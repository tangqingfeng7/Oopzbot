from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock
from unittest.mock import AsyncMock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


def _handler_stub(plugins: Any = None, music: Any = None) -> Any:
    """关停编排会依次触碰这些协作者，缺一个就会在半路抛错。"""
    return SimpleNamespace(
        infrastructure=SimpleNamespace(
            music=music if music is not None else AsyncMock(),
            plugins=plugins if plugins is not None else AsyncMock(),
            chat=AsyncMock(),
        ),
        services=SimpleNamespace(
            safety=SimpleNamespace(recall_scheduler=AsyncMock()),
        ),
    )


class MessageDispatcherTest(unittest.IsolatedAsyncioTestCase):
    async def test_slow_channel_keeps_order_without_blocking_another_channel(self) -> None:
        from app.message_dispatcher import MessageDispatcher

        dispatcher = MessageDispatcher(workers=2, maxsize=2)
        started = asyncio.Event()
        release = asyncio.Event()
        other_done = asyncio.Event()
        order: list[str] = []

        async def slow() -> None:
            started.set()
            await release.wait()
            order.append("first")

        dispatcher.submit("music", slow)
        try:
            await asyncio.wait_for(started.wait(), 1)
            self.assertTrue(dispatcher.submit("music", order.append, "second"))
            self.assertTrue(dispatcher.submit("music", order.append, "third"))
            self.assertFalse(dispatcher.submit("music", order.append, "overflow"))
            self.assertTrue(dispatcher.submit("help", other_done.set))
            await asyncio.wait_for(other_done.wait(), 1)
            self.assertEqual(order, [])
            self.assertEqual(dispatcher.pending_count, 2)
        finally:
            release.set()
            self.assertTrue(await dispatcher.stop(timeout=1))
        self.assertEqual(order, ["first", "second", "third"])
        self.assertEqual(dispatcher.pending_count, 0)
        self.assertEqual(dispatcher.dropped_count, 1)

    async def test_timeout_discards_waiting_messages_and_stops_workers(self) -> None:
        from app.message_dispatcher import MessageDispatcher

        dispatcher = MessageDispatcher(workers=1)
        started = asyncio.Event()
        waiting = mock.Mock()

        async def slow() -> None:
            started.set()
            await asyncio.Event().wait()

        dispatcher.submit("music", slow)
        await asyncio.wait_for(started.wait(), 1)
        dispatcher.submit("other", waiting)
        dispatcher.submit("music", waiting)
        self.assertFalse(await dispatcher.stop(timeout=0.01))
        self.assertTrue(await dispatcher.stop(timeout=1))
        self.assertEqual(dispatcher.pending_count, 0)
        waiting.assert_not_called()


