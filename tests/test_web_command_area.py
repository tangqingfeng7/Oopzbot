
import asyncio
import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from domain.playback import (  # noqa: E402
    AreaId,
    AreaWebCommand,
    GlobalWebCommand,
    PlaybackSessionSnapshot,
    WebCommandDecodeError,
)
from infrastructure.redis.keys import decode_web_command, encode_web_command  # noqa: E402
from infrastructure.redis.protocol import RedisPipeline  # noqa: E402


class EncodeDecodeTest(unittest.TestCase):
    def test_roundtrip(self) -> None:
        command = AreaWebCommand(AreaId("A1"), "next", {})
        self.assertEqual(decode_web_command(encode_web_command(command)), command)

    def test_empty_area_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            AreaWebCommand(AreaId(""), "next", {})

    def test_notify_json_can_contain_old_separator(self) -> None:
        command = AreaWebCommand(
            AreaId("A1"),
            "notify",
            {"name": "a|b", "artists": "c", "position": 1},
        )
        self.assertEqual(decode_web_command(encode_web_command(command)), command)

    def test_all_legacy_payloads_are_invalid(self) -> None:
        for raw in ("next", "A1|next"):
            with self.subTest(raw=raw), self.assertRaises(WebCommandDecodeError):
                decode_web_command(raw)

    def test_area_is_stripped(self) -> None:
        command = AreaWebCommand(AreaId("  A1  "), "stop", {})
        self.assertEqual(command.area.value, "A1")

    def test_validated_command_payload_is_immutable(self) -> None:
        command = GlobalWebCommand("volume", {"value": 20})
        with self.assertRaises(TypeError):
            command.payload["value"] = 30  # type: ignore[index]

    def test_unknown_fields_and_versions_are_rejected(self) -> None:
        base = {
            "version": 1,
            "scope": "global",
            "action": "volume",
            "payload": {"value": 20},
        }
        for patch in ({"version": 2}, {"version": True}, {"extra": True}):
            payload = {**base, **patch}
            with self.subTest(patch=patch), self.assertRaises(WebCommandDecodeError):
                decode_web_command(json.dumps(payload))

    def test_duplicate_fields_and_nonstandard_numbers_are_rejected(self) -> None:
        invalid = (
            '{"version":1,"scope":"global","action":"volume",'
            '"action":"volume","payload":{"value":20}}',
            '{"version":1,"scope":"global","action":"volume",'
            '"payload":{"value":20,"value":30}}',
            '{"version":1,"scope":"global","action":"volume",'
            '"payload":{"value":NaN}}',
        )
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaises(WebCommandDecodeError):
                decode_web_command(raw)

    def test_payload_fields_and_volume_bounds_are_strict(self) -> None:
        invalid = (
            {
                "version": 1,
                "scope": "area",
                "area": "A1",
                "action": "next",
                "payload": {"unexpected": True},
            },
            {
                "version": 1,
                "scope": "global",
                "action": "volume",
                "payload": {"value": 101},
            },
            {
                "version": 1,
                "scope": "global",
                "action": "volume",
                "payload": {"value": True},
            },
            {
                "version": 1,
                "scope": "global",
                "action": "volume",
                "payload": {"value": "20"},
            },
            {
                "version": 1,
                "scope": "area",
                "area": 123,
                "action": "next",
                "payload": {},
            },
            {
                "version": 1,
                "scope": "area",
                "area": "A1",
                "action": "seek",
                "payload": {"time": "10"},
            },
            {
                "version": 1,
                "scope": "area",
                "area": "A1",
                "action": "notify",
                "payload": {"name": None, "artists": "artist", "position": 1},
            },
        )
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(WebCommandDecodeError):
                decode_web_command(json.dumps(payload))


