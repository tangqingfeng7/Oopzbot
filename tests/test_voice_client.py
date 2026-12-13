import asyncio
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from music.audio_playback import AudioPlayback  # noqa: E402
from music.handler import MusicHandler  # noqa: E402
from music.web_control import WebControlExecutor  # noqa: E402
from oopz.voice_browser import ProjectBrowserVoiceTransport  # noqa: E402


class AudioPlaybackTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.voice = Mock()
        self.voice.current_sign = Mock(agora_sign_pid="123")
        self.voice.join = AsyncMock(return_value={"ok": True})
        self.voice.leave = AsyncMock()
        self.voice.play_bytes = AsyncMock(return_value={"ok": True})
        self.voice.play_url = AsyncMock(return_value={"ok": True})
        self.voice.stop = AsyncMock()
        self.voice.pause = AsyncMock(return_value=True)
        self.voice.resume = AsyncMock(return_value=True)
        self.voice.seek = AsyncMock(return_value=True)
        self.voice.set_volume = AsyncMock(return_value=True)
        self.voice.close = AsyncMock()
        self.voice.get_state = AsyncMock(return_value="playing")
        self.controller = AudioPlayback(self.voice, proxy_value=False)

    async def asyncTearDown(self) -> None:
        if not self.controller._closed:
            await self.controller.destroy()

    async def test_rejected_web_controls_leave_playback_unchanged(self) -> None:
        from music.web_command import AreaId, AreaWebCommand

        handler = Mock(voice=self.controller, _playback_lock=asyncio.Lock())
        handler._playback_snapshot_locked.return_value.area = AreaId("A")
        handler._update_play_state_redis = AsyncMock()
        executor = WebControlExecutor(handler)
        for action in ("pause", "resume", "seek"):
            operation = getattr(self.voice, action)
            operation.return_value = False
            command = AreaWebCommand(AreaId("A"), action, {"time": 30} if action == "seek" else {})
            self.assertFalse(await executor.execute(command, Mock()))
            operation.assert_awaited_once()
        handler._update_play_state_redis.assert_not_awaited()
        handler.playback.notify_playing_state_paused.assert_not_called()
        handler.playback.notify_playing_state_resumed.assert_not_called()

    async def test_web_pause_resume_and_stop_update_playback_state(self) -> None:
        handler = Mock(voice=self.controller)
        handler._play_start_time = 0
        handler._update_play_state_redis = AsyncMock()
        queue = Mock(get_play_state=AsyncMock(return_value={"pause_elapsed": 12}))
        executor = WebControlExecutor(handler)
        self.controller.set_playing(True)

        await executor._handle_pause(queue)
        self.voice.pause.assert_awaited_once()
        self.assertFalse(self.controller.is_playing)
        self.assertIsNone(self.controller._playback_watch)

        await executor._handle_resume(queue)
        self.voice.resume.assert_awaited_once()
        self.assertTrue(self.controller.is_playing)
        self.assertIsNotNone(self.controller._playback_watch)

        await executor._stop_voice_audio("test")
        self.voice.stop.assert_awaited_once()
        self.assertFalse(self.controller.is_playing)
        self.assertIsNone(self.controller._playback_watch)

    async def test_web_seek_and_volume_use_sdk_service(self) -> None:
        handler = Mock(voice=self.controller)
        handler._update_play_state_redis = AsyncMock()
        queue = Mock(get_play_state=AsyncMock(return_value={"paused": True}))
        executor = WebControlExecutor(handler)

        await executor._handle_seek(queue, 30)
        self.voice.seek.assert_awaited_once_with(30)
        update = handler._update_play_state_redis.await_args
        assert update is not None
        self.assertTrue(update.kwargs["paused"])
        self.assertEqual(update.kwargs["pause_elapsed"], 30)

        applied = await executor._handle_volume(60)
        self.assertTrue(applied)
        self.voice.set_volume.assert_awaited_once_with(60)

    async def test_closed_controller_can_bind_a_new_session(self) -> None:
        self.controller._playing = True
        self.voice.start = AsyncMock()
        await self.controller.wait_for_warmup()
        await self.controller.destroy()
        replacement = Mock(start=AsyncMock(), join=AsyncMock(), leave=AsyncMock(), close=AsyncMock())

        self.controller.bind_service(replacement, proxy_value=False)

        self.assertTrue(self.controller.available)
        self.assertFalse(self.controller.is_playing)
        await self.controller.wait_for_warmup()
        replacement.start.assert_awaited_once()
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

    async def test_direct_play_is_active_during_started_callback_and_respects_stop(self) -> None:
        async def on_started() -> None:
            self.assertTrue(self.controller.is_playing)
            self.assertFalse(self.controller.playback_ended.is_set())
            self.assertIsNotNone(self.controller._playback_watch)
            self.controller.set_playing(False)

        self.controller.playback_ended.set()
        await self.controller.play_audio(
            "https://m703.music.126.net/song.flac", prefer_remote=True, on_started=on_started,
        )
        self.assertFalse(self.controller.is_playing)
        self.assertIsNone(self.controller._playback_watch)

    async def test_netease_remote_audio_uses_browser_without_python_download(self) -> None:
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/flac"))

        await self.controller.play_audio(
            "http://m703.music.126.net/song.flac",
            prefer_remote=True,
        )

        self.voice.play_url.assert_awaited_once_with(
            "http://m703.music.126.net/song.flac"
        )
        self.controller._fetcher.fetch.assert_not_called()
        self.voice.play_bytes.assert_not_awaited()

    async def test_remote_audio_failure_falls_back_to_safe_download(self) -> None:
        self.voice.play_url.return_value = {"ok": False, "error": "cors"}
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/flac"))

        await self.controller.play_audio(
            "https://m703.music.126.net/song.flac",
            prefer_remote=True,
        )

        self.voice.play_url.assert_awaited_once()
        self.controller._fetcher.fetch.assert_called_once()
        self.voice.play_bytes.assert_awaited_once_with(
            b"audio", mime_type="audio/flac"
        )

    async def test_non_awaitable_remote_player_falls_back_to_safe_download(self) -> None:
        self.voice.play_url = Mock(return_value={"ok": True})
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/flac"))

        await self.controller.play_audio(
            "https://m703.music.126.net/song.flac",
            prefer_remote=True,
        )

        self.voice.play_url.assert_called_once()
        self.controller._fetcher.fetch.assert_called_once()
        self.voice.play_bytes.assert_awaited_once_with(
            b"audio", mime_type="audio/flac"
        )

    async def test_non_netease_remote_audio_keeps_safe_download(self) -> None:
        self.controller._fetcher.fetch = Mock(return_value=(b"audio", "audio/mpeg"))

        await self.controller.play_audio(
            "https://example.com/song.mp3",
            prefer_remote=True,
        )

        self.voice.play_url.assert_not_awaited()
        self.controller._fetcher.fetch.assert_called_once()
        self.voice.play_bytes.assert_awaited_once()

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

        self.voice.get_state.return_value = "finished"

        self.assertTrue(
            await self._wait_until(lambda: not self.controller.is_playing),
            "浏览器报告 finished 后必须复位，否则自动播放监控永远不切下一首",
        )

    async def test_end_detected_when_transient_finished_is_missed(self) -> None:
        await self._play()
        self.voice.get_state.return_value = "joined"

        self.assertTrue(
            await self._wait_until(lambda: not self.controller.is_playing),
            "错过 finished 也必须判定为已结束，否则自动播放永远不切下一首",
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
        self.voice.get_state.side_effect = RuntimeError("浏览器无响应")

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
        self.voice.get_state.return_value = "finished"

        self.assertTrue(
            await self._wait_until(lambda: not self.controller.is_playing),
            "恢复播放后同样要能检测到播完",
        )


class WarmupBeforeJoinTest(unittest.IsolatedAsyncioTestCase):
    """进频道前完成浏览器预热，保证身份绑定及时生效。"""

    def setUp(self) -> None:
        self.voice = Mock()
        self.voice.join = AsyncMock(return_value={"ok": True})
        self.voice.leave = AsyncMock()
        self.voice.close = AsyncMock()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

        async def _start() -> None:
            self.started.set()
            await self.release.wait()

        self.voice.start = AsyncMock(side_effect=_start)
        self.controller = AudioPlayback(self.voice, proxy_value=False)

        handler = self.handler = MusicHandler.__new__(MusicHandler)
        handler.voice = self.controller
        handler._voice_lock = asyncio.Lock()
        handler._voice_channel_id = None
        handler._voice_channel_area = None
        handler._playback_generation = 0
        self.cleanup_membership = AsyncMock()
        handler._cleanup_stale_voice_membership = self.cleanup_membership
        handler._restore_volume_from_redis = AsyncMock()
        handler._mark_web_active_area = AsyncMock()
        handler.names = Mock()

    async def _join(self):
        return await self.handler._do_enter_voice("c1", "a1")

    async def test_join_waits_for_inflight_warmup(self) -> None:
        join = asyncio.create_task(self._join())
        await asyncio.wait_for(self.started.wait(), timeout=1)
        self.cleanup_membership.assert_awaited_once()
        self.voice.join.assert_not_awaited()

        self.release.set()
        await asyncio.wait_for(join, timeout=2)
        self.voice.join.assert_awaited_once()

    async def test_music_startup_does_not_launch_browser(self) -> None:
        from app.background_services import BackgroundServiceRunner
        from app.task_supervisor import TaskSupervisor

        context = Mock(voice=self.controller, supervisor=TaskSupervisor())
        context.handler.infrastructure.music.start_auto_play_monitor = AsyncMock()
        await BackgroundServiceRunner()._start_music_services(context)
        self.assertFalse(context.supervisor.tasks)
        self.voice.start.assert_not_awaited()

    async def test_quick_rejoin_reuses_browser_and_idle_release_allows_restart(self) -> None:
        self.release.set()
        await self._join()
        await self.handler._leave_current_voice_channel()
        await self.handler._release_idle_voice_browser()
        await self._join()
        self.voice.close.assert_not_awaited()
        self.voice.start.assert_awaited_once()
        await self.handler._leave_current_voice_channel()
        self.handler._voice_idle_since = time.monotonic() - 301
        await self.handler._release_idle_voice_browser()
        self.voice.close.assert_awaited_once()
        await self._join()
        self.assertEqual(self.voice.start.await_count, 2)
        self.assertEqual(self.voice.join.await_count, 3)

    async def test_failed_warmup_does_not_block_join(self) -> None:
        self.voice.start = AsyncMock(side_effect=RuntimeError("浏览器起不来"))

        await asyncio.wait_for(self._join(), timeout=1)
        self.voice.join.assert_awaited_once()

    async def test_join_gives_up_waiting_after_timeout(self) -> None:
        with patch("music.audio_playback._WARMUP_WAIT_TIMEOUT", 0.05):
            await asyncio.wait_for(self._join(), timeout=2)

        self.voice.join.assert_awaited_once()
        self.release.set()
        await self.controller.wait_for_warmup()
        self.voice.start.assert_awaited_once()


class SeleniumFallbackTest(unittest.IsolatedAsyncioTestCase):
    async def test_falls_back_when_playwright_initialization_fails(self) -> None:
        transport = ProjectBrowserVoiceTransport(Mock(), proxy_value=False)
        with (
            patch.object(
                transport,
                "_init_playwright_browser",
                AsyncMock(side_effect=RuntimeError("playwright failed")),
            ),
            patch.object(transport, "_init_selenium_browser") as selenium,
            patch(
                "oopz_sdk.transport.voice_browser.BrowserVoiceTransport._shutdown_browser",
                new=AsyncMock(),
            ),
        ):
            await transport._init_browser()

        selenium.assert_called_once_with()
        self.assertTrue(transport._init_done.is_set())

    async def test_does_not_start_selenium_when_playwright_succeeds(self) -> None:
        transport = ProjectBrowserVoiceTransport(Mock(), proxy_value=False)
        with (
            patch.object(transport, "_init_playwright_browser", new=AsyncMock()),
            patch.object(transport, "_init_selenium_browser") as selenium,
        ):
            await transport._init_browser()

        selenium.assert_not_called()


class VoiceBrowserCrashRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def _make_transport(self, *, max_attempts: int = 3) -> ProjectBrowserVoiceTransport:
        cfg = Mock(person_uid="oopz-bot-1")
        return ProjectBrowserVoiceTransport(
            cfg,
            proxy_value=False,
            max_recovery_attempts=max_attempts,
            recovery_backoff_base=0.0,
        )

    async def test_playwright_disconnect_event_restarts_and_rejoins_room(self) -> None:
        transport = self._make_transport()
        browser_events: dict[str, list] = {}
        page_events: dict[str, list] = {}
        fake_browser = Mock()
        fake_browser.is_connected.return_value = True
        fake_browser.on.side_effect = lambda name, cb: browser_events.setdefault(name, []).append(cb)
        fake_page = Mock()
        fake_page.is_closed.return_value = False
        fake_page.on.side_effect = lambda name, cb: page_events.setdefault(name, []).append(cb)

        eval_calls: list[tuple[str, tuple]] = []

        async def fake_start() -> None:
            transport._started = True
            transport._available = True
            transport._browser = fake_browser
            transport._page = fake_page
            fake_browser.is_connected.return_value = True
            fake_page.is_closed.return_value = False
            transport._attach_playwright_crash_listeners(fake_browser, fake_page)

        async def fake_eval(method: str, *args):
            eval_calls.append((method, args))
            if method == "agoraState":
                return "joined"
            return {"ok": True, "uid": 1001}

        with (
            patch.object(transport, "start", side_effect=fake_start) as start_mock,
            patch.object(transport, "_eval_on_browser", side_effect=fake_eval),
        ):
            await transport.start()
            joined = await transport.join(
                app_id="app-1",
                token="tok-1",
                room_id="room-1",
                uid=1001,
                oopz_uid="oopz-bot-1",
            )
            self.assertTrue(joined)
            await transport.set_volume(42)
            await transport.set_voice_state(mic_muted=False, speaker_muted=True)
            eval_calls.clear()

            # 模拟底层 Chromium 进程意外断开
            fake_browser.is_connected.return_value = False
            for cb in browser_events["disconnected"]:
                cb()
            self.assertTrue(transport._crashed)
            self.assertFalse(transport.available)

            state = await transport.get_state()

        self.assertEqual(state, "joined")
        self.assertEqual(start_mock.await_count, 2)
        self.assertEqual(transport.recovery_count, 1)
        self.assertFalse(transport._crashed)
        self.assertEqual(
            [name for name, _ in eval_calls],
            [
                "agoraJoin",
                "agoraSetVoiceIdentity",
                "agoraSetVolume",
                "agoraSetVoiceState",
                "agoraState",
            ],
        )
        self.assertEqual(eval_calls[0][1], ("app-1", "tok-1", "room-1", 1001))
        self.assertEqual(eval_calls[2][1], (42,))
        self.assertEqual(eval_calls[3][1], (False, True))

    async def test_mid_call_target_closed_error_recovers_and_retries_once(self) -> None:
        transport = self._make_transport()
        transport._started = True
        transport._available = True

        class TargetClosedError(RuntimeError):
            pass

        attempts = 0

        async def fake_start() -> None:
            transport._started = True
            transport._available = True

        async def fake_eval(method: str, *args):
            nonlocal attempts
            if method == "agoraPause":
                attempts += 1
                if attempts == 1:
                    raise TargetClosedError("Target page, context or browser has been closed")
                return {"ok": True}
            return {"ok": True}

        with (
            patch.object(transport, "start", side_effect=fake_start),
            patch.object(transport, "_eval_on_browser", side_effect=fake_eval),
        ):
            ok = await transport.pause()

        self.assertTrue(ok)
        self.assertEqual(attempts, 2)
        self.assertEqual(transport.recovery_count, 1)

    async def test_non_crash_error_does_not_trigger_recovery(self) -> None:
        transport = self._make_transport()
        transport._started = True
        transport._available = True

        with (
            patch.object(transport, "_recover_browser", new=AsyncMock()) as recover,
            patch.object(
                transport,
                "_eval_on_browser",
                AsyncMock(side_effect=ValueError("invalid param")),
            ),
            self.assertRaises(ValueError),
        ):
            await transport.seek(10.0)

        recover.assert_not_awaited()

    async def test_concurrent_calls_during_crash_restart_only_once(self) -> None:
        transport = self._make_transport()
        transport._started = True
        transport._crashed = True
        transport._crash_reason = "page crashed"

        started_gate = asyncio.Event()
        release_start = asyncio.Event()
        start_calls = 0

        async def slow_start() -> None:
            nonlocal start_calls
            start_calls += 1
            started_gate.set()
            await release_start.wait()
            transport._started = True
            transport._available = True

        with (
            patch.object(transport, "start", side_effect=slow_start),
            patch.object(transport, "_eval_on_browser", AsyncMock(return_value="joined")),
        ):
            t1 = asyncio.create_task(transport.get_state())
            await asyncio.wait_for(started_gate.wait(), timeout=1)
            t2 = asyncio.create_task(transport.get_state())
            await asyncio.sleep(0.02)
            release_start.set()
            results = await asyncio.gather(t1, t2)

        self.assertEqual(results, ["joined", "joined"])
        self.assertEqual(start_calls, 1)
        self.assertEqual(transport.recovery_count, 1)

    async def test_recovery_fails_fast_after_max_attempts(self) -> None:
        transport = self._make_transport(max_attempts=2)
        transport._started = True
        transport._crashed = True

        with (
            patch.object(
                transport,
                "start",
                AsyncMock(side_effect=RuntimeError("launch failed")),
            ) as start_mock,
            self.assertRaisesRegex(RuntimeError, "已重试 2 次"),
        ):
            await transport.get_state()

        self.assertEqual(start_mock.await_count, 2)
        self.assertTrue(transport._crashed)

    async def test_intentional_close_and_crashed_leave_do_not_trigger_recovery(self) -> None:
        transport = self._make_transport()
        transport._started = True
        transport._crashed = True
        transport._last_join_params = {
            "app_id": "app-1",
            "token": "tok",
            "room_id": "room-1",
            "uid": 1,
            "oopz_uid": "u1",
        }

        with patch.object(transport, "_recover_browser", new=AsyncMock()) as recover:
            await transport.leave()
            self.assertIsNone(transport._last_join_params)
            self.assertIsNone(transport._joined_room)
            await transport.close()

        recover.assert_not_awaited()
        self.assertFalse(transport._started)
        self.assertFalse(transport._crashed)
        self.assertFalse(transport._closing)


class NeteaseDownloadConfigTest(unittest.IsolatedAsyncioTestCase):
    """验证网易云音频下载超时、重试配置以及与 URL 重取的边界（回归 24）。"""

    def setUp(self) -> None:
        self.voice = Mock()
        self.voice.play_bytes = AsyncMock(return_value={"ok": True})
        self.voice.play_url = AsyncMock(return_value={"ok": False, "error": "cors"})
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
                    await self.controller.play_audio(url, platform_name="netease", prefer_remote=True)
                self.assertEqual(fetch.call_count, retries + 1)
        self.voice.play_url.return_value = {"ok": True}
        self.controller.preload_audio(url, platform_name="netease")
        await asyncio.gather(*self.controller._preload_tasks.values())
        await self.controller.play_audio(url, prefer_remote=True)
        self.assertTrue(self.controller.is_playing)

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
            self.controller.preload_audio(url)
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
