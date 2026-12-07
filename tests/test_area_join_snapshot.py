import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from oopz_sdk.exceptions import OopzApiError, OopzRateLimitError  # noqa: E402
from oopz_sdk.models import (  # noqa: E402
    AreaInfo,
    AreaMembersPage,
    AreaOperateLogEntry,
    ChannelGroupInfo,
    OperationResult,
)

from application.services.area_join_notifier import (  # noqa: E402
    OPERATE_LOG_MEMBER_OP_TYPES,
    AreaOperateLogCursor,
    _get_default_area_channel,
    _resolve_area_channel,
    _run_join_poll_loop,
    fetch_member_uid_snapshot,
    fetch_operate_log_changes,
    is_operate_log_permission_denied,
    parse_area_operate_log_changes,
)
from infrastructure.config.area_config import AreaConfig, AreaConfigRegistry  # noqa: E402
from infrastructure.oopz.sender_gateway import SenderGateway  # noqa: E402


def _members(start: int, count: int) -> list[dict]:
    return [{"uid": f"user-{index}"} for index in range(start, start + count)]


class FakeSender:
    """按 offset 返回预置成员分页的假 sender。"""

    def __init__(self, total_members: int, user_count: int | None = None):
        self.bot = SimpleNamespace(areas=self)
        self._total = total_members
        self._user_count = user_count if user_count is not None else total_members

    async def get_area_members(self, area: str, offset_start: int, offset_end: int, force: bool = False) -> AreaMembersPage:
        page = [
            {"uid": f"user-{index}"}
            for index in range(offset_start, min(offset_end + 1, self._total))
        ]
        return AreaMembersPage.from_api({"members": page, "totalCount": self._user_count})


class FetchMemberSnapshotTest(unittest.IsolatedAsyncioTestCase):
    async def test_small_area_returns_complete_snapshot(self) -> None:
        uids, rate_limited, truncated = await fetch_member_uid_snapshot(cast(SenderGateway, FakeSender(150)), "area-1")

        self.assertIsNotNone(uids)
        assert uids is not None
        self.assertEqual(len(uids), 150)
        self.assertFalse(rate_limited)
        self.assertFalse(truncated)

    async def test_stops_early_when_user_count_reached(self) -> None:
        sender = FakeSender(300)
        sender.bot.areas.get_area_members = AsyncMock(side_effect=FakeSender(300).get_area_members)

        uids, _, truncated = await fetch_member_uid_snapshot(cast(SenderGateway, sender), "area-1", member_fetch_max=5000)

        self.assertIsNotNone(uids)
        assert uids is not None
        self.assertEqual(len(uids), 300)
        self.assertFalse(truncated)
        # 300 人 = 3 页，userCount 命中后不应继续翻第 4 页。
        self.assertEqual(sender.bot.areas.get_area_members.call_count, 3)

    async def test_over_cap_area_is_marked_truncated(self) -> None:
        uids, rate_limited, truncated = await fetch_member_uid_snapshot(
            cast(SenderGateway, FakeSender(1200)), "area-1", member_fetch_max=1000
        )

        self.assertTrue(truncated, "超过翻页上限必须标记快照不完整")
        self.assertIsNotNone(uids)
        assert uids is not None
        self.assertEqual(len(uids), 1000)
        self.assertFalse(rate_limited)

    async def test_rate_limit_error_is_reported(self) -> None:
        sender = AsyncMock()
        sender.bot.areas.get_area_members = AsyncMock(side_effect=OopzRateLimitError('HTTP 429 too many requests'))

        uids, rate_limited, truncated = await fetch_member_uid_snapshot(sender, "area-1")

        self.assertIsNone(uids)
        self.assertTrue(rate_limited)
        self.assertFalse(truncated)

    async def test_generic_error_is_not_rate_limit(self) -> None:
        sender = AsyncMock()
        sender.bot.areas.get_area_members = AsyncMock(side_effect=OopzApiError('HTTP 500 boom'))

        uids, rate_limited, truncated = await fetch_member_uid_snapshot(sender, "area-1")

        self.assertIsNone(uids)
        self.assertFalse(rate_limited)
        self.assertFalse(truncated)


