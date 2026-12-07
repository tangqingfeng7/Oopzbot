import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

try:
    from fastapi.testclient import TestClient

    _TESTCLIENT_ERROR = None
except Exception as exc:  # pragma: no cover - 依赖缺失时跳过
    TestClient = None
    _TESTCLIENT_ERROR = exc


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from oopz_sdk import OopzBot  # noqa: E402
from oopz_sdk.models import Message  # noqa: E402
from oopz_sdk.testing.factories import make_config  # noqa: E402

from application.lifecycle.oopz_session import OopzSession  # noqa: E402
from application.services.area_invite_inbox import (  # noqa: E402
    capture_private_area_invites,
    extract_area_invite_codes,
)
from infrastructure.oopz.sender_gateway import SenderGateway  # noqa: E402
from infrastructure.storage import database  # noqa: E402
from infrastructure.storage.database import AreaInviteRequestDB, init_database  # noqa: E402

INVITE_DETAIL = {
    "status": "INVITE_NORMAL",
    "area": "area-1",
    "areaName": "测试域",
    "areaAvatar": "https://cdn.example/avatar.webp",
    "banner": "https://cdn.example/banner.webp",
    "channel": "channel-1",
    "channelName": "主页",
    "channelType": "TEXT",
    "isAreaInvite": True,
}

PENDING_ROW = {
    "code": "kz0nlt",
    "sender_id": "user-1",
    "sender_name": "邀请人",
    "message_id": "message-1",
    "message_timestamp": "1770000000000",
    "invite_status": "INVITE_NORMAL",
    "area_id": "area-1",
    "area_name": "测试域",
    "area_avatar": "https://cdn.example/avatar.webp",
    "banner": "https://cdn.example/banner.webp",
    "channel_id": "channel-1",
    "channel_name": "主页",
    "channel_type": "TEXT",
    "is_area_invite": 1,
    "state": "pending",
    "received_at": "2026-08-25 20:00:00",
}


class AreaInviteCodeTest(unittest.TestCase):
    def test_extracts_all_links_from_private_message_text(self) -> None:
        self.assertEqual(
            extract_area_invite_codes(
                "邀请一 https://oopz.cn/i/kz0nlt 邀请二 "
                "https://www.oopz.vip/s/Ab_12-3?from=chat"
            ),
            ["kz0nlt", "Ab_12-3"],
        )

    def test_auto_capture_requires_oopz_invite_url_not_bare_code(self) -> None:
        for value in ("kz0nlt", "https://example.com/i/kz0nlt", "https://oopz.cn/user/kz0nlt"):
            with self.subTest(value=value):
                self.assertEqual(extract_area_invite_codes(value), [])


class AreaInviteSdkTest(unittest.IsolatedAsyncioTestCase):
    async def test_invite_detail_uses_public_code_detail_endpoint(self) -> None:
        request = AsyncMock(return_value=INVITE_DETAIL)
        gateway = SenderGateway(OopzBot(make_config()))
        self.addAsyncCleanup(gateway.bot.stop)
        gateway.bot.rest.transport.request_data = request

        detail = await gateway.get_area_invite_detail(" kz0nlt ")

        self.assertEqual(detail["area"], "area-1")
        self.assertEqual(detail["areaName"], "测试域")
        self.assertTrue(detail["isAreaInvite"])
        request.assert_awaited_once_with(
            "GET",
            "/invite/v1/codeDetail",
            params={"code": "kz0nlt"},
        )