class ShutdownCoordinatorTest(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_order_keeps_dependencies_alive_during_dispatcher_drain(self) -> None:
        from app.shutdown_coordinator import ShutdownCoordinator
        from storage import database as database_module

        events: list[str] = []
        netease = AsyncMock()
        dispatcher = AsyncMock()
        background = AsyncMock()
        client = AsyncMock()
        supervisor = AsyncMock()

        def recorder(name: str):
            async def _record(*_args, **_kwargs) -> None:
                events.append(name)

            return _record

        background.stop_ingress.side_effect = recorder("ingress")
        background.stop_producers.side_effect = recorder("producers")
        background.stop_plugins.side_effect = recorder("plugins")
        client.stop_ingress.side_effect = recorder("client_ingress")
        client.stop.side_effect = recorder("client")
        netease.stop.side_effect = recorder("netease")
        supervisor.close.side_effect = recorder("supervisor")

        async def stop_dispatcher(*, timeout: float) -> bool:
            # 分发器排空期间，音乐/语音服务、插件、SDK 和下游依赖都必须还活着
            self.assertLessEqual(timeout, ShutdownCoordinator.DISPATCHER_DRAIN_SECONDS)
            background.stop_producers.assert_not_called()
            background.stop_plugins.assert_not_called()
            client.stop.assert_not_called()
            netease.stop.assert_not_called()
            events.append("dispatcher")
            return True

        dispatcher.stop.side_effect = stop_dispatcher

        handler = _handler_stub()
        context: Any = SimpleNamespace(
            client=client,
            dispatcher=dispatcher,
            handler=handler,
            supervisor=supervisor,
        )

        coordinator = ShutdownCoordinator()
        with mock.patch.object(
            database_module,
            "close_database",
            side_effect=recorder("database"),
        ):
            await coordinator.stop(context, netease, background)
            await coordinator.stop(context, netease, background)  # 幂等

        self.assertEqual(
            events,
            [
                "ingress",
                "client_ingress",
                "dispatcher",
                "producers",
                "plugins",
                "client",
                "database",
                "netease",
                "supervisor",
            ],
        )
        background.stop_ingress.assert_awaited_once()
        client.stop_ingress.assert_awaited_once()
        background.stop_producers.assert_awaited_once()
        background.stop_plugins.assert_awaited_once()
        client.stop.assert_awaited_once()
        dispatcher.stop.assert_awaited_once()
        netease.stop.assert_awaited_once()

    async def test_dispatcher_drains_plugin_command_before_registry_unload(self) -> None:
        from app.background_services import BackgroundServiceRunner
        from app.message_dispatcher import MessageDispatcher
        from app.shutdown_coordinator import ShutdownCoordinator
        from plugin_host.base import (
            BotModule,
            PluginCommandCapabilities,
            PluginMetadata,
        )
        from plugin_host.runtime import PluginRuntime
        from storage import database as database_module

        events: list[str] = []
        dispatch_results: list[bool] = []
        blocker_entered = asyncio.Event()
        release_blocker = asyncio.Event()

        class QueuedPlugin(BotModule):
            @property
            def metadata(self) -> PluginMetadata:
                return PluginMetadata(name="queued", description="queued command")

            @property
            def command_capabilities(self) -> PluginCommandCapabilities:
                return PluginCommandCapabilities(mention_prefixes=("queued",))

            async def handle_mention(
                self,
                text: str,
                channel: str,
                area: str,
                user: str,
                handler: Any,
            ) -> bool:
                events.append("handled")
                return True

            async def on_unload(self) -> None:
                events.append("unloaded")

        plugins = PluginRuntime()
        await plugins.registry.register(QueuedPlugin())
        dispatcher = MessageDispatcher(workers=1, maxsize=4)

        async def block_worker() -> None:
            blocker_entered.set()
            await asyncio.wait_for(release_blocker.wait(), timeout=2)

        async def dispatch_queued() -> None:
            dispatch_results.append(
                await plugins.try_dispatch_mention(
                    "queued command", "channel", "area", "user", None
                )
            )

        dispatcher.submit("same-shard", block_worker)
        dispatcher.submit("same-shard", dispatch_queued)
        await asyncio.wait_for(blocker_entered.wait(), timeout=1)

        context: Any = SimpleNamespace(
            client=AsyncMock(),
            onebot_v11=None,
            notifier_callback=None,
            handler=_handler_stub(plugins=plugins),
            dispatcher=dispatcher,
            supervisor=None,
        )
        background = BackgroundServiceRunner()
        background._context = context
        netease = AsyncMock()
        coordinator = ShutdownCoordinator()

        async def shutdown() -> None:
            await coordinator.stop(context, netease, background)

        try:
            with mock.patch.object(database_module, "close_database", new=AsyncMock()):
                task = asyncio.create_task(shutdown())
                # 让关停推进到分发器排空，再放行 in-flight 任务
                await asyncio.sleep(0.05)
                release_blocker.set()
                await asyncio.wait_for(task, timeout=3)
        finally:
            release_blocker.set()

        # 排队中的插件命令必须先被消费，注册表才能卸载
        self.assertEqual(dispatch_results, [True])
        self.assertEqual(events, ["handled", "unloaded"])
        self.assertEqual(plugins.enabled_plugin_names(), [])

    async def test_dispatcher_timeout_skips_plugin_unload_until_worker_exits(self) -> None:
        from app.background_services import BackgroundServiceRunner
        from app.message_dispatcher import MessageDispatcher
        from app.shutdown_coordinator import ShutdownCoordinator
        from plugin_host.base import (
            BotModule,
            PluginCommandCapabilities,
            PluginMetadata,
        )
        from plugin_host.runtime import PluginRuntime
        from storage import database as database_module

        entered = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        unloaded = asyncio.Event()

        class BlockingPlugin(BotModule):
            @property
            def metadata(self) -> PluginMetadata:
                return PluginMetadata(name="blocking", description="blocking command")

            @property
            def command_capabilities(self) -> PluginCommandCapabilities:
                return PluginCommandCapabilities(mention_prefixes=("blocking",))

            async def handle_mention(
                self,
                text: str,
                channel: str,
                area: str,
                user: str,
                handler: Any,
            ) -> bool:
                entered.set()
                try:
                    await asyncio.wait_for(release.wait(), timeout=2)
                except asyncio.CancelledError:
                    raise
                finished.set()
                return True

            async def on_unload(self) -> None:
                unloaded.set()

        plugins = PluginRuntime()
        await plugins.registry.register(BlockingPlugin())
        dispatcher = MessageDispatcher(workers=1, maxsize=4)
        self.assertTrue(
            dispatcher.submit(
                "plugin-command",
                plugins.try_dispatch_mention,
                "blocking command",
                "channel",
                "area",
                "user",
                None,
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=1)

        context: Any = SimpleNamespace(
            client=AsyncMock(),
            onebot_v11=None,
            notifier_callback=None,
            handler=_handler_stub(plugins=plugins),
            dispatcher=dispatcher,
            supervisor=None,
        )
        background = BackgroundServiceRunner()
        background._context = context
        netease = AsyncMock()
        coordinator = ShutdownCoordinator()
        coordinator.DISPATCHER_DRAIN_SECONDS = 0.03

        try:
            with (
                mock.patch.object(database_module, "close_database", new=AsyncMock()),
                mock.patch("app.shutdown_coordinator.logger.warning") as warning,
            ):
                await coordinator.stop(context, netease, background)

            self.assertFalse(unloaded.is_set(), "不得与 in-flight 插件命令并发卸载")
            self.assertEqual(plugins.enabled_plugin_names(), ["blocking"])
            self.assertTrue(
                any("跳过插件卸载" in call.args[0] for call in warning.call_args_list),
                "跳过插件卸载必须留下明确告警",
            )
            netease.stop.assert_awaited_once()
        finally:
            release.set()
            await dispatcher.stop(timeout=1)
            await plugins.stop(timeout=1)

        self.assertTrue(unloaded.is_set(), "worker 退出后插件仍应被卸载")


class BackgroundServiceRunnerIsolationTest(unittest.IsolatedAsyncioTestCase):
    async def test_stop_ingress_survives_web_player_failure(self) -> None:
        from app.background_services import BackgroundServiceRunner

        web_player = AsyncMock()
        web_player.stop.side_effect = RuntimeError("web player stop failed")
        runner = BackgroundServiceRunner()
        runner._web_player = web_player

        # 单个服务失败不能让关停链路断在这里
        await runner.stop_ingress(timeout=1)

        web_player.stop.assert_awaited_once()
        self.assertIsNone(runner._web_player, "失败也要清引用，避免二次关停重复触发")

    async def test_stop_producers_continues_after_each_service_fails(self) -> None:
        from app.background_services import BackgroundServiceRunner

        music = AsyncMock()
        music.stop.side_effect = RuntimeError("music stop failed")
        notifier = AsyncMock()
        recall = AsyncMock()
        recall.stop.side_effect = RuntimeError("recall stop failed")
        plugins = AsyncMock()
        context: Any = SimpleNamespace(
            handler=SimpleNamespace(
                infrastructure=SimpleNamespace(music=music, plugins=plugins),
                services=SimpleNamespace(
                    safety=SimpleNamespace(recall_scheduler=recall),
                ),
            ),
            notifier_callback=notifier,
            onebot_v11=None,
        )
        runner = BackgroundServiceRunner()
        runner._context = context

        await runner.stop_producers(timeout=1)

        # 前面的服务抛异常也不能影响后面的服务被停掉
        music.stop.assert_awaited_once()
        recall.stop.assert_awaited_once()
        notifier.stop.assert_awaited_once()
        plugins.stop.assert_not_awaited()

        await runner.stop_plugins(timeout=1)
        plugins.stop.assert_awaited_once()


class NeteaseApiRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_local_service_uses_configured_port_and_stops_once(self) -> None:
        from app import netease_api_runtime as api

        process = mock.Mock(returncode=None, wait=AsyncMock(return_value=0))
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / ("ncm-server.exe" if api.os.name == "nt" else "ncm-server")
            binary.touch()
            config = {"auto_start_path": tmp, "base_url": "http://localhost:31234/"}
            runtime = api.NeteaseApiRuntime()
            with (
                mock.patch.object(api, "NETEASE_CLOUD", config),
                mock.patch.object(runtime, "_api_is_ready", side_effect=[False, True]),
                mock.patch.object(asyncio, "create_subprocess_exec", return_value=process) as spawn,
            ):
                await runtime.start()
                spawn.assert_awaited_once()
                call = spawn.await_args
                assert call is not None
                self.assertEqual(call.args, (str(binary),))
                self.assertEqual(call.kwargs["env"]["NCM_HOST"], "127.0.0.1")
                self.assertEqual(call.kwargs["env"]["NCM_PORT"], "31234")
                await runtime.stop()
                await runtime.stop()
                process.terminate.assert_called_once()
                process.wait.assert_awaited_once()

    async def test_existing_or_external_service_is_left_running(self) -> None:
        from app import netease_api_runtime as api

        for url, probes in (("http://127.0.0.1:3000", 1), ("http://netease-api:3000", 0)):
            runtime = api.NeteaseApiRuntime()
            with (
                self.subTest(url=url),
                mock.patch.object(api, "NETEASE_CLOUD", {"base_url": url, "auto_start_path": "bin"}),
                mock.patch.object(Path, "is_file", return_value=True),
                mock.patch.object(runtime, "_api_is_ready", return_value=True) as ready,
                mock.patch.object(asyncio, "create_subprocess_exec") as spawn,
            ):
                await runtime.start()
                await runtime.stop()
                self.assertEqual(ready.await_count, probes)
                spawn.assert_not_awaited()


class MusicListenerLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_stop_is_idempotent_and_cancels_auto_play_monitor(self) -> None:
        import music.handler as music_module
        from music.playback_engine import PlaybackEngine

        entered = asyncio.Event()
        exited = asyncio.Event()

        async def fake_monitor(stop_event: asyncio.Event | None = None) -> None:
            entered.set()
            try:
                assert stop_event is not None
                await stop_event.wait()
            finally:
                exited.set()

        handler = cast(Any, music_module.MusicHandler.__new__(music_module.MusicHandler))
        handler._service_stop_event = asyncio.Event()
        handler._playback_generation = 0
        handler._auto_play_task = None
        handler._liked_refresh_task = None
        handler._stream_tasks = set()
        handler._cover_prefetch = {}
        handler._state_listeners = []
        handler.platforms = AsyncMock()
        handler.voice = None
        handler.playback = PlaybackEngine(handler)
        self.addCleanup(handler.playback.close_sync_hook)
        handler.playback.auto_play_monitor = fake_monitor
        handler._cleanup_stale_playback_on_startup = AsyncMock()
        handler._create_task = lambda coro, name=None: asyncio.create_task(coro, name=name)

        await handler.start_auto_play_monitor()
        await asyncio.wait_for(entered.wait(), timeout=1)

        await handler.stop(timeout=1)
        await handler.stop(timeout=1)  # 幂等

        self.assertTrue(exited.is_set(), "停止后自动播放监控必须退出")
        self.assertTrue(handler._service_stop_event.is_set())
        self.assertIsNone(handler._auto_play_task)


class AreaNotifierLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_notifier_stop_wakes_and_cancels_poll_task(self) -> None:
        import bot.area_join_notifier as notifier_module

        stopped = asyncio.Event()

        async def poll_loop(*_args, stop_event, **_kwargs) -> None:
            await stop_event.wait()
            stopped.set()

        with mock.patch.object(notifier_module, "_run_join_poll_loop", poll_loop):
            notifier = notifier_module.AreaJoinNotifier(lambda *_args: None, (), {})
            notifier.start()
            await notifier.stop(timeout=1)
            await notifier.stop(timeout=1)  # 幂等

        self.assertTrue(stopped.is_set(), "stop 必须唤醒轮询任务而不是干等超时")
        self.assertIsNone(notifier._task, "停过之后不应残留任务引用")


class WebPlayerSignalAndStartupLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_web_service_does_not_steal_signals_and_stops_cleanly_with_active_sse(self) -> None:
        import signal
        import socket

        from storage.memory_fallback import _InMemoryRedis
        from storage.redis_keys import WEB_TOKEN_COOKIE
        from web.player import WebPlayerService, create_web_app
        from web.runtime import WebRuntimeState

        redis = _InMemoryRedis()
        await redis.set("music:web_access_token", "tok-live")
        await redis.set("music:web_active_area", "area-live")
        runtime = WebRuntimeState(redis_override=redis)
        asgi_app = create_web_app(runtime)

        sentinel_handler = lambda _sig, _frame: None  # noqa: E731
        prev_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, sentinel_handler)
        service = WebPlayerService(host="127.0.0.1", port=0, asgi_app=asgi_app)
        writer: asyncio.StreamWriter | None = None
        try:
            await service.start(startup_timeout=5.0)
            # Uvicorn 启动后不能覆盖外层（BotApplication）装好的 SIGINT 处理器
            self.assertIs(signal.getsignal(signal.SIGINT), sentinel_handler)
            port = service.bound_port
            self.assertIsNotNone(port)
            assert port is not None

            # 端口已被占用时再起一个服务，必须在 start() 阶段报错而不是假装成功
            busy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                busy_sock.bind(("127.0.0.1", 0))
                busy_sock.listen(1)
                busy_port = busy_sock.getsockname()[1]
                conflict_service = WebPlayerService(
                    host="127.0.0.1",
                    port=busy_port,
                    asgi_app=create_web_app(WebRuntimeState(redis_override=redis)),
                )
                with self.assertRaisesRegex(RuntimeError, "无法监听"):
                    await conflict_service.start(startup_timeout=5.0)
            finally:
                busy_sock.close()

            # 建立真实 TCP SSE 长连接并读到首帧后，直接调用 stop() 必须立即唤醒并退出
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                (
                    f"GET /api/stream HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Cookie: {WEB_TOKEN_COOKIE}=tok-live\r\n"
                    f"\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            chunk = await asyncio.wait_for(reader.read(4096), timeout=3.0)
            self.assertIn(b"text/event-stream", chunk)

            await asyncio.wait_for(service.stop(timeout=3.0), timeout=4.0)
        finally:
            if writer is not None:
                writer.close()
            await service.stop(timeout=2.0)
            signal.signal(signal.SIGINT, prev_sigint)

    async def test_context_builder_continues_when_populate_names_fails_but_reraises_auth_error(self) -> None:
        from oopz_sdk.exceptions import OopzApiError, OopzAuthError

        from app.context_builder import AppContextBuilder
        from app.task_supervisor import TaskSupervisor

        async def _build_with(error: Exception):
            populate_mock = AsyncMock(side_effect=error)
            gateway = SimpleNamespace(
                _proxy_value=False,
                bot=SimpleNamespace(
                    voice=mock.Mock(),
                    areas=SimpleNamespace(populate_names=populate_mock),
                ),
                bind_auto_recall_scheduler=mock.Mock(),
            )
            fake_session = SimpleNamespace(
                sender=gateway,
                voice=None,
                on_voice_disconnect=None,
                start=AsyncMock(),
                stop=AsyncMock(),
            )
            fake_handler = SimpleNamespace(
                start=AsyncMock(),
                services=SimpleNamespace(safety=SimpleNamespace(recall_scheduler=mock.Mock())),
                infrastructure=SimpleNamespace(
                    music=SimpleNamespace(invalidate_voice_session=AsyncMock()),
                    plugins=SimpleNamespace(stop=AsyncMock()),
                ),
            )
            supervisor = TaskSupervisor()
            with (
                mock.patch("app.context_builder.env_flag", return_value=True),
                mock.patch("app.context_builder.OopzSession.create", AsyncMock(return_value=fake_session)),
                mock.patch("app.context_builder.CommandHandler", return_value=fake_handler),
                mock.patch("app.context_builder.get_resolver", return_value=SimpleNamespace(bind_gateway=AsyncMock(), set_area=mock.Mock(), set_channel=mock.Mock())),
                mock.patch("app.context_builder.start_area_join_notifier", return_value=None),
            ):
                ctx = await AppContextBuilder().build(supervisor)
                return ctx, fake_session, supervisor

        # 1) 单个域 403 不应中断启动
        ctx, session_ok, sup_ok = await _build_with(OopzApiError("403 forbidden"))
        try:
            session_ok.stop.assert_not_awaited()
            self.assertIs(ctx.client, session_ok)
        finally:
            assert ctx.dispatcher is not None
            await ctx.dispatcher.stop(timeout=1.0)
            await sup_ok.close(timeout=1.0)

        # 2) 鉴权异常仍必须向上抛出并清理已建资源
        with self.assertRaises(OopzAuthError):
            await _build_with(OopzAuthError("401 unauthorized"))

    async def test_bootstrap_cancels_startup_step_and_stops_when_signal_arrives(self) -> None:
        from app.bootstrap import BotApplication

        app = BotApplication()
        started_netease = asyncio.Event()
        netease_cancelled = asyncio.Event()

        async def _slow_netease_start() -> None:
            started_netease.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                netease_cancelled.set()
                raise

        app._install_signal_handlers = mock.Mock()  # type: ignore[method-assign]
        app._startup_resources = cast(Any, SimpleNamespace(build=AsyncMock()))
        app._netease_runtime = cast(Any, SimpleNamespace(start=AsyncMock(side_effect=_slow_netease_start), stop=AsyncMock()))
        app._context_builder = cast(Any, SimpleNamespace(build=AsyncMock()))
        app._background_services = cast(Any, SimpleNamespace(start=AsyncMock()))
        app._shutdown = cast(Any, SimpleNamespace(stop=AsyncMock()))

        run_task = asyncio.create_task(app.run())
        await asyncio.wait_for(started_netease.wait(), timeout=2.0)
        app._stop_event.set()
        await asyncio.wait_for(run_task, timeout=2.0)

        self.assertTrue(netease_cancelled.is_set())
        app._context_builder.build.assert_not_awaited()
        app._background_services.start.assert_not_awaited()
        app._shutdown.stop.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
