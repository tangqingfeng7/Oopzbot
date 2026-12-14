
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))
# 让同目录的测试助手在 discover 与直接运行两种方式下都可导入
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from async_barrier import AsyncBarrier  # noqa: E402

import storage.redis_client as qm  # noqa: E402
from storage.music_queue import QueueManager  # noqa: E402


def _real_client(name: str) -> AsyncMock:
    """构造真实 Redis 客户端替身：命令方法均为异步。"""
    client = AsyncMock(name=name)
    client.ping = AsyncMock(return_value=True)
    client.aclose = AsyncMock()
    return client


async def _settle() -> None:
    """让出若干次事件循环，等待被唤醒的任务推进到下一个阻塞点。"""
    for _ in range(5):
        await asyncio.sleep(0)


class RedisStateMachineTestCase(unittest.IsolatedAsyncioTestCase):
    """保存并还原状态机的模块级状态。"""

    def setUp(self) -> None:
        self._saved = (
            qm._redis_client,
            qm._last_redis_retry,
            qm._redis_generation,
            qm._redis_probe_in_flight,
            qm._redis_probe_token,
            qm._redis_probe_client,
            qm._REDIS_PROBE_WAIT_TIMEOUT,
        )

    def tearDown(self) -> None:
        (
            qm._redis_client,
            qm._last_redis_retry,
            qm._redis_generation,
            qm._redis_probe_in_flight,
            qm._redis_probe_token,
            qm._redis_probe_client,
            qm._REDIS_PROBE_WAIT_TIMEOUT,
        ) = self._saved

    def _reset_state(self, client: object) -> None:
        qm._redis_client = client
        qm._last_redis_retry = 0.0
        qm._redis_probe_in_flight = False
        qm._redis_probe_token = None
        qm._redis_probe_client = None