class AreaOperateLogChangeTest(unittest.IsolatedAsyncioTestCase):
    def test_parse_join_and_leave_logs(self) -> None:
        changes = parse_area_operate_log_changes(
            "area-1",
            [
                    AreaOperateLogEntry.from_api({"optUid": "user-1", "content": "加入域", "createTime": 100}),
                    AreaOperateLogEntry.from_api({"optUid": "user-1", "content": "退出域", "createTime": 110}),
                    AreaOperateLogEntry.from_api({"optUid": "user-2", "content": "移出域", "createTime": 120}),
                ],
        )

        self.assertEqual([c.action for c in changes], ["join", "leave"])
        self.assertEqual([c.uid for c in changes], ["user-1", "user-1"])
        self.assertEqual([c.create_time for c in changes], [100, 110])

    def test_cursor_skips_initial_logs_and_consumes_new_logs_once(self) -> None:
        cursor = AreaOperateLogCursor()
        first_batch = parse_area_operate_log_changes(
            "area-1",
            [AreaOperateLogEntry.from_api({"optUid": "user-1", "content": "加入域", "createTime": 100})],
        )

        self.assertEqual(cursor.consume("area-1", first_batch), [])
        self.assertEqual(cursor.consume("area-1", first_batch), [])

        second_batch = parse_area_operate_log_changes(
            "area-1",
            [
                    AreaOperateLogEntry.from_api({"optUid": "user-1", "content": "加入域", "createTime": 100}),
                    AreaOperateLogEntry.from_api({"optUid": "user-2", "content": "退出域", "createTime": 110}),
                ],
        )

        fresh = cursor.consume("area-1", second_batch)
        self.assertEqual(len(fresh), 1)
        self.assertEqual(fresh[0].uid, "user-2")
        self.assertEqual(fresh[0].action, "leave")

    async def test_fetch_operate_log_changes_uses_member_op_filters(self) -> None:
        sender = Mock()
        sender.bot.areas.get_area_operate_logs = AsyncMock(
            return_value=[AreaOperateLogEntry.from_api({"optUid": "user-1", "content": "加入域", "createTime": 100})]
        )

        changes, rate_limited, error = await fetch_operate_log_changes(sender, "area-1")

        self.assertFalse(rate_limited)
        self.assertEqual(error, "")
        self.assertIsNotNone(changes)
        assert changes is not None
        self.assertEqual(len(changes), 1)
        sender.bot.areas.get_area_operate_logs.assert_called_once_with(
            area="area-1",
            offset=0,
            op_types=OPERATE_LOG_MEMBER_OP_TYPES,
        )

    async def test_fetch_operate_log_changes_reports_permission_denied_error(self) -> None:
        sender = Mock()
        sender.bot.areas.get_area_operate_logs = AsyncMock(side_effect=OopzApiError('暂无进行此操作的权限'))

        changes, rate_limited, error = await fetch_operate_log_changes(sender, "area-1")

        self.assertIsNone(changes)
        self.assertFalse(rate_limited)
        self.assertTrue(is_operate_log_permission_denied(error))