class PrivateInviteCaptureTest(unittest.IsolatedAsyncioTestCase):
    async def test_private_message_is_resolved_and_saved_without_joining(self) -> None:
        sender = SimpleNamespace(get_area_invite_detail=AsyncMock(return_value=INVITE_DETAIL), bot=SimpleNamespace(areas=SimpleNamespace(enter_area=AsyncMock())))
        resolver = SimpleNamespace(
            ensure_users=AsyncMock(return_value={"user-1": "邀请人"}),
            user_cached=Mock(return_value="邀请人"),
        )
        message = {
            "content": "来我的域 https://oopz.cn/i/kz0nlt",
            "person": "user-1",
            "messageId": "message-1",
            "timestamp": "1770000000000",
        }

        with (
            patch("application.services.area_invite_inbox.get_resolver", return_value=resolver),
            patch.object(AreaInviteRequestDB, "upsert_pending", new=AsyncMock()) as save,
        ):
            captured = await capture_private_area_invites(sender, message)

        self.assertEqual(captured, 1)
        sender.get_area_invite_detail.assert_awaited_once_with("kz0nlt")
        sender.bot.areas.enter_area.assert_not_awaited()
        assert save.await_args is not None
        self.assertEqual(save.await_args.kwargs["sender_id"], "user-1")
        self.assertEqual(save.await_args.kwargs["detail"]["area"], "area-1")

    async def test_message_without_invite_does_not_call_oopz_api(self) -> None:
        sender = SimpleNamespace(get_area_invite_detail=AsyncMock())
        captured = await capture_private_area_invites(sender, {"content": "普通私信"})
        self.assertEqual(captured, 0)
        sender.get_area_invite_detail.assert_not_awaited()

    async def test_gateway_has_a_separate_private_message_callback(self) -> None:
        callback = AsyncMock()
        gateway = OopzSession(on_private_message=callback)
        message = Message.from_api({"content": "https://oopz.cn/i/kz0nlt", "messageId": "invite", "person": "user"})
        await gateway._handle_sdk_private_message(message, None)
        assert callback.await_args is not None
        payload = callback.await_args.args[0]
        self.assertEqual(payload["content"], "https://oopz.cn/i/kz0nlt")
        self.assertEqual(payload["messageId"], "invite")
        self.assertEqual(payload["person"], "user")

    async def test_public_message_callback_preserves_platform_field_names(self) -> None:
        callback = AsyncMock()
        gateway = OopzSession(on_chat_message=callback)
        await gateway._handle_sdk_message(Message.from_api({
            "area": "area", "channel": "channel", "content": "消息", "messageId": "message",
            "person": "user", "timestamp": "123", "mentionList": [{"person": "bot", "isBot": True}],
        }), None)
        assert callback.await_args is not None
        payload = callback.await_args.args[0]
        self.assertEqual(payload["messageId"], "message")
        self.assertEqual(payload["person"], "user")
        self.assertEqual(payload["mentionList"][0]["person"], "bot")
        self.assertTrue(payload["mentionList"][0]["isBot"])

    def test_gateway_registers_private_message_event(self) -> None:
        gateway = OopzSession(on_private_message=AsyncMock())
        bot = Mock()
        with (
            patch("application.lifecycle.oopz_session.OopzBot", return_value=bot),
            patch("application.lifecycle.oopz_session.install_project_transports"),
        ):
            gateway._create_bot(Mock(), None, None)
        bot.on_private_message.assert_called_once_with(gateway._handle_sdk_private_message)


class AreaInvitePersistenceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._db_patch = patch.object(
            database,
            "DB_PATH",
            os.path.join(self._tmpdir.name, "test_cache.db"),
        )
        self._db_patch.start()
        await init_database()

    async def asyncTearDown(self) -> None:
        await database.close_database()
        self._db_patch.stop()
        self._tmpdir.cleanup()

    async def test_pending_invite_survives_reads_and_can_be_processed(self) -> None:
        await AreaInviteRequestDB.upsert_pending(
            code="kz0nlt",
            sender_id="user-1",
            sender_name="邀请人",
            message_id="message-1",
            message_timestamp="1770000000000",
            detail=INVITE_DETAIL,
        )

        pending = await AreaInviteRequestDB.list_pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["area_name"], "测试域")
        self.assertTrue(await AreaInviteRequestDB.mark_processed("kz0nlt", "accepted"))
        self.assertEqual(await AreaInviteRequestDB.list_pending(), [])

    async def test_unverified_invite_captured_on_timeout_and_resolved_on_list_and_expiry_persisted(self) -> None:
        from application.services.area_invite_inbox import UNVERIFIED_INVITE_STATUS

        sender = SimpleNamespace(
            get_area_invite_detail=AsyncMock(side_effect=TimeoutError("codeDetail timeout")),
            bot=SimpleNamespace(areas=SimpleNamespace(get_joined_areas=AsyncMock(return_value=[]))),
        )
        resolver = SimpleNamespace(
            ensure_users=AsyncMock(return_value={"user-1": "邀请人"}),
            user_cached=Mock(return_value="邀请人"),
        )
        with patch("application.services.area_invite_inbox.get_resolver", return_value=resolver):
            captured = await capture_private_area_invites(
                sender,
                {
                    "content": "https://oopz.cn/i/kz0nlt",
                    "person": "user-1",
                    "messageId": "m-1",
                    "timestamp": "1770000000000",
                },
            )
        self.assertEqual(captured, 1)
        rows = await AreaInviteRequestDB.list_pending()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["invite_status"], UNVERIFIED_INVITE_STATUS)

        # 详情接口恢复后，更新待核验记录并持久化失效状态
        self.assertTrue(await AreaInviteRequestDB.update_pending_detail("kz0nlt", INVITE_DETAIL))
        refreshed = await AreaInviteRequestDB.get_pending("kz0nlt")
        assert refreshed is not None
        self.assertEqual(refreshed["invite_status"], "INVITE_NORMAL")
        self.assertEqual(refreshed["area_id"], "area-1")

        self.assertTrue(
            await AreaInviteRequestDB.update_pending_detail(
                "kz0nlt", {**INVITE_DETAIL, "status": "INVITE_EXPIRED"}
            )
        )
        expired = await AreaInviteRequestDB.get_pending("kz0nlt")
        assert expired is not None
        self.assertEqual(expired["invite_status"], "INVITE_EXPIRED")