class RedisFallbackRecoveryTest(RedisStateMachineTestCase):
    async def test_falls_back_to_memory_when_redis_down(self) -> None:
        with patch.object(qm.aioredis, "Redis", side_effect=ConnectionError("down")):
            client = await qm.get_redis_client(force_reset=True)
        self.assertIsInstance(client, qm._InMemoryRedis)

    async def test_recovers_to_real_redis_after_retry_interval(self) -> None:
        with patch.object(qm.aioredis, "Redis", side_effect=ConnectionError("down")):
            fallback = await qm.get_redis_client(force_reset=True)
        self.assertIsInstance(fallback, qm._InMemoryRedis)

        real = _real_client("RealRedis")
        with patch.object(qm.aioredis, "Redis", return_value=real):
            # 冷却期内不应重试
            self.assertIs(await qm.get_redis_client(), fallback)

            qm._last_redis_retry = 0.0
            self.assertIs(await qm.get_redis_client(), real)

    async def test_queue_manager_instances_follow_recovery(self) -> None:
        with patch.object(qm.aioredis, "Redis", side_effect=ConnectionError("down")):
            await qm.get_redis_client(force_reset=True)
            queue = QueueManager(area="test-area")
            self.assertIsInstance(await queue.client(), qm._InMemoryRedis)

        real = _real_client("RealRedis")
        with patch.object(qm.aioredis, "Redis", return_value=real):
            qm._last_redis_retry = 0.0
            self.assertIs(
                await queue.client(), real, "已存在的 QueueManager 应自动切回真实 Redis"
            )

    async def test_retry_failure_keeps_memory_fallback(self) -> None:
        with patch.object(qm.aioredis, "Redis", side_effect=ConnectionError("down")):
            fallback = await qm.get_redis_client(force_reset=True)
            qm._last_redis_retry = 0.0
            self.assertIs(await qm.get_redis_client(), fallback)

    async def test_recovery_probe_waiter_receives_selected_client(self) -> None:
        fallback = qm._InMemoryRedis()
        self._reset_state(fallback)
        entered = asyncio.Event()
        release = asyncio.Event()
        real = _real_client("RecoveredRedis")

        async def blocked_probe():
            entered.set()
            await release.wait()
            return real

        with patch.object(qm, "_try_connect_redis", side_effect=blocked_probe):
            prober = asyncio.create_task(qm.get_redis_client())
            await asyncio.wait_for(entered.wait(), 1)

            waiter = asyncio.create_task(qm.get_redis_client())
            await _settle()
            self.assertFalse(
                waiter.done(), "恢复结果未定时不得交付即将退役的 fallback"
            )

            release.set()
            self.assertIs(await asyncio.wait_for(prober, 1), real)
            self.assertIs(await asyncio.wait_for(waiter, 1), real)

    async def test_unexpected_recovery_probe_error_wakes_waiters(self) -> None:
        fallback = qm._InMemoryRedis()
        self._reset_state(fallback)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def broken_probe():
            entered.set()
            await release.wait()
            raise RuntimeError("unexpected probe failure")

        with patch.object(qm, "_try_connect_redis", side_effect=broken_probe):
            prober = asyncio.create_task(qm.get_redis_client())
            await asyncio.wait_for(entered.wait(), 1)

            waiter = asyncio.create_task(qm.get_redis_client())
            await _settle()
            self.assertFalse(waiter.done())

            release.set()
            self.assertIs(await asyncio.wait_for(prober, 1), fallback)
            self.assertIs(await asyncio.wait_for(waiter, 1), fallback)

        self.assertFalse(qm._redis_probe_in_flight)

    async def test_stale_probe_cannot_overwrite_new_generation(self) -> None:
        first_fallback = qm._InMemoryRedis()
        self._reset_state(first_fallback)
        entered = asyncio.Event()
        release = asyncio.Event()
        stale = _real_client("StaleRealRedis")

        async def blocked_probe():
            entered.set()
            await release.wait()
            return stale

        with patch.object(qm, "_try_connect_redis", side_effect=blocked_probe):
            prober = asyncio.create_task(qm.get_redis_client())
            await asyncio.wait_for(entered.wait(), 1)

            new_fallback = await qm.get_redis_client(force_reset=True)
            self.assertIsInstance(new_fallback, qm._InMemoryRedis)
            self.assertIsNot(new_fallback, first_fallback)

            release.set()
            self.assertIs(await asyncio.wait_for(prober, 1), new_fallback)

        self.assertIs(qm._redis_client, new_fallback)
        stale.aclose.assert_awaited_once_with()

    async def test_probe_wait_timeout_preserves_fallback(self) -> None:
        """探测迟迟不返回时，等待必须有界，且 fallback 与其写入都要保留。"""
        fallback = qm._InMemoryRedis()
        self._reset_state(fallback)
        qm._redis_generation = 10
        entered = asyncio.Event()
        release = asyncio.Event()
        candidate = _real_client("TimedOutCandidate")

        async def blocked_probe():
            entered.set()
            await release.wait()
            return candidate

        with (
            patch.object(qm, "_REDIS_PROBE_WAIT_TIMEOUT", 0.05),
            patch.object(qm, "_try_connect_redis", side_effect=blocked_probe),
        ):
            prober = asyncio.create_task(qm.get_redis_client())
            await asyncio.wait_for(entered.wait(), 1)

            started = qm.time.monotonic()
            selected = await qm.get_redis_client()
            elapsed = qm.time.monotonic() - started

            self.assertIs(selected, fallback)
            self.assertLess(elapsed, 0.5, "探测不返回时等待也必须有界")
            self.assertIsNone(qm._redis_probe_token)
            self.assertIsNone(qm._redis_probe_client)
            self.assertFalse(qm._redis_probe_in_flight)
            self.assertEqual(qm._redis_generation, 11)

            # 超时之后写入 fallback 的数据不得被过期探测的结果冲掉
            await fallback.rpush("after-timeout", "must-survive-old-probe")

            release.set()
            await asyncio.wait_for(prober, 1)

        self.assertIs(qm._redis_client, fallback)
        self.assertEqual(await fallback.llen("after-timeout"), 1)
        candidate.aclose.assert_awaited_once_with()

    async def test_force_reset_closes_idle_real_client_without_closing_replacement(
        self,
    ) -> None:
        old = _real_client("IdleRealRedis")
        replacement = _real_client("ReplacementRedis")
        self._reset_state(old)
        qm._redis_generation = 20

        with patch.object(
            qm, "_try_connect_redis", new=AsyncMock(return_value=replacement)
        ) as probe:
            selected = await qm.get_redis_client(force_reset=True)

        self.assertIs(selected, replacement)
        self.assertIs(qm._redis_client, replacement)
        probe.assert_awaited_once_with()
        old.aclose.assert_awaited_once_with()
        replacement.aclose.assert_not_awaited()

    async def test_stale_health_probe_does_not_close_successor_probe_client(self) -> None:
        """健康探测失败后被新一代取代时，不得关闭仍在被后继探测持有的客户端。"""
        real = _real_client("SharedHealthRedis")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def blocked_failed_health_check() -> bool:
            entered.set()
            await release.wait()
            raise ConnectionError("superseded probe failure")

        real.ping = AsyncMock(side_effect=blocked_failed_health_check)
        self._reset_state(real)
        qm._redis_generation = 40

        prober = asyncio.create_task(qm.get_redis_client())
        await asyncio.wait_for(entered.wait(), 1)

        successor_token = object()
        async with qm._redis_condition:
            qm._redis_generation += 1
            qm._redis_probe_token = successor_token
            qm._redis_probe_client = real
            qm._redis_probe_in_flight = True
            qm._redis_condition.notify_all()

        release.set()
        self.assertIs(await asyncio.wait_for(prober, 1), real)

        self.assertIs(qm._redis_client, real)
        self.assertIs(qm._redis_probe_token, successor_token)
        self.assertIs(qm._redis_probe_client, real)
        real.aclose.assert_not_awaited()

        async with qm._redis_condition:
            qm._redis_probe_token = None
            qm._redis_probe_client = None
            qm._redis_probe_in_flight = False
            qm._redis_condition.notify_all()

    async def test_default_network_timeouts_are_always_applied(self) -> None:
        client = _real_client("Redis")
        with patch.object(qm.aioredis, "Redis", return_value=client) as factory:
            self.assertIs(await qm._try_connect_redis(), client)

        options = factory.call_args.kwargs
        self.assertEqual(options["socket_connect_timeout"], 3.0)
        self.assertEqual(options["socket_timeout"], 5.0)
        self.assertEqual(options["health_check_interval"], 30)

        explicit_none = _real_client("RedisWithExplicitNoneTimeouts")
        with (
            patch.object(
                qm,
                "REDIS_CONFIG",
                {"socket_connect_timeout": None, "socket_timeout": None},
            ),
            patch.object(qm.aioredis, "Redis", return_value=explicit_none) as factory2,
        ):
            self.assertIs(await qm._try_connect_redis(), explicit_none)

        # 配置显式写 None 也不得关掉恢复状态机的网络上界
        self.assertEqual(factory2.call_args.kwargs["socket_connect_timeout"], 3.0)
        self.assertEqual(factory2.call_args.kwargs["socket_timeout"], 5.0)

    async def test_failed_probe_closes_candidate_client(self) -> None:
        client = _real_client("FailedRedis")
        client.ping = AsyncMock(side_effect=TimeoutError("timeout"))

        with patch.object(qm.aioredis, "Redis", return_value=client):
            self.assertIsNone(await qm._try_connect_redis())

        client.aclose.assert_awaited_once_with()

    async def test_runtime_disconnect_enters_fallback_and_can_recover(self) -> None:
        dead = _real_client("DisconnectedRedis")
        dead.ping = AsyncMock(side_effect=ConnectionError("redis went away"))
        self._reset_state(dead)

        fallback = await qm.get_redis_client()
        self.assertIsInstance(fallback, qm._InMemoryRedis)
        self.assertTrue(qm.is_degraded())
        dead.aclose.assert_awaited_once_with()

        real = _real_client("RecoveredRedis")
        qm._last_redis_retry = 0.0
        with patch.object(qm.aioredis, "Redis", return_value=real):
            self.assertIs(await qm.get_redis_client(), real)
        self.assertFalse(qm.is_degraded())