class AreaOperateLogPollingTest(unittest.IsolatedAsyncioTestCase):
    async def test_auth_failures_switch_to_snapshot_in_configured_area(self) -> None:
        """缺少默认频道仍检测配置域；连续 401 后用成员快照发现新人。"""
        sender = Mock()
        sender.bot.areas.get_area_channels = AsyncMock(return_value=[ChannelGroupInfo.model_validate({
            "channels": [{"id": "text-channel", "type": "TEXT"}],
        })])
        sender.get_person_detail_full = AsyncMock(return_value={"name": "新人"})
        sender.send_message = AsyncMock()
        sender.edit_user_role = AsyncMock(return_value=OperationResult())
        registry = Mock()
        registry.get_all_area_ids.return_value = ["configured-area"]
        registry.get.return_value = AreaConfig("configured-area", auto_assign_role_id="42")
        stop_event = asyncio.Event()
        wait_count = 0

        async def wait_six_rounds(event: asyncio.Event, _seconds: float) -> None:
            nonlocal wait_count
            wait_count += 1
            if wait_count >= 6:
                event.set()

        with (
            patch("infrastructure.config.area_config.get_area_registry", return_value=registry),
            patch(
                "application.services.area_join_notifier.fetch_operate_log_changes",
                AsyncMock(return_value=(None, False, "HTTP 401")),
            ) as fetch_logs,
            patch(
                "application.services.area_join_notifier.fetch_member_uid_snapshot",
                AsyncMock(side_effect=[
                    ({"existing"}, False, False),
                    ({"existing", "new-user"}, False, False),
                ]),
            ) as fetch_snapshot,
            patch(
                "application.services.area_join_notifier._wait_or_stop",
                side_effect=wait_six_rounds,
            ),
        ):
            await _run_join_poll_loop(
                sender,
                "welcome {name}",
                2,
                "bot-uid",
                event_source="operate_logs",
                stop_event=stop_event,
            )

        self.assertEqual(fetch_logs.await_count, 5)
        fetch_logs.assert_awaited_with(sender, "configured-area")
        self.assertEqual(fetch_snapshot.await_count, 2)
        fetch_snapshot.assert_awaited_with(sender, "configured-area", 5000)
        sender.bot.areas.get_area_channels.assert_awaited_with("configured-area")
        sender.send_message.assert_awaited_once()
        self.assertEqual(sender.send_message.await_args.kwargs["area"], "configured-area")
        sender.edit_user_role.assert_awaited_once_with(
            "new-user", 42, add=True, area="configured-area",
        )

    async def test_operate_log_recovers_after_permission_granted_when_snapshot_truncated(self) -> None:
        sender = Mock()
        sender.bot.areas.get_area_channels = AsyncMock(return_value=[ChannelGroupInfo.model_validate({
            "channels": [{"id": "text-channel", "type": "TEXT"}],
        })])
        sender.get_person_detail_full = AsyncMock(return_value={"name": "新人"})
        sender.send_message = AsyncMock()
        sender.edit_user_role = AsyncMock(return_value=OperationResult())
        registry = Mock()
        registry.get_all_area_ids.return_value = ["big-area"]
        registry.get.return_value = AreaConfig("big-area", auto_assign_role_id="42")
        stop_event = asyncio.Event()
        wait_count = 0

        async def wait_three_rounds(event: asyncio.Event, _seconds: float) -> None:
            nonlocal wait_count
            wait_count += 1
            if wait_count >= 3:
                event.set()

        baseline = parse_area_operate_log_changes(
            "big-area",
            [AreaOperateLogEntry.from_api({"optUid": "old-user", "content": "加入域", "createTime": 100})],
        )
        with_new = parse_area_operate_log_changes(
            "big-area",
            [
                AreaOperateLogEntry.from_api({"optUid": "old-user", "content": "加入域", "createTime": 100}),
                AreaOperateLogEntry.from_api({"optUid": "fresh-user", "content": "加入域", "createTime": 200}),
            ],
        )

        with (
            patch("infrastructure.config.area_config.get_area_registry", return_value=registry),
            patch("application.services.area_join_notifier.OPERATE_LOG_REPROBE_SECONDS", 0.0),
            patch(
                "application.services.area_join_notifier.fetch_operate_log_changes",
                AsyncMock(side_effect=[
                    (None, 0, OopzApiError("暂无进行此操作的权限")),
                    (baseline, 0, ""),
                    (with_new, 0, ""),
                ]),
            ),
            patch(
                "application.services.area_join_notifier.fetch_member_uid_snapshot",
                AsyncMock(return_value=({"u1"}, 0, True)),
            ),
            patch("application.services.area_join_notifier._wait_or_stop", side_effect=wait_three_rounds),
        ):
            await _run_join_poll_loop(
                sender,
                "welcome {name}",
                2,
                "bot-uid",
                member_fetch_max=200,
                event_source="operate_logs",
                stop_event=stop_event,
            )

        sender.send_message.assert_awaited_once()
        sender.edit_user_role.assert_awaited_once_with("fresh-user", 42, add=True, area="big-area")

    async def test_permission_fallback_assigns_role_without_text_channel(self) -> None:
        sender = Mock()
        sender.bot.areas.get_area_channels = AsyncMock(return_value=[])
        sender.bot.areas.get_area_operate_logs = AsyncMock(side_effect=OopzApiError('暂无进行此操作的权限'))
        sender.bot.areas.get_area_members = AsyncMock(side_effect=[
            AreaMembersPage.from_api({"members": [{"uid": "existing"}]}),
            AreaMembersPage.from_api({"members": [{"uid": "existing"}, {"uid": "new-user"}]}),
            AreaMembersPage.from_api({"members": [{"uid": "existing"}, {"uid": "new-user"}]}),
        ])
        sender.edit_user_role = AsyncMock(return_value=OperationResult())
        sender.send_message = AsyncMock()
        registry = Mock()
        registry.get_all_area_ids.return_value = ["area-1"]
        registry.get.return_value = AreaConfig("area-1", auto_assign_role_id="42")
        changes = AsyncMock()
        stop_event = asyncio.Event()
        rounds = 0

        async def wait_three_rounds(event, _seconds):
            nonlocal rounds
            rounds += 1
            if rounds >= 3:
                event.set()

        with (
            patch("infrastructure.config.area_config.get_area_registry", return_value=registry),
            patch("application.services.area_join_notifier._wait_or_stop", side_effect=wait_three_rounds),
        ):
            await _run_join_poll_loop(
                sender, "欢迎 {name}", 5, "bot-uid",
                on_member_change=changes, stop_event=stop_event,
            )

        sender.bot.areas.get_area_operate_logs.assert_awaited_once()
        self.assertEqual(sender.bot.areas.get_area_members.await_count, 3)
        sender.edit_user_role.assert_awaited_once_with("new-user", 42, add=True, area="area-1")
        changes.assert_awaited_once_with("join", "area-1", "new-user")
        sender.send_message.assert_not_awaited()

    async def test_brief_auth_failure_recovers_without_switching_source(self) -> None:
        sender = Mock()
        sender.bot.areas.get_area_members = AsyncMock()
        sender.bot.areas.get_area_operate_logs = AsyncMock(side_effect=[
            OopzApiError('HTTP 401'), [],
            [AreaOperateLogEntry.from_api({"optUid": "new-user", "content": "加入域", "createTime": 100})]
        ])
        sender.get_person_detail_full = AsyncMock(return_value={"name": "新人"})
        sender.send_message = AsyncMock(side_effect=RuntimeError("send failed"))
        sender.edit_user_role = AsyncMock(return_value=OperationResult())
        registry = Mock()
        registry.get_all_area_ids.return_value = ["area-1"]
        registry.get.return_value = AreaConfig(
            "area-1", default_channel="text", auto_assign_role_id="42",
        )
        stop_event = asyncio.Event()
        rounds = 0

        async def wait_three_rounds(event, _seconds):
            nonlocal rounds
            rounds += 1
            if rounds >= 3:
                event.set()

        with (
            patch("infrastructure.config.area_config.get_area_registry", return_value=registry),
            patch("application.services.area_join_notifier._wait_or_stop", side_effect=wait_three_rounds),
        ):
            await _run_join_poll_loop(sender, "欢迎 {name}", 5, "bot", stop_event=stop_event)

        sender.bot.areas.get_area_members.assert_not_awaited()
        sender.edit_user_role.assert_awaited_once_with("new-user", 42, add=True, area="area-1")
        sender.send_message.assert_awaited_once()


