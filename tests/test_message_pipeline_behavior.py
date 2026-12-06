import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock, sentinel

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"

if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


from application.services.runtime import CommandRuntimeView  # noqa: E402


def _runtime(**components: object) -> CommandRuntimeView:
    """把用例所需的最小运行时切片标记为服务协议测试桩。"""

    return cast(CommandRuntimeView, SimpleNamespace(**components))


def _build_recent_store():
    from application.services.runtime import RecentMessageStore

    return RecentMessageStore()


class MessageContextTest(unittest.TestCase):
    def test_message_context_normalizes_message_payload(self) -> None:
        from application.services.routing.command_message_service import MessageContext

        ctx = MessageContext.from_message(
            {
                "content": "  /help  ",
                "channel": "channel-1",
                "area": "area-1",
                "person": "user-1",
                "messageId": "msg-1",
                "timestamp": "ts-1",
            }
        )

        self.assertEqual(ctx.content, "/help")
        self.assertEqual(ctx.channel, "channel-1")
        self.assertEqual(ctx.area, "area-1")
        self.assertEqual(ctx.user, "user-1")
        self.assertEqual(ctx.message_id, "msg-1")
        self.assertEqual(ctx.timestamp, "ts-1")
        self.assertTrue(ctx.is_slash_command())
        self.assertFalse(ctx.is_mention_command("(met)bot(met)"))

    def test_message_context_extracts_mention_text(self) -> None:
        from application.services.routing.command_message_service import MessageContext

        ctx = MessageContext.from_message(
            {
                "content": "(met)bot(met) help",
                "channel": "channel-1",
                "area": "area-1",
                "person": "user-1",
                "messageId": "msg-1",
            }
        )

        self.assertTrue(ctx.is_mention_command("(met)bot(met)"))
        self.assertTrue(ctx.is_command("(met)bot(met)"))
        self.assertEqual(ctx.mention_text("(met)bot(met)"), "help")


class CommandMessageServiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.sender = AsyncMock()
        self.access = Mock()
        self.command = Mock()
        self.runtime = _runtime(
            sender=self.sender,
            bot_mention="(met)bot(met)",
            services=SimpleNamespace(
                routing=SimpleNamespace(access=self.access, command=self.command),
            ),
            recent_messages=_build_recent_store(),
        )

    def _build_service(self):
        from application.services.routing.command_message_service import CommandMessageService

        return CommandMessageService(self.runtime)

    def test_remember_message_appends_and_limits_recent_messages(self) -> None:
        from application.services.routing.command_message_service import MessageContext

        service = self._build_service()
        for index in range(55):
            ctx = MessageContext(
                raw={},
                content=f"message-{index}",
                channel="channel",
                area="area",
                user="user",
                message_id=f"id-{index}",
                timestamp=f"ts-{index}",
            )
            service.remember_message(ctx)

        recent_messages = list(self.runtime.recent_messages)
        self.assertEqual(len(recent_messages), 50)
        self.assertEqual(recent_messages[0]["messageId"], "id-5")
        self.assertEqual(recent_messages[-1]["messageId"], "id-54")


    async def test_reject_unauthorized_command_sends_denial_message(self) -> None:
        from application.services.routing.command_message_service import MessageContext

        service = self._build_service()
        ctx = MessageContext(
            raw={},
            content="/ban user",
            channel="channel",
            area="area",
            user="user-1",
            message_id="msg-1",
            timestamp="ts-1",
        )
        self.access.is_admin.return_value = False
        self.access.is_public_command.return_value = False

        result = await service.reject_unauthorized_command(ctx)

        self.assertTrue(result)
        self.sender.send_message.assert_called_once()
        self.assertIn("[x]", self.sender.send_message.call_args.args[0])


class CommandRouterTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.mention = Mock()
        self.mention.dispatch = AsyncMock(return_value=False)
        self.slash = Mock()
        self.slash.dispatch = AsyncMock(return_value=True)
        self.plugins = Mock()
        self.plugins.try_dispatch_message = AsyncMock(return_value=True)
        self.recall_scheduler = Mock()
        self.recall_scheduler.cancel_all = AsyncMock()
        self.recall_scheduler.schedule_recall = AsyncMock()
        self.recall_scheduler.schedule_user_message_recall = AsyncMock()
        self.recall_scheduler.stop = AsyncMock()
        self.runtime = _runtime(
            bot_mention="(met)bot(met)",
            plugins=self.plugins,
            plugin_host=sentinel.plugin_host,
            services=SimpleNamespace(
                routing=SimpleNamespace(mention=self.mention, slash=self.slash),
                safety=SimpleNamespace(recall_scheduler=self.recall_scheduler),
            ),
        )

    def _build_router(self):
        from application.services.routing.command_router import CommandRouter

        return CommandRouter(self.runtime)

    async def test_route_mention_dispatches_and_schedules_recall(self) -> None:
        from application.services.routing.command_message_service import MessageContext

        router = self._build_router()
        ctx = MessageContext(
            raw={},
            content="(met)bot(met) help",
            channel="channel",
            area="area",
            user="user-1",
            message_id="msg-1",
            timestamp="ts-1",
        )

        await router.route(ctx)

        self.mention.dispatch.assert_called_once_with(
            "help",
            "channel",
            "area",
            "user-1",
            message_id="msg-1",
        )
        self.recall_scheduler.schedule_user_message_recall.assert_called_once_with(
            "msg-1",
            "channel",
            "area",
            "ts-1",
        )

    async def test_route_slash_dispatches_and_schedules_recall(self) -> None:
        from application.services.routing.command_message_service import MessageContext

        router = self._build_router()
        ctx = MessageContext(
            raw={},
            content="/help",
            channel="channel",
            area="area",
            user="user-1",
            message_id="msg-1",
            timestamp="ts-1",
        )

        await router.route(ctx)

        self.slash.dispatch.assert_called_once_with(
            "/help",
            "channel",
            "area",
            "user-1",
            message_id="msg-1",
        )
        self.recall_scheduler.schedule_user_message_recall.assert_called_once_with(
            "msg-1",
            "channel",
            "area",
            "ts-1",
        )

    async def test_route_plain_chat_delegates_to_plugins(self) -> None:
        from application.services.routing.command_message_service import MessageContext

        router = self._build_router()
        ctx = MessageContext(
            raw={},
            content="plain chat",
            channel="channel",
            area="area",
            user="user-1",
            message_id="msg-1",
            timestamp="ts-1",
        )

        await router.route(ctx)

        self.plugins.try_dispatch_message.assert_called_once_with(
            "plain chat", "channel", "area", "user-1", sentinel.plugin_host,
        )
        self.recall_scheduler.schedule_user_message_recall.assert_not_called()