class CommandAreaGateTest(unittest.TestCase):
    def _handler(self, current_area) -> Any:
        from infrastructure.music.handler import MusicHandler

        handler = MusicHandler.__new__(MusicHandler)  # 跳过 __init__ 的重量级构造
        handler._voice_channel_area = current_area
        handler._voice_channel_id = None
        handler._playback_generation = 0
        return handler

    def test_command_from_another_area_is_skipped(self) -> None:
        handler = self._handler("area-A")
        command = AreaWebCommand(AreaId("area-B"), "next", {})
        self.assertFalse(handler._web_command_applies_here(command))

    def test_command_from_the_playing_area_runs(self) -> None:
        handler = self._handler("area-A")
        command = AreaWebCommand(AreaId("area-A"), "next", {})
        self.assertTrue(handler._web_command_applies_here(command))

    def test_global_scope_only_allows_validated_volume(self) -> None:
        handler = self._handler("area-A")
        self.assertTrue(
            handler._web_command_applies_here(GlobalWebCommand("volume", {"value": 20}))
        )

    def test_no_current_area_rejects_area_command(self) -> None:
        handler = self._handler(None)
        command = AreaWebCommand(AreaId("area-B"), "next", {})
        self.assertFalse(handler._web_command_applies_here(command))


class ConsumeWebCommandTest(unittest.IsolatedAsyncioTestCase):
    """直接测进程内 dispatch_web_command 的域隔离与快照锁语义。"""

    def _handler(self, current_area) -> Any:
        from infrastructure.music.handler import MusicHandler

        handler = MusicHandler.__new__(MusicHandler)
        handler._voice_channel_area = current_area
        handler._voice_channel_id = None
        handler._playback_generation = 0
        handler._playback_lock = asyncio.Lock()
        handler._state_listeners = []
        handler._get_queue = mock.Mock(return_value=mock.sentinel.queue)
        handler._execute_web_command = mock.AsyncMock()
        handler._execute_web_command.return_value = True
        return handler

    async def test_command_from_another_area_is_not_executed(self) -> None:
        handler = self._handler("area-A")

        command = AreaWebCommand(AreaId("area-B"), "next", {})
        self.assertFalse(await handler.dispatch_web_command(command))
        handler._execute_web_command.assert_not_called()

    async def test_command_from_the_playing_area_is_executed(self) -> None:
        handler = self._handler("area-A")

        command = AreaWebCommand(AreaId("area-A"), "next", {})
        self.assertTrue(await handler.dispatch_web_command(command))
        handler._execute_web_command.assert_called_once_with(
            command,
            queue=mock.sentinel.queue,
        )

    async def test_global_volume_is_executed_anywhere(self) -> None:
        handler = self._handler("area-A")
        command = GlobalWebCommand("volume", {"value": 20})

        self.assertTrue(await handler.dispatch_web_command(command))
        handler._execute_web_command.assert_called_once_with(command, queue=None)

    async def test_invalid_command_object_is_dropped(self) -> None:
        handler = self._handler("area-A")

        self.assertFalse(await handler.dispatch_web_command("area-A|next"))
        handler._execute_web_command.assert_not_called()

    async def test_area_command_is_dropped_without_current_area(self) -> None:
        handler = self._handler(None)

        command = AreaWebCommand(AreaId("area-B"), "stop", {})
        self.assertFalse(await handler.dispatch_web_command(command))
        handler._execute_web_command.assert_not_called()

    async def test_area_switch_cannot_redirect_an_inflight_command(self) -> None:
        handler = self._handler("area-A")
        handler._playback_generation = 1
        queue_a = object()
        queue_b = object()
        handler._get_queue.side_effect = lambda area: {
            "area-A": queue_a,
            "area-B": queue_b,
        }[area]
        switch_attempted = asyncio.Event()
        release_command = asyncio.Event()
        executed = []

        async def execute(command, queue=None):
            # 命令执行期间发起域切换：在途命令的目标队列必须仍是快照时解析的那个
            await asyncio.wait_for(switch_attempted.wait(), 1)
            executed.append(queue)
            release_command.set()
            return True

        handler._execute_web_command.side_effect = execute

        async def switch_area():
            switch_attempted.set()
            async with handler._playback_lock:
                handler._voice_channel_area = "area-B"
                handler._playback_generation += 1

        command_task = asyncio.create_task(
            handler.dispatch_web_command(AreaWebCommand(AreaId("area-A"), "stop", {}))
        )
        switch_task = asyncio.create_task(switch_area())
        await asyncio.wait_for(release_command.wait(), 1)
        await asyncio.wait_for(command_task, 1)
        await asyncio.wait_for(switch_task, 1)

        # 契约是「队列在持锁的快照里定死」，而不是执行期间 _voice_channel_area 不变：
        # 生产实现只在锁内捕获快照并解析队列，随后释放锁再执行命令。
        self.assertEqual(executed, [queue_a], "域切换不得把在途命令改投到新域队列")
        self.assertEqual(handler._voice_channel_area, "area-B")

    async def test_only_current_audio_start_publishes_the_song(self) -> None:
        from infrastructure.music.playback_engine import PlaybackEngine

        handler = self._handler("area-A")
        handler._voice_channel_id = "voice-A"
        handler._supervisor = None
        handler._stream_tasks = set()
        handler._play_duration = 180
        handler._get_queue.return_value = mock.AsyncMock()
        handler.voice = mock.Mock(available=True, play_audio=mock.AsyncMock())
        handler.playback = PlaybackEngine(handler)
        handler.playback.notify_playing_state_started = mock.Mock()

        old_session = handler._playback_snapshot_locked()
        handler.playback.start_stream_task({"url": "old.mp3", "name": "A"}, old_session)
        await asyncio.gather(*handler._stream_tasks)
        old_started = handler.voice.play_audio.await_args.kwargs["on_started"]
        new_session = handler._advance_playback_generation_locked()
        handler.playback.start_stream_task({"url": "new.mp3", "name": "B", "platform": "qq"}, new_session)
        await asyncio.gather(*handler._stream_tasks)
        new_started = handler.voice.play_audio.await_args.kwargs["on_started"]
        await old_started()
        handler.playback.notify_playing_state_started.assert_not_called()
        await new_started()
        handler.playback.notify_playing_state_started.assert_called_once_with({"name": "B", "platform": "qq"})

    async def test_stale_stream_task_cannot_play_in_new_area(self) -> None:
        from infrastructure.music.handler import MusicHandler
        from infrastructure.music.playback_engine import PlaybackEngine

        handler = MusicHandler.__new__(MusicHandler)
        handler._playback_lock = asyncio.Lock()
        handler._voice_channel_area = "area-B"
        handler._voice_channel_id = "voice-B"
        handler._playback_generation = 2
        handler._get_queue = mock.Mock()
        handler.voice = mock.Mock(available=True)
        handler.playback = PlaybackEngine(handler)

        await handler.playback.stream_to_voice_channel(
            "https://example.com/song.mp3",
            "song",
            PlaybackSessionSnapshot(AreaId("area-A"), "voice-A", 1),
            "song-id",
        )

        handler._get_queue.assert_not_called()
        handler.voice.play_audio.assert_not_called()

    async def test_stale_stream_task_cannot_override_new_song_in_same_area(self) -> None:
        from infrastructure.music.handler import MusicHandler
        from infrastructure.music.playback_engine import PlaybackEngine

        handler = MusicHandler.__new__(MusicHandler)
        handler._playback_lock = asyncio.Lock()
        handler._voice_channel_area = "area-A"
        handler._voice_channel_id = "voice-A"
        handler._playback_generation = 2
        handler._get_queue = mock.Mock()
        handler.voice = mock.Mock(available=True)
        handler.playback = PlaybackEngine(handler)

        await handler.playback.stream_to_voice_channel(
            "https://example.com/old-song.mp3",
            "old-song",
            PlaybackSessionSnapshot(AreaId("area-A"), "voice-A", 1),
            "old-song-id",
        )

        handler._get_queue.assert_not_called()
        handler.voice.play_audio.assert_not_called()