class AreaChannelResolutionTest(unittest.IsolatedAsyncioTestCase):
    async def test_other_area_does_not_inherit_global_channel(self) -> None:
        with patch.object(AreaConfigRegistry, "_load"):
            registry = AreaConfigRegistry()
        registry._global_default_area = "global-area"
        registry._global_default_channel = "global-channel"
        sender = Mock()
        sender.bot.areas.get_area_channels = AsyncMock(return_value=[ChannelGroupInfo.model_validate({"channels": [
            {"id": "voice", "type": "VOICE"}, {"id": "audio", "type": "AUDIO"},
            {"id": "target-text", "type": "TEXT"},
        ]})])
        with patch("infrastructure.config.area_config.get_area_registry", return_value=registry):
            channel = await _resolve_area_channel(sender, "target-area")
        self.assertEqual(channel, "target-text")
        sender.bot.areas.get_area_channels.assert_awaited_once_with("target-area")

    async def test_explicit_default_area_is_preserved_without_default_channel(self) -> None:
        sender = Mock()
        sender.bot.areas.get_joined_areas = AsyncMock(return_value=[AreaInfo.model_validate({"id": "wrong-area"})])
        sender.bot.areas.get_area_channels = AsyncMock(return_value=[ChannelGroupInfo.model_validate({"channels": [
            {"id": "audio", "type": "AUDIO"},
            {"id": "text", "type": "TEXT"},
        ]})])
        with (
            patch("application.services.area_join_notifier.OOPZ_CONFIG", {"default_area": "target-area"}),
            patch("application.services.area_join_notifier._area_channel_cache", {
                "area": "wrong-area", "channel": "wrong-channel", "ts": float("inf"),
            }),
        ):
            area, channel = await _get_default_area_channel(sender, quiet=True)
        self.assertEqual((area, channel), ("target-area", "text"))
        sender.bot.areas.get_joined_areas.assert_not_awaited()

    async def test_automatic_area_with_only_non_text_channels_has_no_notification_channel(self) -> None:
        sender = Mock()
        sender.bot.areas.get_joined_areas = AsyncMock(return_value=[AreaInfo.model_validate({"id": "area"})])
        sender.bot.areas.get_area_channels = AsyncMock(return_value=[ChannelGroupInfo.model_validate({"channels": [
            {"id": "voice", "type": "VOICE"},
            {"id": "audio", "type": "AUDIO"},
            {"id": "article", "type": "ARTICLE"},
        ]})])
        with (
            patch("application.services.area_join_notifier.OOPZ_CONFIG", {}),
            patch("application.services.area_join_notifier._read_area_channel_cache", return_value=None),
            patch("application.services.area_join_notifier._store_area_channel_cache") as store,
        ):
            result = await _get_default_area_channel(sender)
        self.assertEqual(result, ("area", ""))
        store.assert_not_called()

    async def test_resolve_area_channel_only_selects_explicit_text_channels(self) -> None:
        with patch.object(AreaConfigRegistry, "_load"):
            registry = AreaConfigRegistry()
        registry._global_default_area = ""
        registry._global_default_channel = ""
        sender = Mock()
        sender.bot.areas.get_area_channels = AsyncMock(return_value=[ChannelGroupInfo.model_validate({"channels": [
            {"id": "article", "type": "ARTICLE"},
            {"id": "stage", "type": "STAGE"},
            {"id": "text-1", "type": "TEXT"},
        ]})])
        with patch("infrastructure.config.area_config.get_area_registry", return_value=registry):
            channel = await _resolve_area_channel(sender, "target-area")
        self.assertEqual(channel, "text-1")

    async def test_default_area_stays_in_target_list_after_saving_other_area_config(self) -> None:
        from application.services.area_join_notifier import make_ws_handler

        with patch.object(AreaConfigRegistry, "_load"):
            registry = AreaConfigRegistry()
        registry._global_default_area = "area-A"
        registry._global_default_channel = "ch-A"

        self.assertEqual(registry.get_all_area_ids(), ["area-A"])

        # 只给 B 保存一条独立配置，全局默认域 A 仍必须保留在目标域列表中且去重
        registry.update_config("area-B", {"plugins_disabled": ["stats"]})
        ids = registry.get_all_area_ids()
        self.assertEqual(set(ids), {"area-A", "area-B"})
        self.assertEqual(len(ids), 2)

        # 再给 A 本身保存配置，不能出现重复
        registry.update_config("area-A", {"name": "默认域"})
        self.assertEqual(len(registry.get_all_area_ids()), 2)

        # 验证移除 A 独立配置后，WebSocket 成员通知依然放行全局默认域 A
        registry.remove_config("area-A")
        sender = Mock()
        sender.bot.config.person_uid = "bot-uid"
        sender.send_message = AsyncMock()
        with (
            patch("infrastructure.config.area_config.get_area_registry", return_value=registry),
            patch("application.services.area_join_notifier._parse_member_event", return_value=("join", "area-A", "user-1")),
            patch("application.services.area_join_notifier._resolve_area_channel", AsyncMock(return_value="ch-A")),
            patch("application.services.area_join_notifier._resolve_display_name", AsyncMock(return_value="新人")),
        ):
            handler = make_ws_handler(sender, "欢迎 {name}", "{name} 离开")
            await handler(0, {})
        sender.send_message.assert_awaited_once()
        assert sender.send_message.await_args is not None
        self.assertEqual(sender.send_message.await_args.kwargs["area"], "area-A")


if __name__ == "__main__":
    unittest.main()