class PlaybackControlRedisSwapTest(unittest.IsolatedAsyncioTestCase):
    """慢速平台解析结束后，提交必须使用恢复后的当前 Redis，并通过进程内直调通知。"""

    async def test_add_song_does_not_write_to_retired_fallback(self) -> None:
        from music.control_service import PlaybackControlService
        from music.web_command import AreaId, AreaWebCommand
        from storage.redis_keys import QUEUE, area_key

        retired = qm._InMemoryRedis()
        recovered = qm._InMemoryRedis()
        current = {"client": retired}
        resolver_entered = asyncio.Event()
        release_resolver = asyncio.Event()
        dispatched: list[object] = []

        async def resolve_url(*_args, **_kwargs):
            resolver_entered.set()
            await release_resolver.wait()
            return "https://example.test/song.mp3"

        platform = Mock(name="SlowPlatform")
        platform.get_song_url = AsyncMock(side_effect=resolve_url)

        async def provider():
            return current["client"]

        async def dispatcher(command):
            dispatched.append(command)
            return True

        service = PlaybackControlService(
            retired,
            redis_provider=provider,
            platform_resolver=lambda _name: platform,
            command_dispatcher=dispatcher,
        )
        task = asyncio.create_task(
            service.add_song(
                area="area-A", body={"id": "1", "name": "song", "artists": "artist"}
            )
        )

        await asyncio.wait_for(resolver_entered.wait(), 1)
        current["client"] = recovered
        release_resolver.set()
        result = await asyncio.wait_for(task, 2)

        self.assertEqual(result, {"ok": True, "position": 1, "name": "song"})
        queue_key = area_key(QUEUE, "area-A")
        self.assertEqual(await retired.llen(queue_key), 0)
        self.assertEqual(await recovered.llen(queue_key), 1)
        self.assertEqual(
            dispatched,
            [
                AreaWebCommand(
                    AreaId("area-A"),
                    "notify",
                    {"name": "song", "artists": "artist", "position": 1},
                )
            ],
        )

    async def test_concurrent_add_song_returns_distinct_atomic_positions(self) -> None:
        from music.control_service import PlaybackControlService
        from storage.redis_keys import QUEUE, area_key

        queue_key = area_key(QUEUE, "area-A")
        barrier = AsyncBarrier(2)
        dispatched: list[Any] = []

        class ConcurrentMemoryRedis(qm._InMemoryRedis):
            async def rpush(self, key: str, *values: object) -> int:
                await barrier.wait()
                return await super().rpush(key, *values)

        async def dispatcher(command):
            dispatched.append(command)
            return True

        client = ConcurrentMemoryRedis()
        platform = Mock(name="Platform")
        platform.get_song_url = AsyncMock(return_value="https://example.test/song.mp3")
        service = PlaybackControlService(
            client,
            platform_resolver=lambda _name: platform,
            command_dispatcher=dispatcher,
        )

        results = await asyncio.gather(
            *(
                service.add_song(
                    area="area-A",
                    body={"id": sid, "name": f"song-{sid}", "artists": "artist"},
                )
                for sid in ("1", "2")
            )
        )

        self.assertEqual(sorted(cast("int", r["position"]) for r in results), [1, 2])
        self.assertEqual(await client.llen(queue_key), 2)
        queued = [json.loads(str(raw)) for raw in await client.lrange(queue_key, 0, -1)]
        self.assertEqual(sorted(c.payload["position"] for c in dispatched), [1, 2])
        by_pos = {c.payload["position"]: c.payload["name"] for c in dispatched}
        self.assertEqual([by_pos[1], by_pos[2]], [song["name"] for song in queued])


