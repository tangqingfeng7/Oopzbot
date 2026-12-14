from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
for p in (str(REPO_ROOT), str(SRC_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from bot.area_join_notifier import _run_join_poll_loop  # noqa: E402
from bot.moderation_service import ModerationService  # noqa: E402
from bot.target_resolution import (  # noqa: E402
    TargetResolutionService,
)
from core.area_config import AreaConfig, AreaConfigRegistry  # noqa: E402
from music import PlaybackControlService  # noqa: E402
from music.handler import MusicHandler  # noqa: E402
from music.netease import NeteaseCloud  # noqa: E402
from music.playback_engine import PlaybackEngine  # noqa: E402
from music.web_control import WebControlExecutor  # noqa: E402
from plugin_host.loader import load_plugin  # noqa: E402
from plugin_host.plugin_config import PluginConfig  # noqa: E402
from plugin_host.plugin_operation import PluginOperationCode  # noqa: E402
from plugin_host.registry import PluginRegistry  # noqa: E402
from storage.memory_fallback import _InMemoryRedis  # noqa: E402
from storage.music_queue import QueueManager, queue_item_fingerprint  # noqa: E402
from storage.redis_keys import (  # noqa: E402
    QUEUE,
    VOLUME,
    WEB_TOKEN_COOKIE,
    area_key,
)
from web import config as cfg  # noqa: E402
from web.admin.shared import _area as admin_area_mod  # noqa: E402
from web.link_token import set_active_area, set_token  # noqa: E402
from web.player import create_web_app  # noqa: E402
from web.runtime import WebRuntimeState  # noqa: E402


def _make_admin_client(redis: _InMemoryRedis, *, sender=None, music=None) -> tuple[TestClient, WebRuntimeState]:
    runtime = WebRuntimeState(redis_override=redis, sender=sender, music=music)
    app = create_web_app(runtime=runtime)
    client = TestClient(app)
    return client, runtime


async def _seed_admin_cookie(redis: _InMemoryRedis, client: TestClient) -> None:
    token = "test-admin-session-token"
    await redis.set(cfg.admin_session_key(token), "1", ex=3600)
    client.cookies.set(cfg.admin_cookie_name(), token)


async def _seed_player_cookie(redis: _InMemoryRedis, client: TestClient) -> None:
    await set_token("test-player-token", redis_client=redis)
    client.cookies.set(WEB_TOKEN_COOKIE, "test-player-token")


class MustFix1ModerationDurationTest(unittest.IsolatedAsyncioTestCase):
    async def test_admin_mute_and_mute_mic_use_minutes_and_real_sdk_tiers(self) -> None:
        redis = _InMemoryRedis()
        mute_user = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        mute_mic = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        sender = SimpleNamespace(
            bot=SimpleNamespace(
                moderation=SimpleNamespace(mute_user=mute_user, mute_mic=mute_mic),
                areas=SimpleNamespace(cache=SimpleNamespace(invalidate_area_members_pages=Mock())),
            ),
        )
        client, _ = _make_admin_client(redis, sender=sender)
        await _seed_admin_cookie(redis, client)

        with patch.dict(cfg.WEB_PLAYER_CONFIG, {"admin_enabled": True, "admin_password": "pw"}):
            # 后台提交 5 分钟 -> SDK 收到 5（而非 300 放大成 1 天）
            res_text = client.post("/admin/api/members/u1/mute", json={"area": "A1", "duration": 5})
            self.assertEqual(res_text.status_code, 200)
            body_text = res_text.json()
            self.assertTrue(body_text["ok"])
            self.assertEqual(body_text["duration_minutes"], 5)
            self.assertEqual(body_text["duration_label"], "5分钟")
            self.assertIn("5分钟", body_text["message"])
            mute_user.assert_awaited_once_with("A1", "u1", duration=5)

            # 省略 duration 的默认禁麦为 5 分钟（受支持档位），而不是旧的 10 分钟放大到 1 小时
            res_mic = client.post("/admin/api/members/u1/mute-mic", json={"area": "A1"})
            self.assertEqual(res_mic.status_code, 200)
            body_mic = res_mic.json()
            self.assertTrue(body_mic["ok"])
            self.assertEqual(body_mic["duration_minutes"], 5)
            self.assertEqual(body_mic["duration_label"], "5分钟")
            mute_mic.assert_awaited_once_with("A1", "u1", duration=5)

            # 非正数 duration 返回 400
            bad = client.post("/admin/api/members/u1/mute", json={"area": "A1", "duration": 0})
            self.assertEqual(bad.status_code, 400)

    async def test_chat_command_defaults_to_5m_and_reports_effective_tier(self) -> None:
        resolver_svc = TargetResolutionService(SimpleNamespace(sender=None))
        uid, duration = await resolver_svc.parse_mute_args("(met)uid123(met)", area="A1")
        self.assertEqual(uid, "uid123")
        self.assertEqual(duration, 5)

        mute_user = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        mute_mic = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        send_message = AsyncMock()
        sender = SimpleNamespace(
            bot=SimpleNamespace(
                moderation=SimpleNamespace(mute_user=mute_user, mute_mic=mute_mic),
                areas=SimpleNamespace(cache=SimpleNamespace(invalidate_area_members_pages=Mock())),
            ),
            send_message=send_message,
        )
        mod_svc = ModerationService(cast(Any, SimpleNamespace(sender=sender)))
        await mod_svc.mute_user("uid-123", 10, "C1", "A1")
        # 传入 10 分钟按 SDK 向上选档为 1 小时（60 分钟），并在回执里显示实际时长
        mute_user.assert_awaited_once_with("A1", "uid-123", duration=60)
        self.assertIn("1小时", send_message.await_args_list[-1].args[0])

        await mod_svc.mute_mic("uid-123", "C1", "A1")
        mute_mic.assert_awaited_once_with("A1", "uid-123", duration=5)
        self.assertIn("5分钟", send_message.await_args_list[-1].args[0])

        # 非正数时长直接报错，不调用 SDK
        mute_user.reset_mock()
        await mod_svc.mute_user("uid-123", 0, "C1", "A1")
        mute_user.assert_not_awaited()
        self.assertIn("大于 0", send_message.await_args_list[-1].args[0])

    def test_members_page_ui_uses_real_sdk_minute_tiers(self) -> None:
        content = (REPO_ROOT / "ui" / "src" / "admin" / "pages" / "MembersPage.tsx").read_text(encoding="utf-8")
        self.assertNotIn("sec: 300", content)
        self.assertIn("minutes: 1", content)
        self.assertIn("minutes: 5", content)
        self.assertIn("minutes: 60", content)
        self.assertIn("minutes: 1440", content)
        self.assertIn("minutes: 4320", content)
        self.assertIn("minutes: 10080", content)


class MustFix2QueueGuardAndAreaBindingTest(unittest.IsolatedAsyncioTestCase):
    async def test_admin_queue_reads_only_requested_page_and_keeps_absolute_indices(self) -> None:
        redis = _InMemoryRedis()
        await set_active_area("AREA_A", redis_client=redis)
        key = area_key(QUEUE, "AREA_A")
        raw = json.dumps({"song_id": "1", "name": "Same Song"}).encode()
        await redis.rpush(key, *([raw] * 12))
        client, _ = _make_admin_client(redis)
        await _seed_admin_cookie(redis, client)
        with (
            patch.dict(cfg.WEB_PLAYER_CONFIG, {"admin_enabled": True, "admin_password": "pw"}),
            patch.object(redis, "lrange", wraps=redis.lrange) as read,
        ):
            page = client.get("/admin/api/queue?page=9&page_size=10").json()
            read.assert_awaited_once_with(key, 10, 19)
        self.assertEqual((page["total"], page["page"], page["pages"]), (12, 2, 2))
        self.assertEqual([song["index"] for song in page["queue"]], [10, 11])
        stored = await redis.lrange(key, 0, -1)
        self.assertEqual(stored[:10], [raw] * 10)
        self.assertNotEqual(stored[10], stored[11])
        self.assertEqual(
            [song["item_token"] for song in page["queue"]],
            [queue_item_fingerprint(entry) for entry in stored[10:]],
        )

    async def test_stale_queue_index_rejected_for_both_admin_and_public_player(self) -> None:
        redis = _InMemoryRedis()
        await set_active_area("AREA_A", redis_client=redis)
        songs = [
            {"song_id": "1", "name": "Song A", "artists": "Art", "platform": "netease"},
            {"song_id": "2", "name": "Song B", "artists": "Art", "platform": "netease"},
            {"song_id": "3", "name": "Song C", "artists": "Art", "platform": "netease"},
        ]
        for s in songs:
            await redis.rpush(area_key(QUEUE, "AREA_A"), json.dumps(s, ensure_ascii=False))

        client, _ = _make_admin_client(redis)
        await _seed_admin_cookie(redis, client)
        await _seed_player_cookie(redis, client)

        with patch.dict(cfg.WEB_PLAYER_CONFIG, {"admin_enabled": True, "admin_password": "pw"}):
            # 页面加载 [A, B, C]，记住 B 在旧索引 1 的 item_token
            q_before = client.get("/admin/api/queue").json()["queue"]
            b_token = q_before[1]["item_token"]
            pub_before = client.get("/api/queue?area=AREA_A").json()["queue"]
            self.assertEqual(pub_before[1]["item_token"], b_token)

            # A 自然出队，队列变成 [B, C]
            await redis.lpop(area_key(QUEUE, "AREA_A"))

            # 后台用旧 index=1（现在实际是 C）+ B 的 token 点击删除 -> 必须拒绝，C 和 B 都保留
            res_admin = client.post(
                "/admin/api/queue/action",
                json={"area": "AREA_A", "action": "remove", "index": 1, "item_token": b_token},
            ).json()
            self.assertFalse(res_admin["ok"])
            self.assertEqual(res_admin["code"], "queue_changed")
            self.assertEqual([x["name"] for x in res_admin["queue"]], ["Song B", "Song C"])

            # 公开播放器同样拒绝
            res_pub = client.post(
                "/api/queue/action?area=AREA_A",
                json={"action": "top", "index": 1, "item_token": b_token},
            ).json()
            self.assertFalse(res_pub["ok"])
            self.assertEqual(res_pub["code"], "queue_changed")

            # 队列仍然完整保持 [B, C]
            remaining = [json.loads(str(x))["name"] for x in await redis.lrange(area_key(QUEUE, "AREA_A"), 0, -1)]
            self.assertEqual(remaining, ["Song B", "Song C"])

    async def test_clear_queue_respects_displayed_area_after_active_area_switches(self) -> None:
        redis = _InMemoryRedis()
        await set_active_area("AREA_NEW", redis_client=redis)
        await redis.rpush(area_key(QUEUE, "AREA_OLD"), json.dumps({"song_id": "1", "name": "OldSong"}))
        await redis.rpush(area_key(QUEUE, "AREA_NEW"), json.dumps({"song_id": "2", "name": "NewSong"}))

        client, _ = _make_admin_client(redis)
        await _seed_admin_cookie(redis, client)

        with patch.dict(cfg.WEB_PLAYER_CONFIG, {"admin_enabled": True, "admin_password": "pw"}):
            res = client.post("/admin/api/queue/clear", json={"area": "AREA_OLD"}).json()
            self.assertTrue(res["ok"])

        self.assertEqual(await redis.llen(area_key(QUEUE, "AREA_OLD")), 0)
        self.assertEqual(await redis.llen(area_key(QUEUE, "AREA_NEW")), 1)

    async def test_duplicate_song_entries_get_distinct_item_tokens(self) -> None:
        redis = _InMemoryRedis()
        await set_active_area("AREA_A", redis_client=redis)
        platform = SimpleNamespace(get_song_url=AsyncMock(return_value="https://example.com/b.mp3"))
        svc = PlaybackControlService(redis, platform_resolver=lambda _name: platform)

        for sid, name in (("1", "Song A"), ("2", "Song B"), ("3", "Song C"), ("2", "Song B")):
            res = await svc.add_song(
                body={"id": sid, "name": name, "artists": "Art", "platform": "netease", "duration": 180000},
                area="AREA_A",
            )
            self.assertTrue(res["ok"])

        client, _ = _make_admin_client(redis)
        await _seed_admin_cookie(redis, client)
        with patch.dict(cfg.WEB_PLAYER_CONFIG, {"admin_enabled": True, "admin_password": "pw"}):
            q_before = client.get("/admin/api/queue").json()["queue"]
            self.assertEqual([x["name"] for x in q_before], ["Song A", "Song B", "Song C", "Song B"])
            b1_token = q_before[1]["item_token"]
            b2_token = q_before[3]["item_token"]
            self.assertNotEqual(b1_token, b2_token)

            # A 和第一条 B 出队，队列变成 [C, B2]（现在位置 1 是 B2）
            await redis.lpop(area_key(QUEUE, "AREA_A"))
            await redis.lpop(area_key(QUEUE, "AREA_A"))

            # 用旧页面第一条 B 的 (index=1, token=b1_token) 删除 -> 必须拒绝，B2 保留
            res = client.post(
                "/admin/api/queue/action",
                json={"area": "AREA_A", "action": "remove", "index": 1, "item_token": b1_token},
            ).json()
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "queue_changed")
            self.assertEqual([x["name"] for x in res["queue"]], ["Song C", "Song B"])
            self.assertEqual(res["queue"][1]["item_token"], b2_token)

    async def test_legacy_duplicate_queue_items_and_missing_item_token_are_protected(self) -> None:
        redis = _InMemoryRedis()
        await set_active_area("AREA_A", redis_client=redis)
        # 模拟升级前遗留在 Redis 里、没有 queue_item_id 的 [A, B, C, B]
        legacy_a = json.dumps({"song_id": "1", "name": "Song A", "platform": "netease"}, ensure_ascii=False)
        legacy_b = json.dumps({"song_id": "2", "name": "Song B", "platform": "netease"}, ensure_ascii=False)
        legacy_c = json.dumps({"song_id": "3", "name": "Song C", "platform": "netease"}, ensure_ascii=False)
        for raw in (legacy_a, legacy_b, legacy_c, legacy_b):
            await redis.rpush(area_key(QUEUE, "AREA_A"), raw)

        client, _ = _make_admin_client(redis)
        await _seed_admin_cookie(redis, client)
        await _seed_player_cookie(redis, client)

        with patch.dict(cfg.WEB_PLAYER_CONFIG, {"admin_enabled": True, "admin_password": "pw"}):
            # 1) 公开 API 与后台 API 省略 item_token 必须直接拒绝，队列不动
            pub_no_token = client.post(
                "/api/queue/action?area=AREA_A",
                json={"action": "remove", "index": 1},
            ).json()
            self.assertFalse(pub_no_token["ok"])
            self.assertEqual(pub_no_token["code"], "missing_item_token")

            admin_no_token = client.post(
                "/admin/api/queue/action",
                json={"area": "AREA_A", "action": "top", "index": 1},
            ).json()
            self.assertFalse(admin_no_token["ok"])
            self.assertEqual(admin_no_token["code"], "missing_item_token")

            # 2) 重新写入未补齐 ID 的旧队列：绕过读取直接用重复旧 B 的指纹删除 -> 必须拒绝（ambiguous -> queue_changed）
            await redis.delete(area_key(QUEUE, "AREA_A"))
            for raw in (legacy_a, legacy_b, legacy_c, legacy_b):
                await redis.rpush(area_key(QUEUE, "AREA_A"), raw)
            legacy_b_fp = queue_item_fingerprint(legacy_b)
            direct_res = client.post(
                "/api/queue/action?area=AREA_A",
                json={"action": "remove", "index": 1, "item_token": legacy_b_fp},
            ).json()
            self.assertFalse(direct_res["ok"])
            self.assertEqual(direct_res["code"], "queue_changed")
            self.assertEqual(await redis.llen(area_key(QUEUE, "AREA_A")), 4)

            # 3) 打开后台队列页后，旧条目被原子补齐独立 queue_item_id，两条 B 拿到不同 item_token
            q_after = client.get("/admin/api/queue").json()["queue"]
            b1_token = q_after[1]["item_token"]
            b2_token = q_after[3]["item_token"]
            self.assertNotEqual(b1_token, b2_token)

            # 等 A 和第一条 B 出队，再用旧页面第一条 B 的 (index=1, b1_token) 删除 -> 必须拒绝，B2 保留
            await redis.lpop(area_key(QUEUE, "AREA_A"))
            await redis.lpop(area_key(QUEUE, "AREA_A"))
            stale_res = client.post(
                "/admin/api/queue/action",
                json={"area": "AREA_A", "action": "remove", "index": 1, "item_token": b1_token},
            ).json()
            self.assertFalse(stale_res["ok"])
            self.assertEqual(stale_res["code"], "queue_changed")
            self.assertEqual([x["name"] for x in stale_res["queue"]], ["Song C", "Song B"])

            # 使用 B2 自己的 token 仍可正常操作
            ok_res = client.post(
                "/admin/api/queue/action",
                json={"area": "AREA_A", "action": "remove", "index": 1, "item_token": b2_token},
            ).json()
            self.assertTrue(ok_res["ok"])
            self.assertEqual([x["name"] for x in ok_res["queue"]], ["Song C"])

    async def test_legacy_queue_id_backfill_timeout_withholds_token_and_rejects_stale_delete(self) -> None:
        redis = _InMemoryRedis()
        await set_active_area("AREA_A", redis_client=redis)
        legacy_a = json.dumps({"song_id": "1", "name": "Song A", "platform": "netease"}, ensure_ascii=False)
        legacy_b = json.dumps({"song_id": "2", "name": "Song B", "platform": "netease"}, ensure_ascii=False)
        legacy_c = json.dumps({"song_id": "3", "name": "Song C", "platform": "netease"}, ensure_ascii=False)
        for raw in (legacy_a, legacy_b, legacy_c, legacy_b):
            await redis.rpush(area_key(QUEUE, "AREA_A"), raw)

        # 用带超时 eval 的 Redis 包装器模拟：lrange 成功，但补 ID 的 EVAL 超时且未写入
        class _TimeoutEvalRedis:
            async def llen(self, key: str):
                return await redis.llen(key)

            async def lrange(self, key: str, start: int, end: int):
                return await redis.lrange(key, start, end)

            async def get(self, key: str):
                return await redis.get(key)

            async def eval(self, *_args, **_kwargs):
                raise asyncio.TimeoutError("EVAL ensure_ids timeout")

        client, runtime = _make_admin_client(redis)
        await _seed_admin_cookie(redis, client)
        await _seed_player_cookie(redis, client)

        with (
            patch.dict(cfg.WEB_PLAYER_CONFIG, {"admin_enabled": True, "admin_password": "pw"}),
            patch.object(runtime, "get_redis", AsyncMock(return_value=_TimeoutEvalRedis())),
        ):
            # 1) 补 ID 超时时仍可展示原列表，但不给缺 ID 的旧条目发放可操作 token
            admin_q = client.get("/admin/api/queue").json()["queue"]
            self.assertEqual([x["name"] for x in admin_q], ["Song A", "Song B", "Song C", "Song B"])
            self.assertTrue(all(x["item_token"] == "" for x in admin_q))

            pub_q = client.get("/api/queue?area=AREA_A").json()["queue"]
            self.assertEqual([x["name"] for x in pub_q], ["Song A", "Song B", "Song C", "Song B"])
            self.assertTrue(all(x["item_token"] == "" for x in pub_q))

        # 2) 等 A 和第一条 B 出队，队列里只剩 [C, B2]（已无重复项），绕过前端用旧 B 指纹删位置 1 仍须拒绝
        await redis.lpop(area_key(QUEUE, "AREA_A"))
        await redis.lpop(area_key(QUEUE, "AREA_A"))
        legacy_b_fp = queue_item_fingerprint(legacy_b)

        with patch.dict(cfg.WEB_PLAYER_CONFIG, {"admin_enabled": True, "admin_password": "pw"}):
            res = client.post(
                "/api/queue/action?area=AREA_A",
                json={"action": "remove", "index": 1, "item_token": legacy_b_fp},
            ).json()
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "queue_changed")
            self.assertEqual(await redis.llen(area_key(QUEUE, "AREA_A")), 2)


