"""退域通知的模板继承、成员快照和昵称降级回归测试。"""

import asyncio
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from oopz_sdk.exceptions import OopzRateLimitError  # noqa: E402
from oopz_sdk.models import AreaMembersPage, AreaOperateLogEntry  # noqa: E402

from bot.area_join_notifier import (  # noqa: E402
    _RecentMemberEventDeduper,
    _resolve_display_name,
    _run_join_poll_loop,
    make_ws_handler,
)
from core.area_config import AreaConfig, AreaConfigRegistry  # noqa: E402


class LeaveNotificationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patches = ExitStack()
        self.addCleanup(patches.close)
        with patch.object(AreaConfigRegistry, "_load"):
            self.registry = AreaConfigRegistry()
        self.registry.update_config("area-1", {"default_channel": "text-1"})
        patches.enter_context(patch("core.area_config.get_area_registry", return_value=self.registry))
        self.resolver = Mock()
        self.resolver.user_cached.return_value = "小明"
        self.resolver.ensure_users = AsyncMock(return_value={"u1": "小明"})
        self.resolver.user.return_value = "小明"
        patches.enter_context(patch("oopz.name_resolver.get_resolver", return_value=self.resolver))
        self.sender = Mock()
        self.sender.send_message = AsyncMock()
        self.sender.bot.areas.get_area_members = AsyncMock(side_effect=[
            AreaMembersPage.from_api({"members": [{"uid": "bot"}, {"uid": "u1"}]}),
            AreaMembersPage.from_api({"members": [{"uid": "bot"}]}),
            AreaMembersPage.from_api({"members": [{"uid": "bot"}]}),
        ])
        self.changed = AsyncMock()

    async def run_poll(self, template="再见 {name}（{uid}）", *, rounds=3, source="member_snapshot"):
        stop = asyncio.Event()
        completed = 0

        async def next_round(event, _seconds):
            nonlocal completed
            completed += 1
            if completed >= rounds:
                event.set()

        with patch("bot.area_join_notifier._wait_or_stop", side_effect=next_round):
            await _run_join_poll_loop(
                self.sender, "欢迎 {name}", 5, "bot",
                message_template_leave=template,
                on_member_change=self.changed,
                event_source=source,
                stop_event=stop,
            )

    async def test_join_templates_use_global_default_and_explicit_area_override(self):
        for configured, expected in (("", "欢迎 小明"), ("本域欢迎 {uid}", "本域欢迎 u1")):
            with self.subTest(configured=configured):
                self.registry.update_config("area-1", {
                    "default_channel": "text-1", "welcome_message": configured,
                })
                self.sender.send_message.reset_mock()
                self.sender.bot.areas.get_area_members.side_effect = [
                    AreaMembersPage.from_api({"members": [{"uid": "bot"}]}),
                    AreaMembersPage.from_api({"members": [{"uid": "bot"}, {"uid": "u1"}]}),
                ]
                await self.run_poll(rounds=2)
                handler = make_ws_handler(self.sender, "欢迎 {name}", "")
                await handler(99, {"body": {"area": "area-1", "person": "u1", "action": "join"}})
                messages = [call.args[0] for call in self.sender.send_message.await_args_list]
                self.assertEqual(len(messages), 2)
                for text in messages:
                    self.assertEqual(text.split("\n", 1)[1], expected)

    async def test_ws_handler_follows_global_channel_changes_without_restart(self):
        self.registry.update_config("area-1", {"name": "A"})
        handler = make_ws_handler(self.sender, "欢迎 {name}", "再见 {name}")
        for channel in ("old", "new"):
            self.registry.sync_global_defaults(oopz={
                "default_area": "area-1", "default_channel": channel,
            })
            await handler(99, {"body": {"area": "area-1", "person": "u1", "action": "leave"}})
        self.assertEqual(
            [call.kwargs["channel"] for call in self.sender.send_message.await_args_list],
            ["old", "new"],
        )

    async def test_snapshot_leave_uses_global_template_and_cached_name_once(self):
        await self.run_poll()
        self.sender.send_message.assert_awaited_once_with(
            "再见 小明（u1）", area="area-1", channel="text-1", auto_recall=False,
        )
        self.changed.assert_awaited_once_with("leave", "area-1", "u1")

    async def test_empty_global_template_suppresses_message_but_keeps_callback(self):
        await self.run_poll(template="")
        self.sender.send_message.assert_not_awaited()
        self.changed.assert_awaited_once_with("leave", "area-1", "u1")

    async def test_area_template_overrides_global(self):
        self.registry.update_config("area-1", {
            "default_channel": "text-1", "leave_message": "{name} 离开了本域",
        })
        await self.run_poll()
        self.assertEqual(self.sender.send_message.await_args.args[0], "小明 离开了本域")

    async def test_failed_snapshot_does_not_report_everyone_leaving(self):
        self.sender.bot.areas.get_area_members.side_effect = [
            AreaMembersPage.from_api({"members": [{"uid": "bot"}, {"uid": "u1"}]}),
            OopzRateLimitError('HTTP 429'),
            AreaMembersPage.from_api({"members": [{"uid": "bot"}, {"uid": "u1"}]}),
            AreaMembersPage.from_api({"members": [{"uid": "bot"}]}),
        ]
        await self.run_poll(rounds=4)
        self.sender.send_message.assert_awaited_once()
        self.changed.assert_awaited_once_with("leave", "area-1", "u1")

    async def test_incomplete_snapshot_is_not_used_as_leave_baseline(self):
        with patch("bot.area_join_notifier.fetch_member_uid_snapshot", AsyncMock(side_effect=[
            ({"bot", "u1"}, False, False),
            ({"bot"}, False, True),
            ({"bot", "u1"}, False, False),
        ])):
            await self.run_poll()
        self.sender.send_message.assert_not_awaited()
        self.changed.assert_not_awaited()

    async def test_send_failure_does_not_lose_member_callback(self):
        self.sender.send_message.side_effect = RuntimeError("send failed")
        await self.run_poll()
        self.changed.assert_awaited_once_with("leave", "area-1", "u1")

    async def test_operate_logs_skip_history_and_repeated_leave(self):
        old = AreaOperateLogEntry.from_api({"optUid": "old-user", "content": "退出域", "createTime": 10})
        fresh = AreaOperateLogEntry.from_api({"optUid": "u1", "content": "退出域", "createTime": 20})
        self.sender.bot.areas.get_area_operate_logs = AsyncMock(side_effect=[
            [old], [fresh, old], [fresh, old],
        ])
        await self.run_poll(source="operate_logs")
        self.sender.send_message.assert_awaited_once()
        self.changed.assert_awaited_once_with("leave", "area-1", "u1")

    async def test_ws_leave_obeys_template_and_ignores_voice_leave(self):
        handler = make_ws_handler(self.sender, "欢迎 {name}", "再见 {name}")
        await handler(19, {"body": {"area": "area-1", "person": "u1", "action": "leave"}})
        self.sender.send_message.assert_not_awaited()
        await handler(99, {"body": {"area": "area-1", "person": "u1", "action": "leave"}})
        self.sender.send_message.assert_awaited_once_with(
            "再见 小明", area="area-1", channel="text-1", auto_recall=False,
        )

    async def test_ws_empty_template_sends_no_message(self):
        handler = make_ws_handler(self.sender, "欢迎 {name}", "")
        await handler(99, {"body": {"area": "area-1", "person": "u1", "action": "leave"}})
        self.sender.send_message.assert_not_awaited()

    async def test_quick_rejoin_assigns_role_again_without_replaying_polled_events(self):
        deduper = _RecentMemberEventDeduper()
        self.sender.edit_user_role = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        handler = make_ws_handler(
            self.sender, "欢迎", "再见", auto_role_id="9",
            on_member_change=self.changed, deduper=deduper,
        )
        for action in ("join", "join", "leave", "join"):
            await handler(99, {"body": {"area": "area-1", "person": "u1", "action": action}})
        self.assertEqual([call.args[0] for call in self.changed.await_args_list], ["join", "leave", "join"])
        self.assertEqual(self.sender.edit_user_role.await_count, 2)
        for action in ("join", "leave", "join"):
            self.assertFalse(deduper.claim(action, "area-1", "u1"))

    async def test_ws_join_and_leave_assign_role_forward_callback_and_tolerate_braces(self):
        self.sender.edit_user_role = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        handler = make_ws_handler(
            self.sender,
            "欢迎 {name} 加入 {公会}!",
            "{name} 离开了 {公会}",
            auto_role_id="9",
            on_member_change=self.changed,
        )
        await handler(99, {"body": {"area": "area-1", "person": "u1", "action": "join"}})
        self.sender.edit_user_role.assert_awaited_once_with("u1", 9, add=True, area="area-1")
        self.changed.assert_awaited_once_with("join", "area-1", "u1")
        self.assertIn("欢迎 小明 加入 {公会}!", self.sender.send_message.await_args.args[0])

        self.changed.reset_mock()
        self.sender.send_message.reset_mock()
        await handler(99, {"body": {"area": "area-1", "person": "u1", "action": "leave"}})
        self.changed.assert_awaited_once_with("leave", "area-1", "u1")
        self.sender.send_message.assert_awaited_once_with(
            "小明 离开了 {公会}", area="area-1", channel="text-1", auto_recall=False,
        )

    async def test_name_lookup_uses_sdk_backed_resolver(self):
        self.resolver.ensure_users.return_value = {"u1": "查询到的昵称"}
        self.assertEqual(await _resolve_display_name(self.sender, "u1"), "查询到的昵称")
        self.resolver.ensure_users.assert_awaited_once_with(["u1"])

    async def test_name_lookup_failure_keeps_event_name(self):
        self.resolver.ensure_users.side_effect = RuntimeError("unavailable")
        self.assertEqual(await _resolve_display_name(self.sender, "u1", "事件名称"), "事件名称")

    def test_unconfigured_area_does_not_override_global_leave_template(self):
        self.assertEqual(self.registry.get("unconfigured").leave_message, "")
        for value in ({}, {"leave_message": ""}, {"leave_message": None}, {"leave_message": "  "}):
            with self.subTest(value=value):
                cfg = AreaConfig.from_dict("area-1", value)
                self.assertEqual(cfg.leave_message, "")
                self.assertEqual(AreaConfigRegistry.config_to_dict(cfg)["leave_message"], "")


if __name__ == "__main__":
    unittest.main()