class QueueManagerAppendPositionTest(unittest.IsolatedAsyncioTestCase):
    async def test_add_to_queue_uses_rpush_return_value_directly(self) -> None:
        client = AsyncMock(name="Redis")
        client.rpush = AsyncMock(return_value=3)
        client.pipeline = Mock()
        with patch.object(qm, "get_redis_client", new=AsyncMock(return_value=client)):
            queue = QueueManager(area="area-A")
            position = await queue.add_to_queue({"name": "song"})

        self.assertEqual(position, 2)
        client.rpush.assert_awaited_once()
        client.pipeline.assert_not_called()


class _FakeRemoteRedis:
    """模拟独立远端 Redis 服务器（非 _InMemoryRedis 子类），用于验证断线恢复队列合并。"""

    def __init__(self) -> None:
        self._store = qm._InMemoryRedis()
        self.ping_ok = True
        self.fail_on_key: str | None = None
        self.closed = False
        self.receipts: dict[str, tuple[str, int, int, int, int]] = {}

    async def ping(self) -> bool:
        if not self.ping_ok:
            raise ConnectionError("remote redis down")
        return True

    async def aclose(self) -> None:
        self.closed = True

    async def eval(self, script, numkeys, key, receipt, batch, revision, clear_version, *items):
        previous = self.receipts.get(receipt)
        if previous and previous[:2] == (batch, revision):
            return 0
        queue = await self.lrange(key, 0, -1)
        start, tail = len(queue), []
        if clear_version and (not previous or previous[0] != batch or previous[2] != clear_version):
            start = 0
        elif previous and previous[0] == batch:
            start = min(len(queue), previous[3])
            tail = queue[start + previous[4]:]
        if key == self.fail_on_key:
            raise ConnectionError("redis died during merge")
        await self.delete(key)
        values = [*queue[:start], *items, *tail]
        if values:
            await self.rpush(key, *values)
        self.receipts[receipt] = (batch, revision, clear_version, start, len(items))
        return 1

    async def rpush(self, key: str, *values: object) -> int:
        return await self._store.rpush(key, *values)

    async def lpush(self, key: str, *values: object) -> int:
        return await self._store.lpush(key, *values)

    async def lrange(self, key: str, start: int, end: int) -> list[object]:
        return await self._store.lrange(key, start, end)

    async def llen(self, key: str) -> int:
        return await self._store.llen(key)

    async def lpop(self, key: str) -> object | None:
        return await self._store.lpop(key)

    async def lindex(self, key: str, index: int) -> object | None:
        return await self._store.lindex(key, index)

    async def delete(self, *keys: str) -> int:
        return await self._store.delete(*keys)

    async def get(self, key: str) -> object | None:
        return await self._store.get(key)

    async def set(self, key: str, value: object, **kwargs: Any) -> None:
        await self._store.set(key, value, **kwargs)