class MustFix3And4UiSafetyContractTest(unittest.TestCase):
    def test_config_page_preserves_empty_and_zero_and_diffs_updates(self) -> None:
        content = (REPO_ROOT / "ui" / "src" / "admin" / "pages" / "ConfigPage.tsx").read_text(encoding="utf-8")
        self.assertIn("baselineValsRef", content)
        self.assertIn("disabled={!configLoaded}", content)
        self.assertIn("raw !== undefined && raw !== null ? raw : def", content)
        self.assertNotIn("raw || def", content)
        self.assertIn("playingState?.pending", content)
        self.assertIn("updates.playing_state = {}", content)

    def test_areas_page_does_not_mask_config_load_failure_as_empty(self) -> None:
        areas_content = (REPO_ROOT / "ui" / "src" / "admin" / "pages" / "AreasPage.tsx").read_text(encoding="utf-8")
        card_content = (REPO_ROOT / "ui" / "src" / "admin" / "pages" / "areas" / "AreaConfigCard.tsx").read_text(encoding="utf-8")
        self.assertNotIn("catch((): AreaConfigResponse => ({ config: {} }))", areas_content)
        self.assertIn("canSave={acLoaded && !acLoadError && acAreaId === currentArea}", areas_content)
        self.assertIn("disabled={!canSave}", card_content)
        self.assertIn("继承全局", card_content)


class MustFix5And6PlaybackRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def _make_handler(self, redis: _InMemoryRedis) -> Any:
        handler: Any = MusicHandler.__new__(MusicHandler)
        handler.voice = SimpleNamespace(
            available=True,
            is_playing=False,
            service=SimpleNamespace(
                stop=AsyncMock(),
                leave=AsyncMock(),
                join=AsyncMock(return_value={}),
                get_state=AsyncMock(return_value="joined"),
                set_volume=AsyncMock(return_value=True),
            ),
            cancel_preloads=Mock(),
            set_playing=Mock(),
            playback_ended=asyncio.Event(),
        )
        handler.sender = SimpleNamespace(
            send_message=AsyncMock(),
            bot=SimpleNamespace(
                config=SimpleNamespace(person_uid="bot-uid"),
                channels=SimpleNamespace(
                    get_voice_channel_for_user=AsyncMock(return_value=None),
                    leave_voice_channel=AsyncMock(return_value=SimpleNamespace(ok=True, message="")),
                ),
            ),
        )
        handler.names = SimpleNamespace(channel=lambda c: c)
        handler._playback_lock = asyncio.Lock()
        handler._voice_lock = asyncio.Lock()
        handler._playback_generation = 1
        handler._service_stop_event = asyncio.Event()
        handler._auto_play_task = None
        handler._liked_refresh_task = None
        handler._stream_tasks = set()
        handler._cover_prefetch = {}
        handler._state_listeners = []
        handler._queue_cache = {}
        handler._active_area_cache = ""
        handler._background_area_cache = ("", 0.0)
        handler._play_start_time = 0.0
        handler._play_duration = 0.0
        handler._voice_channel_id = "VC1"
        handler._voice_channel_area = "AREA1"
        handler._voice_enter_time = time.time()
        handler._playlist_idle_since = 0.0
        handler._web_link_released_due_to_idle = False
        handler.platforms = SimpleNamespace(close=AsyncMock())
        handler.playback = PlaybackEngine(handler)
        handler._web_control = WebControlExecutor(handler)
        return handler

    async def test_must_fix_5_set_current_timeout_rolls_back_loading_state(self) -> None:
        redis = _InMemoryRedis()
        handler = self._make_handler(redis)
        queue = QueueManager("AREA1")

        with (
            patch("storage.music_queue.redis_client_store.get_redis_client", AsyncMock(return_value=redis)),
            patch("music.handler.get_redis_client", AsyncMock(return_value=redis)),
        ):
            with (
                patch.object(queue, "set_current", AsyncMock(side_effect=asyncio.TimeoutError("SET timeout"))),
                self.assertRaises(asyncio.TimeoutError),
            ):
                await handler.playback.set_current_song(
                    {"song_id": "1", "name": "TimeoutSong", "duration_ms": 180000},
                    "AREA1",
                    queue,
                )

            self.assertIsNone(handler.playback._active_state)
            self.assertEqual(handler._play_start_time, 0)
            self.assertIsNone(await queue.get_play_state())
            self.assertFalse(await handler.playback.is_playing(queue=queue))

    async def test_must_fix_6_reenter_same_voice_channel_clears_stale_state_keeps_queue(self) -> None:
        redis = _InMemoryRedis()
        handler = self._make_handler(redis)
        queue = QueueManager("AREA1")
        notified: list[str] = []
        handler.add_state_listener(notified.append)

        with (
            patch("storage.music_queue.redis_client_store.get_redis_client", AsyncMock(return_value=redis)),
            patch("music.handler.get_redis_client", AsyncMock(return_value=redis)),
        ):
            # 模拟正在加载/暂停的旧会话 + 待播队列有歌
            await handler.playback.set_current_song(
                {"song_id": "1", "name": "StuckSong", "duration_ms": 180000},
                "AREA1",
                queue,
            )
            await handler.playback.sync_position(queue, 25.0, paused=True)
            await queue.add_to_queue({"song_id": "2", "name": "QueuedSong"})
            self.assertTrue(await handler.playback.is_playing(queue=queue))

            # 服务端已无 bot 成员记录 -> enter_voice_channel 同频道重进
            res = await handler.enter_voice_channel("VC1", "AREA1")
            self.assertTrue(res.get("status"))
            self.assertIsNone(await queue.get_current())
            self.assertIsNone(await queue.get_play_state())
            self.assertIsNone(handler.playback._active_state)
            self.assertFalse(await handler.playback.is_playing(queue=queue))
            self.assertEqual(await queue.get_queue_length(), 1)
            self.assertIn("AREA1", notified)

    async def test_worth_4_stop_and_startup_clean_stale_playback_preserve_queue(self) -> None:
        redis = _InMemoryRedis()
        handler = self._make_handler(redis)
        queue = QueueManager("AREA1")

        with (
            patch("storage.music_queue.redis_client_store.get_redis_client", AsyncMock(return_value=redis)),
            patch("music.handler.get_redis_client", AsyncMock(return_value=redis)),
        ):
            await handler.playback.set_current_song(
                {"song_id": "1", "name": "PlayingBeforeShutdown", "duration_ms": 120000},
                "AREA1",
                queue,
            )
            await queue.add_to_queue({"song_id": "2", "name": "WaitSong"})

            # 正常关停应清除 current 和 play_state，保留待播队列
            handler.voice.destroy = AsyncMock()
            await handler.stop(timeout=1.0)
            self.assertIsNone(await queue.get_current())
            self.assertIsNone(await queue.get_play_state())
            self.assertEqual(await queue.get_queue_length(), 1)

            # 模拟进程异常重启：Redis 仍留有活跃域、current 和 play_state，default_area 为空
            await set_active_area("AREA1", redis_client=redis)
            await queue.set_current({"song_id": "9", "name": "CrashLeftover"})
            await queue.set_play_state({"start_time": time.time(), "duration": 180, "loading": False})

            fresh = self._make_handler(redis)
            fresh._voice_channel_id = None
            fresh._voice_channel_area = None
            with patch.dict(cfg.OOPZ_CONFIG, {"default_area": ""}):
                await fresh._cleanup_stale_playback_on_startup()
            self.assertIsNone(await queue.get_current())
            self.assertIsNone(await queue.get_play_state())
            self.assertEqual(await queue.get_queue_length(), 1)

    async def test_worth_8_first_join_applies_default_volume_when_redis_empty(self) -> None:
        redis = _InMemoryRedis()
        handler = self._make_handler(redis)

        with patch("music.handler.get_redis_client", AsyncMock(return_value=redis)):
            with patch.dict(cfg.MUSIC_CONFIG, {"default_volume": 12}):
                await handler._restore_volume_from_redis()
                handler.voice.service.set_volume.assert_awaited_once_with(12)

            handler.voice.service.set_volume.reset_mock()
            await redis.set(VOLUME, "37")
            await handler._restore_volume_from_redis()
            handler.voice.service.set_volume.assert_awaited_once_with(37)