class ProducerCarriesAreaTest(unittest.IsolatedAsyncioTestCase):
    """Web 播放控制通过进程内直调分派类型化命令，必须严格带域或全局作用域。"""

    class _Recorder:
        def __init__(self):
            self.values: dict[str, object] = {}
            self.dispatched: list[object] = []

        async def rpush(self, key: str, *values: object) -> int:
            return len(values)

        async def delete(self, *keys: str) -> int:
            return len(keys)

        async def set(
            self,
            key: str,
            value: object,
            ex: int | None = None,
            px: int | None = None,
            **kwargs: object,
        ) -> None:
            self.values[key] = value
            return None

        def pipeline(self, transaction: bool = False) -> RedisPipeline:
            raise AssertionError("该测试路径不应创建 pipeline")

        async def dispatch(self, command) -> bool:
            self.dispatched.append(command)
            return True

    def _service(self, recorder: _Recorder):
        from application.services.playback.control_service import PlaybackControlService

        return PlaybackControlService(
            recorder,
            command_dispatcher=recorder.dispatch,
        )

    async def test_track_scoped_actions_tag_the_area(self) -> None:
        """作用在某个域正在播的那首歌上的命令必须带域并直接分派。"""
        for action, body in (
            ("next", {}),
            ("stop", {}),
            ("pause", {}),
            ("resume", {}),
            ("seek", {"time": 12}),
        ):
            with self.subTest(action=action):
                r = self._Recorder()
                result = await self._service(r).control(
                    action=action,
                    payload=body,
                    area="area-A",
                )

                self.assertTrue(result["ok"])
                self.assertEqual(len(r.dispatched), 1, f"{action} 应分派一条命令")
                command = r.dispatched[0]
                self.assertIsInstance(command, AreaWebCommand)
                assert isinstance(command, AreaWebCommand)
                self.assertEqual(command.area.value, "area-A")
                if action == "seek":
                    self.assertEqual(command.payload, {"time": 12.0})

    async def test_volume_is_not_area_scoped(self) -> None:
        """音量作用于全局唯一的 Agora 输出设备，必须作为全局命令分派。"""
        r = self._Recorder()
        result = await self._service(r).control(
            action="volume",
            payload={"value": 50},
            area="area-A",
        )

        self.assertEqual(result, {"ok": True, "volume": 50})
        self.assertEqual(r.dispatched, [GlobalWebCommand("volume", {"value": 50})])

    async def test_stop_after_current_is_a_persisted_play_mode(self) -> None:
        r = self._Recorder()
        result = await self._service(r).control(
            action="mode",
            payload={"value": "stop"},
            area="area-A",
        )

        self.assertEqual(result, {"ok": True, "mode": "stop"})
        self.assertIn("stop", r.values.values())
        self.assertEqual(r.dispatched, [])

    async def test_track_control_without_area_is_rejected(self) -> None:
        for action, body in (
            ("next", {}),
            ("clear", {}),
            ("stop", {}),
            ("pause", {}),
            ("resume", {}),
            ("seek", {"time": 12}),
            ("mode", {"value": "loop"}),
        ):
            with self.subTest(action=action):
                r = self._Recorder()
                result = await self._service(r).control(
                    action=action,
                    payload=body,
                    area="",
                )

                self.assertFalse(result["ok"])
                self.assertEqual(r.dispatched, [])

    async def test_area_action_fails_cleanly_when_music_dispatcher_missing(self) -> None:
        from application.services.playback.control_service import PlaybackControlService

        r = self._Recorder()
        service = PlaybackControlService(r, command_dispatcher=None)
        result = await service.control(action="next", payload={}, area="area-A")

        self.assertFalse(result["ok"])
        self.assertIn("未就绪", str(result["error"]))

    async def test_web_next_dequeue_error_preserves_current_song_and_distinguishes_empty_queue(self) -> None:
        from application.services.playback.control_service import PlaybackControlService
        from infrastructure.music.handler import MusicHandler
        from infrastructure.music.playback_engine import PlaybackEngine
        from infrastructure.music.web_control import WebControlExecutor
        from infrastructure.redis.memory_fallback import _InMemoryRedis
        from infrastructure.redis.music_queue import QueueManager

        mem = _InMemoryRedis()
        qa = QueueManager("area-A")
        qa.client = mock.AsyncMock(return_value=mem)  # type: ignore[method-assign]

        handler = MusicHandler.__new__(MusicHandler)
        handler._playback_lock = asyncio.Lock()
        handler._voice_lock = asyncio.Lock()
        handler._voice_channel_area = "area-A"
        handler._voice_channel_id = "vc-A"
        handler._playback_generation = 5
        handler._play_start_time = 100.0
        handler._play_duration = 180.0
        handler._stream_tasks = set()
        handler._queue_cache = {"area-A": qa}
        handler._state_listeners = []
        handler.voice = mock.Mock(
            available=True,
            service=mock.Mock(stop=mock.AsyncMock()),
            set_playing=mock.Mock(),
        )
        handler.sender = mock.Mock(send_message=mock.AsyncMock(), playing_state=None)
        handler._get_web_link = mock.AsyncMock(return_value="")
        handler.playback = PlaybackEngine(handler)
        self.addCleanup(handler.playback.close_sync_hook)
        handler.playback.start_stream_task = mock.Mock()
        handler.playback.record_play = mock.AsyncMock()
        handler.playback.preload_next_song_if_any = mock.AsyncMock()
        handler.playback.ensure_notify_attachments = mock.AsyncMock(return_value=[])
        handler._web_control = WebControlExecutor(handler)
        handler._execute_web_command = handler._web_control.execute  # type: ignore[method-assign]

        await qa.set_current({"song_id": "cur", "name": "CurrentSong", "url": "https://a/cur.mp3"})
        await qa.set_play_state({"start_time": 100.0, "duration": 180.0})

        service = PlaybackControlService(mem, command_dispatcher=handler.dispatch_web_command)

        # 1. 出队抛错：必须返回失败，且不能停音频、清状态或推进代次
        with (
            mock.patch.object(handler, "_dequeue_manual_next", mock.AsyncMock(side_effect=RuntimeError("redis err"))),
            mock.patch.object(qa, "clear_current", wraps=qa.clear_current) as clear_cur,
            mock.patch.object(qa, "clear_play_state", wraps=qa.clear_play_state) as clear_ps,
        ):
            res_err = await service.control(action="next", payload={}, area="area-A")

        self.assertFalse(res_err["ok"])
        handler.voice.service.stop.assert_not_awaited()
        clear_cur.assert_not_awaited()
        clear_ps.assert_not_awaited()
        self.assertEqual(handler._playback_generation, 5)
        self.assertEqual((await qa.get_current() or {}).get("name"), "CurrentSong")

        # 2. 正常出队：切换到下一首，返回 switched=True
        await qa.add_to_queue({"song_id": "nxt", "name": "NextSong", "artists": "Art", "url": "https://a/nxt.mp3"})
        await qa.set_play_mode("shuffle")
        with mock.patch.object(mem, "queue_pop_random", side_effect=ConnectionError("redis err")):
            failed = await service.control(action="next", payload={}, area="area-A")
            self.assertFalse(failed["ok"])
            await handler.play_next("text-1", "area-A", "u1")
            self.assertIn("读取队列失败", handler.sender.send_message.await_args.args[0])
        handler.voice.service.stop.assert_not_awaited()
        self.assertEqual(handler._playback_generation, 5)
        self.assertEqual(await qa.get_queue_length(), 1)
        self.assertEqual((await qa.get_current() or {}).get("song_id"), "cur")
        self.assertEqual((await qa.get_play_state() or {}).get("start_time"), 100.0)

        res_ok = await service.control(action="next", payload={}, area="area-A")
        self.assertTrue(res_ok["ok"])
        self.assertTrue(res_ok["switched"])
        self.assertFalse(res_ok["empty"])
        self.assertEqual((await qa.get_current() or {}).get("name"), "NextSong")

        # 3. 真实空队列：停止播放并明确返回 empty=True, switched=False
        await qa.set_play_mode("list")
        with mock.patch("infrastructure.music.handler._music_auto_play_enabled", return_value=False):
            res_empty = await service.control(action="next", payload={}, area="area-A")
        self.assertTrue(res_empty["ok"])
        self.assertFalse(res_empty["switched"])
        self.assertTrue(res_empty["empty"])
        self.assertIsNone(await qa.get_current())


if __name__ == "__main__":
    unittest.main()
