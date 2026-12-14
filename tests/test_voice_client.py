import asyncio
import io
import sys
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from oopz_sdk import OopzConfig
from oopz_sdk.transport.agora import AgoraError, AgoraSession

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from music.audio_playback import AudioPlayback  # noqa: E402
from music.handler import MusicHandler  # noqa: E402
from music.web_control import WebControlExecutor  # noqa: E402
from oopz.connection import ProjectNativeVoiceTransport  # noqa: E402


class NativeVoiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.voice = ProjectNativeVoiceTransport(OopzConfig(person_uid="bot"))
        self.addAsyncCleanup(self.voice.close)
        self.frames: list[int] = []
        self.join_args = dict(app_id="app", token="token", room_id="room", uid="42")
        self.published = asyncio.Event()
        loop = asyncio.get_running_loop()

        async def publish(session, player):
            pcm = player.read_frame()
            self.frames.append(int.from_bytes(pcm[:2], "little", signed=True))
            loop.call_soon_threadsafe(self.published.set)

        for method in ("open", "send_data_stream", "publish"):
            stub = patch.object(AgoraSession, method, publish if method == "publish" else AsyncMock())
            stub.start()
            self.addCleanup(stub.stop)

        audio = io.BytesIO()
        with wave.open(audio, "wb") as wav:
            wav.setnchannels(2)
            wav.setsampwidth(2)
            wav.setframerate(48000)
            wav.writeframes((10000).to_bytes(2, "little") * 2 * 48000)
        self.audio = audio.getvalue()

    async def test_volume_applies_before_first_frame_and_survives_track_changes(self) -> None:
        await self.voice.join(**self.join_args)
        self.assertTrue(await self.voice.set_volume(25))
        self.assertTrue((await self.voice.play_bytes(self.audio))["ok"])
        self.assertTrue(await self.voice.set_volume(0))
        self.assertTrue((await self.voice.play_bytes(self.audio))["ok"])
        self.assertEqual(self.frames, [2500, 0])
        self.assertTrue(await self.voice.pause())
        self.assertEqual(await self.voice.get_state(), "paused")
        self.assertTrue(await self.voice.resume())
        await self.voice.leave()
        self.assertFalse(self.voice.available)
        await self.voice.join(**self.join_args)
        self.assertEqual(await self.voice.get_state(), "joined")

    async def test_reconnect_preserves_volume_for_current_and_next_track(self) -> None:
        await self.voice.join(**self.join_args)
        await self.voice.play_bytes(self.audio)
        await self.voice.set_volume(40)
        self.published.clear()
        session = self.voice._session
        assert session is not None
        session.lost.get_loop().call_soon_threadsafe(session.lost.set_result, AgoraError("断线"))
        await asyncio.wait_for(self.published.wait(), timeout=3)
        self.assertTrue((await self.voice.play_bytes(self.audio))["ok"])
        self.assertEqual(self.frames, [10000, 4000, 4000])


class AudioPlaybackTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.voice = Mock()
        self.voice.current_sign = Mock(agora_sign_pid="123")
        self.voice.join = AsyncMock(return_value={"ok": True})
        self.voice.leave = AsyncMock()
        self.voice.play_bytes = AsyncMock(return_value={"ok": True})
        self.voice.stop = AsyncMock()
        self.voice.pause = AsyncMock(return_value=True)
        self.voice.resume = AsyncMock(return_value=True)
        self.voice.seek = AsyncMock(return_value=True)
        self.voice.set_volume = AsyncMock(return_value=True)
        self.voice.close = AsyncMock()
        self.voice.get_state = AsyncMock(return_value="playing")
        self.voice.get_current_time = AsyncMock(return_value=12.0)
        self.controller = AudioPlayback(self.voice, proxy_value=False)

    async def asyncTearDown(self) -> None:
        if not self.controller._closed:
            await self.controller.destroy()

    async def test_rejected_web_controls_leave_playback_unchanged(self) -> None:
        from music.web_command import AreaId, AreaWebCommand

        handler = Mock(voice=self.controller, _playback_lock=asyncio.Lock())
        handler._playback_snapshot_locked.return_value.area = AreaId("A")
        handler.playback.sync_position = AsyncMock()
        executor = WebControlExecutor(handler)
        for action in ("pause", "resume", "seek"):
            operation = getattr(self.voice, action)
            operation.return_value = False
            command = AreaWebCommand(AreaId("A"), action, {"time": 30} if action == "seek" else {})
            self.assertFalse(await executor.execute(command, Mock()))
            operation.assert_awaited_once()
        handler.playback.sync_position.assert_not_awaited()
        handler.playback.notify_playing_state_paused.assert_not_called()
        handler.playback.notify_playing_state_resumed.assert_not_called()

    async def test_web_pause_resume_and_stop_update_playback_state(self) -> None:
        handler = Mock(voice=self.controller)
        handler.playback.sync_position = AsyncMock()
        queue = Mock(area="A")
        executor = WebControlExecutor(handler)
        self.controller.set_playing(True)

        await executor._handle_pause(queue)
        self.voice.pause.assert_awaited_once()
        handler.playback.sync_position.assert_awaited_once_with(queue, 12.0, paused=True)
        self.assertFalse(self.controller.is_playing)
        self.assertIsNone(self.controller._playback_watch)

        await executor._handle_resume(queue)
        self.voice.resume.assert_awaited_once()
        handler.playback.sync_position.assert_awaited_with(queue, 12.0)
        self.assertTrue(self.controller.is_playing)
        self.assertIsNotNone(self.controller._playback_watch)

        await executor._stop_voice_audio("test")
        self.voice.stop.assert_awaited_once()
        self.assertFalse(self.controller.is_playing)
        self.assertIsNone(self.controller._playback_watch)

    async def test_web_seek_and_volume_use_sdk_service(self) -> None:
        handler = Mock(voice=self.controller)
        handler.playback.sync_position = AsyncMock()
        queue = Mock(area="A")
        self.voice.get_state.return_value = "paused"
        self.voice.get_current_time.return_value = 28.5
        executor = WebControlExecutor(handler)

        await executor._handle_seek(queue, 30)
        self.voice.seek.assert_awaited_once_with(30)
        handler.playback.sync_position.assert_awaited_once_with(queue, 28.5, paused=True)

        applied = await executor._handle_volume(60)
        self.assertTrue(applied)
        self.voice.set_volume.assert_awaited_once_with(60)

    async def test_closed_controller_can_bind_a_new_session(self) -> None:
        self.controller._playing = True
        await self.controller.destroy()
        replacement = Mock(play_bytes=AsyncMock(return_value={"ok": True}), leave=AsyncMock(), close=AsyncMock())

        self.controller.bind_service(replacement, proxy_value=False)

        self.assertTrue(self.controller.available)
        self.assertFalse(self.controller.is_playing)
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/mpeg"))
        await self.controller.play_audio("https://example.com/new.mp3")
        replacement.play_bytes.assert_awaited_once_with(b"audio", mime_type="audio/mpeg")
        self.assertIs(self.controller.service, replacement)
        self.voice.join.assert_not_awaited()

    async def test_preload_is_reused_by_playback(self) -> None:
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/mpeg"))
        self.controller.preload_audio("https://example.com/song.mp3")
        await asyncio.gather(*self.controller._preload_tasks.values())

        await self.controller.play_audio("https://example.com/song.mp3")

        self.controller._fetcher.fetch.assert_called_once()
        self.voice.play_bytes.assert_awaited_once_with(b"audio", mime_type="audio/mpeg")
        self.assertTrue(self.controller.is_playing)

    async def test_preload_keeps_current_and_next_audio(self) -> None:
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/mpeg"))
        for url in ("old", "current", "next"):
            self.controller.preload_audio(url)
            await asyncio.gather(*self.controller._preload_tasks.values())
        self.controller.cancel_preloads(keep_url="current")
        self.assertEqual(list(self.controller._preloaded), ["current", "next"])

    async def test_stream_headers_are_used_for_preload_and_direct_download(self) -> None:
        headers = {
            "User-Agent": "browser",
            "Referer": "https://www.bilibili.com/video/BV1test",
        }
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/mp4"))

        self.controller.preload_audio("https://cdn.example/preloaded.m4s", headers=headers)
        await asyncio.gather(*self.controller._preload_tasks.values())
        await self.controller.play_audio("https://cdn.example/preloaded.m4s", headers=headers)
        await self.controller.play_audio("https://cdn.example/direct.m4s", headers=headers)

        self.assertEqual(self.controller._fetcher.fetch.call_count, 2)
        for call in self.controller._fetcher.fetch.call_args_list:
            self.assertEqual(call.kwargs["headers"], headers)

    async def test_playback_awaits_async_started_callback(self) -> None:
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/ogg"))
        callback = AsyncMock()

        await self.controller.play_audio("https://example.com/song.ogg", callback)

        callback.assert_awaited_once_with()

    async def test_playback_is_active_during_started_callback_and_respects_stop(self) -> None:
        async def on_started() -> None:
            self.assertTrue(self.controller.is_playing)
            self.assertFalse(self.controller.playback_ended.is_set())
            self.assertIsNotNone(self.controller._playback_watch)
            self.controller.set_playing(False)

        self.controller.playback_ended.set()
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/flac"))
        await self.controller.play_audio(
            "https://m703.music.126.net/song.flac", platform_name="netease", on_started=on_started,
        )
        self.assertFalse(self.controller.is_playing)
        self.assertIsNone(self.controller._playback_watch)

    async def test_netease_download_retries_with_configured_timeout(self) -> None:
        from core.settings import NETEASE_CLOUD

        fetch = Mock(side_effect=[TimeoutError(), (b"audio", "audio/flac")])
        self.controller._fetcher.fetch = fetch
        with patch.dict(NETEASE_CLOUD, {"audio_download_retries": 1, "audio_download_timeout": 45}):
            await self.controller.play_audio("https://m703.music.126.net/song.flac", platform_name="netease")
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args.kwargs["timeout"], (10, 45))
        self.voice.play_bytes.assert_awaited_once_with(b"audio", mime_type="audio/flac")

    async def test_sdk_play_error_is_not_reported_as_success(self) -> None:
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/mpeg"))
        self.voice.play_bytes.return_value = {"ok": False, "error": "decode failed"}

        with self.assertRaisesRegex(RuntimeError, "decode failed"):
            await self.controller.play_audio("https://example.com/song.mp3")
        self.assertFalse(self.controller.is_playing)

    async def test_destroy_is_idempotent_and_closes_sdk_backend(self) -> None:
        await self.controller.destroy()
        await self.controller.destroy()

        self.voice.close.assert_awaited_once_with()
        self.assertFalse(self.controller.available)