class Worth2And3And6WebControlTest(unittest.IsolatedAsyncioTestCase):
    def _make_handler(self, redis: _InMemoryRedis) -> Any:
        handler: Any = MusicHandler.__new__(MusicHandler)
        handler.voice = SimpleNamespace(
            available=True,
            is_playing=True,
            service=SimpleNamespace(
                stop=AsyncMock(return_value=True),
                leave=AsyncMock(return_value=True),
                pause=AsyncMock(return_value=True),
                resume=AsyncMock(return_value=True),
                seek=AsyncMock(return_value=True),
                get_state=AsyncMock(return_value="joined"),
            ),
            cancel_preloads=Mock(),
            set_playing=Mock(),
            playback_ended=asyncio.Event(),
        )
        handler.sender = SimpleNamespace(send_message=AsyncMock())
        handler.names = SimpleNamespace(channel=lambda c: c)
        handler._playback_lock = asyncio.Lock()
        handler._voice_lock = asyncio.Lock()
        handler._playback_generation = 1
        handler._service_stop_event = asyncio.Event()
        handler._auto_play_task = None
        handler._liked_refresh_task = None
        handler._stream_tasks = set()
        handler._cover_prefetch = {}
        handler._state_listeners = []
        handler._queue_cache = {}
        handler._active_area_cache = "AREA1"
        handler._background_area_cache = ("", 0.0)
        handler._play_start_time = time.time() - 36.0
        handler._play_duration = 200.0
        handler._voice_channel_id = "VC1"
        handler._voice_channel_area = "AREA1"
        handler._voice_enter_time = time.time()
        handler._playlist_idle_since = 0.0
        handler._web_link_released_due_to_idle = False
        handler.playback = PlaybackEngine(handler)
        handler._web_control = WebControlExecutor(handler)
        return handler

    async def test_worth_2_stop_still_stops_audio_and_leaves_when_clear_queue_times_out(self) -> None:
        redis = _InMemoryRedis()
        handler = self._make_handler(redis)
        queue = QueueManager("AREA1")
        handler._queue_cache["AREA1"] = queue
        changed: list[str] = []

        with (
            patch("storage.music_queue.redis_client_store.get_redis_client", AsyncMock(return_value=redis)),
            patch("music.handler.get_redis_client", AsyncMock(return_value=redis)),
        ):
            await queue.set_current({"song_id": "1", "name": "Playing"})
            await queue.add_to_queue({"song_id": "2", "name": "Queued"})

            with patch.object(queue, "clear_queue", AsyncMock(side_effect=asyncio.TimeoutError("DEL queue timeout"))):
                svc = PlaybackControlService(
                    redis,
                    command_dispatcher=handler.dispatch_web_command,
                    on_change=changed.append,
                )
                res = await svc.control(action="stop", payload={}, area="AREA1")

        self.assertFalse(res["ok"])
        self.assertTrue(res["stopped"])
        self.assertFalse(res["queue_cleared"])
        self.assertEqual(res["error"], "播放已停止，队列清空失败")
        handler.voice.service.stop.assert_awaited_once()
        handler.voice.service.leave.assert_awaited_once()
        self.assertIsNone(handler._voice_channel_id)
        self.assertIn("AREA1", changed)

    async def test_stop_clears_session_and_queue_even_when_voice_leave_times_out(self) -> None:
        redis = _InMemoryRedis()
        handler = self._make_handler(redis)
        queue = QueueManager("AREA1")
        handler._queue_cache["AREA1"] = queue
        handler.voice.service.leave = AsyncMock(side_effect=asyncio.TimeoutError("leave timeout"))

        with (
            patch("storage.music_queue.redis_client_store.get_redis_client", AsyncMock(return_value=redis)),
            patch("music.handler.get_redis_client", AsyncMock(return_value=redis)),
        ):
            await queue.set_current({"song_id": "1", "name": "Playing"})
            await queue.add_to_queue({"song_id": "2", "name": "Queued"})

            svc = PlaybackControlService(redis, command_dispatcher=handler.dispatch_web_command)
            res = await svc.control(action="stop", payload={}, area="AREA1")

            self.assertFalse(res["ok"])
            self.assertTrue(res["stopped"])
            self.assertFalse(res["left_voice"])
            self.assertTrue(res["queue_cleared"])
            self.assertEqual(res["error"], "播放已停止，退出语音频道失败")
            self.assertIsNone(handler._voice_channel_id)
            self.assertIsNone(handler._voice_channel_area)
            self.assertEqual(await queue.get_queue_length(), 0)
            self.assertIsNone(await queue.get_current())

    async def test_worth_3_empty_next_delete_timeout_does_not_misreport_or_replay_in_single_loop(self) -> None:
        redis = _InMemoryRedis()
        handler = self._make_handler(redis)
        queue = QueueManager("AREA1")
        handler._queue_cache["AREA1"] = queue
        handler._dequeue_manual_next = AsyncMock(return_value=(None, "single"))
        handler._dequeue_next_song = AsyncMock(return_value=(None, "single"))
        handler._release_web_link_if_needed = AsyncMock()
        handler.playback.start_stream_task = Mock()

        with (
            patch("storage.music_queue.redis_client_store.get_redis_client", AsyncMock(return_value=redis)),
            patch("music.handler.get_redis_client", AsyncMock(return_value=redis)),
        ):
            await queue.set_current({"song_id": "1", "name": "OldTrack"})
            await queue.set_play_mode("single")

            # 模拟 clear_current 单次超时，Redis 残留 OldTrack
            with patch.object(queue, "clear_current", AsyncMock(side_effect=asyncio.TimeoutError("DEL timeout"))):
                svc = PlaybackControlService(
                    redis,
                    command_dispatcher=handler.dispatch_web_command,
                )
                res = await svc.control(action="next", payload={}, area="AREA1")

            self.assertTrue(res["ok"])
            self.assertFalse(res["switched"])
            self.assertTrue(res["empty"])
            self.assertFalse(res["cleaned"])
            self.assertIn("队列已空", str(res["message"]))
            self.assertIn("AREA1", handler.playback._cleared_areas)
            self.assertIn("AREA1", handler.playback._pending_clear_retry_areas)

            # Redis 恢复后跑一轮 auto_play_monitor：不能把残留 OldTrack 当自然播完触发单曲循环重播
            handler.voice.is_playing = False
            stop_event = asyncio.Event()

            async def _stop_soon():
                await asyncio.sleep(0.05)
                stop_event.set()

            stopper = asyncio.create_task(_stop_soon())
            await handler.playback.auto_play_monitor(stop_event=stop_event)
            await stopper

            handler.playback.start_stream_task.assert_not_called()
            handler._dequeue_next_song.assert_not_awaited()
            self.assertIsNone(await queue.get_current())
            self.assertNotIn("AREA1", handler.playback._pending_clear_retry_areas)

    async def test_disconnected_native_voice_keeps_pending_queue(self) -> None:
        redis = _InMemoryRedis()
        handler = self._make_handler(redis)
        self.addCleanup(handler.playback.close_sync_hook)
        handler.voice.service.get_state.return_value = "idle"
        handler.voice.is_playing = False
        handler.playback.wait_next_check = AsyncMock(return_value=True)
        handler.playback.start_stream_task = Mock()
        handler._resolve_background_area = Mock(return_value="AREA1")
        queue = handler._get_queue("AREA1")
        queue.client = AsyncMock(return_value=redis)
        await queue.set_current({"song_id": "1", "name": "当前曲目"})
        await queue.add_to_queue({"song_id": "2", "name": "待播曲目"})

        await handler.playback.auto_play_monitor()

        handler.voice.service.leave.assert_awaited_once()
        self.assertIsNone(handler._voice_channel_id)
        self.assertIsNone(await queue.get_current())
        self.assertEqual([item["song_id"] for item in await queue.get_queue()], ["2"])
        handler.playback.start_stream_task.assert_not_called()

    async def test_link_idle_timer_reuses_monitor_queue_reads(self) -> None:
        redis = _InMemoryRedis()
        handler = self._make_handler(redis)
        self.addCleanup(handler.playback.close_sync_hook)
        queue = handler._get_queue("AREA1")
        queue.get_current = AsyncMock(return_value=None)
        queue.get_queue_length = AsyncMock(return_value=0)
        handler.playback.wait_next_check = AsyncMock(return_value=True)
        handler.playback.is_playing = AsyncMock(side_effect=[False, True])
        with patch("music.handler.WEB_PLAYER_CONFIG", {"link_idle_release_seconds": 300}):
            await handler.playback.auto_play_monitor()
            self.assertGreater(handler._playlist_idle_since, 0)
            await handler.playback.auto_play_monitor()
            self.assertEqual(handler._playlist_idle_since, 0)
        queue.get_current.assert_awaited_once()
        queue.get_queue_length.assert_awaited_once()

    async def test_worth_3_degraded_mode_does_not_spin_clear_or_emit_sse_in_monitor(self) -> None:
        redis = _InMemoryRedis()
        handler = self._make_handler(redis)
        queue = QueueManager("AREA1")
        handler._queue_cache["AREA1"] = queue
        handler.voice.is_playing = False
        handler._release_web_link_if_needed = AsyncMock()
        notified: list[str] = []
        handler.add_state_listener(notified.append)

        with (
            patch("storage.music_queue.redis_client_store.get_redis_client", AsyncMock(return_value=redis)),
            patch("music.handler.get_redis_client", AsyncMock(return_value=redis)),
            patch("music.playback_engine.is_degraded", return_value=True),
        ):
            cleaned = await handler.playback.clear_current_playback("AREA1", queue)
            self.assertTrue(cleaned)
            # 降级模式下仍保留 _cleared_areas 供恢复 Redis 时清远端，但不在重试集合中
            self.assertIn("AREA1", handler.playback._cleared_areas)
            self.assertNotIn("AREA1", handler.playback._pending_clear_retry_areas)

            notified.clear()
            stop_event = asyncio.Event()

            async def _stop_soon():
                await asyncio.sleep(0.05)
                stop_event.set()

            stopper = asyncio.create_task(_stop_soon())
            await handler.playback.auto_play_monitor(stop_event=stop_event)
            await stopper

            self.assertEqual(notified, [])

    async def test_next_set_current_timeout_requeues_song_and_blocks_stale_single_replay(self) -> None:
        # 同时覆盖两种超时：1) SET 未写入 Redis（留着旧 A）；2) SET 已写入 B 但响应超时且清理也失败
        for wrote_before_timeout in (False, True):
            with self.subTest(wrote_before_timeout=wrote_before_timeout):
                redis = _InMemoryRedis()
                handler = self._make_handler(redis)
                queue = QueueManager("AREA1")
                handler._queue_cache["AREA1"] = queue
                handler._release_web_link_if_needed = AsyncMock()
                handler.playback.start_stream_task = Mock()
                handler.playback.preload_next_song_if_any = AsyncMock()
                handler.playback.ensure_notify_attachments = AsyncMock(return_value=[])
                handler.playback.build_now_playing_text = AsyncMock(return_value="自动播放 B")

                with (
                    patch("storage.music_queue.redis_client_store.get_redis_client", AsyncMock(return_value=redis)),
                    patch("music.handler.get_redis_client", AsyncMock(return_value=redis)),
                ):
                    await queue.set_play_mode("single")
                    await queue.set_current({"song_id": "A", "name": "Song A", "channel": "C1", "area": "AREA1"})
                    await queue.add_to_queue({"song_id": "B", "name": "Song B", "channel": "C1", "area": "AREA1"})

                    orig_set_current = queue.set_current

                    async def _flaky_set_current(
                        song: dict,
                        *,
                        _write: bool = wrote_before_timeout,
                        _orig: Any = orig_set_current,
                    ) -> None:
                        if _write:
                            await _orig(song)
                        raise asyncio.TimeoutError("SET current timeout")

                    with (
                        patch.object(queue, "set_current", side_effect=_flaky_set_current),
                        patch.object(queue, "clear_current", AsyncMock(side_effect=asyncio.TimeoutError("DEL timeout"))),
                    ):
                        svc = PlaybackControlService(redis, command_dispatcher=handler.dispatch_web_command)
                        res = await svc.control(action="next", payload={}, area="AREA1")

                    self.assertFalse(res["ok"])
                    self.assertTrue(res["requeued"])
                    # B 已放回队列，不会丢失
                    queued_after_fail = await queue.get_queue()
                    self.assertEqual([s["song_id"] for s in queued_after_fail], ["B"])
                    self.assertIn("AREA1", handler.playback._pending_clear_retry_areas)

                    # Redis 恢复后运行监控：先清理残留 current，绝不触发单曲循环重播 A，再按正常队列取 B 开播
                    handler.voice.is_playing = False
                    stop_event = asyncio.Event()

                    async def _stop_soon(_ev: asyncio.Event = stop_event) -> None:
                        await asyncio.sleep(0.05)
                        _ev.set()

                    stopper = asyncio.create_task(_stop_soon())
                    await handler.playback.auto_play_monitor(stop_event=stop_event)
                    await stopper

                    handler.playback.start_stream_task.assert_called_once()
                    started_song = handler.playback.start_stream_task.call_args.args[0]
                    self.assertEqual(started_song["song_id"], "B")
                    self.assertEqual(await queue.get_queue_length(), 0)
                    self.assertNotIn("AREA1", handler.playback._pending_clear_retry_areas)

    async def test_monitor_corrects_position_once_after_native_reconnect(self) -> None:
        handler = self._make_handler(_InMemoryRedis())
        self.addCleanup(handler.playback.close_sync_hook)
        queue = handler._get_queue("AREA1")
        queue.client = AsyncMock(return_value=_InMemoryRedis())
        handler._mark_web_active_area = AsyncMock()
        handler.playback.wait_next_check = AsyncMock(return_value=True)
        await handler.playback.set_current_song({"name": "重连", "duration_ms": 180000}, "AREA1", queue)
        await handler.playback.sync_position(queue, 50.0)
        status = {"connected": False, "state": "playing", "currentTime": 32.0}
        handler.voice.service.get_state.return_value = "playing"
        handler.voice.service.backend = SimpleNamespace(get_status=AsyncMock(return_value=status))
        changes: list[str] = []
        handler.add_state_listener(changes.append)

        await handler.playback.auto_play_monitor()
        self.assertEqual(changes, [])
        status["connected"] = True
        await handler.playback.auto_play_monitor()
        state = await queue.get_play_state()
        assert state is not None
        self.assertAlmostEqual(time.time() - state["start_time"], 32.0, delta=0.5)
        self.assertEqual(handler._play_start_time, state["start_time"])
        await handler.playback.auto_play_monitor()
        self.assertEqual(changes, ["AREA1"])

    async def test_resume_uses_native_position_when_redis_pause_write_failed(self) -> None:
        redis = _InMemoryRedis()
        handler = self._make_handler(redis)
        queue = QueueManager("AREA1")
        handler._queue_cache["AREA1"] = queue

        with (
            patch("storage.music_queue.redis_client_store.get_redis_client", AsyncMock(return_value=redis)),
            patch("music.handler.get_redis_client", AsyncMock(return_value=redis)),
        ):
            await handler.playback.set_current_song(
                {"song_id": "1", "name": "ResumeTrack", "duration_ms": 200000},
                "AREA1",
                queue,
            )
            # 断线期间网页计时继续走，音轨停在第 36 秒。
            handler.voice.service.get_current_time = AsyncMock(return_value=36.0)
            handler._play_start_time = time.time() - 60.0
            await queue.set_play_state({"start_time": handler._play_start_time, "duration": 200.0, "loading": False})

            # 暂停时写 Redis 失败
            with patch.object(queue, "set_play_state", AsyncMock(side_effect=asyncio.TimeoutError("SET pause timeout"))):
                ok_pause = await handler._web_control._handle_pause(queue)
                self.assertTrue(ok_pause)

            self.assertEqual(handler.playback._active_state.pause_elapsed, 36.0)
            ok_resume = await handler._web_control._handle_resume(queue)
            self.assertTrue(ok_resume)
            resumed_elapsed = time.time() - handler._play_start_time
            self.assertGreaterEqual(resumed_elapsed, 34.0)
            self.assertLessEqual(resumed_elapsed, 40.0)


