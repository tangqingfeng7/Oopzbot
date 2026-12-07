import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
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
            message_timestamp="ts-1",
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
            message_timestamp="ts-1",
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

    async def test_parse_mute_args_preserves_spaced_name_and_rejects_ambiguous(self) -> None:
        from unittest.mock import patch

        from application.services.community.target_resolution_service import TargetResolutionService

        members = [SimpleNamespace(uid="u-blue"), SimpleNamespace(uid="u-blue-cat")]
        sender = SimpleNamespace(
            bot=SimpleNamespace(
                areas=SimpleNamespace(get_all_area_members=AsyncMock(return_value=members))
            )
        )
        resolver_stub = SimpleNamespace(
            find_uid_by_name=Mock(side_effect=lambda name: "u-blue" if name.lower() == "blue" else None),
            ensure_users=AsyncMock(return_value={"u-blue": "Blue", "u-blue-cat": "Blue Cat"}),
            user_cached=lambda uid: {"u-blue": "Blue", "u-blue-cat": "Blue Cat"}.get(uid, ""),
        )
        svc = TargetResolutionService(SimpleNamespace(sender=sender))

        with patch("application.services.community.target_resolution_service.get_resolver", return_value=resolver_stub):
            uid, duration = await svc.parse_mute_args("Blue Cat 5", area="area-1")
            self.assertEqual((uid, duration), ("u-blue-cat", 5))

            # 同域存在同名成员时返回 None，避免误禁
            members.append(SimpleNamespace(uid="u-blue-cat-2"))
            resolver_stub.ensure_users = AsyncMock(
                return_value={"u-blue": "Blue", "u-blue-cat": "Blue Cat", "u-blue-cat-2": "Blue Cat"}
            )
            uid_dup, duration_dup = await svc.parse_mute_args("Blue Cat 5", area="area-1")
            self.assertEqual((uid_dup, duration_dup), (None, 5))

    async def test_song_candidates_keep_previous_on_send_failure_and_keep_until_commit(self) -> None:
        from application.services.interaction.music_command_service import MusicCommandService
        from application.services.interaction.selection_service import SelectionService

        selection = SelectionService()
        sender = Mock(send_message=AsyncMock(side_effect=[None, RuntimeError("503")]))
        music = Mock(
            supports_interactive_selection=True,
            play_song_choice=AsyncMock(side_effect=[False, True]),
        )
        runtime = _runtime(
            sender=sender,
            infrastructure=SimpleNamespace(sender=sender, music=music),
            services=SimpleNamespace(interaction=SimpleNamespace(selection=selection)),
        )
        service = MusicCommandService(runtime)

        await service._send_song_candidates(
            "first", "netease", "ch-1", "area-1", "u1", [{"id": "1", "name": "Song A", "artists": "Artist A"}]
        )
        with self.assertRaises(RuntimeError):
            await service._send_song_candidates(
                "second", "netease", "ch-1", "area-1", "u1", [{"id": "2", "name": "Song B", "artists": "Artist B"}]
            )

        # 第一次 /pick 未进语音频道（play_song_choice 返回 False）时保留候选
        self.assertTrue(await service.handle_pick(1, "ch-1", "area-1", "u1"))
        self.assertEqual(music.play_song_choice.await_args_list[0].args[0]["id"], "1")
        self.assertIsNotNone(selection.get("u1", "ch-1", "area-1"))

        # 进语音频道后再次 /pick 成功提交（返回 True）再清除候选
        self.assertTrue(await service.handle_pick(1, "ch-1", "area-1", "u1"))
        self.assertEqual(music.play_song_choice.await_args_list[1].args[0]["id"], "1")
        self.assertIsNone(selection.get("u1", "ch-1", "area-1"))

    async def test_recall_removes_recalled_message_from_recent_store(self) -> None:
        import asyncio

        from application.services.safety.message_recall_scheduler import MessageRecallScheduler
        from application.services.safety.recall_service import RecallService

        recent = _build_recent_store()
        recent.append({"messageId": "m-plain", "channel": "ch-1", "area": "area-1", "content": "hi", "timestamp": "1"})
        recent.append({"messageId": "m-help", "channel": "ch-1", "area": "area-1", "content": "/help", "timestamp": "2"})

        recall_mock = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        get_messages_mock = AsyncMock(
            side_effect=[
                [
                    SimpleNamespace(
                        message_id="m-plain",
                        channel="ch-1",
                        area="area-1",
                        content="hi",
                        timestamp="1",
                    ),
                ],
                [
                    SimpleNamespace(
                        message_id="m-user-help",
                        channel="ch-1",
                        area="area-1",
                        content="/help",
                        timestamp="10",
                    ),
                    SimpleNamespace(
                        message_id="m-bot-reply",
                        channel="ch-1",
                        area="area-1",
                        content="帮助列表",
                        timestamp="11",
                    ),
                    SimpleNamespace(
                        message_id="m-cmd-recall",
                        channel="ch-1",
                        area="area-1",
                        content="/recall last",
                        timestamp="12",
                    ),
                ],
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
        runtime = _runtime(sender=sender, recent_messages=recent, services=None)
        scheduler = MessageRecallScheduler(runtime)
        recall_svc = RecallService(runtime)

        try:
            self.assertTrue(await scheduler.schedule_recall("m-help", "ch-1", "area-1", "2", delay=0.02))
            await asyncio.sleep(0.08)
            self.assertEqual([m["messageId"] for m in recent], ["m-plain"])

            await recall_svc.recall_message("last", "ch-1", "area-1")
            self.assertEqual(recall_mock.await_args_list[-1].args[0], "m-plain")
            self.assertEqual(list(recent), [])

            # 本地只有用户发的 /help 时，/recall last 仍应按服务端最新历史撤回 Bot 刚发的回复
            recent.append({"messageId": "m-user-help", "channel": "ch-1", "area": "area-1", "content": "/help", "timestamp": "10"})
            await recall_svc.recall_message("last", "ch-1", "area-1", exclude_message_id="m-cmd-recall")
            self.assertEqual(recall_mock.await_args_list[-1].args[0], "m-bot-reply")
        finally:
            await scheduler.stop()

    async def test_recall_ignores_messages_sent_after_recall_command(self) -> None:
        from unittest.mock import patch

        from application.services.routing.command_message_service import CommandMessageService
        from application.services.routing.command_router import CommandRouter
        from application.services.routing.slash_command_router import SlashCommandRouter
        from application.services.safety.recall_service import MessageLookupService, RecallService

        recall_mock = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        # 1) /recall last: 等待接口返回期间有成员插嘴发了新消息（按服务端常见倒序返回）
        # 2) /recall 2: 等待期间新进两条消息，应只撤回命令前的两条
        # 3) /recall last 且命令本身已不在返回里，靠命令 timestamp 截断新消息
        get_messages_mock = AsyncMock(
            side_effect=[
                [
                    SimpleNamespace(message_id="m-after-cmd", channel="ch-1", area="area-1", content="new msg", timestamp="250"),
                    SimpleNamespace(message_id="m-cmd-1", channel="ch-1", area="area-1", content="/recall last", timestamp="200"),
                    SimpleNamespace(message_id="m-bot-reply", channel="ch-1", area="area-1", content="bot reply", timestamp="150"),
                    SimpleNamespace(message_id="m-user-help", channel="ch-1", area="area-1", content="/help", timestamp="100"),
                ],
                [
                    SimpleNamespace(message_id="m-after-2", channel="ch-1", area="area-1", content="after 2", timestamp="360"),
                    SimpleNamespace(message_id="m-after-1", channel="ch-1", area="area-1", content="after 1", timestamp="350"),
                    SimpleNamespace(message_id="m-cmd-2", channel="ch-1", area="area-1", content="/recall 2", timestamp="300"),
                    SimpleNamespace(message_id="m-before-2", channel="ch-1", area="area-1", content="before 2", timestamp="290"),
                    SimpleNamespace(message_id="m-before-1", channel="ch-1", area="area-1", content="before 1", timestamp="280"),
                ],
                [
                    SimpleNamespace(message_id="m-after-3", channel="ch-1", area="area-1", content="after 3", timestamp="450"),
                    SimpleNamespace(message_id="m-before-3", channel="ch-1", area="area-1", content="before 3", timestamp="390"),
                ],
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
        plugins = SimpleNamespace(try_dispatch_slash=AsyncMock(return_value=False))
        runtime: Any = SimpleNamespace(
            sender=sender,
            plugins=plugins,
            plugin_host=None,
            bot_mention="",
            recent_messages=[],
            services=None,
        )
        lookup_svc = MessageLookupService(runtime)
        recall_svc = RecallService(runtime)
        runtime.services = SimpleNamespace(
            routing=SimpleNamespace(
                access=SimpleNamespace(is_admin=lambda uid, area="": True),
                mention=SimpleNamespace(dispatch=AsyncMock()),
                slash=None,
            ),
            interaction=SimpleNamespace(music=SimpleNamespace(handle_slash=AsyncMock(return_value=False))),
            safety=SimpleNamespace(
                message_lookup=lookup_svc,
                recall=recall_svc,
                recall_scheduler=SimpleNamespace(schedule_user_message_recall=AsyncMock()),
            ),
        )
        runtime.services.routing.slash = SlashCommandRouter(runtime)
        msg_svc = CommandMessageService(runtime)
        router = CommandRouter(runtime)

        await router.route(
            msg_svc.build_context({
                "messageId": "m-cmd-1",
                "channel": "ch-1",
                "area": "area-1",
                "person": "admin-1",
                "content": "/recall last",
                "timestamp": "200",
            })
        )
        self.assertEqual(recall_mock.await_args_list[-1].args[0], "m-bot-reply")

        recall_mock.reset_mock()
        with patch("application.services.safety.recall_service.asyncio.sleep", new=AsyncMock()):
            await router.route(
                msg_svc.build_context({
                    "messageId": "m-cmd-2",
                    "channel": "ch-1",
                    "area": "area-1",
                    "person": "admin-1",
                    "content": "/recall 2",
                    "timestamp": "300",
                })
            )
        self.assertEqual([call.args[0] for call in recall_mock.await_args_list], ["m-before-2", "m-before-1"])

        recall_mock.reset_mock()
        await router.route(
            msg_svc.build_context({
                "messageId": "m-cmd-3",
                "channel": "ch-1",
                "area": "area-1",
                "person": "admin-1",
                "content": "/recall last",
                "timestamp": "400",
            })
        )
        self.assertEqual(recall_mock.await_args_list[-1].args[0], "m-before-3")

    async def test_unblock_resolves_from_area_block_list_by_full_name_or_uid(self) -> None:
        from unittest.mock import patch

        from application.services.community.target_resolution_service import TargetResolutionService
        from application.services.routing.builtin_command_actions import ModerationCommandActions

        blocked_uid = "a" * 32
        blocks = [SimpleNamespace(uid=blocked_uid, name="Blocked Cat")]
        sender = SimpleNamespace(
            send_message=AsyncMock(),
            bot=SimpleNamespace(
                areas=SimpleNamespace(get_all_area_members=AsyncMock(return_value=[])),
                moderation=SimpleNamespace(get_area_blocks=AsyncMock(return_value=blocks)),
            ),
        )
        resolver_stub = SimpleNamespace(
            ensure_users=AsyncMock(side_effect=RuntimeError("503")),
            user_cached=lambda uid, fallback=True: "",
        )
        target_resolution = TargetResolutionService(SimpleNamespace(sender=sender))
        unblock_mock = AsyncMock()
        runtime = _runtime(
            sender=sender,
            services=SimpleNamespace(
                community=SimpleNamespace(target_resolution=target_resolution),
                safety=SimpleNamespace(moderation=SimpleNamespace(unblock_in_area=unblock_mock)),
            ),
        )
        actions = ModerationCommandActions(runtime)

        with patch("application.services.community.target_resolution_service.get_resolver", return_value=resolver_stub):
            await actions.unblock_in_area("Blocked Cat", "ch-1", "area-1", "usage")
            unblock_mock.assert_awaited_once_with(blocked_uid, "ch-1", "area-1")

            # 封禁列表出现同名时不乱解封，直接传完整 UID 仍可解封
            unblock_mock.reset_mock()
            blocks.append(SimpleNamespace(uid="b" * 32, name="Blocked Cat"))
            await actions.unblock_in_area("Blocked Cat", "ch-1", "area-1", "usage")
            unblock_mock.assert_not_awaited()

            await actions.unblock_in_area(blocked_uid, "ch-1", "area-1", "usage")
            unblock_mock.assert_awaited_once_with(blocked_uid, "ch-1", "area-1")

    async def test_show_block_list_uses_block_name_and_full_uid_when_duplicate_or_unnamed(self) -> None:
        from unittest.mock import patch

        from application.services.safety.moderation_service import ModerationService

        uid_1, uid_2, uid_3, uid_4 = "1" * 32, "2" * 32, "3" * 32, "4" * 32
        blocks = [
            SimpleNamespace(uid=uid_1, name="Unique Cat"),
            SimpleNamespace(uid=uid_2, name="Dup Cat"),
            SimpleNamespace(uid=uid_3, name="Dup Cat"),
            SimpleNamespace(uid=uid_4, name=""),
        ]
        send_message = AsyncMock()
        sender = SimpleNamespace(
            send_message=send_message,
            bot=SimpleNamespace(moderation=SimpleNamespace(get_area_blocks=AsyncMock(return_value=blocks))),
        )
        resolver_stub = SimpleNamespace(
            area=lambda area: area,
            ensure_users=AsyncMock(side_effect=RuntimeError("503")),
            user_cached=lambda uid, fallback=True: "",
        )
        svc = ModerationService(cast(Any, SimpleNamespace(sender=sender)))

        with patch("application.services.safety.moderation_service.get_resolver", return_value=resolver_stub):
            await svc.show_block_list("ch-1", "area-1")

        assert send_message.await_args is not None
        text = send_message.await_args.args[0]
        self.assertIn(f"1. Unique Cat ({uid_1[:8]}...)", text)
        self.assertIn(f"2. Dup Cat ({uid_2})", text)
        self.assertIn(f"3. Dup Cat ({uid_3})", text)
        self.assertIn(f"4. {uid_4}", text)

    async def test_play_song_choice_consumes_selection_on_commit_even_if_ack_fails_and_keeps_on_reject(self) -> None:
        from application.services.interaction.music_command_service import MusicCommandService
        from application.services.interaction.selection_service import SelectionService
        from infrastructure.music.handler import MusicHandler

        selection = SelectionService()
        sender = Mock(send_message=AsyncMock(side_effect=[None, RuntimeError("503")]))
        handler: Any = object.__new__(MusicHandler)
        handler.sender = sender
        handler.platforms = {"netease": SimpleNamespace()}
        handler._build_song_data_from_platform_data = Mock(return_value={"name": "Song A", "area": "area-1"})
        handler._kickoff_cover_prefetch = Mock()
        handler._check_and_enter_voice_channel = AsyncMock(return_value=True)
        handler._requester_name = AsyncMock(return_value="Tester")
        handler._commit_song_request = AsyncMock(
            side_effect=[
                {"code": "playback_session_changed", "message": "播放域已变化，请重试。", "attachments": []},
                {"code": "success", "message": "已加入队列", "attachments": []},
            ]
        )

        runtime = _runtime(
            sender=sender,
            infrastructure=SimpleNamespace(sender=sender, music=handler),
            services=SimpleNamespace(interaction=SimpleNamespace(selection=selection)),
        )
        service = MusicCommandService(runtime)
        selection.store(
            user="u1",
            channel="ch-1",
            area="area-1",
            kind="song",
            query="first",
            items=[{"id": "1", "name": "Song A", "artists": "Artist A", "platform": "netease", "url": "http://a.mp3"}],
        )

        # 1) _commit_song_request 拒绝提交时保留候选
        self.assertTrue(await service.handle_pick(1, "ch-1", "area-1", "u1"))
        self.assertIsNotNone(selection.get("u1", "ch-1", "area-1"))

        # 2) _commit_song_request 成功后即使回执 503，也已先消费候选
        with self.assertRaises(RuntimeError):
            await service.handle_pick(1, "ch-1", "area-1", "u1")
        self.assertIsNone(selection.get("u1", "ch-1", "area-1"))


if __name__ == "__main__":
    unittest.main()