class AdminAreaInviteApiTest(unittest.TestCase):
    def setUp(self) -> None:
        if TestClient is None:
            self.skipTest(f"缺少 TestClient 依赖: {_TESTCLIENT_ERROR}")
        import interfaces.web.web_player as web_player

        self.web_player = web_player
        import interfaces.web.web_rate_limit as web_rate_limit

        web_rate_limit.reset_all()
        self.client = TestClient(web_player.app, client=("127.0.0.1", 50001))

    def _request(self, sender, method: str, path: str, payload: dict | None = None):
        import interfaces.web.admin.shared._runtime as runtime

        with (
            patch.object(self.web_player.cfg, "admin_enabled", return_value=True),
            patch.object(self.web_player, "is_admin_authorized", AsyncMock(return_value=True)),
            patch.object(runtime, "_get_sender", return_value=sender),
        ):
            return self.client.request(method, path, json=payload)

    def test_list_returns_only_stored_private_invites(self) -> None:
        sender = SimpleNamespace(bot=SimpleNamespace(areas=SimpleNamespace(get_joined_areas=AsyncMock(return_value=[]))))
        with patch.object(
            AreaInviteRequestDB,
            "list_pending",
            new=AsyncMock(return_value=[PENDING_ROW]),
        ):
            response = self._request(sender, "GET", "/admin/api/area-invites")

        self.assertEqual(response.status_code, 200)
        invite = response.json()["invites"][0]
        self.assertEqual(invite["senderName"], "邀请人")
        self.assertEqual(invite["area"], "area-1")
        self.assertTrue(invite["canAccept"])

    def test_accept_requires_a_stored_pending_private_invite(self) -> None:
        sender = SimpleNamespace(get_area_invite_detail=AsyncMock(), bot=SimpleNamespace(areas=SimpleNamespace(get_joined_areas=AsyncMock(return_value=[]), enter_area=AsyncMock())))
        with patch.object(
            AreaInviteRequestDB,
            "get_pending",
            new=AsyncMock(return_value=None),
        ):
            response = self._request(
                sender,
                "POST",
                "/admin/api/area-invites/accept",
                {"code": "kz0nlt"},
            )

        self.assertEqual(response.status_code, 404)
        sender.get_area_invite_detail.assert_not_awaited()
        sender.bot.areas.enter_area.assert_not_awaited()

    def test_accept_reresolves_and_joins_server_supplied_area(self) -> None:
        sender = SimpleNamespace(get_area_invite_detail=AsyncMock(return_value=INVITE_DETAIL), bot=SimpleNamespace(areas=SimpleNamespace(get_joined_areas=AsyncMock(return_value=[]), enter_area=AsyncMock(return_value=SimpleNamespace(ok=True, message='')))))
        import interfaces.web.admin.members._members as member_routes

        with (
            patch.object(
                AreaInviteRequestDB,
                "get_pending",
                new=AsyncMock(return_value=PENDING_ROW),
            ),
            patch.object(
                AreaInviteRequestDB,
                "mark_processed",
                new=AsyncMock(return_value=True),
            ) as mark_processed,
            patch.object(member_routes._areas_cache, "invalidate") as invalidate,
        ):
            response = self._request(
                sender,
                "POST",
                "/admin/api/area-invites/accept",
                {"code": "kz0nlt", "area": "tampered-area"},
            )

        self.assertEqual(response.status_code, 200)
        sender.bot.areas.enter_area.assert_awaited_once_with(area="area-1", recover=False)
        mark_processed.assert_awaited_once_with("kz0nlt", "accepted")
        invalidate.assert_called_once_with("all")

    def test_reject_removes_pending_invite_without_joining(self) -> None:
        sender = SimpleNamespace(bot=SimpleNamespace(areas=SimpleNamespace(enter_area=AsyncMock())))
        with patch.object(
            AreaInviteRequestDB,
            "mark_processed",
            new=AsyncMock(return_value=True),
        ) as mark_processed:
            response = self._request(
                sender,
                "POST",
                "/admin/api/area-invites/reject",
                {"code": "kz0nlt"},
            )

        self.assertEqual(response.status_code, 200)
        mark_processed.assert_awaited_once_with("kz0nlt", "rejected")
        sender.bot.areas.enter_area.assert_not_awaited()

    def test_list_rechecks_unverified_and_accept_persists_expired_status(self) -> None:
        from application.services.area_invite_inbox import UNVERIFIED_INVITE_STATUS

        unverified_row = {
            **PENDING_ROW,
            "invite_status": UNVERIFIED_INVITE_STATUS,
            "area_id": "",
            "area_name": "",
            "is_area_invite": 0,
        }
        sender = SimpleNamespace(
            get_area_invite_detail=AsyncMock(
                side_effect=[
                    INVITE_DETAIL,
                    {**INVITE_DETAIL, "status": "INVITE_EXPIRED"},
                ]
            ),
            bot=SimpleNamespace(
                areas=SimpleNamespace(
                    get_joined_areas=AsyncMock(return_value=[]),
                    enter_area=AsyncMock(),
                )
            ),
        )
        with (
            patch.object(AreaInviteRequestDB, "list_pending", new=AsyncMock(return_value=[unverified_row])),
            patch.object(AreaInviteRequestDB, "update_pending_detail", new=AsyncMock(return_value=True)) as update_detail,
        ):
            list_resp = self._request(sender, "GET", "/admin/api/area-invites")

        self.assertEqual(list_resp.status_code, 200)
        item = list_resp.json()["invites"][0]
        self.assertTrue(item["canAccept"])
        self.assertEqual(item["area"], "area-1")
        update_detail.assert_awaited_once()

        with (
            patch.object(AreaInviteRequestDB, "get_pending", new=AsyncMock(return_value=PENDING_ROW)),
            patch.object(AreaInviteRequestDB, "update_pending_detail", new=AsyncMock(return_value=True)) as update_expired,
        ):
            accept_resp = self._request(sender, "POST", "/admin/api/area-invites/accept", {"code": "kz0nlt"})

        self.assertEqual(accept_resp.status_code, 409)
        self.assertFalse(accept_resp.json()["invite"]["canAccept"])
        update_expired.assert_awaited_once()
        assert update_expired.await_args is not None
        self.assertEqual(update_expired.await_args.args[1]["status"], "INVITE_EXPIRED")

    def test_join_area_by_direct_id(self) -> None:
        areas_svc = SimpleNamespace(
            get_joined_areas=AsyncMock(
                side_effect=[[], [SimpleNamespace(area_id="01M0TBKSY3PMC2ZZDF9CRJW3QG", name="新域")]]
            ),
            enter_area=AsyncMock(return_value=SimpleNamespace(ok=True, message="")),
        )
        sender = SimpleNamespace(bot=SimpleNamespace(areas=areas_svc))
        response = self._request(
            sender,
            "POST",
            "/admin/api/areas/join",
            {"area": "01M0TBKSY3PMC2ZZDF9CRJW3QG"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["area"], "01M0TBKSY3PMC2ZZDF9CRJW3QG")
        self.assertEqual(data["name"], "新域")
        areas_svc.enter_area.assert_awaited_once_with(area="01M0TBKSY3PMC2ZZDF9CRJW3QG", recover=False)

    def test_join_area_by_numeric_code_resolves_via_find(self) -> None:
        transport = SimpleNamespace(
            request_data=AsyncMock(return_value={"id": "01M0TBKSY3PMC2ZZDF9CRJW3QG", "name": "测试"})
        )
        areas_svc = SimpleNamespace(
            get_joined_areas=AsyncMock(return_value=[]),
            enter_area=AsyncMock(return_value=SimpleNamespace(ok=True, message="")),
        )
        sender = SimpleNamespace(bot=SimpleNamespace(areas=areas_svc, rest=SimpleNamespace(transport=transport)))
        response = self._request(sender, "POST", "/admin/api/areas/join", {"area": "603840324"})
        self.assertEqual(response.status_code, 200)
        transport.request_data.assert_awaited_once_with(
            "GET", "/client/v1/area/v1/find", params={"code": "603840324"}
        )
        areas_svc.enter_area.assert_awaited_once_with(area="01M0TBKSY3PMC2ZZDF9CRJW3QG", recover=False)
        self.assertEqual(response.json()["name"], "测试")

    def test_join_area_rejects_already_joined_and_invalid_input(self) -> None:
        areas_svc = SimpleNamespace(
            get_joined_areas=AsyncMock(return_value=[SimpleNamespace(area_id="01M0TBKSY3PMC2ZZDF9CRJW3QG", name="测试")]),
            enter_area=AsyncMock(),
        )
        sender = SimpleNamespace(bot=SimpleNamespace(areas=areas_svc))

        dup = self._request(sender, "POST", "/admin/api/areas/join", {"area": "01M0TBKSY3PMC2ZZDF9CRJW3QG"})
        self.assertEqual(dup.status_code, 409)
        areas_svc.enter_area.assert_not_awaited()

        bad = self._request(sender, "POST", "/admin/api/areas/join", {"area": "bad id!!"})
        self.assertEqual(bad.status_code, 400)


class AreaInviteUiContractTest(unittest.TestCase):
    def test_area_admin_page_exposes_private_message_approval_flow(self) -> None:
        areas_files = [
            REPO_ROOT / "ui/src/admin/pages/AreasPage.tsx",
            *sorted((REPO_ROOT / "ui/src/admin/pages/areas").glob("*.tsx")),
        ]
        areas_page = "\n".join(path.read_text(encoding="utf-8") for path in areas_files)

        self.assertIn("/admin/api/area-invites", areas_page)
        self.assertIn("/admin/api/area-invites/accept", areas_page)
        self.assertIn("/admin/api/area-invites/reject", areas_page)
        self.assertIn("/admin/api/areas/join", areas_page)
        self.assertIn("接受域邀请", areas_page)
        self.assertIn("拒绝域邀请", areas_page)
        self.assertIn("confirm(", areas_page)


if __name__ == "__main__":
    unittest.main()