class Worth1AreaRoleGroupInheritanceTest(unittest.IsolatedAsyncioTestCase):
    async def test_area_role_name_overrides_global_role_id(self) -> None:
        edit_user_role = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        get_can_give = AsyncMock(return_value=[SimpleNamespace(role_id=777, name="域专属身份")])
        stop_event = asyncio.Event()
        calls = 0

        async def _get_logs(**_kw):
            nonlocal calls
            calls += 1
            if calls == 1:
                return [SimpleNamespace(operator_uid="u0", content="加入域", create_time=100)]
            stop_event.set()
            return [
                SimpleNamespace(operator_uid="u_new", content="加入域", create_time=101),
                SimpleNamespace(operator_uid="u0", content="加入域", create_time=100),
            ]

        sender = SimpleNamespace(
            bot=SimpleNamespace(
                config=SimpleNamespace(person_uid="bot1"),
                areas=SimpleNamespace(
                    get_joined_areas=AsyncMock(return_value=[SimpleNamespace(area_id="A1")]),
                    get_area_channels=AsyncMock(
                        return_value=[SimpleNamespace(channels=[SimpleNamespace(channel_id="C1", channel_type="TEXT")])]
                    ),
                    get_area_can_give_list=get_can_give,
                    get_area_operate_logs=AsyncMock(side_effect=_get_logs),
                ),
            ),
            edit_user_role=edit_user_role,
            send_message=AsyncMock(),
        )

        reg = AreaConfigRegistry()
        reg._configs.clear()
        reg.set_config(AreaConfig(area_id="A1", auto_assign_role_id="", auto_assign_role_name="域专属身份"))

        waits = 0

        async def _fake_wait(ev: asyncio.Event, _delay: float) -> bool:
            nonlocal waits
            waits += 1
            if waits >= 5:
                ev.set()
            return ev.is_set()

        with (
            patch("core.area_config.get_area_registry", return_value=reg),
            patch("bot.area_join_notifier._wait_or_stop", side_effect=_fake_wait),
        ):
            await _run_join_poll_loop(
                sender=sender,  # type: ignore[arg-type]
                message_template_join="欢迎 {name}",
                interval_seconds=2,
                bot_uid="bot1",
                auto_role_id="999",
                auto_role_name="",
                stop_event=stop_event,
            )

        get_can_give.assert_awaited_once_with("A1", "u_new")
        edit_user_role.assert_awaited_once_with("u_new", 777, add=True, area="A1")


class Worth5And7And9WebTest(unittest.IsolatedAsyncioTestCase):
    async def test_worth_7_admin_music_area_auto_probes_joined_areas(self) -> None:
        redis = _InMemoryRedis()
        get_joined = AsyncMock(return_value=[SimpleNamespace(area_id="AUTO_AREA")])
        sender = SimpleNamespace(bot=SimpleNamespace(areas=SimpleNamespace(get_joined_areas=get_joined)))
        client, _ = _make_admin_client(redis, sender=sender)
        await _seed_admin_cookie(redis, client)

        admin_area_mod._resolved_area_cache.update(value="", ts=0.0)
        with (
            patch.dict(cfg.OOPZ_CONFIG, {"default_area": ""}),
            patch.dict(cfg.WEB_PLAYER_CONFIG, {"admin_enabled": True, "admin_password": "pw"}),
        ):
            res = client.get("/admin/api/queue")
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["area"], "AUTO_AREA")
            self.assertEqual(body["music_area"]["source"], "auto")
            get_joined.assert_awaited_once()

    async def test_worth_9_netease_transient_errors_are_not_cached(self) -> None:
        redis = _InMemoryRedis()
        nc = NeteaseCloud()
        # 1) 歌词：先失败一次，再成功返回；失败不应被缓存
        nc._request = AsyncMock(side_effect=[None, {"code": 200, "lrc": {"lyric": "[00:01.00]Hello"}}])
        nc.get_cloud_lyric = AsyncMock(return_value=None)
        music = SimpleNamespace(netease=nc, platforms=None, add_state_listener=Mock(), remove_state_listener=Mock())
        client, runtime = _make_admin_client(redis, music=music)
        await _seed_player_cookie(redis, client)

        first = client.get("/api/lyric?id=12345&platform=netease").json()
        self.assertIn("error", first)
        self.assertEqual(nc._request.await_count, 1)

        second = client.get("/api/lyric?id=12345&platform=netease").json()
        self.assertEqual(second["lyric"], "[00:01.00]Hello")
        self.assertEqual(client.get("/api/lyric?id=12345&platform=netease").json(), second)
        self.assertEqual(nc._request.await_count, 2)

        # 2) 喜欢列表搜索（51 首分两批）：第二批失败不应缓存部分结果
        ids = list(range(1, 52))
        runtime.set_liked_ids_cache(ids)
        batch1_resp = {"code": 200, "songs": [{"id": i, "name": f"Song {i}", "ar": [{"name": "A"}], "al": {}, "dt": 1000} for i in range(1, 51)]}
        batch2_resp = {"code": 200, "songs": [{"id": 51, "name": "Target 51", "ar": [{"name": "A"}], "al": {}, "dt": 1000}]}
        nc._request = AsyncMock(side_effect=[batch1_resp, None, batch1_resp, batch2_resp])

        partial_fail = client.get("/api/liked?keyword=Target").json()
        self.assertIn("error", partial_fail)
        self.assertEqual(runtime.get_liked_details_cache(), ((), []))

        recovered = client.get("/api/liked?keyword=Target").json()
        self.assertNotIn("error", recovered)
        self.assertEqual(recovered["total"], 1)
        self.assertEqual(recovered["songs"][0]["id"], 51)
        self.assertEqual(len(runtime.get_liked_details_cache()[1]), 51)
        await nc.close()

    async def test_worth_9_cloud_lyric_failure_is_not_cached_as_placeholder(self) -> None:
        redis = _InMemoryRedis()
        nc = NeteaseCloud()
        nc.cookie = "MUSIC_U=test"
        nc._user_id = 42
        placeholder = {"code": 200, "lrc": {"lyric": "[00:00.00]暂无歌词"}}
        # 第一次云盘歌词请求超时返回 None，第二次恢复返回真实歌词
        nc._request = AsyncMock(
            side_effect=[
                placeholder,
                None,
                placeholder,
                {"code": 200, "lrc": {"lyric": "[00:02.00]云盘真实歌词"}},
            ]
        )
        music = SimpleNamespace(netease=nc, platforms=None, add_state_listener=Mock(), remove_state_listener=Mock())
        client, _ = _make_admin_client(redis, music=music)
        await _seed_player_cookie(redis, client)

        first = client.get("/api/lyric?id=99999&platform=netease").json()
        self.assertIn("error", first)
        self.assertEqual(nc._request.await_count, 2)

        second = client.get("/api/lyric?id=99999&platform=netease").json()
        self.assertNotIn("error", second)
        self.assertEqual(second["lyric"], "[00:02.00]云盘真实歌词")
        self.assertEqual(client.get("/api/lyric?id=99999&platform=netease").json(), second)
        self.assertEqual(nc._request.await_count, 4)

        # 云盘接口成功返回 200 无歌词时，仍允许缓存占位歌词
        nc._request = AsyncMock(side_effect=[placeholder, {"code": 200, "lrc": {"lyric": ""}}])
        third = client.get("/api/lyric?id=88888&platform=netease").json()
        self.assertNotIn("error", third)
        self.assertEqual(third["lyric"], "[00:00.00]暂无歌词")
        self.assertEqual(client.get("/api/lyric?id=88888&platform=netease").json(), third)
        self.assertEqual(nc._request.await_count, 2)
        await nc.close()

    async def test_worth_9_login_status_timeout_does_not_cache_cloud_placeholder_lyric(self) -> None:
        redis = _InMemoryRedis()
        nc = NeteaseCloud()
        nc.cookie = "MUSIC_U=test"
        nc._user_id = None
        placeholder = {"code": 200, "lrc": {"lyric": "[00:00.00]暂无歌词"}}

        # 账号接口恢复后应重新获取云盘歌词。
        nc._request = AsyncMock(
            side_effect=[
                placeholder,
                None,
                placeholder,
                {"code": 200, "profile": {"userId": 42, "nickname": "tester"}},
                {"code": 200, "lrc": {"lyric": "[00:03.00]恢复后的云盘歌词"}},
            ]
        )
        music = SimpleNamespace(netease=nc, platforms=None, add_state_listener=Mock(), remove_state_listener=Mock())
        client, _ = _make_admin_client(redis, music=music)
        await _seed_player_cookie(redis, client)

        first = client.get("/api/lyric?id=77777&platform=netease").json()
        self.assertIn("error", first)
        self.assertEqual(nc._request.await_count, 2)

        second = client.get("/api/lyric?id=77777&platform=netease").json()
        self.assertNotIn("error", second)
        self.assertEqual(second["lyric"], "[00:03.00]恢复后的云盘歌词")
        self.assertEqual(client.get("/api/lyric?id=77777&platform=netease").json(), second)
        self.assertEqual(nc._request.await_count, 5)

        # 明确未登录（/login/status 返回 code=200 且 profile=None）时，保留原空结果缓存行为
        nc._user_id = None
        nc._request = AsyncMock(side_effect=[placeholder, {"code": 200, "account": None, "profile": None}])
        third = client.get("/api/lyric?id=66666&platform=netease").json()
        self.assertNotIn("error", third)
        self.assertEqual(third["lyric"], "[00:00.00]暂无歌词")
        self.assertEqual(client.get("/api/lyric?id=66666&platform=netease").json(), third)
        self.assertEqual(nc._request.await_count, 2)
        await nc.close()

    async def test_worth_5_sse_retries_after_transient_redis_timeout(self) -> None:
        redis = _InMemoryRedis()
        await set_active_area("AREA1", redis_client=redis)
        await set_token("tok1", redis_client=redis)
        music = SimpleNamespace(add_state_listener=Mock(), remove_state_listener=Mock())
        runtime = WebRuntimeState(redis_override=redis, music=music)

        # 直接通过 create_player_router 调用 api_stream 的内部流生成器，验证快照超时后下一轮自动重试
        from web import player as wp

        original_lrange = redis.lrange
        fail_once = {"failed": False}

        async def _flaky_lrange(key, start, end):
            if not fail_once["failed"] and key == area_key(QUEUE, "AREA1"):
                fail_once["failed"] = True
                raise asyncio.TimeoutError("transient redis read timeout")
            return await original_lrange(key, start, end)

        await redis.rpush(area_key(QUEUE, "AREA1"), json.dumps({"song_id": "7", "name": "RecoveredSong"}))

        router = wp.create_player_router()
        stream_endpoint = next(
            r.endpoint for r in router.routes if isinstance(r, APIRoute) and r.path == "/api/stream"
        )

        fake_req = SimpleNamespace(
            cookies={"oopz_web_token": "tok1"},
            is_disconnected=AsyncMock(return_value=False),
        )

        with (
            patch.object(redis, "lrange", side_effect=_flaky_lrange),
            patch.object(wp, "_SSE_KEEPALIVE_SECONDS", 0.08),
        ):
            resp = await stream_endpoint(fake_req, runtime, area="AREA1")
            chunks: list[str] = []
            async for chunk in resp.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
                chunks.append(text)
                if "RecoveredSong" in text:
                    runtime._closing = True
                    break
                if len(chunks) >= 5:
                    runtime._closing = True
                    break

        joined = "".join(chunks)
        self.assertIn("event: state", joined)
        self.assertIn("RecoveredSong", joined)

    async def test_sse_does_not_cache_unidentified_legacy_queue_and_retries_until_backfilled(self) -> None:
        redis = _InMemoryRedis()
        await set_active_area("AREA1", redis_client=redis)
        await set_token("tok1", redis_client=redis)
        legacy_raw = json.dumps({"song_id": "7", "name": "LegacySong"}, ensure_ascii=False)
        await redis.rpush(area_key(QUEUE, "AREA1"), legacy_raw)

        eval_state = {"calls": 0}

        class _FlakyBackfillRedis:
            async def eval(self, _script: str, _numkeys: int, key: str, *_args):
                eval_state["calls"] += 1
                if eval_state["calls"] == 1:
                    raise asyncio.TimeoutError("first backfill EVAL timeout")
                return await redis.queue_ensure_item_ids(key)

            def __getattr__(self, name: str):
                return getattr(redis, name)

        music = SimpleNamespace(add_state_listener=Mock(), remove_state_listener=Mock())
        runtime = WebRuntimeState(redis_override=cast(Any, _FlakyBackfillRedis()), music=music)

        from web import player as wp

        router = wp.create_player_router()
        stream_endpoint = next(
            r.endpoint for r in router.routes if isinstance(r, APIRoute) and r.path == "/api/stream"
        )
        fake_req = SimpleNamespace(
            cookies={"oopz_web_token": "tok1"},
            is_disconnected=AsyncMock(return_value=False),
        )

        state_payloads: list[dict[str, Any]] = []
        with patch.object(wp, "_SSE_KEEPALIVE_SECONDS", 0.08):
            resp = await stream_endpoint(fake_req, runtime, area="AREA1")
            async for chunk in resp.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
                if text.startswith("event: state\ndata: "):
                    body = json.loads(text.split("data: ", 1)[1].strip())
                    state_payloads.append(body)
                    if len(state_payloads) == 1:
                        # 首次补 ID 超时时展示旧列表但 token 为空，且快照缓存不留脏结果
                        self.assertEqual(body["queue"][0]["item_token"], "")
                        self.assertNotIn("AREA1", runtime._snapshot_cache)
                    elif len(state_payloads) >= 2:
                        runtime._closing = True
                        break

        self.assertGreaterEqual(len(state_payloads), 2)
        self.assertEqual(state_payloads[0]["queue"][0]["name"], "LegacySong")
        self.assertEqual(state_payloads[0]["queue"][0]["item_token"], "")
        self.assertNotEqual(state_payloads[1]["queue"][0]["item_token"], "")
        self.assertIn("AREA1", runtime._snapshot_cache)
        self.assertFalse(runtime._snapshot_cache["AREA1"].needs_retry)


