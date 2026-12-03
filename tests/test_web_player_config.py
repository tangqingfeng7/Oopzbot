import copy
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"

if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


import infrastructure.config.settings as settings_store  # noqa: E402
import interfaces.web.web_player_config as cfg  # noqa: E402


class WebPlayerConfigPersistTest(unittest.TestCase):
    def _config_example_dicts(self) -> dict:
        return settings_store.load_settings_yaml(
            (REPO_ROOT / "config" / "settings.example.yaml").read_text(encoding="utf-8")
        )

    def test_save_retries_disk_failure_and_persists_runtime_only_values(self) -> None:
        updates = {"music": {"default_volume": 37}}
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict(cfg.MUSIC_CONFIG, default_volume=50),
        ):
            path = Path(directory) / "settings.yaml"
            path.write_text("music: {default_volume: 50}\n", encoding="utf-8")
            with mock.patch.object(cfg, "CONFIG_FILE_PATH", str(path)):
                with mock.patch.object(settings_store, "replace_text_files_atomically", side_effect=OSError("只读")):
                    applied, errors, written = cfg.apply_config_updates(updates, persist=True)
                self.assertTrue(errors)
                self.assertEqual((applied, written, cfg.default_music_volume()), ({}, {}, 50))
                self.assertEqual(cfg.apply_config_updates(updates, persist=True), (updates, [], updates))
                self.assertEqual(settings_store.read_settings_dict(str(path))["music"]["default_volume"], 37)

                temporary = {"music": {"default_volume": 21}}
                cfg.apply_config_updates(temporary, persist=False)
                self.assertEqual(cfg.apply_config_updates(temporary, persist=True), ({}, [], temporary))
                self.assertEqual(settings_store.read_settings_dict(str(path))["music"]["default_volume"], 21)
                with mock.patch.object(settings_store, "replace_text_files_atomically") as write:
                    self.assertEqual(cfg.apply_config_updates(temporary, persist=True), ({}, [], {}))
                    write.assert_not_called()

    def test_saving_default_value_creates_missing_settings_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.yaml"
            updates = {"music": {"default_volume": 50}}
            self.assertEqual(cfg.persist_config_updates(updates, str(path)), updates)
            self.assertEqual(yaml.safe_load(path.read_text(encoding="utf-8"))["music"]["default_volume"], 50)

    def test_invalid_patch_and_file_reload_leave_all_live_settings_intact(self) -> None:
        from infrastructure.config.area_config import get_area_registry

        before = copy.deepcopy(settings_store.SECTION_CONTAINERS)
        locked = settings_store.get_env_locked_fields()
        registry = get_area_registry()
        areas = registry.export_all()
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / "settings.yaml"
            path.write_text("{}\n", encoding="utf-8")
            with mock.patch.object(cfg, "CONFIG_FILE_PATH", str(path)):
                valid = {"music": {"default_volume": 63}, "area_configs": {"new": {"name": "新域"}}}
                applied, errors, written = cfg.apply_config_updates(
                    {"music": valid["music"], "redis": {"socket_timeout": 0}}, persist=True,
                )
                self.assertTrue(errors)
                self.assertEqual((applied, written, path.read_text(encoding="utf-8")), ({}, {}, "{}\n"))
                for invalid in (
                    {"redis": {"socket_timeout": 0}},
                    {"command_cooldown": {"default_seconds": -1}},
                    {"area_configs": {"bad": {"admin_uids": 123}}},
                ):
                    with self.subTest(invalid=invalid):
                        path.write_text(yaml.safe_dump({**valid, **invalid}), encoding="utf-8")
                        with self.assertRaises((TypeError, ValueError)):
                            cfg.reload_config_from_file()
                        self.assertEqual(settings_store.SECTION_CONTAINERS, before)
                        self.assertEqual(registry.export_all(), areas)
                        self.assertEqual(settings_store.get_env_locked_fields(), locked)

    def test_schema_defaults_match_settings_example_and_core_defaults(self) -> None:
        """CONFIG_FIELD_SCHEMA 的默认值必须与 settings.example.yaml 及 core.settings 一致。"""
        example = self._config_example_dicts()
        for group, fields in cfg.GROUP_DEFAULTS.items():
            source_name = cfg.CONFIG_GROUP_SOURCES[group]
            self.assertIn(source_name, example, f"settings.example.yaml 缺少 {source_name}")
            self.assertIn(source_name, settings_store.DEFAULT_SETTINGS)
            for field, default in fields.items():
                self.assertEqual(
                    example[source_name].get(field),
                    default,
                    f"{group}.{field} 默认值与 settings.example.yaml 漂移",
                )
                self.assertEqual(
                    settings_store.DEFAULT_SETTINGS[source_name].get(field),
                    default,
                    f"{group}.{field} 默认值与 core.settings.DEFAULT_SETTINGS 漂移",
                )

    def test_config_field_schema_omits_sensitive_defaults(self) -> None:
        """敏感字段不下发明文默认；普通字段必须带 type 与 default。"""
        schema = cfg.config_field_schema()
        self.assertNotIn("default", schema["web_player"]["admin_password"])
        self.assertEqual(schema["web_player"]["port"]["default"], 8080)
        self.assertEqual(schema["web_player"]["host"]["default"], "0.0.0.0")
        self.assertTrue(schema["web_player"]["send_link_enabled"]["default"])
        self.assertEqual(schema["music"]["default_volume"]["default"], 50)
        self.assertEqual(schema["web_player"]["port"]["type"], "int")

    def test_web_host_port_fall_back_to_schema_defaults(self) -> None:
        self.assertEqual(cfg.config_default("web_player", "port"), 8080)
        self.assertEqual(cfg.config_default("web_player", "host"), "0.0.0.0")
        self.assertIsInstance(cfg.web_port(), int)
        self.assertTrue(cfg.web_host())

    def test_trusted_proxy_cidrs_default_to_loopback_only(self) -> None:
        marker = object()
        old = cfg.WEB_PLAYER_CONFIG.pop("trusted_proxy_cidrs", marker)
        try:
            self.assertEqual(
                cfg.trusted_proxy_cidrs(),
                ("127.0.0.1/32", "::1/128"),
            )
        finally:
            if old is not marker:
                cfg.WEB_PLAYER_CONFIG["trusted_proxy_cidrs"] = old

    def test_invalid_trusted_proxy_cidr_is_rejected(self) -> None:
        original = copy.deepcopy(cfg.WEB_PLAYER_CONFIG)
        try:
            cfg.WEB_PLAYER_CONFIG["trusted_proxy_cidrs"] = ["not-a-cidr"]
            with self.assertRaises(ValueError):
                cfg.trusted_proxy_cidrs()
        finally:
            cfg.WEB_PLAYER_CONFIG.clear()
            cfg.WEB_PLAYER_CONFIG.update(original)

    def test_hot_update_rejects_invalid_trusted_proxy_cidr(self) -> None:
        _applied, errors, _persist = cfg.apply_config_updates(
            {"web_player": {"trusted_proxy_cidrs": ["bad-network"]}}
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("无效网段", errors[0])

    def test_config_snapshot_uses_schema_default_for_missing_field(self) -> None:
        marker = object()
        old_value = cfg.WEB_PLAYER_CONFIG.pop("send_link_enabled", marker)
        try:
            snapshot = cfg.config_snapshot()
        finally:
            if old_value is not marker:
                cfg.WEB_PLAYER_CONFIG["send_link_enabled"] = old_value

        self.assertTrue(snapshot["web_player"]["send_link_enabled"])

    def test_persist_config_updates_creates_missing_music_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "settings.yaml"
            config_path.write_text(
                yaml.safe_dump({"web_player": {"url": ""}}, allow_unicode=True),
                encoding="utf-8",
            )

            cfg.persist_config_updates(
                {"music": {"default_volume": 50}},
                path=str(config_path),
            )

            saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            self.assertIn("music", saved)
            self.assertEqual(saved["music"]["default_volume"], 50)
            self.assertIn("auto_play_enabled", saved["music"])

    def test_persist_updates_replace_symlink_target_without_replacing_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "runtime-settings.yaml"
            link = Path(tmp) / "settings.yaml"
            target.write_text(
                yaml.safe_dump({"admin_uids": [], "web_player": {"url": ""}}, allow_unicode=True),
                encoding="utf-8",
            )
            link.symlink_to(target)

            cfg.persist_config_updates(
                {"web_player": {"url": "https://docker.example"}},
                path=str(link),
            )
            cfg.persist_admin_uids(["docker-admin"], path=str(link))

            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), target.resolve())
            self.assertEqual(list(Path(tmp).glob(".runtime-settings.yaml.*.tmp")), [])
            saved = yaml.safe_load(target.read_text(encoding="utf-8"))
            self.assertEqual(saved["web_player"]["url"], "https://docker.example")
            self.assertEqual(saved["admin_uids"], ["docker-admin"])

    def test_concurrent_config_and_admin_updates_are_serialized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "settings.yaml"
            config_path.write_text(
                yaml.safe_dump({"admin_uids": [], "web_player": {"url": ""}}, allow_unicode=True),
                encoding="utf-8",
            )
            if os.name != "nt":
                config_path.chmod(0o640)
            barrier = threading.Barrier(2)
            errors: list[BaseException] = []
            real_lock = cfg.config_file_write_lock

            @contextmanager
            def synchronized_lock():
                barrier.wait(timeout=2)
                with real_lock():
                    yield

            def update_config() -> None:
                try:
                    cfg.persist_config_updates(
                        {"web_player": {"url": "https://concurrent.example"}},
                        path=str(config_path),
                    )
                except BaseException as exc:
                    errors.append(exc)

            def update_admins() -> None:
                try:
                    cfg.persist_admin_uids(["concurrent-admin"], path=str(config_path))
                except BaseException as exc:
                    errors.append(exc)

            with mock.patch.object(cfg, "config_file_write_lock", synchronized_lock):
                threads = [
                    threading.Thread(target=update_config),
                    threading.Thread(target=update_admins),
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=3)

            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])
            saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["web_player"]["url"], "https://concurrent.example")
            self.assertEqual(saved["admin_uids"], ["concurrent-admin"])
            if os.name != "nt":
                self.assertEqual(config_path.stat().st_mode & 0o777, 0o640)
            self.assertEqual(list(config_path.parent.glob(".settings.yaml.*")), [])

    def test_reload_from_file_preserves_env_overrides(self) -> None:
        """从磁盘重新加载配置后，必须重跑环境变量覆盖，防止容器部署参数被冲掉。"""
        saved_redis = copy.deepcopy(cfg.REDIS_CONFIG)
        saved_web = copy.deepcopy(cfg.WEB_PLAYER_CONFIG)
        saved_oopz = copy.deepcopy(cfg.OOPZ_CONFIG)
        saved_locked = settings_store.get_env_locked_fields()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                settings_file = Path(tmp) / "settings.yaml"
                settings_file.write_text(
                    yaml.safe_dump(
                        {
                            "redis": {"host": "127.0.0.1", "port": 6379},
                            "web_player": {"admin_path": "/admin", "port": 8080},
                            "oopz": {"proxy": ""},
                        },
                        allow_unicode=True,
                    ),
                    encoding="utf-8",
                )
                with mock.patch.dict(
                    os.environ,
                    {
                        "BOT_REDIS_HOST": "redis-container",
                        "BOT_WEB_ADMIN_PATH": "/ops-secret",
                        "BOT_OOPZ_PROXY": "direct",
                    },
                    clear=False,
                ):
                    cfg.reload_config_from_file(path=str(settings_file))
                    self.assertEqual(cfg.REDIS_CONFIG["host"], "redis-container")
                    self.assertEqual(cfg.WEB_PLAYER_CONFIG["admin_path"], "/ops-secret")
                    self.assertEqual(cfg.OOPZ_CONFIG["proxy"], "direct")
                    locked = cfg.env_locked_fields()
                    self.assertEqual(locked["redis"]["host"], "BOT_REDIS_HOST")
                    self.assertEqual(locked["web_player"]["admin_path"], "BOT_WEB_ADMIN_PATH")
                    self.assertEqual(locked["oopz"]["proxy"], "BOT_OOPZ_PROXY")
        finally:
            cfg.REDIS_CONFIG.clear()
            cfg.REDIS_CONFIG.update(saved_redis)
            cfg.WEB_PLAYER_CONFIG.clear()
            cfg.WEB_PLAYER_CONFIG.update(saved_web)
            cfg.OOPZ_CONFIG.clear()
            cfg.OOPZ_CONFIG.update(saved_oopz)
            settings_store.set_env_locked_fields(saved_locked)

    def test_legacy_config_py_and_private_key_py_auto_migrate(self) -> None:
        """首次启动存在旧版 config.py / private_key.py / area_configs_override.json 时自动迁移。"""
        saved_snapshot = {
            key: copy.deepcopy(value)
            for key, value in settings_store.SECTION_CONTAINERS.items()
        }
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                legacy_cfg = root / "config.py"
                legacy_cfg.write_text(
                    'OOPZ_CONFIG = {"person_uid": "uid-legacy", "proxy": "direct"}\n'
                    'WEB_PLAYER_CONFIG = {"admin_enabled": True, "admin_path": "/ops-123"}\n'
                    'ADMIN_UIDS = ["admin-1"]\n',
                    encoding="utf-8",
                )
                legacy_key = root / "private_key.py"
                legacy_key.write_text(
                    'PRIVATE_KEY_PEM = b"""-----BEGIN PRIVATE KEY-----\nlegacy-key-data\n-----END PRIVATE KEY-----"""\n',
                    encoding="utf-8",
                )
                legacy_area = root / "area_configs_override.json"
                legacy_area.write_text(
                    json.dumps({"area-1": {"name": "测试域", "default_channel": "ch-1"}}),
                    encoding="utf-8",
                )

                target_settings = root / "config" / "settings.yaml"
                target_key = root / "config" / "private_key.pem"

                migrated = settings_store.migrate_legacy_config_files(
                    settings_path=str(target_settings),
                    private_key_path=str(target_key),
                    legacy_config_paths=(str(legacy_cfg),),
                    legacy_private_key_paths=(str(legacy_key),),
                    legacy_area_overrides_path=str(legacy_area),
                )

                self.assertEqual(len(migrated), 2)
                self.assertTrue(target_settings.is_file())
                self.assertTrue(target_key.is_file())
                data = yaml.safe_load(target_settings.read_text(encoding="utf-8"))
                self.assertEqual(data["oopz"]["person_uid"], "uid-legacy")
                self.assertEqual(data["oopz"]["proxy"], "direct")
                self.assertTrue(data["web_player"]["admin_enabled"])
                self.assertEqual(data["web_player"]["admin_path"], "/ops-123")
                self.assertEqual(data["admin_uids"], ["admin-1"])
                self.assertEqual(data["area_configs"]["area-1"]["name"], "测试域")
                self.assertIn("legacy-key-data", target_key.read_text(encoding="utf-8"))
                # 旧文件原样保留不删，方便用户回退核对
                self.assertTrue(legacy_cfg.is_file())
                self.assertTrue(legacy_key.is_file())
        finally:
            for key, value in saved_snapshot.items():
                container = settings_store.SECTION_CONTAINERS[key]
                if isinstance(container, dict) and isinstance(value, dict):
                    container.clear()
                    container.update(value)
                elif isinstance(container, list) and isinstance(value, list):
                    container.clear()
                    container.extend(value)

    def test_sensitive_transaction_artifacts_are_ignored(self) -> None:
        git_patterns = {
            "/config/settings.yaml",
            "/config/private_key.pem",
            "/config/.settings.yaml.*.tmp",
            "/config/.settings.yaml.*.bak",
            "/config/.private_key.pem.*.tmp",
            "/config/.private_key.pem.*.bak",
        }
        docker_patterns = {pattern.removeprefix("/") for pattern in git_patterns}
        gitignore = set((REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines())
        dockerignore = set(
            (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        )

        self.assertTrue(git_patterns <= gitignore)
        self.assertTrue(docker_patterns <= dockerignore)

    def test_reload_config_refreshes_running_area_config_registry(self) -> None:
        from infrastructure.config.area_config import get_area_registry

        saved_areas = copy.deepcopy(settings_store.AREA_CONFIGS)
        saved_locked = settings_store.get_env_locked_fields()
        reg = get_area_registry()
        try:
            reg.update_config("old-area", {"name": "旧域"})
            self.assertTrue(reg.is_configured("old-area"))
            with tempfile.TemporaryDirectory() as tmp:
                settings_file = Path(tmp) / "settings.yaml"
                settings_file.write_text(
                    yaml.safe_dump(
                        {"area_configs": {"new-area": {"name": "新域", "default_channel": "ch-new"}}},
                        allow_unicode=True,
                    ),
                    encoding="utf-8",
                )
                cfg.reload_config_from_file(path=str(settings_file))
                self.assertFalse(reg.is_configured("old-area"))
                self.assertTrue(reg.is_configured("new-area"))
                self.assertEqual(reg.get("new-area").name, "新域")
        finally:
            settings_store.AREA_CONFIGS.clear()
            settings_store.AREA_CONFIGS.update(saved_areas)
            settings_store.set_env_locked_fields(saved_locked)
            reg.reload()

    def test_explicit_empty_area_configs_does_not_resurrect_legacy_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy_area = root / "area_configs_override.json"
            legacy_area.write_text(
                json.dumps({"ghost-area": {"name": "幽灵旧域"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            empty_settings = root / "settings_empty.yaml"
            empty_settings.write_text("area_configs: {}\n", encoding="utf-8")
            missing_key_settings = root / "settings_missing.yaml"
            missing_key_settings.write_text("oopz: {}\n", encoding="utf-8")

            loaded_empty = settings_store.read_settings_dict(
                path=str(empty_settings),
                legacy_area_overrides_path=str(legacy_area),
            )
            self.assertEqual(loaded_empty["area_configs"], {})

            loaded_missing = settings_store.read_settings_dict(
                path=str(missing_key_settings),
                legacy_area_overrides_path=str(legacy_area),
            )
            self.assertIn("ghost-area", loaded_missing["area_configs"])

    def test_env_locked_field_cannot_be_overwritten_via_apply_config_updates(self) -> None:
        saved_redis = copy.deepcopy(cfg.REDIS_CONFIG)
        saved_recall = copy.deepcopy(cfg.AUTO_RECALL_CONFIG)
        saved_locked = settings_store.get_env_locked_fields()
        try:
            cfg.REDIS_CONFIG["host"] = "redis-env"
            settings_store.set_env_locked_fields({"redis": {"host": "BOT_REDIS_HOST"}})

            # 改被环境变量锁定的字段：必须被拦截，且不改内存也不落盘
            applied, errors, persist_payload = cfg.apply_config_updates(
                {"redis": {"host": "127.0.0.1"}},
                persist=False,
            )
            self.assertEqual(cfg.REDIS_CONFIG["host"], "redis-env")
            self.assertEqual(applied, {})
            self.assertEqual(persist_payload, {})
            self.assertEqual(len(errors), 1)
            self.assertIn("BOT_REDIS_HOST", errors[0])

            # 连同整张表单一起提交时，锁定字段保持原值不应误报，其他字段正常生效
            applied_ok, errors_ok, _ = cfg.apply_config_updates(
                {
                    "redis": {"host": "redis-env"},
                    "auto_recall": {"delay": 45},
                },
                persist=False,
            )
            self.assertEqual(errors_ok, [])
            self.assertEqual(applied_ok, {"auto_recall": {"delay": 45}})
            self.assertEqual(cfg.REDIS_CONFIG["host"], "redis-env")
        finally:
            cfg.REDIS_CONFIG.clear()
            cfg.REDIS_CONFIG.update(saved_redis)
            cfg.AUTO_RECALL_CONFIG.clear()
            cfg.AUTO_RECALL_CONFIG.update(saved_recall)
            settings_store.set_env_locked_fields(saved_locked)

    def test_settings_example_yaml_and_manual_yaml_quirks(self) -> None:
        example_path = REPO_ROOT / "config" / "settings.example.yaml"
        raw_text = example_path.read_text(encoding="utf-8")
        self.assertIn("#", raw_text)

        parsed = settings_store.load_settings_yaml(raw_text)
        self.assertEqual(parsed, settings_store.DEFAULT_SETTINGS)

        # 手动编辑 YAML 时常见的空值与未加引号数字也能正常读入
        with tempfile.TemporaryDirectory() as tmp:
            hand_edited = Path(tmp) / "settings.yaml"
            hand_edited.write_text(
                "\n".join(
                    [
                        "oopz:",
                        "  login_phone: 13800138000",
                        "  proxy:",
                        "netease:",
                        "  cookie:",
                        "admin_uids:",
                        "  - 123456",
                        "area_configs:",
                        "  998877:",
                        "    name: 测试域",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            merged = settings_store.read_settings_dict(
                path=str(hand_edited),
                legacy_area_overrides_path="",
            )
            self.assertEqual(merged["oopz"]["login_phone"], "13800138000")
            self.assertEqual(merged["oopz"]["proxy"], "")
            self.assertEqual(merged["netease"]["cookie"], "")
            self.assertEqual(merged["admin_uids"], ["123456"])
            self.assertIn("998877", merged["area_configs"])
            self.assertEqual(merged["area_configs"]["998877"]["name"], "测试域")


if __name__ == "__main__":
    unittest.main()
