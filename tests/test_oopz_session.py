"""SDK 会话与应用发送器、语音控制器的生命周期契约。"""

import asyncio
import sys
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from oopz_sdk.models import Message
from oopz_sdk.testing.factories import make_config

from app import oopz_session
from oopz.connection import ProjectNativeVoiceTransport
from plugin_host.runtime import build_bot_infrastructure
from storage.proxy import ProxySettings


class OopzSessionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = patch.object(
            oopz_session, "build_bot_config",
            AsyncMock(side_effect=lambda *args: (make_config(), ProxySettings(mode="direct"), False)),
        )
        self.config.start()
        self.addCleanup(self.config.stop)
        self.session = await oopz_session.OopzSession.create()
        self.addAsyncCleanup(self.session.stop)

    async def test_runtime_shares_one_sender_and_sdk_instance(self):
        sender = self.session.sender
        infrastructure = build_bot_infrastructure(sender)
        self.assertIs(infrastructure.sender, sender)
        self.assertIs(sender.bot, self.session.bot)
        self.assertIs(sender.bot.messages, self.session.bot.rest.messages)
        self.assertIs(sender.bot.messages.transport, self.session.bot.rest.transport)
        self.assertIsInstance(sender.bot.voice.backend, ProjectNativeVoiceTransport)

    async def test_credentials_update_rebinds_sender_and_voice(self):
        sender = self.session.sender
        old_bot = sender.bot
        voice = Mock(destroy=AsyncMock())
        self.session.voice = voice
        recall = Mock()
        sender.bind_auto_recall_scheduler(recall)

        with patch.object(old_bot, "stop", AsyncMock()) as stop:
            assert sender.rebuild_credentials is not None
            await sender.rebuild_credentials(cast(Any, object()))

        stop.assert_awaited_once()
        self.assertIs(self.session.sender, sender)
        self.assertIs(sender.bot, self.session.bot)
        self.assertIsNot(sender.bot, old_bot)
        self.assertIs(sender._auto_recall_scheduler, recall)
        voice.destroy.assert_awaited_once()
        voice.bind_service.assert_called_once_with(self.session.bot.voice, proxy_value=False)
        await old_bot.stop()

    async def test_failed_rebuild_restores_shared_sender_and_voice(self):
        old_bot = self.session.bot
        voice = Mock(destroy=AsyncMock())
        self.session.voice = voice
        on_disconnect = AsyncMock()
        self.session.on_voice_disconnect = on_disconnect

        async def fail_persist(_creds):
            raise RuntimeError("invalid credentials")

        with self.assertRaisesRegex(RuntimeError, "invalid credentials"):
            await self.session.rebuild_credentials(cast(Any, object()), persist=fail_persist)

        on_disconnect.assert_awaited_once()
        voice.destroy.assert_awaited_once()
        self.assertIs(self.session.bot, old_bot)
        self.assertIs(self.session.sender.bot, old_bot)
        voice.bind_service.assert_called_once_with(old_bot.voice, proxy_value=False)

    async def _make_supervised_session(self):
        from app.task_supervisor import TaskSupervisor

        dispatched: list[dict[str, Any]] = []

        async def on_chat(msg: dict[str, Any]) -> None:
            dispatched.append(msg)

        session = await oopz_session.OopzSession.create(on_chat_message=on_chat)
        session._voice_chat_enabled = False
        session.sender.playing_state.close = AsyncMock()  # type: ignore[method-assign]
        session.sender.playing_state.on_sdk_ready = Mock()  # type: ignore[method-assign]
        supervisor = TaskSupervisor()

        old_ready = asyncio.Event()
        old_release = asyncio.Event()

        async def old_start():
            await session._handle_sdk_ready(None)
            old_ready.set()
            await old_release.wait()

        session.bot.start = AsyncMock(side_effect=old_start)  # type: ignore[method-assign]
        session.bot.stop = AsyncMock()  # type: ignore[method-assign]
        session.bot.ws = Mock(_is_running=False, stop=AsyncMock())  # type: ignore[assignment]

        await session.start(supervisor)
        await asyncio.wait_for(old_ready.wait(), timeout=1.0)
        failure_waiter = asyncio.create_task(supervisor.wait_failure())

        async def cleanup() -> None:
            old_release.set()
            if not failure_waiter.done():
                failure_waiter.cancel()
                await asyncio.gather(failure_waiter, return_exceptions=True)
            await session.stop()
            await supervisor.close(timeout=1.0)

        self.addAsyncCleanup(cleanup)
        return session, supervisor, failure_waiter, dispatched, old_release

    def _make_fake_candidate(self, start_coro_factory, *, uid: str = "uid-new"):
        candidate = Mock()
        candidate.config = make_config()
        candidate.config.person_uid = uid
        candidate.voice = Mock()
        candidate.ws = Mock(_is_running=False, stop=AsyncMock())
        candidate.stop = AsyncMock()
        candidate.start = AsyncMock(side_effect=start_coro_factory)
        return candidate

    async def test_rebuild_failure_modes_do_not_trigger_supervisor_failure(self):
        import web.config as web_cfg
        from core import settings as settings_store
        from web.admin.shared import _oopz as admin_oopz

        modes = ("immediate", "async", "timeout")
        for mode in modes:
            with self.subTest(mode=mode):
                session, _supervisor, failure_waiter, dispatched, _release = (
                    await self._make_supervised_session()
                )
                old_bot = session.bot
                old_uid = "uid-old"
                old_token = "tok-old"
                persist = AsyncMock(return_value=["settings.yaml"])

                def make_candidate(_cfg, _proxy, *, on_ready=None, _mode=mode):
                    async def start_impl():
                        if _mode == "immediate":
                            raise RuntimeError("immediate boom")
                        if _mode == "async":
                            await asyncio.sleep(0.01)
                            raise RuntimeError("async boom")
                        await asyncio.Event().wait()

                    return self._make_fake_candidate(start_impl, uid="uid-new")

                fake_creds = {
                    "person_uid": "uid-new",
                    "device_id": "dev-new",
                    "jwt_token": "tok-new",
                    "private_key_pem": "PEM",
                    "app_version": "1.0",
                }
                orig_oopz = {"person_uid": old_uid, "jwt_token": old_token}

                with (
                    patch.dict(settings_store.OOPZ_CONFIG, orig_oopz, clear=True),
                    patch.dict(web_cfg.OOPZ_CONFIG, orig_oopz, clear=True),
                    patch.object(oopz_session, "_SESSION_READY_TIMEOUT", 0.05),
                    patch.object(session, "_create_bot", side_effect=make_candidate),
                    patch.object(admin_oopz, "_get_sender", return_value=session.sender),
                ):
                    expected_exc = TimeoutError if mode == "timeout" else RuntimeError
                    with self.assertRaises(expected_exc):
                        await admin_oopz._refresh_oopz_runtime(
                            cast(Any, fake_creds), persist=persist
                        )

                    persist.assert_not_awaited()
                    self.assertEqual(settings_store.OOPZ_CONFIG["person_uid"], old_uid)
                    self.assertEqual(settings_store.OOPZ_CONFIG["jwt_token"], old_token)
                    self.assertEqual(web_cfg.OOPZ_CONFIG["jwt_token"], old_token)

                await asyncio.sleep(0.02)
                self.assertFalse(failure_waiter.done())
                self.assertIs(session.bot, old_bot)
                self.assertIs(session.sender.bot, old_bot)

                # 旧会话恢复后依然可以正常收发消息
                msg = Message(
                    channel="text", messageId=f"m-{mode}", timestamp="500",
                    person="user-1", area="area-1", content="/help",
                )
                await session._handle_sdk_message(msg, None)
                self.assertEqual([m["messageId"] for m in dispatched], [f"m-{mode}"])

    async def test_rebuild_invalidates_music_voice_session_before_voice_destroy(self):
        from music.handler import MusicHandler
        from music.playback_engine import PlaybackEngine

        voice = Mock(
            available=True,
            destroy=AsyncMock(),
            set_playing=Mock(),
            cancel_preloads=Mock(),
            bind_service=Mock(),
        )
        music = MusicHandler.__new__(MusicHandler)
        music._playback_lock = asyncio.Lock()
        music._voice_lock = asyncio.Lock()
        music._voice_channel_id = "vc-1"
        music._voice_channel_area = "area-1"
        music._voice_enter_time = 123.0
        music._playback_generation = 1
        music._play_start_time = 50.0
        music._play_duration = 180.0
        music.voice = voice
        music.sender = Mock(playing_state=None)
        music._stream_tasks = set()
        music._state_listeners = []
        notified: list[str] = []
        music._state_listeners.append(notified.append)
        fake_queue = Mock(clear_current=AsyncMock(), clear_play_state=AsyncMock())
        music._get_queue = Mock(return_value=fake_queue)  # type: ignore[method-assign]
        music.playback = PlaybackEngine(music)
        self.addCleanup(music.playback.close_sync_hook)

        async def _wait_forever() -> None:
            await asyncio.Event().wait()

        stream_task: asyncio.Task[None] = asyncio.create_task(_wait_forever())
        music._stream_tasks.add(stream_task)

        events: list[str] = []
        orig_invalidate = music.invalidate_voice_session

        async def tracked_invalidate() -> None:
            events.append("invalidate")
            await orig_invalidate()

        async def tracked_destroy() -> None:
            events.append("destroy")

        voice.destroy.side_effect = tracked_destroy
        self.session.voice = voice
        self.session.on_voice_disconnect = tracked_invalidate

        await self.session.rebuild_credentials(cast(Any, object()))

        self.assertEqual(events, ["invalidate", "destroy"])
        self.assertIsNone(music._voice_channel_id)
        self.assertIsNone(music._voice_channel_area)
        self.assertEqual(music._playback_generation, 2)
        self.assertTrue(stream_task.cancelled())
        fake_queue.clear_current.assert_awaited_once()
        fake_queue.clear_play_state.assert_awaited_once()
        self.assertEqual(notified, ["area-1"])

    async def test_stop_cancels_sdk_task_and_clears_readiness(self):
        running = asyncio.Event()
        with patch.object(self.session.bot, "start", AsyncMock(side_effect=running.wait)):
            await self.session.start()
            task = self.session._run_task
            await self.session._handle_sdk_ready(None)
            self.assertTrue(self.session.ready)
            await self.session.stop()

        assert task is not None
        self.assertTrue(task.cancelled())
        self.assertFalse(self.session.ready)

    async def _voice_chat_session(self) -> tuple[oopz_session.OopzSession, AsyncMock]:
        dispatch = AsyncMock()
        session = await oopz_session.OopzSession.create(on_chat_message=dispatch)
        self.addAsyncCleanup(session.stop)
        session._voice_chat_since = (150, "")
        bot_uid = session.bot.config.person_uid
        members = Mock(channel_members={
            "voice": [Mock(uid="user")],
            "empty": [],
            "bot_only": [Mock(uid=bot_uid)],
        })
        with (
            patch.object(session.bot.areas, "get_joined_areas", AsyncMock(return_value=[Mock(area_id="area")])),
            patch.object(session.bot.channels, "get_voice_channel_members", AsyncMock(return_value=members)),
        ):
            await session._load_voice_channels()
        return session, dispatch

    async def test_voice_chat_polls_occupied_channels_concurrently_with_limit(self):
        session, _dispatch = await self._voice_chat_session()
        for i in range(5):
            session._track_voice_channel("area", f"ch-{i}", ["user"])
        release = asyncio.Event()
        full = asyncio.Event()
        complete = asyncio.Event()
        started: set[str] = set()
        finished: set[str] = set()

        async def poll(channel, _history):
            started.add(channel)
            if len(started) == 4:
                full.set()
            await release.wait()
            finished.add(channel)
            if finished == session._voice_chat_active:
                complete.set()

        with (
            patch.object(session, "_load_voice_channels", AsyncMock()),
            patch.object(session, "_poll_voice_chat", poll),
        ):
            task = asyncio.create_task(session._run_voice_chat_history())
            try:
                await asyncio.wait_for(full.wait(), 1)
                self.assertEqual(len(started), 4)
                release.set()
                await asyncio.wait_for(complete.wait(), 1)
                self.assertNotIn("empty", started)
                self.assertNotIn("bot_only", started)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_voice_chat_tracks_all_voice_channels_but_polls_occupied_ones(self):
        session, _dispatch = await self._voice_chat_session()

        self.assertEqual(set(session._voice_chat_history), {"voice", "empty", "bot_only"})
        self.assertEqual(session._voice_chat_active, {"voice"})
        self.assertIn("empty", session.sender.voice_channels)

        bot_uid = session.bot.config.person_uid
        await session._handle_voice_enter(None, Mock(area="area", channel="bot_only", persons=[bot_uid]))
        self.assertEqual(session._voice_chat_active, {"voice"})
        await session._handle_voice_enter(None, Mock(area="area2", channel="new", persons=["user"]))
        self.assertEqual(session._voice_chat_active, {"voice", "new"})
        self.assertEqual(session._voice_chat_history["new"].area, "area2")

        await session._handle_voice_leave(None, Mock(channel="new", active_num=1))
        self.assertEqual(session._voice_chat_active, {"voice", "new"})
        await session._handle_voice_leave(None, Mock(channel="new", active_num=0))
        self.assertEqual(session._voice_chat_active, {"voice"})
        await session._handle_channel_delete(None, Mock(area="area", channel="voice"))
        self.assertEqual(session._voice_chat_active, set())
        self.assertNotIn("voice", session._voice_chat_history)

    async def test_leaving_active_area_preserves_queue_and_other_voice_channels(self):
        from types import SimpleNamespace

        from music.handler import MusicHandler
        from storage.memory_fallback import _InMemoryRedis
        from web.admin import area_membership, members
        from web.admin.shared import _area
        from web.link_token import get_active_area, set_active_area
        from web.runtime import WebRuntimeState, bind_request_runtime

        session, _ = await self._voice_chat_session()
        session._track_voice_channel("other", "voice-2", ["member"])
        session._voice_chat_areas_pending.update({"area", "other"})
        store = _InMemoryRedis()
        await set_active_area("area", store)
        await store.rpush("music:area:queue", "待播")
        music = MusicHandler.__new__(MusicHandler)
        music._active_area_cache = "area"
        music._background_area_cache = ("area", 123.0)
        music._playback_lock = asyncio.Lock()
        music._voice_channel_area = "area"
        music._voice_channel_id = "voice"
        music._playback_generation = 1
        music._voice_lock = asyncio.Lock()
        music._queue_cache = {}
        music.playback = Mock(clear_current_playback=AsyncMock())
        music.voice = None
        music.names = Mock()
        runtime = WebRuntimeState(
            sender=session.sender, oopz_client=session, music=music, redis_override=store
        )
        old = SimpleNamespace(area_id="area", name="旧域")
        other = SimpleNamespace(area_id="other", name="新域", code="2", avatar="")
        request = Mock(json=AsyncMock(return_value={"area": "area"}))
        self.addCleanup(members._areas_cache.invalidate)
        with (
            bind_request_runtime(runtime),
            patch.dict(_area._resolved_area_cache, value="area"),
            patch.dict(_area.cfg.OOPZ_CONFIG, default_area="area"),
            patch.object(session.bot.areas, "get_joined_areas", AsyncMock(side_effect=[[old, other], [other]])),
            patch.object(session.bot.areas, "leave_area", AsyncMock(return_value=Mock(ok=True))),
        ):
            response = await area_membership.admin_leave_area(request)
            assert isinstance(response, dict)
            self.assertTrue(response["ok"])
            self.assertEqual(_area._resolved_area_cache["value"], "")
            self.assertEqual(await get_active_area(store), "")
            self.assertEqual((await _area._music_area_context())["area"], "other")
        self.assertEqual(music._active_area_cache, "")
        self.assertEqual(music._background_area_cache[0], "")
        self.assertIsNone(music._voice_channel_id)
        self.assertEqual(await store.lrange("music:area:queue", 0, -1), ["待播"])
        self.assertEqual(session._voice_chat_active, {"voice-2"})
        self.assertEqual(set(session._voice_chat_history), {"voice-2"})
        self.assertEqual(session._voice_chat_areas_pending, {"other"})

    async def test_voice_chat_dispatches_messages_after_start_once(self):
        session, dispatch = await self._voice_chat_session()
        history = session._voice_chat_history["voice"]
        old = Message(channel="voice", messageId="1", timestamp="100", person="user", content="/help")
        live = Message(channel="voice", messageId="2", timestamp="200", person="user", area="area", content="/help")
        polled = Message(channel="voice", messageId="3", timestamp="300", person="user", content="/help")
        own = Message(channel="voice", messageId="4", timestamp="400", person=session.bot.config.person_uid)
        with patch.object(
            session.bot.messages,
            "get_channel_messages",
            AsyncMock(side_effect=[[old], [own, polled, live, old], [own, polled, live, old]]),
        ):
            await session._poll_voice_chat("voice", history)
            dispatch.assert_not_awaited()
            await session._handle_sdk_message(live, None)
            await session._poll_voice_chat("voice", history)
            with patch.object(Message, "model_copy") as copy:
                await session._poll_voice_chat("voice", history)
                copy.assert_not_called()
            await session._handle_sdk_message(polled, None)

        messages = [call.args[0] for call in dispatch.await_args_list]
        self.assertEqual([message["messageId"] for message in messages], ["2", "3"])
        self.assertEqual([message["area"] for message in messages], ["area", "area"])

    async def test_voice_chat_reloads_members_after_ws_reconnect_and_preserves_cursor(self):
        session, _dispatch = await self._voice_chat_session()
        existing_history = session._voice_chat_history["voice"]
        existing_history.advance((500, "msg-500"))
        self.assertEqual(session._voice_chat_active, {"voice"})

        # WebSocket 重连就绪：标记重载并立刻可重试
        await session._handle_sdk_ready(None)
        self.assertTrue(session._voice_chat_areas_need_reload)

        # 断线期间：原空频道 empty 进人，原有人频道 voice 变空
        reloaded_members = Mock(channel_members={
            "voice": [],
            "empty": [Mock(uid="user-after-reconnect")],
        })
        with (
            patch.object(session.bot.areas, "get_joined_areas", AsyncMock(return_value=[Mock(area_id="area")])),
            patch.object(session.bot.channels, "get_voice_channel_members", AsyncMock(return_value=reloaded_members)),
        ):
            await session._load_voice_channels()

        self.assertFalse(session._voice_chat_areas_need_reload)
        self.assertEqual(session._voice_chat_active, {"empty"})
        # 已登记频道沿用原游标，不重置历史位置
        self.assertIs(session._voice_chat_history["voice"], existing_history)
        self.assertEqual(session._voice_chat_history["voice"].cursor, (500, "msg-500"))

    async def test_sender_uses_v2_for_voice_channels(self):
        session, _dispatch = await self._voice_chat_session()
        with patch.object(session.bot.messages, "send_message", AsyncMock()) as send:
            await session.sender.send_message("hi", area="area", channel="empty", auto_recall=False)
            await session.sender.send_message("hi", area="area", channel="text", auto_recall=False)

        self.assertEqual([call.kwargs["version"] for call in send.await_args_list], ["v2", "v1"])