@unittest.skipUnless(
    (REPO_ROOT / "data" / "plugins" / "lol_fa8_local").is_dir(),
    "仅本地安装了 lol_fa8_local 插件时运行",
)
class MustFix7LolFa8LocalDependencyTest(unittest.IsolatedAsyncioTestCase):
    async def test_lol_fa8_installed_in_data_plugins_and_missing_dep_fails_on_load(self) -> None:
        # 1) 运行插件目录里已安装 lol_fa8，启用态加载 lol_fa8_local 成功
        self.assertTrue((REPO_ROOT / "data" / "plugins" / "lol_fa8" / "service.py").is_file())
        enabled_cfg = PluginConfig.from_mapping(
            "lol_fa8_local",
            {"enabled": True, "auto_checkin": False},
            path="config/plugins/lol_fa8_local/config.json",
            exists=True,
        )
        reg_ok = PluginRegistry()
        with patch(
            "plugin_host.loader.load_plugin_config",
            return_value=enabled_cfg,
        ):
            res_ok = await load_plugin(
                reg_ok,
                "lol_fa8_local",
                plugins_dir=REPO_ROOT / "data" / "plugins",
                handler=SimpleNamespace(),
            )
            self.assertTrue(res_ok.ok, res_ok.message)
            await reg_ok.stop_all()

        # 2) 缺少 lol_fa8 依赖时，即使 auto_checkin=False，启用加载也必须在加载阶段明确报错
        with tempfile.TemporaryDirectory() as tmp:
            src_local = REPO_ROOT / "data" / "plugins" / "lol_fa8_local"
            dst_local = Path(tmp) / "lol_fa8_local"
            dst_local.mkdir()
            for item in src_local.iterdir():
                if item.is_file():
                    (dst_local / item.name).write_bytes(item.read_bytes())

            # 临时隔离 sys.modules 中的 plugins.lol_fa8 和 plugins.__path__
            saved_mods = {
                k: sys.modules.pop(k)
                for k in list(sys.modules)
                if k == "plugins" or k.startswith("plugins.")
            }
            try:
                reg_fail = PluginRegistry()
                with patch(
                    "plugin_host.loader.load_plugin_config",
                    return_value=enabled_cfg,
                ):
                    res_fail = await load_plugin(
                        reg_fail,
                        "lol_fa8_local",
                        plugins_dir=tmp,
                        handler=SimpleNamespace(),
                    )
                self.assertFalse(res_fail.ok)
                self.assertEqual(res_fail.code, PluginOperationCode.ON_LOAD_FAILED)
                self.assertIn("lol_fa8", res_fail.message)
                self.assertIsNone(reg_fail.get("lol_fa8_local"))
            finally:
                for k in list(sys.modules):
                    if k == "plugins" or k.startswith("plugins."):
                        sys.modules.pop(k, None)
                sys.modules.update(saved_mods)

    async def test_disabled_lol_fa8_does_not_intercept_lol_fa8_local_slash_command(self) -> None:
        disabled_base = PluginConfig.from_mapping(
            "lol_fa8",
            {"enabled": False},
            path="config/plugins/lol_fa8/config.json",
            exists=True,
        )
        enabled_local = PluginConfig.from_mapping(
            "lol_fa8_local",
            {"enabled": True, "auto_checkin": False},
            path="config/plugins/lol_fa8_local/config.json",
            exists=True,
        )

        def _fake_cfg(name: str, *_args, **_kwargs):
            return disabled_base if name == "lol_fa8" else enabled_local

        reg = PluginRegistry()
        with patch("plugin_host.loader.load_plugin_config", side_effect=_fake_cfg):
            res_base = await load_plugin(
                reg,
                "lol_fa8",
                plugins_dir=REPO_ROOT / "data" / "plugins",
                handler=SimpleNamespace(),
            )
            res_local = await load_plugin(
                reg,
                "lol_fa8_local",
                plugins_dir=REPO_ROOT / "data" / "plugins",
                handler=SimpleNamespace(),
            )
            self.assertTrue(res_base.ok, res_base.message)
            self.assertTrue(res_local.ok, res_local.message)

            local_mod = reg.get("lol_fa8_local")
            assert local_mod is not None
            fake_service = SimpleNamespace(
                query=AsyncMock(return_value="local-pool-reply"),
                close=AsyncMock(),
            )
            cast(Any, local_mod)._handler = fake_service
            sender = SimpleNamespace(send_message=AsyncMock())
            handler = SimpleNamespace(sender=sender)

            handled = await reg.try_dispatch_slash("/zj", "玩家#1234", None, "CH1", "AREA1", "U1", handler)
            self.assertTrue(handled)
            fake_service.query.assert_awaited_once_with("玩家#1234")
            sent_texts = [call.args[0] for call in sender.send_message.await_args_list]
            self.assertTrue(any("local-pool-reply" in text for text in sent_texts))
            self.assertFalse(any("战绩查询功能未启用" in text for text in sent_texts))
            await reg.stop_all()