class PlaybackEndDetectionTest(unittest.IsolatedAsyncioTestCase):
    """一首歌自然播完后要能自己复位播放状态。

    回归背景：SDK 播完不会回调，而 _playing 只有 stop/pause/leave/destroy 会清。
    少了结束轮询，is_playing 会永远停在 True，自动播放监控就不再切下一首，
    只能去 Web 播放器手动点。
    """

    def setUp(self) -> None:
        self.voice = Mock()
        self.voice.play_bytes = AsyncMock(return_value={"ok": True})
        self.voice.stop = AsyncMock()
        self.voice.leave = AsyncMock()
        self.voice.close = AsyncMock()
        self.voice.pause = AsyncMock(return_value=True)
        self.voice.resume = AsyncMock(return_value=True)
        self.voice.get_state = AsyncMock(return_value="playing")
        self.controller = AudioPlayback(self.voice, proxy_value=False)
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/mpeg"))
        patcher = patch("music.audio_playback._PLAY_POLL_INTERVAL", 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        if not self.controller._closed:
            await self.controller.destroy()

    async def _play(self) -> None:
        await self.controller.play_audio("https://example.com/song.mp3")

    async def _wait_until(self, predicate, timeout: float = 2.0) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return predicate()

    async def test_natural_end_clears_playing(self) -> None:
        await self._play()
        self.assertTrue(self.controller.is_playing, "刚开播时应为播放中")

        self.voice.get_state.return_value = "joined"

        self.assertTrue(
            await self._wait_until(lambda: not self.controller.is_playing),
            "音轨播完回到 joined 后应切下一首",
        )

    async def test_idle_state_also_counts_as_ended(self) -> None:
        await self._play()
        self.voice.get_state.return_value = "idle"

        self.assertTrue(await self._wait_until(lambda: not self.controller.is_playing))

    async def test_end_sets_wake_event_for_auto_play(self) -> None:
        """播完要置位唤醒事件，自动播放监控靠它立刻切下一首而不是干等轮询。"""
        await self._play()
        self.assertFalse(self.controller.playback_ended.is_set(), "开播时应清空")

        self.voice.get_state.return_value = "joined"
        await asyncio.wait_for(self.controller.playback_ended.wait(), timeout=2)

    async def test_new_playback_clears_wake_event(self) -> None:
        await self._play()
        self.voice.get_state.return_value = "joined"
        await asyncio.wait_for(self.controller.playback_ended.wait(), timeout=2)

        self.voice.get_state.return_value = "playing"
        await self._play()
        self.assertFalse(
            self.controller.playback_ended.is_set(),
            "新一首开播必须清位，否则监控会被旧事件反复唤醒",
        )

    async def test_paused_state_is_not_treated_as_ended(self) -> None:
        await self._play()
        self.voice.get_state.return_value = "paused"
        await asyncio.sleep(0.05)

        self.assertTrue(self.controller.is_playing, "暂停不是播完，不能当作结束")

    async def test_still_playing_state_does_not_clear(self) -> None:
        await self._play()
        await asyncio.sleep(0.05)
        self.assertTrue(self.controller.is_playing, "状态仍是 playing 时不能提前判定播完")

    async def test_state_query_failure_does_not_stick_forever(self) -> None:
        await self._play()
        self.voice.get_state.side_effect = RuntimeError("语音服务无响应")

        self.assertTrue(
            await self._wait_until(lambda: not self.controller.is_playing),
            "查不到状态时应按已停止处理，让上层回退到按时长判定，而不是永久卡住",
        )

    async def test_inactive_playback_and_destroy_cancel_watcher(self) -> None:
        await self._play()
        self.controller.set_playing(False)
        self.assertIsNone(self.controller._playback_watch)
        self.assertFalse(self.controller.is_playing)

        await self._play()
        await self.controller.destroy()
        self.assertIsNone(self.controller._playback_watch)
        self.assertFalse(self.controller.is_playing)

    async def test_resume_restarts_end_detection(self) -> None:
        await self._play()
        self.controller.set_playing(False)
        self.assertFalse(self.controller.is_playing)

        self.controller.set_playing(True)
        self.assertTrue(self.controller.is_playing)
        self.voice.get_state.return_value = "joined"

        self.assertTrue(
            await self._wait_until(lambda: not self.controller.is_playing),
            "恢复播放后同样要能检测到播完",
        )


class NeteaseDownloadConfigTest(unittest.IsolatedAsyncioTestCase):
    """验证网易云音频下载超时、重试配置以及与 URL 重取的边界（回归 24）。"""

    def setUp(self) -> None:
        self.voice = Mock()
        self.voice.play_bytes = AsyncMock(return_value={"ok": True})
        self.voice.leave = AsyncMock()
        self.voice.close = AsyncMock()
        self.voice.get_state = AsyncMock(return_value="playing")
        self.controller = AudioPlayback(self.voice, proxy_value=False)

    async def asyncTearDown(self) -> None:
        if not self.controller._closed:
            await self.controller.destroy()

    async def test_failed_preload_and_playback_share_download_attempts(self) -> None:
        from core.settings import NETEASE_CLOUD

        url = "https://m703.music.126.net/next.mp3"
        fetch = Mock(side_effect=TimeoutError("timeout"))
        self.controller._fetcher.fetch = fetch
        for retries in (0, 2):
            with self.subTest(retries=retries), patch.dict(NETEASE_CLOUD, {"audio_download_retries": retries}):
                fetch.reset_mock()
                self.controller.preload_audio(url, platform_name="netease")
                with self.assertRaisesRegex(RuntimeError, "下载次数"):
                    await self.controller.play_audio(url, platform_name="netease")
                self.assertEqual(fetch.call_count, retries + 1)

    async def test_web_stop_cancels_inflight_preload_without_retry(self) -> None:
        import threading

        from core.settings import NETEASE_CLOUD
        from music.playback_engine import PlaybackEngine

        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def fetch(*_args, **_kwargs):
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=3)
            raise TimeoutError("timeout")

        h = MusicHandler.__new__(MusicHandler)
        h._voice_lock = asyncio.Lock()
        h._voice_channel_area = "area-1"
        h._voice_channel_id = "vc"
        h._playback_generation = 1
        h.voice = self.controller
        h.names = Mock()
        h.playback = PlaybackEngine(h)
        self.addCleanup(h.playback.close_sync_hook)
        self.voice.stop = AsyncMock()
        self.controller._fetcher.fetch = Mock(side_effect=fetch)
        url = "https://m703.music.126.net/next.mp3"
        queue = AsyncMock()
        queue.area = "area-1"
        with patch.dict(NETEASE_CLOUD, {"audio_download_retries": 2}):
            self.controller.preload_audio(url, platform_name="netease")
            task = self.controller._preload_tasks[url]
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                await WebControlExecutor(h)._handle_stop(queue)
            finally:
                release.set()
            await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())
        self.assertEqual(self.controller._fetcher.fetch.call_count, 1)
        self.assertFalse(self.controller._preload_tasks)


if __name__ == "__main__":
    unittest.main()