class DisableVoiceEnvTest(unittest.IsolatedAsyncioTestCase):
    async def test_bot_disable_voice_keeps_empty_app_id_and_skips_voice_service(self) -> None:
        from app.background_services import BackgroundServiceRunner
        from app.context_builder import AppContextBuilder
        from app.task_supervisor import TaskSupervisor
        from core import settings as settings_store

        saved_locked = settings_store.get_env_locked_fields()
        fake_oopz = {
            "device_id": "dev-1",
            "person_uid": "uid-1",
            "jwt_token": "tok-1",
            "login_phone": "",
            "login_password": "",
            "phone": "",
            "password": "",
            "agora_app_id": "358eebceadb94c2a9fd91ecd7b341602",
        }
        try:
            with (
                patch.dict(settings_store.OOPZ_CONFIG, fake_oopz, clear=True),
                patch.dict("os.environ", {"BOT_DISABLE_VOICE": "1"}, clear=False),
                patch.object(oopz_session, "_login_account", return_value=("", "")),
                patch.object(oopz_session, "_load_private_key", return_value=None),
                patch.object(oopz_session, "_persist_credentials", AsyncMock()),
            ):
                from app.runtime import apply_runtime_overrides

                apply_runtime_overrides()
                self.assertEqual(settings_store.OOPZ_CONFIG["agora_app_id"], "")

                config, _proxy, _raw = await oopz_session.build_bot_config()
                self.assertEqual(config.agora_app_id, "")

                fake_session = Mock()
                fake_session.sender = Mock(
                    _proxy_value=False,
                    bot=Mock(
                        config=config,
                        voice=Mock(start=AsyncMock()),
                        areas=Mock(populate_names=AsyncMock()),
                    ),
                )
                fake_session.voice = None
                fake_session.start = AsyncMock()
                fake_session.stop = AsyncMock()

                supervisor = TaskSupervisor()
                fake_handler = Mock()
                fake_handler.start = AsyncMock()
                fake_handler.services = Mock(safety=Mock(recall_scheduler=Mock()))
                fake_handler.infrastructure = Mock(
                    music=Mock(start_auto_play_monitor=AsyncMock()),
                    plugins=Mock(stop=AsyncMock()),
                )

                with (
                    patch("app.context_builder.OopzSession.create", AsyncMock(return_value=fake_session)),
                    patch("app.context_builder.CommandHandler", return_value=fake_handler),
                    patch("app.context_builder.get_resolver", return_value=Mock(bind_gateway=AsyncMock(), set_area=Mock(), set_channel=Mock())),
                    patch("app.context_builder.start_area_join_notifier", return_value=None),
                ):
                    ctx = await AppContextBuilder().build(supervisor)

                try:
                    self.assertIsNone(ctx.voice)
                    self.assertIsNone(fake_session.voice)

                    runner = BackgroundServiceRunner()
                    await runner._start_music_services(ctx)
                    fake_session.sender.bot.voice.start.assert_not_awaited()
                finally:
                    assert ctx.dispatcher is not None
                    await ctx.dispatcher.stop(timeout=1.0)
                    await supervisor.close(timeout=1.0)
        finally:
            settings_store.set_env_locked_fields(saved_locked)

    async def test_relogin_uses_temporary_admin_account_and_blocks_uid_mismatch(self):
        from cryptography.hazmat.primitives import serialization
        from oopz_sdk.auth import OopzLoginCredentials
        from oopz_sdk.exceptions import OopzAuthError

        import core.settings as settings_store
        from web.admin import config as admin_config

        pem = make_config().private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")

        creds_b = OopzLoginCredentials(
            device_id="dev-b",
            person_uid="uid-b",
            jwt_token="jwt-b-1",
            private_key_pem=pem,
            app_version="69514",
        )
        creds_b_refreshed = OopzLoginCredentials(
            device_id="dev-b",
            person_uid="uid-b",
            jwt_token="jwt-b-2",
            private_key_pem=pem,
            app_version="69514",
        )
        creds_a_wrong = OopzLoginCredentials(
            device_id="dev-a",
            person_uid="uid-a",
            jwt_token="jwt-a-9",
            private_key_pem=pem,
            app_version="69514",
        )

        # 1) 后台登录路由应把本次输入的账号密码传给 _refresh_oopz_runtime
        req = Mock()
        req.json = AsyncMock(return_value={"phone": "13800000002", "password": "pw-b"})
        with (
            patch.dict(admin_config.cfg.OOPZ_CONFIG, {"login_phone": "13800000001", "login_password": "pw-a"}, clear=True),
            patch("oopz_sdk.auth.login_with_password", AsyncMock(return_value=creds_b)) as route_login,
            patch.object(admin_config, "_refresh_oopz_runtime", AsyncMock(return_value=({"config": True, "sdk_session": True}, ["settings.yaml"]))) as refresh_mock,
        ):
            resp = await admin_config.admin_oopz_login(req)
        self.assertEqual(resp.status_code, 200)
        route_login.assert_awaited_once_with("13800000002", "pw-b", timeout=90.0)
        assert refresh_mock.await_args is not None
        self.assertEqual(refresh_mock.await_args.kwargs["login_account"], ("13800000002", "pw-b"))

        # 2) 配置里仍是账号 A，但传入 login_account=(B) 后，续期应使用 B，且不改配置里的账密
        fake_oopz = {
            "device_id": "dev-a",
            "person_uid": "uid-a",
            "jwt_token": "jwt-a",
            "login_phone": "13800000001",
            "login_password": "pw-a",
            "base_url": "https://gateway.oopz.cn",
            "app_version": "69514",
            "proxy": False,
        }
        login_mock = AsyncMock(side_effect=[creds_b_refreshed, creds_a_wrong])
        persist_mock = AsyncMock()
        with (
            patch.dict(settings_store.OOPZ_CONFIG, fake_oopz, clear=True),
            patch.object(oopz_session, "login_with_password", login_mock),
            patch.object(oopz_session, "_persist_credentials", persist_mock),
            patch.object(oopz_session, "_load_private_key", return_value=None),
        ):
            config, _proxy, _raw = await oopz_session.build_bot_config(
                creds_b,
                login_account=("13800000002", "pw-b"),
            )
            assert config._auth_relogin is not None

            refreshed = await config._auth_relogin()
            self.assertEqual(refreshed.person_uid, "uid-b")
            self.assertEqual(login_mock.await_args_list[0].args, ("13800000002", "pw-b"))
            persist_mock.assert_awaited_once_with(creds_b_refreshed, login_phone="13800000002")
            self.assertEqual(settings_store.OOPZ_CONFIG["login_phone"], "13800000001")
            self.assertEqual(settings_store.OOPZ_CONFIG["login_password"], "pw-a")

            # 3) 若续期意外返回了另一个 UID，必须在写回凭据前报错拦截
            persist_mock.reset_mock()
            with self.assertRaises(OopzAuthError):
                await config._auth_relogin()
            persist_mock.assert_not_awaited()

    async def test_restart_after_temp_account_switch_relogins_configured_account(self):
        import base64
        import json
        import tempfile
        import time

        from cryptography.hazmat.primitives import serialization
        from oopz_sdk.auth import OopzLoginCredentials

        import core.settings as settings_store
        from oopz import credentials as creds_store

        def _make_jwt(exp_ts: int) -> str:
            header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
            body = base64.urlsafe_b64encode(json.dumps({"exp": exp_ts}).encode()).decode().rstrip("=")
            return f"{header}.{body}.sig"

        pem = make_config().private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        fresh_exp = int(time.time()) + 86400 * 7
        jwt_b = _make_jwt(fresh_exp)
        jwt_a = _make_jwt(fresh_exp)
        creds_a = OopzLoginCredentials(
            device_id="dev-a",
            person_uid="uid-a",
            jwt_token=jwt_a,
            private_key_pem=pem,
            app_version="69514",
        )
        creds_b = OopzLoginCredentials(
            device_id="dev-b",
            person_uid="uid-b",
            jwt_token=jwt_b,
            private_key_pem=pem,
            app_version="69514",
        )

        # 1) save_credentials 记录 credential_phone，且不把密码写入 settings.yaml
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = str(Path(tmpdir) / "settings.yaml")
            key_path = str(Path(tmpdir) / "private_key.pem")
            Path(cfg_path).write_text("oopz:\n  login_phone: '13800000001'\n  login_password: 'pw-a'\n", encoding="utf-8")
            with (
                patch.object(creds_store, "CONFIG_PATH", cfg_path),
                patch.object(creds_store, "PRIVATE_KEY_PATH", key_path),
                patch.dict(settings_store.OOPZ_CONFIG, {"login_phone": "13800000001", "login_password": "pw-a"}, clear=True),
            ):
                creds_store.save_credentials(creds_b, login_phone="13800000002")
                self.assertEqual(settings_store.OOPZ_CONFIG["credential_phone"], "13800000002")
                saved_yaml = Path(cfg_path).read_text(encoding="utf-8")
                self.assertIn("credential_phone: '13800000002'", saved_yaml)
                self.assertIn("login_phone: '13800000001'", saved_yaml)

                # 抓包工具未传手机号写入其他账号凭据时，必须清空残留的旧 credential_phone
                creds_store.save_credentials(
                    {"person_uid": "uid-b", "device_id": "dev-b", "jwt_token": jwt_b},
                    require_private_key=False,
                )
                self.assertEqual(settings_store.OOPZ_CONFIG["credential_phone"], "")
                cleared_yaml = Path(cfg_path).read_text(encoding="utf-8")
                self.assertIn("credential_phone: ''", cleared_yaml)
                self.assertNotIn("credential_phone: '13800000002'", cleared_yaml)

        # 2) 重启时磁盘里是未过期的 B JWT，但配置账号是 A：应启动阶段切回 A，后续续期不触发 UID 冲突
        mismatch_oopz = {
            "device_id": "dev-b",
            "person_uid": "uid-b",
            "jwt_token": jwt_b,
            "credential_phone": "13800000002",
            "login_phone": "13800000001",
            "login_password": "pw-a",
            "base_url": "https://gateway.oopz.cn",
            "app_version": "69514",
            "proxy": False,
        }
        login_mock = AsyncMock(side_effect=[creds_a, creds_a])
        persist_mock = AsyncMock()
        with (
            patch.dict(settings_store.OOPZ_CONFIG, mismatch_oopz, clear=True),
            patch.object(oopz_session, "login_with_password", login_mock),
            patch.object(oopz_session, "_persist_credentials", persist_mock),
            patch.object(oopz_session, "_load_private_key", return_value=make_config().private_key),
        ):
            config, _proxy, _raw = await oopz_session.build_bot_config()
            self.assertEqual(config.person_uid, "uid-a")
            self.assertEqual(login_mock.await_args_list[0].args, ("13800000001", "pw-a"))
            self.assertIsNone(login_mock.await_args_list[0].kwargs["device_id"])
            persist_mock.assert_awaited_once_with(creds_a, login_phone="13800000001")
            assert config._auth_relogin is not None
            relogged = await config._auth_relogin()
            self.assertEqual(relogged.person_uid, "uid-a")

        # 3) 归属账号与配置账号一致且 JWT 未过期时，启动直接复用，不打登录接口
        matched_oopz = {**mismatch_oopz, "device_id": "dev-a", "person_uid": "uid-a", "jwt_token": jwt_a, "credential_phone": "13800000001"}
        login_matched = AsyncMock()
        with (
            patch.dict(settings_store.OOPZ_CONFIG, matched_oopz, clear=True),
            patch.object(oopz_session, "login_with_password", login_matched),
            patch.object(oopz_session, "_load_private_key", return_value=make_config().private_key),
        ):
            config_matched, _proxy, _raw = await oopz_session.build_bot_config()
            self.assertEqual(config_matched.person_uid, "uid-a")
            login_matched.assert_not_awaited()
            self.assertIsNotNone(config_matched._auth_relogin)

        # 4) 老配置或抓包写入后 credential_phone 为空且配置了自动登录账号时，启动应重登并写回归属
        unknown_owner_oopz = {**mismatch_oopz, "credential_phone": ""}
        login_unknown = AsyncMock(return_value=creds_a)
        persist_unknown = AsyncMock()
        with (
            patch.dict(settings_store.OOPZ_CONFIG, unknown_owner_oopz, clear=True),
            patch.object(oopz_session, "login_with_password", login_unknown),
            patch.object(oopz_session, "_persist_credentials", persist_unknown),
            patch.object(oopz_session, "_load_private_key", return_value=make_config().private_key),
        ):
            config_unknown, _proxy, _raw = await oopz_session.build_bot_config()
            self.assertEqual(config_unknown.person_uid, "uid-a")
            login_unknown.assert_awaited_once_with("13800000001", "pw-a", device_id=None, timeout=20)
            persist_unknown.assert_awaited_once_with(creds_a, login_phone="13800000001")

        # 5) 账号不一致且启动重登失败时，不把错配的续期回调绑到旧账号会话上
        login_failed = AsyncMock(side_effect=RuntimeError("network down"))
        with (
            patch.dict(settings_store.OOPZ_CONFIG, mismatch_oopz, clear=True),
            patch.object(oopz_session, "login_with_password", login_failed),
            patch.object(oopz_session, "_load_private_key", return_value=make_config().private_key),
        ):
            config_degraded, _proxy, _raw = await oopz_session.build_bot_config()
            self.assertEqual(config_degraded.person_uid, "uid-b")
            self.assertIsNone(config_degraded._auth_relogin)

    async def test_refresh_oopz_runtime_invalidates_joined_areas_cache_on_account_switch(self):
        from types import SimpleNamespace

        from storage.memory_fallback import _InMemoryRedis
        from web.admin import members as members_mod
        from web.admin.shared import _area
        from web.admin.shared import _oopz as admin_oopz
        from web.link_token import get_active_area, set_active_area
        from web.runtime import WebRuntimeState, bind_request_runtime

        members_mod._areas_cache.invalidate()
        members_mod._area_meta_cache.invalidate()
        self.addCleanup(members_mod._areas_cache.invalidate)
        self.addCleanup(members_mod._area_meta_cache.invalidate)

        bot_a = SimpleNamespace(
            config=SimpleNamespace(person_uid="uid-a"),
            areas=SimpleNamespace(
                get_joined_areas=AsyncMock(
                    return_value=[SimpleNamespace(area_id="area-a", name="域A", code="A", avatar="")]
                )
            ),
        )
        bot_b = SimpleNamespace(
            config=SimpleNamespace(person_uid="uid-b"),
            areas=SimpleNamespace(
                get_joined_areas=AsyncMock(
                    return_value=[SimpleNamespace(area_id="area-b", name="域B", code="B", avatar="")]
                )
            ),
        )

        gateway: Any = SimpleNamespace(bot=bot_a, rebuild_credentials=None)

        async def _rebuild_same(_creds, **_kwargs):
            return []

        async def _rebuild_switch(_creds, **_kwargs):
            gateway.bot = bot_b
            return ["settings.yaml"]

        # 先用账号 A 填充已加入域缓存与域元数据缓存
        areas_before = await members_mod._joined_areas(gateway)
        self.assertEqual([a["id"] for a in areas_before], ["area-a"])
        members_mod._area_meta_cache.set("area-a", {"ok": True, "area": "area-a", "roles": []})

        # 同账号刷新凭据不应清空缓存
        gateway.rebuild_credentials = _rebuild_same
        with (
            patch.object(admin_oopz, "_get_sender", return_value=gateway),
            patch.object(admin_oopz, "_apply_oopz_config_updates", return_value=True),
        ):
            await admin_oopz._refresh_oopz_runtime(cast(Any, {"person_uid": "uid-a", "jwt_token": "tok-a2"}))
        self.assertIsNotNone(members_mod._areas_cache.get("all"))
        self.assertIsNotNone(members_mod._area_meta_cache.get("area-a"))

        # 切换到不同账号 B 时，缓存必须失效并立即查出新账号的域
        gateway.rebuild_credentials = _rebuild_switch
        store = _InMemoryRedis()
        await set_active_area("area-a", store)
        members_mod._members_resp_cache.set("__all__:pool", {"members": ["uid-a"]})
        with (
            bind_request_runtime(WebRuntimeState(sender=gateway, redis_override=store)),
            patch.dict(_area._resolved_area_cache, value="area-a"),
            patch.object(admin_oopz, "_get_sender", return_value=gateway),
            patch.object(admin_oopz, "_apply_oopz_config_updates", return_value=True),
        ):
            await admin_oopz._refresh_oopz_runtime(
                cast(Any, {"person_uid": "uid-b", "jwt_token": "tok-b"}),
                login_account=("13800000002", "pw-b"),
            )
            self.assertEqual(_area._resolved_area_cache["value"], "")
            self.assertEqual(await get_active_area(store), "")
        self.assertIsNone(members_mod._members_resp_cache.get("__all__:pool"))
        self.assertIsNone(members_mod._area_meta_cache.get("area-a"))

        areas_after = await members_mod._joined_areas(gateway)
        self.assertEqual([a["id"] for a in areas_after], ["area-b"])
        bot_b.areas.get_joined_areas.assert_awaited_once()