class Round2AuditFixesTest(unittest.IsolatedAsyncioTestCase):
    async def test_recall_last_and_multiple_exclude_command_message_and_explicit_id_works(self) -> None:
        from collections import deque

        from bot.command_router import CommandRouter
        from bot.mention_router import MentionCommandRouter
        from bot.message_service import CommandMessageService
        from bot.recall_service import MessageLookupService, RecallService
        from bot.slash_router import SlashCommandRouter

        recall_mock = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        remote_last_messages = [
            SimpleNamespace(
                message_id="m-normal-1",
                channel="CH1",
                area="AREA1",
                content="hello",
                timestamp="150",
            ),
            SimpleNamespace(
                message_id="m-cmd-last",
                channel="CH1",
                area="AREA1",
                content="/recall last",
                timestamp="200",
            ),
        ]
        remote_multi_messages = [
            SimpleNamespace(
                message_id="m-remote",
                channel="CH1",
                area="AREA1",
                content="older remote",
                timestamp="100",
            ),
            SimpleNamespace(
                message_id="m-normal-2",
                channel="CH1",
                area="AREA1",
                content="second",
                timestamp="250",
            ),
            SimpleNamespace(
                message_id="m-cmd-multi",
                channel="CH1",
                area="AREA1",
                content="/recall 2",
                timestamp="300",
            ),
        ]
        get_messages_mock = AsyncMock(side_effect=[remote_last_messages, remote_multi_messages, []])
        sender = SimpleNamespace(
            send_message=AsyncMock(),
            bot=SimpleNamespace(
                messages=SimpleNamespace(
                    recall_message=recall_mock,
                    get_channel_messages=get_messages_mock,
                )
            ),
        )
        plugins = SimpleNamespace(
            try_dispatch_slash=AsyncMock(return_value=False),
            try_dispatch_mention=AsyncMock(return_value=False),
            try_dispatch_message=AsyncMock(return_value=False),
        )
        runtime: Any = SimpleNamespace(
            sender=sender,
            plugins=plugins,
            bot_mention="(met)bot(met)",
            recent_messages=deque(maxlen=200),
            plugin_host=SimpleNamespace(),
            services=None,
        )
        recall_svc = RecallService(runtime)
        lookup_svc = MessageLookupService(runtime)
        msg_svc = CommandMessageService(runtime)
        access_svc = SimpleNamespace(is_admin=Mock(return_value=True))
        music_svc = SimpleNamespace(
            handle_slash=AsyncMock(return_value=False),
            handle_mention=AsyncMock(return_value=False),
        )
        chat_svc = SimpleNamespace(
            send_unknown_command=AsyncMock(),
            send_unknown_mention_command=AsyncMock(),
        )
        help_svc = SimpleNamespace(suggest_commands=Mock(return_value=[]))
        recall_scheduler = SimpleNamespace(schedule_user_message_recall=AsyncMock())

        runtime.services = SimpleNamespace(
            safety=SimpleNamespace(
                recall=recall_svc,
                message_lookup=lookup_svc,
                recall_scheduler=recall_scheduler,
                moderation=SimpleNamespace(),
            ),
            routing=SimpleNamespace(
                access=access_svc,
                message=msg_svc,
                slash=None,
                mention=None,
                command=None,
            ),
            interaction=SimpleNamespace(
                music=music_svc,
                chat=chat_svc,
                help=help_svc,
            ),
            community=SimpleNamespace(),
            plugins=SimpleNamespace(),
        )
        runtime.services.routing.slash = SlashCommandRouter(runtime)
        runtime.services.routing.mention = MentionCommandRouter(runtime)
        router = CommandRouter(runtime)
        runtime.services.routing.command = router

        # 1) 先记录普通消息，再发 /recall last（命令消息也先写入 recent_messages）
        msg_svc.remember_message(
            msg_svc.build_context({
                "messageId": "m-normal-1",
                "channel": "CH1",
                "area": "AREA1",
                "person": "U2",
                "content": "hello",
                "timestamp": "150",
            })
        )
        cmd_last = msg_svc.build_context({
            "messageId": "m-cmd-last",
            "channel": "CH1",
            "area": "AREA1",
            "person": "ADMIN",
            "content": "/recall last",
            "timestamp": "200",
        })
        msg_svc.remember_message(cmd_last)
        await router.route(cmd_last)
        self.assertEqual(recall_mock.await_args_list[0].args[0], "m-normal-1")

        # 2) /recall 2 应排除命令自身，补拉远程消息也排除命令自身，撤回 2 条真实目标消息
        recall_mock.reset_mock()
        runtime.recent_messages.clear()
        msg_svc.remember_message(
            msg_svc.build_context({
                "messageId": "m-normal-2",
                "channel": "CH1",
                "area": "AREA1",
                "person": "U2",
                "content": "second",
                "timestamp": "250",
            })
        )
        cmd_multi = msg_svc.build_context({
            "messageId": "m-cmd-multi",
            "channel": "CH1",
            "area": "AREA1",
            "person": "ADMIN",
            "content": "/recall 2",
            "timestamp": "300",
        })
        msg_svc.remember_message(cmd_multi)
        with patch("bot.recall_service.asyncio.sleep", new=AsyncMock()):
            await router.route(cmd_multi)
        recalled_ids = [call.args[0] for call in recall_mock.await_args_list]
        self.assertEqual(recalled_ids, ["m-normal-2", "m-remote"])
        self.assertNotIn("m-cmd-multi", recalled_ids)
        self.assertEqual(get_messages_mock.await_args_list[-1].args, ("AREA1", "CH1", 12))

        # 3) 指定消息 ID 时保持原样撤回
        recall_mock.reset_mock()
        cmd_explicit = msg_svc.build_context({
            "messageId": "m-cmd-explicit",
            "channel": "CH1",
            "area": "AREA1",
            "person": "ADMIN",
            "content": "/recall explicit-id-999",
            "timestamp": "350",
        })
        msg_svc.remember_message(cmd_explicit)
        await router.route(cmd_explicit)
        self.assertEqual(recall_mock.await_args_list[0].args[0], "explicit-id-999")

    async def test_autorecall_rejects_zero_and_invalid_delay_without_enabling(self) -> None:
        from bot.recall_service import RecallService
        from core.settings import AUTO_RECALL_CONFIG

        saved = dict(AUTO_RECALL_CONFIG)
        try:
            AUTO_RECALL_CONFIG["enabled"] = False
            AUTO_RECALL_CONFIG["delay"] = 30
            sender = SimpleNamespace(send_message=AsyncMock())
            svc = RecallService(cast(Any, SimpleNamespace(sender=sender)))

            await svc.configure_auto_recall("开 0", "CH1", "AREA1")
            self.assertFalse(AUTO_RECALL_CONFIG["enabled"])
            self.assertEqual(AUTO_RECALL_CONFIG["delay"], 30)
            self.assertIn("大于 0", sender.send_message.await_args.args[0])

            sender.send_message.reset_mock()
            await svc.configure_auto_recall("开 abc", "CH1", "AREA1")
            self.assertFalse(AUTO_RECALL_CONFIG["enabled"])
            self.assertEqual(AUTO_RECALL_CONFIG["delay"], 30)

            sender.send_message.reset_mock()
            await svc.configure_auto_recall("开 15", "CH1", "AREA1")
            self.assertTrue(AUTO_RECALL_CONFIG["enabled"])
            self.assertEqual(AUTO_RECALL_CONFIG["delay"], 15)
        finally:
            AUTO_RECALL_CONFIG.clear()
            AUTO_RECALL_CONFIG.update(saved)

    async def test_cross_area_members_fetches_all_pages_beyond_100_and_preserves_partial_errors(self) -> None:
        from web.admin import members as members_mod

        area1_members = [
            SimpleNamespace(
                uid=f"u-{i:03d}",
                online=1 if i == 101 else 0,
                role="member",
                role_sort=1,
                playing_state="",
                display_type="",
            )
            for i in range(1, 102)
        ]

        async def _fake_get_all(area_id: str, *, page_size: int = 100, force: bool = False):
            self.assertEqual(page_size, 100)
            if area_id == "A1":
                return area1_members
            raise RuntimeError("area 2 unavailable")

        async def _fake_person_map(_sender, uids: list[str]):
            return {
                uid: SimpleNamespace(
                    name="第101位成员" if uid == "u-101" else f"用户{uid}",
                    avatar="",
                    pid=uid,
                )
                for uid in uids
            }

        fake_sender = SimpleNamespace(
            bot=SimpleNamespace(areas=SimpleNamespace(get_all_area_members=_fake_get_all))
        )
        fake_resolver = SimpleNamespace(user_cached=Mock(return_value=""))

        members_mod._members_resp_cache.invalidate()
        with (
            patch.object(members_mod, "_get_sender", return_value=fake_sender),
            patch.object(members_mod, "_area_name_map", new=AsyncMock(return_value={"A1": "一域", "A2": "二域"})),
            patch.object(members_mod, "_person_map", side_effect=_fake_person_map),
            patch.object(members_mod, "get_resolver", return_value=fake_resolver),
        ):
            resp_all = await members_mod._members_across_all_areas(offset=0, limit=20, keyword="", refresh=True)
            data_all = json.loads(bytes(resp_all.body).decode("utf-8"))
            self.assertTrue(data_all["ok"])
            self.assertEqual(data_all["total"], 101)
            self.assertEqual(data_all["partial"], ["二域"])

            resp_search = await members_mod._members_across_all_areas(
                offset=0, limit=20, keyword="第101位成员", refresh=True
            )
            data_search = json.loads(bytes(resp_search.body).decode("utf-8"))
            self.assertTrue(data_search["ok"])
            self.assertEqual(data_search["total"], 1)
            self.assertEqual(data_search["members"][0]["uid"], "u-101")

    def test_deploy_installs_ncm_once_in_configured_directory(self) -> None:
        import deploy

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "bin"

            def install(target: Path) -> Path:
                target.mkdir()
                binary = target / deploy.install_ncm.EXECUTABLE
                binary.write_bytes(b"ncm-server")
                binary.chmod(0o755)
                return binary

            with (
                patch.object(deploy, "ROOT", Path(tmp)),
                patch.object(deploy, "_read_settings_yaml", return_value={"netease": {"auto_start_path": "bin"}}),
                patch.dict("os.environ", {"BOT_DISABLE_AUTO_START_NETEASE": "0", "BOT_NETEASE_BASE_URL": ""}),
                patch.object(deploy.install_ncm, "install", side_effect=install) as download,
            ):
                deploy.setup_netease(install=False)
                download.assert_not_called()
                self.assertFalse(deploy.netease_ready())
                deploy.setup_netease(install=True)
                self.assertTrue(deploy.netease_ready())
                deploy.setup_netease(install=True)
                download.assert_called_once_with(directory)

    def test_deploy_skips_download_for_external_ncm_service(self) -> None:
        import deploy

        for config in ({"auto_start_path": ""}, {"base_url": "http://netease-api:3000"}):
            with (
                self.subTest(config=config),
                patch.dict("os.environ", {"BOT_DISABLE_AUTO_START_NETEASE": "0", "BOT_NETEASE_BASE_URL": ""}),
                patch.object(deploy, "_read_settings_yaml", return_value={"netease": config}),
                patch.object(deploy.install_ncm, "install") as download,
            ):
                deploy.setup_netease(install=True)
                download.assert_not_called()

    def test_deploy_start_redis_container_reuses_existing_and_mounts_named_volume(self) -> None:
        import subprocess

        import deploy

        # 1) 同名容器已存在：直接 docker start 恢复，不执行 docker rm -f
        cmds_existing: list[list[str]] = []

        def _fake_run_start_ok(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
            cmds_existing.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="oopzbot-redis\n", stderr="")

        with (
            patch.object(deploy, "docker_container_exists", return_value=True),
            patch.object(deploy, "run", side_effect=_fake_run_start_ok),
            patch.object(deploy, "wait_for_redis", return_value=True),
        ):
            self.assertTrue(deploy.start_redis_container())
        self.assertEqual(cmds_existing, [["docker", "start", "oopzbot-redis"]])

        # 2) 同名容器启动失败：报错并保留容器，不删不重建
        cmds_fail: list[list[str]] = []

        def _fake_run_start_fail(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
            cmds_fail.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="port in use")

        with (
            patch.object(deploy, "docker_container_exists", return_value=True),
            patch.object(deploy, "run", side_effect=_fake_run_start_fail),
            patch.object(deploy, "warn") as warn_mock,
        ):
            self.assertFalse(deploy.start_redis_container())
        self.assertEqual(cmds_fail, [["docker", "start", "oopzbot-redis"]])
        self.assertIn("port in use", warn_mock.call_args.args[0])

        # 3) 首次创建：挂载固定命名卷 /data，不执行 docker rm -f
        cmds_create: list[list[str]] = []

        def _fake_quiet_ok(cmd: list[str]) -> bool:
            cmds_create.append(cmd)
            return True

        with (
            patch.object(deploy, "docker_container_exists", return_value=False),
            patch.object(deploy, "configured_redis_password", return_value=""),
            patch.object(deploy, "quiet_ok", side_effect=_fake_quiet_ok),
            patch.object(deploy, "wait_for_redis", return_value=True),
        ):
            self.assertTrue(deploy.start_redis_container())
        self.assertEqual(len(cmds_create), 1)
        self.assertEqual(cmds_create[0][:4], ["docker", "run", "-d", "--name"])
        self.assertIn(f"{deploy.REDIS_VOLUME_NAME}:/data", cmds_create[0])

    async def test_liked_list_chat_index_remains_bound_after_web_refresh(self) -> None:
        from music.handler import MusicHandler

        handler = MusicHandler.__new__(MusicHandler)
        handler._supervisor = None
        handler.sender = cast(Any, SimpleNamespace(send_message=AsyncMock()))
        handler.netease = cast(
            Any,
            SimpleNamespace(
                get_user_id=AsyncMock(return_value="uid-1"),
                get_liked_ids=AsyncMock(return_value=[101, 102]),
                get_song_details_batch=AsyncMock(
                    return_value=[
                        {"id": 101, "name": "Song A", "artists": "Art A", "durationText": "03:00"},
                        {"id": 102, "name": "Song B", "artists": "Art B", "durationText": "03:10"},
                    ]
                ),
            ),
        )
        handler._liked_cache = []
        handler._liked_ids_cache = []
        handler._liked_list_snapshots = {}
        handler._liked_search_index = []
        handler._liked_search_loaded_at = 0.0
        handler._check_and_enter_voice_channel = AsyncMock(return_value=True)
        handler._fetch_netease_song_data = AsyncMock(
            side_effect=lambda sid, *_args: {"song_id": sid, "name": f"Song {sid}"}
        )
        handler._kickoff_cover_prefetch = Mock()
        handler._requester_name = AsyncMock(return_value="Tester")
        handler._commit_song_request = AsyncMock(return_value={"message": "ok", "attachments": []})

        await handler.show_liked_list("CH1", "AREA1", page=1)
        # 模拟网页端刷新共享喜欢列表，在头部新增一首歌曲 103
        handler.clear_liked_cache()
        handler.set_liked_ids_cache([103, 101, 102])

        await handler.play_liked_by_index(2, "CH1", "AREA1", "U1")
        handler._fetch_netease_song_data.assert_awaited_once_with(102, "CH1", "AREA1", "U1")

    async def test_liked_list_send_failure_preserves_previous_snapshot_and_account_reload_clears_it(self) -> None:
        from music.handler import MusicHandler
        from music.platform import PlatformRegistry

        handler = MusicHandler.__new__(MusicHandler)
        handler._supervisor = None
        handler.sender = cast(Any, SimpleNamespace(send_message=AsyncMock()))
        old_netease = SimpleNamespace(
            name="netease",
            get_user_id=AsyncMock(return_value="uid-1"),
            get_liked_ids=AsyncMock(side_effect=[[101, 102], [103, 101, 102]]),
            get_song_details_batch=AsyncMock(
                side_effect=[
                    [
                        {"id": 101, "name": "Song A", "artists": "Art A", "durationText": "03:00"},
                        {"id": 102, "name": "Song B", "artists": "Art B", "durationText": "03:10"},
                    ],
                    [
                        {"id": 103, "name": "Song C", "artists": "Art C", "durationText": "03:20"},
                        {"id": 101, "name": "Song A", "artists": "Art A", "durationText": "03:00"},
                        {"id": 102, "name": "Song B", "artists": "Art B", "durationText": "03:10"},
                    ],
                ]
            ),
            close=AsyncMock(),
        )
        handler.netease = cast(Any, old_netease)
        handler.platforms = PlatformRegistry()
        handler.platforms.register(cast(Any, old_netease))
        handler._liked_cache = []
        handler._liked_ids_cache = []
        handler._liked_list_snapshots = {}
        handler._liked_search_index = []
        handler._liked_search_loaded_at = 0.0
        handler._check_and_enter_voice_channel = AsyncMock(return_value=True)
        handler._fetch_netease_song_data = AsyncMock(
            side_effect=lambda sid, *_args: {"song_id": sid, "name": f"Song {sid}"}
        )
        handler._kickoff_cover_prefetch = Mock()
        handler._requester_name = AsyncMock(return_value="Tester")
        handler._commit_song_request = AsyncMock(return_value={"message": "ok", "attachments": []})

        # 1) 首次成功发送列表：编号 2 对应 102
        await handler.show_liked_list("CH1", "AREA1", page=1)

        # 2) Web 刷新缓存后再次 /like list，但发送消息超时失败：应保留旧快照
        handler.clear_liked_cache()
        handler.sender.send_message = AsyncMock(side_effect=asyncio.TimeoutError("send timeout"))
        with self.assertRaises(asyncio.TimeoutError):
            await handler.show_liked_list("CH1", "AREA1", page=1)

        handler.sender.send_message = AsyncMock()
        await handler.play_liked_by_index(2, "CH1", "AREA1", "U1")
        handler._fetch_netease_song_data.assert_awaited_once_with(102, "CH1", "AREA1", "U1")

        # 3) 网易云配置热更新切换账号后，旧频道编号快照必须清空
        new_netease = SimpleNamespace(name="netease", close=AsyncMock())
        with patch("music.handler.NeteaseCloud", return_value=new_netease):
            await handler.refresh_platforms({"netease"})

        handler._fetch_netease_song_data.reset_mock()
        handler.sender.send_message.reset_mock()
        await handler.play_liked_by_index(2, "CH1", "AREA1", "U1")
        handler._fetch_netease_song_data.assert_not_awaited()
        last_call = handler.sender.send_message.await_args
        assert last_call is not None
        self.assertIn("/like list", last_call.args[0])

    async def test_inflight_liked_list_does_not_write_stale_snapshot_after_account_switch(self) -> None:
        from music.handler import MusicHandler
        from music.platform import PlatformRegistry

        handler = MusicHandler.__new__(MusicHandler)
        handler._supervisor = None
        send_started = asyncio.Event()
        allow_send_finish = asyncio.Event()

        async def _slow_send(*_args, **_kwargs):
            send_started.set()
            await allow_send_finish.wait()

        handler.sender = cast(Any, SimpleNamespace(send_message=AsyncMock(side_effect=_slow_send)))
        old_netease = SimpleNamespace(
            name="netease",
            get_user_id=AsyncMock(return_value="uid-a"),
            get_liked_ids=AsyncMock(return_value=[201, 202]),
            get_song_details_batch=AsyncMock(
                return_value=[
                    {"id": 201, "name": "A1", "artists": "Art", "durationText": "03:00"},
                    {"id": 202, "name": "A2", "artists": "Art", "durationText": "03:10"},
                ]
            ),
            close=AsyncMock(),
        )
        handler.netease = cast(Any, old_netease)
        handler.platforms = PlatformRegistry()
        handler.platforms.register(cast(Any, old_netease))
        handler._liked_cache = []
        handler._liked_ids_cache = []
        handler._liked_list_snapshots = {}
        handler._liked_search_index = []
        handler._liked_search_loaded_at = 0.0
        handler._check_and_enter_voice_channel = AsyncMock(return_value=True)
        handler._fetch_netease_song_data = AsyncMock()

        list_task = asyncio.create_task(handler.show_liked_list("CH1", "AREA1", page=1))
        await send_started.wait()

        # 列表发送在途时热更新切换到账号 B
        new_netease = SimpleNamespace(name="netease", close=AsyncMock())
        with patch("music.handler.NeteaseCloud", return_value=new_netease):
            await handler.refresh_platforms({"netease"})

        allow_send_finish.set()
        await list_task

        self.assertEqual(handler._liked_list_snapshots, {})
        self.assertEqual(handler._liked_cache, [])
        handler.sender.send_message = AsyncMock()
        await handler.play_liked_by_index(2, "CH1", "AREA1", "U1")
        handler._fetch_netease_song_data.assert_not_awaited()
        last_call = handler.sender.send_message.await_args
        assert last_call is not None
        self.assertIn("/like list", last_call.args[0])

    async def test_recall_last_falls_back_to_channel_history_when_local_only_has_command(self) -> None:
        from collections import deque

        from bot.recall_service import MessageLookupService, RecallService

        recall_mock = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        get_messages_mock = AsyncMock(
            return_value=[
                SimpleNamespace(
                    message_id="m-before-restart",
                    channel="CH1",
                    area="AREA1",
                    content="before restart",
                    timestamp="120",
                ),
                SimpleNamespace(
                    message_id="m-cmd-after-restart",
                    channel="CH1",
                    area="AREA1",
                    content="/recall last",
                    timestamp="200",
                ),
            ]
        )
        sender = SimpleNamespace(
            send_message=AsyncMock(),
            bot=SimpleNamespace(
                messages=SimpleNamespace(
                    recall_message=recall_mock,
                    get_channel_messages=get_messages_mock,
                )
            ),
        )
        runtime: Any = SimpleNamespace(
            sender=sender,
            recent_messages=deque(
                [
                    {
                        "messageId": "m-cmd-after-restart",
                        "channel": "CH1",
                        "area": "AREA1",
                        "content": "/recall last",
                        "timestamp": "200",
                    }
                ],
                maxlen=200,
            ),
            services=None,
        )
        lookup_svc = MessageLookupService(runtime)
        runtime.services = SimpleNamespace(safety=SimpleNamespace(message_lookup=lookup_svc))
        recall_svc = RecallService(runtime)

        await recall_svc.recall_message("last", "CH1", "AREA1", exclude_message_id="m-cmd-after-restart")
        get_messages_mock.assert_awaited_once_with("AREA1", "CH1", 11)
        recall_mock.assert_awaited_once_with(
            "m-before-restart",
            channel="CH1",
            timestamp="120",
            area="AREA1",
        )

    async def test_liked_search_index_rebuilds_after_clear_and_throttles_failed_retries(self) -> None:
        from music.handler import MusicHandler

        handler = MusicHandler.__new__(MusicHandler)
        handler._supervisor = None
        favorite_song = {"id": 9001, "name": "稻香", "artists": "周杰伦", "album": "魔杰座"}
        get_details = AsyncMock(side_effect=[[favorite_song], []])
        handler.netease = cast(
            Any,
            SimpleNamespace(
                get_user_id=AsyncMock(return_value="uid-1"),
                get_all_liked_song_details=get_details,
            ),
        )
        handler._liked_ids_cache = [9001]
        handler._liked_cache = []
        handler._liked_list_snapshots = {}
        handler._liked_search_index = [favorite_song]
        handler._liked_search_loaded_at = time.time()
        handler._liked_search_last_attempt_at = time.time()
        handler._liked_probe_at = 0.0
        handler._liked_refresh_task = cast(asyncio.Task[None] | None, None)

        # 1) Web 刷新清空喜欢索引后，下一次 /bf 会自动触发后台重建，完成后恢复命中
        handler.clear_liked_cache()
        self.assertIsNone(await handler._lookup_liked_song("稻香"))
        task = handler._liked_refresh_task
        assert task is not None
        await task
        hit = await handler._lookup_liked_song("稻香")
        self.assertEqual(hit, favorite_song)
        self.assertEqual(get_details.await_count, 1)

        # 2) 重建返回空或失败时保留重试间隔，短期内不重复打接口
        handler.clear_liked_cache()
        await handler._lookup_liked_song("稻香")
        task2 = handler._liked_refresh_task
        assert task2 is not None
        await task2
        self.assertEqual(get_details.await_count, 2)

        await handler._lookup_liked_song("稻香")
        self.assertEqual(get_details.await_count, 2)

    async def test_disabling_auto_recall_cancels_queued_jobs_from_chat_and_admin(self) -> None:
        from bot.recall_scheduler import MessageRecallScheduler
        from bot.recall_service import RecallService
        from core.settings import AUTO_RECALL_CONFIG
        from web.admin import config as admin_config_mod

        saved = dict(AUTO_RECALL_CONFIG)
        recall_mock = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        sender = SimpleNamespace(
            send_message=AsyncMock(),
            bot=SimpleNamespace(messages=SimpleNamespace(recall_message=recall_mock)),
            _auto_recall_scheduler=None,
        )
        runtime: Any = SimpleNamespace(sender=sender, services=None)
        scheduler = MessageRecallScheduler(runtime)
        sender._auto_recall_scheduler = scheduler
        runtime.services = SimpleNamespace(safety=SimpleNamespace(recall_scheduler=scheduler))
        recall_svc = RecallService(runtime)

        try:
            # 1) 聊天命令 /autorecall off 应取消已排队任务，到期后不再撤回
            AUTO_RECALL_CONFIG["enabled"] = True
            AUTO_RECALL_CONFIG["delay"] = 0.08
            scheduled = await scheduler.schedule_user_message_recall("m-queued-1", "CH1", "AREA1", "100")
            self.assertTrue(scheduled)
            await recall_svc.configure_auto_recall("off", "CH1", "AREA1")
            await asyncio.sleep(0.14)
            recall_mock.assert_not_awaited()

            # 2) 后台配置同步关闭 auto_recall 时也应取消已排队任务
            AUTO_RECALL_CONFIG["enabled"] = True
            AUTO_RECALL_CONFIG["delay"] = 0.08
            scheduled2 = await scheduler.schedule_user_message_recall("m-queued-2", "CH1", "AREA1", "200")
            self.assertTrue(scheduled2)
            AUTO_RECALL_CONFIG["enabled"] = False
            fake_runtime: Any = SimpleNamespace()
            fake_manager = SimpleNamespace(
                apply_config=AsyncMock(return_value=True),
                sync=AsyncMock(return_value=True),
                snapshot=Mock(return_value={"pending": False}),
            )
            with (
                patch.object(admin_config_mod, "_get_sender", return_value=sender),
                patch.object(admin_config_mod, "_playing_state_manager", return_value=fake_manager),
                patch.object(admin_config_mod.cfg, "refresh_runtime_dependents"),
            ):
                await admin_config_mod._sync_runtime_after_config_change({"auto_recall"}, fake_runtime)
            await asyncio.sleep(0.14)
            recall_mock.assert_not_awaited()
        finally:
            await scheduler.stop()
            AUTO_RECALL_CONFIG.clear()
            AUTO_RECALL_CONFIG.update(saved)

    async def test_chat_play_next_requeues_song_and_replies_when_voice_stop_fails(self) -> None:
        from music.handler import MusicHandler
        from music.playback_engine import PlaybackEngine

        redis = _InMemoryRedis()
        queue = QueueManager("AREA1")
        with patch(
            "storage.music_queue.redis_client_store.get_redis_client",
            AsyncMock(return_value=redis),
        ):
            await queue.set_current({"song_id": "1", "name": "OldSong"})
            await queue.add_to_queue({"song_id": "2", "name": "QueuedSong"})

            handler = MusicHandler.__new__(MusicHandler)
            handler._supervisor = None
            handler._playback_lock = asyncio.Lock()
            handler._playback_generation = 1
            handler._voice_channel_id = "VC1"
            handler._voice_channel_area = "AREA1"
            handler._play_start_time = 100.0
            handler._play_duration = 180.0
            handler._queue_cache = {"AREA1": queue}
            handler._state_listeners = []
            handler.sender = cast(Any, SimpleNamespace(send_message=AsyncMock()))
            handler.voice = cast(
                Any,
                SimpleNamespace(
                    available=True,
                    is_playing=True,
                    set_playing=Mock(),
                    service=SimpleNamespace(stop=AsyncMock(side_effect=RuntimeError("voice disconnected"))),
                ),
            )
            handler.playback = PlaybackEngine(cast(Any, handler))
            handler.playback.notify_playing_state_stopped = Mock()

            await handler.play_next("CH1", "AREA1", "U1")

            # 歌曲必须退回队首，旧 current 不被覆盖，并告知用户切歌失败
            remaining = await queue.get_queue()
            self.assertEqual([s["name"] for s in remaining], ["QueuedSong"])
            current = await queue.get_current()
            assert current is not None
            self.assertEqual(current["name"], "OldSong")
            last_call = handler.sender.send_message.await_args
            assert last_call is not None
            self.assertIn("切换下一首失败", last_call.args[0])

    async def test_voice_channels_startup_isolates_area_failure_and_retries_failed_area(self) -> None:
        from oopz_sdk.exceptions import OopzError

        from app.oopz_session import OopzSession

        session = OopzSession()
        area1_calls = {"count": 0}

        async def _fake_voice_members(area_id: str):
            if area_id == "AREA1":
                area1_calls["count"] += 1
                if area1_calls["count"] == 1:
                    raise OopzError("503 Service Unavailable")
                return SimpleNamespace(channel_members={"VC-A1": [SimpleNamespace(uid="U1")]})
            return SimpleNamespace(channel_members={"VC-A2": [SimpleNamespace(uid="U2")]})

        session.bot = cast(
            Any,
            SimpleNamespace(
                config=SimpleNamespace(person_uid="BOT_UID"),
                areas=SimpleNamespace(
                    get_joined_areas=AsyncMock(
                        return_value=[SimpleNamespace(area_id="AREA1"), SimpleNamespace(area_id="AREA2")]
                    )
                ),
                channels=SimpleNamespace(get_voice_channel_members=_fake_voice_members),
            ),
        )

        # 首次加载：AREA1 503 不影响 AREA2 完成登记，且 AREA1 进入待重试集合
        await session._load_voice_channels()
        self.assertIn("VC-A2", session._voice_chat_active)
        self.assertNotIn("VC-A1", session._voice_chat_active)
        self.assertEqual(session._voice_chat_areas_pending, {"AREA1"})

        # 重试失败域：AREA1 恢复后成功登记并移出待重试集合
        await session._load_voice_channels(list(session._voice_chat_areas_pending))
        self.assertIn("VC-A1", session._voice_chat_active)
        self.assertEqual(session._voice_chat_areas_pending, set())

    async def test_resume_without_track_clears_paused_state_and_keeps_queue(self) -> None:
        from music.handler import MusicHandler
        from music.playback_engine import PlaybackEngine
        from music.web_control import WebControlExecutor

        redis = _InMemoryRedis()
        queue = QueueManager("AREA1")
        with patch(
            "storage.music_queue.redis_client_store.get_redis_client",
            AsyncMock(return_value=redis),
        ):
            await queue.set_current({"song_id": "1", "name": "PausedSong"})
            await queue.set_play_state({"start_time": 100.0, "duration": 180.0, "paused": True, "pause_elapsed": 30.0})
            await queue.add_to_queue({"song_id": "2", "name": "NextSong"})

            handler = MusicHandler.__new__(MusicHandler)
            handler._supervisor = None
            handler._playback_lock = asyncio.Lock()
            handler._playback_generation = 1
            handler._voice_channel_id = "VC1"
            handler._voice_channel_area = "AREA1"
            handler._play_start_time = 100.0
            handler._play_duration = 180.0
            handler._queue_cache = {"AREA1": queue}
            handler._state_listeners = []
            handler.sender = cast(Any, SimpleNamespace(send_message=AsyncMock()))
            handler.voice = cast(
                Any,
                SimpleNamespace(
                    available=True,
                    is_playing=False,
                    set_playing=Mock(),
                    service=SimpleNamespace(
                        resume=AsyncMock(return_value=False), get_state=AsyncMock(return_value="idle"),
                    ),
                ),
            )
            handler.playback = PlaybackEngine(cast(Any, handler))
            handler.playback.notify_playing_state_stopped = Mock()
            handler.notify_state_changed = Mock()

            executor = WebControlExecutor(handler)
            res = await executor._handle_resume(queue)
            self.assertFalse(res)
            # 失轨后应清掉当前曲目和暂停状态，保留待播队列，且不再误判为播放中
            self.assertIsNone(await queue.get_current())
            self.assertIsNone(await queue.get_play_state())
            self.assertFalse(await handler.playback.is_playing(queue))
            self.assertEqual([s["name"] for s in await queue.get_queue()], ["NextSong"])
            handler.notify_state_changed.assert_called_with("AREA1")

    async def test_onebot_member_change_reuses_polled_channel_without_second_lookup(self) -> None:
        from oopz_sdk.adapters.onebot.v11.types import make_group_source

        from bot import area_join_notifier as ajn

        emitted: list[dict[str, Any]] = []

        class _FakeIds:
            def createId(self, source: str):
                return SimpleNamespace(number=abs(hash(source)) % 1000000)

        fake_ids = _FakeIds()
        fake_adapter = SimpleNamespace(
            protocol="onebot.v11",
            self_id=10001,
            ids=fake_ids,
            emit_payload=lambda payload: emitted.append(payload),
        )
        sender = cast(
            Any,
            SimpleNamespace(
                bot=SimpleNamespace(
                    config=SimpleNamespace(person_uid="BOT_UID"),
                    adapters=[fake_adapter],
                ),
                send_message=AsyncMock(),
            ),
        )
        callback = ajn.make_onebot_member_change_callback(sender)

        resolve_calls = {"count": 0}

        async def _flaky_resolve(_sender, _area_id: str) -> str:
            resolve_calls["count"] += 1
            if resolve_calls["count"] == 1:
                return "ch-1"
            raise RuntimeError("503 on second resolve")

        stop_event = asyncio.Event()
        poll_calls = {"count": 0}
        fake_registry = SimpleNamespace(
            get_all_area_ids=lambda: ["AREA1"],
            get=lambda _aid: SimpleNamespace(
                auto_assign_role_id="",
                auto_assign_role_name="",
                welcome_message="欢迎 {name}",
                leave_message="",
            ),
        )

        with (
            patch("core.area_config.get_area_registry", return_value=fake_registry),
            patch.object(ajn, "_resolve_area_channel", side_effect=_flaky_resolve),
            patch.object(ajn, "_resolve_display_name", new=AsyncMock(return_value="新人")),
            patch.object(ajn, "_wait_or_stop", new=AsyncMock()),
        ):
            # 1) 直接传 ch-1 给 OneBot 回调，不再二次查频道
            await callback("join", "AREA1", "U9", "ch-1")
            self.assertEqual(resolve_calls["count"], 0)
            self.assertEqual(len(emitted), 1)
            expected_group = fake_ids.createId(make_group_source(area="AREA1", channel="ch-1")).number
            self.assertEqual(emitted[0]["group_id"], expected_group)

            # 2) 验证 _run_join_poll_loop 内把已解析的 ch-1 传给回调（两轮只查 2 次频道，不触发第 3 次 503）
            emitted.clear()
            poll_calls["count"] = 0
            resolve_calls["count"] = 0
            stop_event.clear()

            async def _fake_snapshot_members(_sender, _area_id: str, _max: int):
                poll_calls["count"] += 1
                if poll_calls["count"] == 1:
                    return {"BOT_UID"}, 0, False
                stop_event.set()
                return {"BOT_UID", "U9"}, 0, False

            async def _resolve_once_per_loop(_sender, _area_id: str) -> str:
                resolve_calls["count"] += 1
                if resolve_calls["count"] <= 2:
                    return "ch-1"
                raise RuntimeError("503 on extra lookup")

            with (
                patch.object(ajn, "_resolve_area_channel", side_effect=_resolve_once_per_loop),
                patch.object(ajn, "fetch_member_uid_snapshot", side_effect=_fake_snapshot_members),
            ):
                await ajn._run_join_poll_loop(
                    sender=sender,
                    message_template_join="欢迎 {name}",
                    interval_seconds=2,
                    bot_uid="BOT_UID",
                    on_member_change=callback,
                    event_source=ajn.EVENT_SOURCE_MEMBER_SNAPSHOT,
                    stop_event=stop_event,
                )

            self.assertEqual(resolve_calls["count"], 2)
            self.assertEqual(len(emitted), 1)
            self.assertEqual(emitted[0]["group_id"], expected_group)


