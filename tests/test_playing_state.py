import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from oopz_sdk import OopzConfig
from oopz_sdk.services.person import Person
from oopz_sdk.state.cache import CacheStore
from oopz_sdk.transport.http import HttpResponse, HttpTransport

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

import web.config as cfg  # noqa: E402
from bot.common_commands import (  # noqa: E402
    CommonCommandService,
)
from oopz.playing_state import (  # noqa: E402
    PlayingStateManager,
    build_music_activity,
    normalize_display_type,
    resolve_game_icon,
    split_text_and_icon_suffix,
)


def _response(status_code: int = 200, ok: bool = True, data=None) -> HttpResponse:
    text = json.dumps({"status": ok, "data": data})
    return HttpResponse(status_code=status_code, text=text, headers={}, content=text.encode())


def _fake_transport():
    config = OopzConfig(person_uid="bot-uid")
    transport = HttpTransport(config, Mock())
    request = AsyncMock(return_value=_response())
    transport.request = request
    sender = SimpleNamespace(
        bot=SimpleNamespace(person=Person(Mock(), config, transport, Mock(), CacheStore(config))),
        send_message=AsyncMock(),
    )
    return sender, request


def _last_payload(request: AsyncMock) -> dict:
    return request.await_args_list[-1].kwargs["body"]


def _admin_client() -> TestClient:
    from web.admin.config import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


class PlayingStateUnitTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._orig_cfg = copy.deepcopy(cfg.PLAYING_STATE_CONFIG)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config_path = patch.object(cfg, "CONFIG_FILE_PATH", str(Path(directory.name) / "settings.yaml"))
        config_path.start()
        self.addCleanup(config_path.stop)
        cfg.PLAYING_STATE_CONFIG.clear()
        cfg.PLAYING_STATE_CONFIG.update(cfg.group_defaults("playing_state"))

    def tearDown(self) -> None:
        cfg.PLAYING_STATE_CONFIG.clear()
        cfg.PLAYING_STATE_CONFIG.update(self._orig_cfg)

    def test_normalize_display_type_and_schema_validation(self) -> None:
        self.assertEqual(normalize_display_type(""), "")
        self.assertEqual(normalize_display_type("game"), "GAME")
        self.assertEqual(normalize_display_type("music"), "MUSIC")
        with self.assertRaises(ValueError):
            normalize_display_type("INVALID")

        _applied, errors, _persist = cfg.apply_config_updates(
            {"playing_state": {"default_display": "BAD"}}
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("动态类型", errors[0])

    def test_build_music_activity_maps_platforms(self) -> None:
        netease = build_music_activity({"platform": "netease", "name": "晴天"})
        self.assertEqual(netease.display, "MUSIC")
        self.assertEqual(netease.music_state, "网易云音乐")
        self.assertEqual(netease.song_state, "晴天")
        qq = build_music_activity({"platform": "qq", "name": "七里香"})
        self.assertEqual(qq.music_state, "QQ音乐")
        bili = build_music_activity({"platform": "bilibili", "name": "起风了"})
        self.assertEqual(bili.music_state, "哔哩哔哩")

    async def test_music_sync_lifecycle_and_default_fallback(self) -> None:
        cfg.PLAYING_STATE_CONFIG.update(
            {
                "enabled": True,
                "sync_music": True,
                "default_display": "GAME",
                "default_text": "Oopz Bot 在线中",
                "default_music_app": "网易云音乐",
            }
        )
        sender, request = _fake_transport()
        manager = PlayingStateManager(sender)

        # 初始同步 -> 默认 GAME 动态
        await manager.sync()
        self.assertEqual(request.await_count, 1)
        self.assertEqual(
            _last_payload(request),
            {
                "display": "GAME",
                "playingState": "Oopz Bot 在线中",
                "musicState": "",
                "songState": "",
            },
        )

        # 相同 payload 去重不重复上报
        await manager.sync()
        self.assertEqual(request.await_count, 1)

        # 开始放歌 -> 自动切换为 MUSIC 动态
        await manager.on_song_started({"platform": "netease", "name": "行走的鱼"})
        self.assertEqual(request.await_count, 2)
        self.assertEqual(
            _last_payload(request),
            {
                "display": "MUSIC",
                "playingState": "",
                "musicState": "网易云音乐",
                "songState": "行走的鱼",
            },
        )

        # 暂停 -> 恢复空闲默认动态
        await manager.on_song_paused()
        self.assertEqual(
            _last_payload(request)["playingState"],
            "Oopz Bot 在线中",
        )

        # 恢复播放 -> 回到当前歌曲
        await manager.on_song_resumed({"platform": "netease", "name": "行走的鱼"})
        self.assertEqual(
            _last_payload(request)["songState"],
            "行走的鱼",
        )

        # 停播 -> 恢复空闲默认动态
        await manager.on_song_stopped()
        self.assertEqual(
            _last_payload(request)["display"],
            "GAME",
        )

    async def test_rejected_activity_stays_pending(self) -> None:
        sender, request = _fake_transport()
        manager = PlayingStateManager(sender)
        request.return_value = _response(data={"ok": False, "message": "动态设置失败"})
        await manager.on_song_started({"name": "歌曲 A"})
        snapshot = manager.snapshot()
        self.assertTrue(snapshot["pending"])
        self.assertIsNone(snapshot["confirmed"])
        self.assertIn("动态设置失败", snapshot["sync_error"])

    async def test_disabled_always_clears_online_state(self) -> None:
        cfg.PLAYING_STATE_CONFIG.update(
            {
                "enabled": False,
                "sync_music": True,
                "default_display": "GAME",
                "default_text": "不会被发送",
            }
        )
        sender, request = _fake_transport()
        manager = PlayingStateManager(sender)

        await manager.on_song_started({"platform": "netease", "name": "晴天"})
        self.assertEqual(
            _last_payload(request),
            {"display": "", "playingState": "", "musicState": "", "songState": ""},
        )

    async def test_session_ready_resyncs_non_empty_activity(self) -> None:
        cfg.PLAYING_STATE_CONFIG.update(
            {
                "enabled": True,
                "default_display": "GAME",
                "default_text": "重连自动恢复",
            }
        )
        sender, request = _fake_transport()
        manager = PlayingStateManager(sender)

        await manager.sync()
        self.assertEqual(request.await_count, 1)

        manager.on_session_ready(delay=0.0)
        assert manager._resync_task is not None
        await manager._resync_task
        self.assertEqual(request.await_count, 2)

    async def test_chat_reports_saved_config_and_last_confirmed_activity_after_failure(self) -> None:
        sender, request = _fake_transport()
        manager = sender.playing_state = PlayingStateManager(sender)
        service = CommonCommandService(Mock(sender=sender, music=Mock()))
        with patch.object(cfg, "persist_config_updates"):
            await service.configure_playing_state("原动态", "ch", "area")
            request.return_value = _response(503)
            await service.configure_playing_state("新动态", "ch", "area")
            self.assertIn("已保存", sender.send_message.await_args.args[0])
            self.assertIn("待同步", sender.send_message.await_args.args[0])
            self.assertNotIn("当前生效", sender.send_message.await_args.args[0])
            await service.configure_playing_state("", "ch", "area")
            self.assertIn("上次确认：正在玩 原动态", sender.send_message.await_args.args[0])
        self.assertFalse(manager.snapshot()["synced"])
        request.return_value = _response()
        self.assertTrue(await manager.sync())
        self.assertEqual(manager.snapshot()["confirmed"]["playing_state"], "新动态")

    def test_admin_surfaces_remote_rejection_and_retries_saved_config(self) -> None:
        sender, request = _fake_transport()
        sender.playing_state = PlayingStateManager(sender)
        patch_body = {"playing_state": {"default_display": "GAME", "default_text": "新动态"}}
        with (
            _admin_client() as client,
            patch("web.admin.config._get_sender", return_value=sender),
            patch("web.admin.config._music_area_context", new_callable=AsyncMock, return_value={}),
            patch.object(
                cfg.settings_store, "replace_text_files_atomically",
                wraps=cfg.settings_store.replace_text_files_atomically,
            ) as write,
        ):
            request.return_value = _response(ok=False)
            data = client.post("/admin/api/config", json={"updates": patch_body}).json()
            self.assertTrue(data["persisted"])
            self.assertIn("待同步", data["message"])
            self.assertFalse(data["runtime"]["playing_state"]["synced"])
            self.assertIsNone(client.get("/admin/api/playing-state").json()["confirmed"])
            request.return_value = _response()
            retried = client.post("/admin/api/config", json={"updates": patch_body}).json()
            self.assertTrue(retried["runtime"]["playing_state"]["synced"])
            self.assertFalse(retried["persisted"])
            write.assert_called_once()

    def test_offline_admin_validates_whole_patch_before_saving(self) -> None:
        with (
            _admin_client() as client,
            patch("web.admin.config._get_sender", return_value=None),
            patch("web.admin.config._music_area_context", new_callable=AsyncMock, return_value={}),
            patch.object(cfg, "persist_config_updates") as write,
        ):
            invalid = {"default_display": "MUSIC", "default_text": "歌" * 65}
            for url, body in (
                ("/admin/api/playing-state", invalid),
                ("/admin/api/config", {"updates": {"playing_state": invalid}}),
            ):
                with self.subTest(url=url):
                    data = client.post(url, json=body).json()
                    self.assertFalse(data["ok"])
                    self.assertIn("default_text", data["errors"][0])
                    self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_display"], "")
                    write.assert_not_called()
            saved = client.post("/admin/api/playing-state", json={"default_display": "MUSIC"}).json()
            self.assertTrue(saved["ok"])
            self.assertFalse(saved["synced"])
            self.assertIn("尚未连接", saved["message"])
            snapshot = client.get("/admin/api/playing-state").json()
            self.assertFalse(snapshot["synced"])
            self.assertEqual(snapshot["effective"]["display"], "MUSIC")

    async def test_invalid_command_preserves_config_and_online_state(self) -> None:
        sender, request = _fake_transport()
        manager = sender.playing_state = PlayingStateManager(sender)
        await manager.sync()
        before = manager.snapshot()
        service = CommonCommandService(Mock(sender=sender, music=Mock()))
        with patch.object(cfg, "persist_config_updates") as write:
            await service.configure_playing_state("music " + "歌" * 65, "ch", "area")
        self.assertIn("default_text", sender.send_message.await_args.args[0])
        self.assertEqual(manager.snapshot(), before)
        write.assert_not_called()
        request.assert_awaited_once()

    async def test_write_failure_can_retry_same_command(self) -> None:
        import yaml

        sender, request = _fake_transport()
        manager = PlayingStateManager(sender)
        change = {"default_display": "GAME", "default_text": "落盘"}
        with tempfile.TemporaryDirectory() as tmp:
            config_file = Path(tmp) / "settings.yaml"
            config_file.write_text("{}\n", encoding="utf-8")
            with patch.object(cfg, "CONFIG_FILE_PATH", str(config_file)):
                with patch.object(cfg, "persist_config_updates", side_effect=PermissionError("read-only")):
                    applied, errors = await manager.update_and_persist(change)
                self.assertTrue(errors)
                self.assertFalse(applied)
                self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_display"], "")
                self.assertEqual(config_file.read_text(encoding="utf-8"), "{}\n")
                request.assert_not_awaited()
                _, errors = await manager.update_and_persist(change)
                self.assertFalse(errors)
                self.assertEqual(yaml.safe_load(config_file.read_text(encoding="utf-8"))["playing_state"]["default_text"], "落盘")
                await manager.update_and_persist({"default_text": "临时"}, persist=False)
                self.assertEqual(yaml.safe_load(config_file.read_text(encoding="utf-8"))["playing_state"]["default_text"], "落盘")
                await manager.update_and_persist({"default_text": "临时"})
                self.assertEqual(yaml.safe_load(config_file.read_text(encoding="utf-8"))["playing_state"]["default_text"], "临时")

    def test_save_adds_fields_to_partial_yaml_config(self) -> None:
        import yaml

        samples = (
            {},
            {"playing_state": {}},
            {"playing_state": {"enabled": True}},
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.yaml"
            for sample in samples:
                with self.subTest(sample=sample):
                    path.write_text(yaml.safe_dump(sample, allow_unicode=True), encoding="utf-8")
                    cfg.persist_config_updates({"playing_state": {"default_display": "GAME", "default_text": "开播"}}, str(path))
                    saved = yaml.safe_load(path.read_text(encoding="utf-8"))["playing_state"]
                    self.assertEqual(saved["default_display"], "GAME")
                    self.assertEqual(saved["default_text"], "开播")
                    if sample.get("playing_state", {}).get("enabled") is True:
                        self.assertIs(saved["enabled"], True)

    async def test_reconnect_retries_failed_clear_only(self) -> None:
        sender, request = _fake_transport()
        manager = PlayingStateManager(sender)
        manager.on_session_ready(delay=0)
        assert manager._resync_task is not None
        await manager._resync_task
        request.assert_not_awaited()
        await manager.on_song_started({"name": "歌曲 A"})
        request.side_effect = ConnectionError("连接中断")
        await manager.on_song_stopped()
        self.assertFalse(manager.snapshot()["synced"])
        self.assertEqual(manager.snapshot()["confirmed"]["song_state"], "歌曲 A")
        request.side_effect = None
        manager.on_session_ready(delay=0)
        assert manager._resync_task is not None
        await manager._resync_task
        self.assertEqual(request.await_count, 3)
        self.assertEqual(_last_payload(request)["display"], "")
        self.assertTrue(manager.snapshot()["synced"])

    async def test_pause_resume_keeps_manual_override_until_next_track(self) -> None:
        sender, _ = _fake_transport()
        manager = PlayingStateManager(sender)
        for display, text in (("GAME", "摸鱼中"), ("", "")):
            with self.subTest(display=display):
                await manager.on_song_started({"name": "歌曲 A"})
                await manager.update_and_persist(
                    {"default_display": display, "default_text": text}, persist=False, prefer_over_song=True,
                )
                await manager.on_song_paused()
                await manager.on_song_resumed()
                self.assertTrue(manager.snapshot()["music_playing"])
                self.assertEqual(manager.snapshot()["confirmed"]["display"], display)
                await manager.on_song_started({"name": "歌曲 B"})
                self.assertEqual(manager.snapshot()["confirmed"]["source"], "music")
                self.assertEqual(manager.snapshot()["confirmed"]["song_state"], "歌曲 B")

    async def test_command_service_custom_game_music_sync_and_clear(self) -> None:
        sender, request = _fake_transport()
        sender.playing_state = PlayingStateManager(sender)
        runtime = Mock(sender=sender, music=Mock())
        service = CommonCommandService(runtime)

        with patch.object(cfg, "persist_config_updates") as persist_mock:
            # 1. 自定义 GAME 文案
            await service.configure_playing_state("正在写代码", "ch1", "a1")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_display"], "GAME")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_text"], "正在写代码")
            self.assertIn("正在玩 正在写代码", sender.send_message.await_args.args[0])
            persist_mock.assert_called()

            # 2. 自定义 MUSIC 播放器与歌名
            await service.configure_playing_state("music QQ音乐 七里香", "ch1", "a1")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_display"], "MUSIC")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_music_app"], "QQ音乐")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_text"], "七里香")
            self.assertEqual(
                _last_payload(request),
                {
                    "display": "MUSIC",
                    "playingState": "",
                    "musicState": "QQ音乐",
                    "songState": "七里香",
                },
            )

            # 3. 切换放歌联动开关
            await service.configure_playing_state("sync off", "ch1", "a1")
            self.assertFalse(cfg.PLAYING_STATE_CONFIG["sync_music"])

            # 4. 清空动态
            await service.configure_playing_state("clear", "ch1", "a1")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_display"], "")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_text"], "")
            self.assertEqual(
                _last_payload(request)["display"],
                "",
            )

            # 5. 无参数查询当前动态
            await service.configure_playing_state("", "ch1", "a1")
            self.assertIn("Bot 当前动态", sender.send_message.await_args.args[0])

    def test_admin_api_playing_state_endpoint(self) -> None:
        sender, request = _fake_transport()
        sender.playing_state = PlayingStateManager(sender)
        with (
            _admin_client() as client,
            patch("web.admin.config._get_sender", return_value=sender),
            patch.object(cfg, "persist_config_updates") as persist_mock,
        ):
            response = client.post("/admin/api/playing-state", json={
                "default_display": "GAME", "default_text": "后台设置动态",
            })
            self.assertEqual(response.status_code, 200)
            persist_mock.assert_called_once()
            self.assertEqual(_last_payload(request)["playingState"], "后台设置动态")
            snapshot = client.get("/admin/api/playing-state").json()
            self.assertTrue(snapshot["synced"])
            self.assertEqual(snapshot["confirmed"]["playing_state"], "后台设置动态")
            cleared = client.post("/admin/api/playing-state", json={"action": "clear"})
            self.assertTrue(cleared.json()["synced"])
            self.assertEqual(_last_payload(request)["display"], "")

    async def test_custom_text_borrowing_game_icon_and_auto_match(self) -> None:
        preset = resolve_game_icon("三角洲")
        assert preset is not None
        self.assertEqual(preset.game_id, 111)
        self.assertEqual(getattr(resolve_game_icon("原神"), "game_id", None), 35782)
        self.assertEqual(getattr(resolve_game_icon("鸣潮"), "game_id", None), 36669)
        self.assertEqual(getattr(resolve_game_icon("明末"), "game_id", None), 99)
        self.assertEqual(split_text_and_icon_suffix("摸鱼中 #Among Us"), ("摸鱼中", 72, ""))
        self.assertEqual(split_text_and_icon_suffix("摸鱼中 \uFF03Wallpaper Engine"), ("摸鱼中", 88, ""))
        self.assertEqual(split_text_and_icon_suffix("今天 #音乐 分享"), ("今天 #音乐 分享", None, ""))
        self.assertEqual(split_text_and_icon_suffix("24小时点歌中 #oopz"), ("24小时点歌中", 1, ""))
        self.assertEqual(split_text_and_icon_suffix("摸鱼写代码中 #116"), ("摸鱼写代码中", 116, ""))

        sender, request = _fake_transport()
        sender.playing_state = PlayingStateManager(sender)
        runtime = Mock(sender=sender, music=Mock())
        service = CommonCommandService(runtime)

        with patch.object(cfg, "persist_config_updates"):
            # 1. 任意自定义文案 + 借用指定游戏官方图标
            await service.configure_playing_state("24小时点歌中 #绝区零", "ch1", "a1")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_text"], "24小时点歌中")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_game_id"], 116)
            self.assertEqual(
                _last_payload(request),
                {
                    "display": "GAME",
                    "playingState": "24小时点歌中",
                    "musicState": "",
                    "songState": "",
                    "gameId": 116,
                },
            )

            # 2. 只换借用的图标，保留文案
            await service.configure_playing_state("icon 1", "ch1", "a1")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_text"], "24小时点歌中")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_game_id"], 1)
            self.assertEqual(_last_payload(request)["gameId"], 1)

            # 3. 直接输入预设游戏名，自动带上 gameId
            await service.configure_playing_state("三角洲行动", "ch1", "a1")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_game_id"], 111)
            self.assertEqual(_last_payload(request)["gameId"], 111)

            # 4. 清除借用图标
            await service.configure_playing_state("icon 0", "ch1", "a1")
            self.assertEqual(cfg.PLAYING_STATE_CONFIG["default_game_id"], 0)

            # 5. 查看内置图标列表
            await service.configure_playing_state("icons", "ch1", "a1")
            self.assertIn("#116 绝区零", sender.send_message.await_args.args[0])

    async def test_probe_game_icon_preset_and_remote_restore(self) -> None:
        from web.admin.config import admin_probe_playing_state_icon

        sender, request = _fake_transport()
        manager = PlayingStateManager(sender)
        sender.playing_state = manager
        cfg.PLAYING_STATE_CONFIG.update({
            "enabled": True,
            "default_display": "GAME",
            "default_text": "原动态",
            "default_game_id": 1,
        })
        await manager.sync()
        request.reset_mock()

        with patch("web.admin.config._get_sender", return_value=sender):
            # 预设命中：零远程请求
            r_preset = await admin_probe_playing_state_icon(game_id=116)
            self.assertEqual(r_preset.status_code, 200)
            self.assertIn("13426fb8384011ef9fbeceebbe0dec19.webp", json.loads(bytes(r_preset.body))["icon_url"])
            self.assertEqual(request.await_count, 0)

            # 未知编号：在线探测并立刻还原原动态
            request.side_effect = [
                _response(),
                _response(data={"playingGameImage": "https://generalcdn.oopz.cn/game_icons/test_250.webp"}),
                _response(),
            ]
            r_remote = await admin_probe_playing_state_icon(game_id=999250)
            self.assertEqual(r_remote.status_code, 200)
            preview = json.loads(bytes(r_remote.body))
            self.assertTrue(preview["restored"])
            self.assertIn("test_250.webp", preview["icon_url"])
            probe, query, restore = request.await_args_list
            self.assertEqual(probe.kwargs["body"]["gameId"], 999250)
            self.assertEqual(query.args[0], "GET")
            self.assertEqual(query.kwargs["params"], {"uid": "bot-uid"})
            self.assertEqual(restore.kwargs["body"]["playingState"], "原动态")
            self.assertEqual(restore.kwargs["body"]["gameId"], 1)

    async def test_failed_icon_restore_leaves_original_activity_pending(self) -> None:
        sender, request = _fake_transport()
        manager = PlayingStateManager(sender)
        await manager.on_song_started({"name": "歌曲 A"})
        request.side_effect = [
            _response(),
            _response(data={"playingGameImage": "https://example.test/icon.webp"}),
            _response(503),
            _response(),
        ]
        with patch.dict("oopz.playing_state._PROBED_ICON_CACHE", clear=True):
            preview = await manager.probe_game_icon(999251)
            self.assertTrue(preview["found"])
            self.assertFalse(preview["restored"])
            self.assertFalse(manager.snapshot()["synced"])
            self.assertEqual(manager.snapshot()["confirmed"]["playing_state"], "icon-999251")
            self.assertTrue(await manager.sync())
        self.assertEqual(_last_payload(request)["songState"], "歌曲 A")
        self.assertTrue(manager.snapshot()["synced"])


if __name__ == "__main__":
    unittest.main()