class MentionCommandRouterTest(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_command_returns_hint(self) -> None:
        from application.services.routing.mention_command_router import MentionCommandRouter

        sender = Mock()
        plugins = Mock()
        plugins.try_dispatch_mention = AsyncMock(return_value=False)
        chat = AsyncMock()
        music = Mock()
        music.handle_mention = AsyncMock(return_value=False)
        help_service = Mock()
        help_service.suggest_commands.return_value = ["@bot 播放<歌名>"]

        runtime = _runtime(
            sender=sender,
            infrastructure=SimpleNamespace(sender=sender, plugins=plugins),
            plugins=plugins,
            plugin_host=object(),
            services=SimpleNamespace(
                interaction=SimpleNamespace(help=help_service, chat=chat, music=music),
                community=SimpleNamespace(member=Mock(), role=Mock(), target_resolution=Mock()),
                safety=SimpleNamespace(moderation=Mock(), recall=Mock()),
                plugins=SimpleNamespace(management=Mock()),
            ),
        )

        router = MentionCommandRouter(runtime)
        await router.dispatch("播发 稻香", "channel", "area", "user-1")

        chat.send_unknown_mention_command.assert_called_once()


class AreaPluginFilterAndCooldownTest(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_plugin_in_area_receives_no_commands_or_observations(self) -> None:
        from domain.plugins.base import (
            BotModule,
            PluginCommandCapabilities,
            PluginHelpTopic,
            PluginMetadata,
        )
        from infrastructure.config.area_config import get_area_registry
        from infrastructure.runtime.plugin_runtime.registry import PluginRegistry

        observed: list[str] = []
        handled: list[tuple[str, str]] = []

        class _DemoPlugin(BotModule):
            @property
            def help_topics(self):
                return (PluginHelpTopic("demo", "演示", "演示插件", (), ("/demo",)),)

            @property
            def metadata(self) -> PluginMetadata:
                return PluginMetadata(name="demo_plug", description="demo")

            @property
            def command_capabilities(self) -> PluginCommandCapabilities:
                return PluginCommandCapabilities(
                    mention_prefixes=("演示",),
                    slash_commands=("/demo",),
                    is_public_command=True,
                )

            async def on_message_observed(self, channel, area, user, text, handler) -> None:
                observed.append(area)

            async def handle_mention(self, text, channel, area, user, handler) -> bool:
                handled.append(("mention", area))
                return True

            async def handle_slash(self, command, subcommand, arg, channel, area, user, handler) -> bool:
                handled.append(("slash", area))
                return True

            async def handle_message(self, text, channel, area, user, handler) -> bool:
                handled.append(("chat", area))
                return True

        reg = get_area_registry()
        reg.update_config("area-blocked", {"plugins_disabled": ["demo_plug"]})
        reg.update_config("area-allowed", {"plugins_enabled": ["demo_plug"]})
        self.addCleanup(reg.remove_config, "area-blocked")
        self.addCleanup(reg.remove_config, "area-allowed")

        plugins = PluginRegistry()
        await plugins.register(_DemoPlugin())

        self.assertEqual(plugins.list_help_topics("area-blocked"), [])
        self.assertEqual([item.key for item in plugins.list_help_topics("area-allowed")], ["demo"])
        self.assertEqual(plugins.list_command_descriptors(area="area-blocked"), [])
        self.assertEqual([item.name for item in plugins.list_command_descriptors(area="area-allowed")], ["demo_plug"])
        self.assertFalse(plugins.has_public_slash_command("/demo", "area-blocked"))
        self.assertFalse(plugins.has_public_mention_prefix("演示 1", "area-blocked"))
        self.assertTrue(plugins.has_public_slash_command("/demo", "area-allowed"))

        await plugins.notify_message_observed("ch", "area-blocked", "u1", "hi", None)
        self.assertFalse(await plugins.try_dispatch_slash("/demo", None, None, "ch", "area-blocked", "u1", None))
        self.assertFalse(await plugins.try_dispatch_mention("演示 1", "ch", "area-blocked", "u1", None))
        self.assertFalse(await plugins.try_dispatch_message("hi", "ch", "area-blocked", "u1", None))

        await plugins.notify_message_observed("ch", "area-allowed", "u1", "hi", None)
        self.assertTrue(await plugins.try_dispatch_slash("/demo", None, None, "ch", "area-allowed", "u1", None))
        self.assertTrue(await plugins.try_dispatch_mention("演示 1", "ch", "area-allowed", "u1", None))
        self.assertTrue(await plugins.try_dispatch_message("hi", "ch", "area-allowed", "u1", None))

        self.assertEqual(observed, ["area-allowed"])
        self.assertEqual(
            handled,
            [("slash", "area-allowed"), ("mention", "area-allowed"), ("chat", "area-allowed")],
        )

    async def test_public_command_cooldown_blocks_consecutive_non_admin_commands(self) -> None:
        from unittest.mock import patch

        from infrastructure.config import settings as settings_store
        from interfaces.bot.command_handler import CommandHandler

        now = 100.0
        sender = AsyncMock()
        sender.bot = SimpleNamespace(config=SimpleNamespace(person_uid="bot-uid"))
        handler = CommandHandler(sender)
        handler.services.routing.message._clock = lambda: now
        handler.services.routing.command.route = AsyncMock()

        msg = {
            "content": "/help",
            "channel": "ch-1",
            "area": "area-1",
            "person": "plain-user",
            "messageId": "m-1",
            "timestamp": "1",
        }
        admin_msg = {**msg, "person": "admin-user", "messageId": "m-a"}

        cooldown_cfg = {"enabled": True, "default_seconds": 30, "exempt_admins": True}
        with (
            patch.dict(settings_store.COMMAND_COOLDOWN_CONFIG, cooldown_cfg, clear=True),
            patch.object(handler.services.routing.access, "is_admin", side_effect=lambda u, _a="": u == "admin-user"),
            patch.object(handler.services.routing.access, "is_public_command", return_value=True),
        ):
            # 第一次放行，10 秒后第二次被拦截并提醒，20 秒后第三次仍拦截但不重复刷屏
            await handler.handle_message(msg)
            now = 110.0
            await handler.handle_message({**msg, "messageId": "m-2"})
            now = 120.0
            await handler.handle_message({**msg, "messageId": "m-3"})

            self.assertEqual(handler.services.routing.command.route.await_count, 1)
            sender.send_message.assert_awaited_once()
            self.assertIn("20 秒", sender.send_message.await_args.args[0])

            # 管理员豁免冷却，连发两次都能执行
            await handler.handle_message(admin_msg)
            await handler.handle_message({**admin_msg, "messageId": "m-a2"})
            self.assertEqual(handler.services.routing.command.route.await_count, 3)

            # 过了 30 秒冷却后普通用户恢复可用
            now = 131.0
            await handler.handle_message({**msg, "messageId": "m-4"})
            self.assertEqual(handler.services.routing.command.route.await_count, 4)

    async def test_chinese_playlist_mention_routes_to_queue_not_play(self) -> None:
        from application.services.interaction.music_command_service import MusicCommandService

        sender = Mock(send_message=AsyncMock())
        music = Mock(
            show_queue=AsyncMock(),
            play_song=AsyncMock(),
            play_netease=AsyncMock(),
        )
        runtime = _runtime(
            sender=sender,
            infrastructure=SimpleNamespace(sender=sender, music=music),
        )
        service = MusicCommandService(runtime)
        service._play = AsyncMock()  # type: ignore[method-assign]

        for cmd in ("播放列表", "列表", "队列"):
            music.show_queue.reset_mock()
            service._play.reset_mock()
            self.assertTrue(await service.handle_mention(cmd, "ch-1", "area-1", "u1"))
            music.show_queue.assert_awaited_once_with("ch-1", "area-1")
            service._play.assert_not_awaited()

        # “播放 海阔天空” 仍正常点歌，单独 “播放” 仍提示输入歌名
        music.show_queue.reset_mock()
        service._play.reset_mock()
        self.assertTrue(await service.handle_mention("播放 海阔天空", "ch-1", "area-1", "u1"))
        service._play.assert_awaited_once_with("海阔天空", "ch-1", "area-1", "u1")
        music.show_queue.assert_not_awaited()

        service._play.reset_mock()
        sender.send_message.reset_mock()
        self.assertTrue(await service.handle_mention("播放", "ch-1", "area-1", "u1"))
        service._play.assert_not_awaited()
        sender.send_message.assert_awaited_once()
        self.assertIn("请输入歌名", sender.send_message.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