class SecurityAndRuntimeFixesRegressionTest(unittest.IsolatedAsyncioTestCase):
    async def test_redis_keyspace_isolation_blocks_admin_session_forgery(self) -> None:
        from music.web_command import AreaId
        from storage.redis_keys import ADMIN_SESSION, PLAY_MODE, area_key
        from web.runtime import WebRuntimeState, is_admin_authorized

        self.assertFalse(ADMIN_SESSION.startswith("music:"))
        with self.assertRaises(ValueError):
            AreaId("admin_session:forged")
        with self.assertRaises(ValueError):
            area_key(PLAY_MODE, "admin_session:forged")

        redis = _InMemoryRedis()
        runtime = WebRuntimeState(redis_override=redis)
        await redis.set(cfg.admin_session_key("forged:play_mode"), "list")
        await redis.set(cfg.admin_session_key("valid-token"), "1")

        fake_req_forged = SimpleNamespace(cookies={cfg.admin_cookie_name(): "forged:play_mode"})
        fake_req_valid = SimpleNamespace(cookies={cfg.admin_cookie_name(): "valid-token"})
        with patch.object(cfg, "admin_enabled", return_value=True):
            self.assertFalse(await is_admin_authorized(fake_req_forged, runtime))  # type: ignore[arg-type]
            self.assertTrue(await is_admin_authorized(fake_req_valid, runtime))  # type: ignore[arg-type]

    async def test_admin_overview_stream_exits_promptly_when_runtime_closes(self) -> None:
        from web.admin.music import admin_overview_stream
        from web.runtime import WebRuntimeState

        runtime = WebRuntimeState(redis_override=_InMemoryRedis())
        req = SimpleNamespace(
            cookies={cfg.admin_cookie_name(): "tok"},
            is_disconnected=AsyncMock(return_value=False),
        )
        with (
            patch.object(cfg, "admin_enabled", return_value=True),
            patch(
                "web.admin.music._overview_payload",
                AsyncMock(return_value={"ok": True, "uptime_seconds": 1}),
            ),
        ):
            resp = await admin_overview_stream(req, runtime)  # type: ignore[arg-type]
            gen = cast(Any, resp.body_iterator)
            first_chunk = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
            self.assertIn("event: overview", str(first_chunk))

            async def _close_soon() -> None:
                await asyncio.sleep(0.05)
                await runtime.close()

            closer = asyncio.create_task(_close_soon())
            started = time.monotonic()
            with self.assertRaises(StopAsyncIteration):
                await asyncio.wait_for(gen.__anext__(), timeout=0.6)
            elapsed = time.monotonic() - started
            await closer
            self.assertLess(elapsed, 0.5)

    async def test_voice_chat_history_poll_survives_non_oopz_errors_and_bad_timestamp(self) -> None:
        from app.oopz_session import (
            OopzSession,
            _message_position,
            _VoiceChatHistory,
        )

        bad_msg = SimpleNamespace(timestamp="not-a-number", message_id="m1")
        self.assertEqual(_message_position(bad_msg), (0, "m1"))  # type: ignore[arg-type]

        session = OopzSession.__new__(OopzSession)
        session._voice_chat_history = {"ch-1": _VoiceChatHistory("area-1", (0, ""))}
        session._voice_chat_active = {"ch-1"}
        session._voice_chat_areas_need_reload = False
        session._voice_chat_areas_pending = set()
        session._voice_chat_retry_at = 0.0
        session._load_voice_channels = AsyncMock()
        poll_calls = 0

        async def _flaky_poll(_channel: str, _history: Any) -> None:
            nonlocal poll_calls
            poll_calls += 1
            if poll_calls == 1:
                raise ValueError("unexpected payload")
            raise asyncio.CancelledError

        session._poll_voice_chat = _flaky_poll  # type: ignore[method-assign]
        with (
            patch("app.oopz_session._VOICE_CHAT_POLL_SECONDS", 0.0),
            self.assertRaises(asyncio.CancelledError),
        ):
            await session._run_voice_chat_history()
        self.assertEqual(poll_calls, 2)

    async def test_audio_playback_stops_when_aborted_after_publish(self) -> None:
        from music.audio_playback import AudioPlayback, PlaybackAbortedError

        allow = True
        voice_service = SimpleNamespace(
            play_bytes=AsyncMock(),
            stop=AsyncMock(),
        )

        async def _slow_play_bytes(_data: bytes, **_kwargs: Any) -> dict[str, Any]:
            nonlocal allow
            allow = False
            return {"ok": True}

        voice_service.play_bytes.side_effect = _slow_play_bytes
        playback = AudioPlayback(voice_service)
        playback._preloaded["https://example.test/a.mp3"] = (b"mp3", "audio/mpeg")

        with self.assertRaises(PlaybackAbortedError):
            await playback.play_audio(
                "https://example.test/a.mp3",
                should_play=lambda: allow,
            )
        voice_service.stop.assert_awaited_once()

    async def test_refetch_passes_netease_duration_and_updates_current_url(self) -> None:
        from music.playback_engine import PlaybackEngine
        from music.web_command import AreaId, PlaybackSessionSnapshot

        redis = _InMemoryRedis()
        queue = QueueManager("AREA1")
        play_urls: list[str] = []

        async def _fake_play_audio(url: str, **kwargs: Any) -> dict[str, Any]:
            play_urls.append(url)
            if url == "https://example.test/expired.mp3":
                raise RuntimeError("403 expired")
            on_started = kwargs.get("on_started")
            if on_started is not None:
                await cast(Any, on_started)()
            return {"ok": True}

        netease = SimpleNamespace(get_song_url=AsyncMock(return_value="https://example.test/fresh.mp3"))
        host = SimpleNamespace(
            voice=SimpleNamespace(
                available=True, play_audio=_fake_play_audio,
                service=SimpleNamespace(get_current_time=AsyncMock(return_value=2.5)),
            ),
            sender=SimpleNamespace(),
            platforms=SimpleNamespace(get=lambda name: netease if name == "netease" else None),
            netease=netease,
            _playback_lock=asyncio.Lock(),
            _service_stop_event=asyncio.Event(),
            _voice_channel_id="vc-1",
            _voice_channel_area="AREA1",
            _voice_enter_time=time.time(),
            _play_start_time=0.0,
            _play_duration=0.0,
            _stream_tasks=set(),
            _get_queue=lambda _a: queue,
            _mark_web_active_area=AsyncMock(),
            _playback_snapshot_is_current_locked=lambda _s: True,
            notify_state_changed=Mock(),
        )
        engine = PlaybackEngine(host)  # type: ignore[arg-type]
        song = {
            "song_id": 123,
            "name": "测试曲",
            "platform": "netease",
            "url": "https://example.test/expired.mp3",
            "duration_ms": 215000,
        }
        session = PlaybackSessionSnapshot(area=AreaId("AREA1"), channel="vc-1", generation=1)

        with (
            patch("storage.music_queue.redis_client_store.get_redis_client", AsyncMock(return_value=redis)),
            patch("music.playback_engine.SongCache.record_play", AsyncMock()),
        ):
            await engine.set_current_song(song, "AREA1", queue)
            await engine.stream_to_voice_channel(
                "https://example.test/expired.mp3",
                "测试曲",
                session,
                song_id="123",
                platform_name="netease",
                song=song,
            )
            saved = await queue.get_current()
            state = await queue.get_play_state()
            assert state is not None
            self.assertAlmostEqual(time.time() - state["start_time"], 2.5, delta=0.5)

        engine.close_sync_hook()
        netease.get_song_url.assert_awaited_once_with(
            "123",
            expected_duration_ms=215000,
            song_name="测试曲",
        )
        self.assertEqual(play_urls, ["https://example.test/expired.mp3", "https://example.test/fresh.mp3"])
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual(saved["url"], "https://example.test/fresh.mp3")

    async def test_web_next_autoplay_does_not_hold_playback_lock_during_fetch(self) -> None:
        from music.web_command import AreaId, AreaWebCommand
        from music.web_control import WebControlExecutor

        redis = _InMemoryRedis()
        queue = QueueManager("AREA1")
        lock = asyncio.Lock()
        lock_was_held = {"value": True}
        handler = SimpleNamespace(
            _playback_lock=lock,
            voice=SimpleNamespace(
                available=True,
                set_playing=Mock(),
                cancel_preloads=Mock(),
                service=SimpleNamespace(stop=AsyncMock()),
            ),
            sender=SimpleNamespace(send_message=AsyncMock()),
            _playback_generation=1,
            _voice_channel_id="vc-1",
            _voice_channel_area="AREA1",
        )

        def _snap():
            from music.web_command import PlaybackSessionSnapshot

            return PlaybackSessionSnapshot(
                area=AreaId("AREA1"),
                channel="vc-1",
                generation=handler._playback_generation,
            )

        def _advance():
            handler._playback_generation += 1
            return _snap()

        async def _build_autoplay(_cur: Any) -> dict[str, Any]:
            lock_was_held["value"] = lock.locked()
            return {"song_id": "99", "name": "续播歌", "url": "https://example.test/99.mp3"}

        handler._playback_snapshot_locked = _snap
        handler._playback_snapshot_is_current_locked = (
            lambda s: s.generation == handler._playback_generation and s.area == AreaId("AREA1")
        )
        handler._advance_playback_generation_locked = _advance
        handler._dequeue_manual_next = AsyncMock(return_value=(None, "autoplay"))
        handler._build_autoplay_song = _build_autoplay
        handler.playback = SimpleNamespace(
            set_current_song=AsyncMock(),
            start_stream_task=Mock(),
            preload_next_song_if_any=AsyncMock(),
            ensure_notify_attachments=AsyncMock(return_value=[]),
            build_now_playing_text=AsyncMock(return_value="切换到下一首"),
            notify_playing_state_stopped=Mock(),
        )
        executor = WebControlExecutor(handler)

        with patch(
            "storage.music_queue.redis_client_store.get_redis_client",
            AsyncMock(return_value=redis),
        ):
            res = await executor.execute(AreaWebCommand(AreaId("AREA1"), "next", {}), queue=queue)

        self.assertFalse(lock_was_held["value"])
        self.assertIsInstance(res, dict)
        assert isinstance(res, dict)
        self.assertTrue(res.get("ok"))
        self.assertTrue(res.get("switched"))

    def test_deploy_env_local_overrides_env_file(self) -> None:
        import os
        import tempfile

        import deploy

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text('TEST_DEPLOY_A=from_env\nTEST_DEPLOY_B="keep"\n', encoding="utf-8")
            (root / ".env.local").write_text('export TEST_DEPLOY_A="from_local"\n', encoding="utf-8")
            saved_a = os.environ.pop("TEST_DEPLOY_A", None)
            saved_b = os.environ.pop("TEST_DEPLOY_B", None)
            try:
                with patch.object(deploy, "ROOT", root), patch.object(deploy, "say"):
                    deploy.load_env_files()
                self.assertEqual(os.environ.get("TEST_DEPLOY_A"), "from_local")
                self.assertEqual(os.environ.get("TEST_DEPLOY_B"), "keep")
            finally:
                os.environ.pop("TEST_DEPLOY_A", None)
                os.environ.pop("TEST_DEPLOY_B", None)
                if saved_a is not None:
                    os.environ["TEST_DEPLOY_A"] = saved_a
                if saved_b is not None:
                    os.environ["TEST_DEPLOY_B"] = saved_b

    async def test_admin_plugin_config_save_does_not_deadlock_on_plugin_lock(self) -> None:
        import json
        import tempfile

        from plugin_host import loader as plugin_loader
        from plugin_host.base import BotModule, PluginMetadata
        from plugin_host.runtime import PluginRuntime
        from web.admin import plugins as admin_plugins

        class _DemoPlugin(BotModule):
            def __init__(self) -> None:
                self.reloaded_values: list[object] = []

            @property
            def metadata(self) -> PluginMetadata:
                return PluginMetadata(name="demo_lock_plugin", description="demo")

            async def on_config_reload(self, handler: Any, config: Any) -> None:
                self.reloaded_values.append(config.get("flag"))

        with tempfile.TemporaryDirectory() as tmp:
            plugins_dir = Path(tmp) / "plugins"
            config_dir = Path(tmp) / "config_plugins"
            state_path = Path(tmp) / "state.json"
            plugins_dir.mkdir()
            config_dir.mkdir()

            plugin = _DemoPlugin()
            runtime = PluginRuntime(
                plugins_dir=str(plugins_dir),
                state_path=str(state_path),
            )
            await runtime.registry.register(plugin)
            fake_req = SimpleNamespace(json=AsyncMock(return_value={"config": {"flag": "ok"}}))
            real_load = plugin_loader.load_plugin_config
            with (
                patch.object(admin_plugins, "DEFAULT_PLUGIN_CONFIG_DIR", str(config_dir)),
                patch.object(
                    plugin_loader,
                    "load_plugin_config",
                    side_effect=lambda name: real_load(name, config_dir=str(config_dir)),
                ),
                patch.object(admin_plugins, "_get_plugin_runtime", return_value=runtime),
                patch.object(admin_plugins, "_get_plugin_host", return_value=None),
            ):
                response = await asyncio.wait_for(
                    admin_plugins.admin_plugin_config_save("demo_lock_plugin", cast(Any, fake_req)),
                    timeout=2.0,
                )

            payload = json.loads(bytes(response.body))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["reloaded"])
            self.assertEqual(plugin.reloaded_values, ["ok"])
            self.assertFalse(runtime.plugin_lock("demo_lock_plugin").locked())

    def test_web_app_disables_public_openapi_schema(self) -> None:
        from web.player import create_web_app

        app = create_web_app()
        self.assertIsNone(app.openapi_url)
        paths = {getattr(route, "path", "") for route in app.routes}
        self.assertNotIn("/openapi.json", paths)
        self.assertNotIn("/docs", paths)
        self.assertNotIn("/redoc", paths)

    async def test_build_now_playing_text_respects_send_link_enabled(self) -> None:
        from music.playback_engine import PlaybackEngine

        host = SimpleNamespace(
            _get_web_link=AsyncMock(return_value="http://player.test/w/abc"),
        )
        engine = PlaybackEngine(cast(Any, host))
        self.addCleanup(engine.close_sync_hook)
        song = {
            "name": "晴天",
            "artists": "周杰伦",
            "platform": "netease",
            "area": "AREA1",
        }
        with patch.dict("music.playback_engine.WEB_PLAYER_CONFIG", {"send_link_enabled": False}):
            text_off = await engine.build_now_playing_text("自动播放", song)
        host._get_web_link.assert_not_awaited()
        self.assertNotIn("http://player.test", text_off)

        with patch.dict("music.playback_engine.WEB_PLAYER_CONFIG", {"send_link_enabled": True}):
            text_on = await engine.build_now_playing_text("自动播放", song)
        host._get_web_link.assert_awaited_once()
        self.assertIn("http://player.test/w/abc", text_on)


if __name__ == "__main__":
    unittest.main()