class RedisRecoveryQueueMergeTest(RedisStateMachineTestCase):
    """Redis 断线恢复时，应按域合并未消费的离线点歌并同步离线清空，再对外暴露新客户端。"""

    async def test_area_left_during_outage_is_not_restored_on_recovery(self) -> None:
        from web.admin.shared._area import _forget_area
        from web.link_token import get_active_area, set_active_area
        from web.runtime import WebRuntimeState, bind_request_runtime

        remote = _FakeRemoteRedis()
        self._reset_state(remote)
        await set_active_area("A", remote)
        remote.ping_ok = False
        with bind_request_runtime(WebRuntimeState()):
            await _forget_area("B")
            self.assertEqual(await get_active_area(await qm.get_redis_client()), "A")
            await _forget_area("A")
        remote.ping_ok = True
        qm._last_redis_retry = 0
        with patch.object(qm, "_try_connect_redis", AsyncMock(return_value=remote)):
            self.assertIs(await qm.get_redis_client(), remote)
        self.assertEqual(await get_active_area(remote), "")

    async def test_recovery_keeps_offline_settings_and_refreshes_player(self) -> None:
        from music.control_service import PlaybackControlService
        from music.handler import MusicHandler
        from storage.redis_keys import PLAY_MODE, VOLUME, area_key
        from web.runtime import WebRuntimeState

        remote = _FakeRemoteRedis()
        await remote.set(area_key(PLAY_MODE, "A"), "stop")
        await remote.set(area_key(PLAY_MODE, "B"), "single")
        await remote.set(VOLUME, "85")
        self._reset_state(remote)
        remote.ping_ok = False
        runtime = WebRuntimeState()
        offline = await runtime.get_redis()
        controls = PlaybackControlService(offline)
        a, b = QueueManager("A"), QueueManager("B")
        handler = MusicHandler.__new__(MusicHandler)
        self.assertEqual(await handler.get_play_mode(b), "list")
        await controls.control(action="mode", area="A", payload={"value": "list"})
        await controls.control(action="volume", payload={"value": 20})
        await a.add_to_queue({"name": "待播"})

        remote.ping_ok = True
        qm._last_redis_retry = 0
        with runtime.subscribe_playback("A") as changed, patch.object(
            qm, "_try_connect_redis", AsyncMock(return_value=remote)
        ):
            self.assertIs(await runtime.get_redis(), remote)
            self.assertTrue(changed.is_set())
            changed.clear()
            await runtime.get_redis()
            self.assertFalse(changed.is_set())
        self.assertEqual(await remote.get(VOLUME), "20")
        self.assertEqual(await b.get_play_mode(), "single")
        song, source = await handler._dequeue_next_song(True, {"name": "当前"}, queue=a)
        self.assertEqual(source, "queue")
        self.assertEqual((song or {}).get("name"), "待播")

    async def test_config_reload_only_reconnects_for_changed_redis_options(self) -> None:
        from copy import deepcopy

        from core import settings
        from core.area_config import get_area_registry
        from web.admin import config
        from web.runtime import WebRuntimeState

        saved = deepcopy(settings.SECTION_CONTAINERS)
        self.addCleanup(get_area_registry().reload)
        self.addCleanup(settings.apply_settings, saved)
        self.addCleanup(settings.set_env_locked_fields, settings.get_env_locked_fields())
        self._reset_state(None)
        runtime = AsyncMock(spec=WebRuntimeState)
        runtime.refresh_music_platforms.return_value = {}
        runtime.reset_redis.side_effect = WebRuntimeState().reset_redis
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {}, clear=True),
            patch.object(config.cfg, "CONFIG_FILE_PATH", str(Path(directory) / "settings.yaml")),
            patch.object(qm, "_try_connect_redis", new=AsyncMock(return_value=None)),
            patch.object(config, "_get_sender", return_value=None),
        ):
            path = Path(config.cfg.CONFIG_FILE_PATH)
            path.write_text("redis: {db: 0}\n", encoding="utf-8")
            config.cfg.reload_config_from_file()
            queue = QueueManager("A")
            await queue.add_to_queue({"name": "离线歌曲"})
            request = cast(
                Any,
                SimpleNamespace(
                    cookies={},
                    url=SimpleNamespace(scheme="http"),
                    headers={},
                ),
            )
            for content in ("redis: {db: 0}\n", "music: {default_volume: 37}\n"):
                path.write_text(content, encoding="utf-8")
                response = await config.admin_reset_config_overrides(request, runtime)
                self.assertTrue(json.loads(bytes(response.body))["ok"])
                runtime.reset_redis.assert_not_awaited()
                self.assertEqual([s["name"] for s in await queue.get_queue()], ["离线歌曲"])
            fallback = qm._redis_client
            path.write_text("redis: {socket_timeout: 10}\n", encoding="utf-8")
            response = await config.admin_reset_config_overrides(request, runtime)
            self.assertTrue(json.loads(bytes(response.body))["ok"])
            runtime.reset_redis.assert_awaited_once_with(force=True)
            self.assertIs(qm._redis_client, fallback)
            self.assertEqual([s["name"] for s in await queue.get_queue()], ["离线歌曲"])
            runtime.reset_redis.reset_mock()
            path.write_text("redis: {db: 1}\n", encoding="utf-8")
            response = await config.admin_reset_config_overrides(request, runtime)
            self.assertTrue(json.loads(bytes(response.body))["ok"])
            runtime.reset_redis.assert_awaited_once_with(force=True)
            self.assertEqual(await queue.get_queue(), [])

    async def test_partial_merge_keeps_all_areas_usable_and_retries_latest_queues(self) -> None:
        from storage.redis_keys import QUEUE, area_key

        fallback = qm._InMemoryRedis()
        self._reset_state(fallback)
        qm._last_redis_retry = qm.time.monotonic()
        a, b, c = (QueueManager(name) for name in ("A", "B", "C"))
        remote = _FakeRemoteRedis()
        key_a, key_b, key_c = (area_key(QUEUE, name) for name in ("A", "B", "C"))
        for key in (key_a, key_b, key_c):
            await remote.rpush(key, json.dumps({"name": "原有歌曲"}))
        await a.add_to_queue({"name": "第一首"})
        await a.add_to_queue({"name": "重复曲目"})
        await b.add_to_queue({"name": "稍后清空"})
        await c.add_to_queue({"name": "最后的域"})
        merge = remote.eval

        async def lose_reply(script, numkeys, key, *args):
            await merge(script, numkeys, key, *args)
            if key == key_b:
                raise ConnectionError("Redis 已写入，回执中断")
            return 1

        with patch.object(qm, "_try_connect_redis", new=AsyncMock(return_value=remote)):
            qm._last_redis_retry = 0.0
            with patch.object(remote, "eval", side_effect=lose_reply):
                self.assertIs(await qm.get_redis_client(), fallback)
            self.assertEqual([s["name"] for s in await a.get_queue()], ["第一首", "重复曲目"])
            self.assertEqual(await b.get_queue_length(), 1)
            self.assertEqual(await c.get_queue_length(), 1)
            popped = await a.play_next()
            self.assertIsNotNone(popped)
            assert popped is not None
            self.assertEqual(popped["name"], "第一首")
            await a.add_to_queue({"name": "重复曲目"})
            await b.clear_queue()
            await b.add_to_queue({"name": "清空后"})
            qm._last_redis_retry = 0.0
            self.assertIs(await qm.get_redis_client(), remote)

        self.assertEqual([s["name"] for s in await a.get_queue()], ["原有歌曲", "重复曲目", "重复曲目"])
        self.assertEqual([s["name"] for s in await b.get_queue()], ["清空后"])
        self.assertEqual([s["name"] for s in await c.get_queue()], ["原有歌曲", "最后的域"])

    async def test_recovery_merges_offline_additions_and_clears_per_area(self) -> None:
        from storage.redis_keys import QUEUE, area_key

        remote = _FakeRemoteRedis()
        # 断线前远端 Redis 已存有四个域的队列
        await remote.rpush(area_key(QUEUE, "area-A"), json.dumps({"name": "OldA1"}), json.dumps({"name": "OldA2"}))
        await remote.rpush(area_key(QUEUE, "area-B"), json.dumps({"name": "OldB1"}), json.dumps({"name": "OldB2"}))
        await remote.rpush(area_key(QUEUE, "area-C"), json.dumps({"name": "OldC1"}))
        await remote.rpush(area_key(QUEUE, "area-D"), json.dumps({"name": "OldD1"}))

        # 模拟 Redis 断线并降级到内存队列
        remote.ping_ok = False
        self._reset_state(remote)
        fallback = await qm.get_redis_client()
        self.assertIsInstance(fallback, qm._InMemoryRedis)

        qa = QueueManager("area-A")
        qb = QueueManager("area-B")
        qc = QueueManager("area-C")
        qd = QueueManager("area-D")

        # 断线期间操作：
        # - area-A 点了两首新歌，其中第一首已消费播放，仅剩 NewA2 未消费
        await qa.add_to_queue({"name": "NewA1"})
        await qa.add_to_queue({"name": "NewA2"})
        consumed = await qa.play_next()
        self.assertIsNotNone(consumed)
        assert consumed is not None
        self.assertEqual(consumed["name"], "NewA1")
        # - area-B 清空队列后又点了新歌 AfterClearB1
        await qb.clear_queue()
        await qb.add_to_queue({"name": "AfterClearB1"})
        # - area-C 仅清空队列
        await qc.clear_queue()
        # - area-D 离线期间未操作

        # Redis 恢复上线
        remote.ping_ok = True
        remote.closed = False
        qm._last_redis_retry = 0.0
        with patch.object(qm, "_try_connect_redis", new=AsyncMock(return_value=remote)):
            recovered = await qm.get_redis_client()

        self.assertIs(recovered, remote)
        self.assertFalse(qm.is_degraded())
        self.assertEqual(
            [s["name"] for s in await qa.get_queue()],
            ["OldA1", "OldA2", "NewA2"],
        )
        self.assertEqual(
            [s["name"] for s in await qb.get_queue()],
            ["AfterClearB1"],
        )
        self.assertEqual(await qc.get_queue(), [])
        self.assertEqual(
            [s["name"] for s in await qd.get_queue()],
            ["OldD1"],
        )

    async def test_merge_failure_keeps_fallback_and_retries_without_losing_songs(self) -> None:
        from storage.redis_keys import QUEUE, area_key

        fallback = qm._InMemoryRedis()
        self._reset_state(fallback)
        qm._last_redis_retry = qm.time.monotonic()
        qa, qb = QueueManager("A"), QueueManager("B")
        await qa.add_to_queue({"name": "OfflineSong"})
        await qb.add_to_queue({"name": "OtherSong"})

        flaky = _FakeRemoteRedis()
        flaky.fail_on_key = area_key(QUEUE, "B")
        qm._last_redis_retry = 0.0
        with patch.object(qm, "_try_connect_redis", new=AsyncMock(return_value=flaky)):
            selected = await qm.get_redis_client()

        # 合并失败不得切回，且必须关闭失败候选并保留离线歌曲
        self.assertIs(selected, fallback)
        self.assertTrue(flaky.closed)
        self.assertEqual(await flaky.llen(area_key(QUEUE, "A")), 1)
        self.assertEqual([s["name"] for s in await qa.get_queue()], ["OfflineSong"])

        # 远端重启后丢失上次进度，两个域都需要补回。
        healthy = _FakeRemoteRedis()
        qm._last_redis_retry = 0.0
        with patch.object(qm, "_try_connect_redis", new=AsyncMock(return_value=healthy)):
            recovered = await qm.get_redis_client()

        self.assertIs(recovered, healthy)
        self.assertEqual([s["name"] for s in await qa.get_queue()], ["OfflineSong"])
        self.assertEqual([s["name"] for s in await qb.get_queue()], ["OtherSong"])

    async def test_cancelling_health_probe_preserves_healthy_client_and_wakes_waiters(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        real = _real_client("HealthyRedis")
        ping_calls = 0

        async def slow_ping() -> bool:
            nonlocal ping_calls
            ping_calls += 1
            if ping_calls == 1:
                entered.set()
                await release.wait()
            return True

        real.ping = AsyncMock(side_effect=slow_ping)
        self._reset_state(real)

        prober = asyncio.create_task(qm.get_redis_client())
        await asyncio.wait_for(entered.wait(), 1)

        prober.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await prober

        self.assertFalse(qm.is_degraded())
        self.assertFalse(qm._redis_probe_in_flight)
        real.aclose.assert_not_awaited()

        # 后续请求仍能拿到同一个健康客户端，不会发生误关闭或误降级
        release.set()
        self.assertIs(await qm.get_redis_client(), real)
        self.assertFalse(qm.is_degraded())
        real.aclose.assert_not_awaited()

    async def test_stop_discovers_disconnect_and_clears_remote_state_on_recovery(self) -> None:
        from music.handler import MusicHandler
        from music.playback_engine import PlaybackEngine

        remote = _FakeRemoteRedis()
        self._reset_state(remote)
        queue = QueueManager("area-A")
        await queue.set_current({"name": "old"})
        await queue.set_play_state({"paused": True})
        await queue.add_to_queue({"name": "next"})
        handler = MusicHandler.__new__(MusicHandler)
        handler._playback_lock = asyncio.Lock()
        handler._voice_channel_id = "vc-A"
        handler._voice_channel_area = "area-A"
        handler._playback_generation = 1
        handler._queue_cache = {"area-A": queue}
        handler.voice = Mock(available=True, service=Mock(stop=AsyncMock()))
        handler.sender = Mock(playing_state=None, send_message=AsyncMock())
        handler._leave_current_voice_channel = AsyncMock()
        handler.playback = PlaybackEngine(handler)
        self.addCleanup(handler.playback.close_sync_hook)

        remote.ping_ok = False
        await handler.stop_play("text-A", "area-A")
        self.assertTrue(qm.is_degraded())
        self.assertIsNone(await queue.get_current())

        remote.ping_ok = True
        remote.closed = False
        qm._last_redis_retry = 0.0
        with patch.object(qm, "_try_connect_redis", new=AsyncMock(return_value=remote)):
            self.assertIs(await qm.get_redis_client(), remote)
        self.assertIsNone(await queue.get_current())
        self.assertIsNone(await queue.get_play_state())
        self.assertEqual([s["name"] for s in await queue.get_queue()], ["next"])


if __name__ == "__main__":
    unittest.main()
