
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


def _load_deploy() -> Any:
    """deploy.py 在仓库根目录、不是包的一部分，按路径加载。

    标成 Any：类型检查器推不出动态加载模块的属性，而测试要 patch 其中的常量。
    """
    spec = importlib.util.spec_from_file_location("deploy_script", REPO_ROOT / "deploy.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


deploy: Any = _load_deploy()


class CredentialDetectionTest(unittest.TestCase):
    """凭据判断错了会导致「没配也去启动」或「配了却不启动」。"""

    def test_phone_and_password_is_enough(self) -> None:
        self.assertTrue(
            deploy.has_usable_credentials(
                {"login_phone": "138", "login_password": "pw", "device_id": "",
                 "person_uid": "", "jwt_token": ""}
            )
        )

    def test_full_token_triple_is_enough(self) -> None:
        self.assertTrue(
            deploy.has_usable_credentials(
                {"login_phone": "", "login_password": "", "device_id": "d",
                 "person_uid": "p", "jwt_token": "t"}
            )
        )

    def test_partial_token_triple_is_not_enough(self) -> None:
        self.assertFalse(
            deploy.has_usable_credentials(
                {"login_phone": "", "login_password": "", "device_id": "d",
                 "person_uid": "p", "jwt_token": ""}
            ),
            "缺一项就连不上，不能当作已配置",
        )

    def test_phone_without_password_is_not_enough(self) -> None:
        self.assertFalse(
            deploy.has_usable_credentials(
                {"login_phone": "138", "login_password": "", "device_id": "",
                 "person_uid": "", "jwt_token": ""}
            )
        )

    def test_empty_config_is_not_enough(self) -> None:
        self.assertFalse(
            deploy.has_usable_credentials(
                dict.fromkeys(
                    ["login_phone", "login_password", "device_id", "person_uid", "jwt_token"], ""
                )
            )
        )


class NeteaseDirTest(unittest.TestCase):
    """回归背景：目录名写死成 NeteaseCloudMusicApi 会把用户改过名的
    （比如 NeteaseAPI_tmp）已装环境误报成「没装」。
    """

    def test_follows_configured_path(self) -> None:
        with patch.object(deploy, "config_value", return_value="NeteaseAPI_tmp"):
            self.assertEqual(deploy.netease_dir(), deploy.ROOT / "NeteaseAPI_tmp")

    def test_falls_back_to_default_when_unset(self) -> None:
        with patch.object(deploy, "config_value", return_value=""):
            self.assertEqual(
                deploy.netease_dir(), deploy.ROOT / deploy.NETEASE_DEFAULT_DIR
            )

    def test_absolute_path_is_kept(self) -> None:
        import tempfile

        abs_path = Path(tempfile.gettempdir()).resolve() / "ncm"
        with patch.object(deploy, "config_value", return_value=str(abs_path)):
            self.assertEqual(deploy.netease_dir(), abs_path)


class NeteaseInstallTest(unittest.TestCase):
    """生产安装不能执行依赖 devDependencies 的上游 prepare 脚本。"""

    def test_source_install_skips_development_lifecycle_scripts(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "NeteaseCloudMusicApi"

            def fake_run_ok(cmd: list[str], **kwargs: Any) -> bool:
                if cmd[:2] == ["git", "clone"]:
                    target.mkdir()
                    (target / "app.js").write_text("", encoding="utf-8")
                return True

            with (
                patch.object(deploy, "IS_WINDOWS", False),
                patch.object(deploy, "run_ok", side_effect=fake_run_ok) as run_ok,
            ):
                self.assertTrue(deploy.install_netease_from_source(target))

            npm_call = run_ok.call_args_list[1]
            self.assertEqual(
                npm_call.args[0],
                ["npm", "install", "--omit=dev", "--ignore-scripts"],
            )
            self.assertEqual(npm_call.kwargs["cwd"], target)

    def test_docker_fallback_is_restartable_and_waits_until_ready(self) -> None:
        with (
            patch.object(deploy.shutil, "which", return_value="/usr/bin/docker"),
            patch.object(deploy, "quiet_ok", return_value=True),
            patch.object(deploy, "run_ok", return_value=True) as run_ok,
            patch.object(deploy, "wait_for_port", return_value=True) as wait_for_port,
        ):
            self.assertTrue(deploy.start_netease_container())

        docker_run = run_ok.call_args.args[0]
        self.assertIn("--restart", docker_run)
        self.assertIn("unless-stopped", docker_run)
        wait_for_port.assert_called_once_with("127.0.0.1", 3000, 20)


class ConfigWriteTest(unittest.TestCase):
    """写凭据不能破坏 config/settings.yaml 的 YAML 结构与其他字段。"""

    def test_writes_values_without_breaking_the_file(self) -> None:
        import tempfile

        import yaml

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "config" / "settings.yaml"
            settings_path.parent.mkdir(parents=True)
            settings_path.write_text(
                yaml.safe_dump(
                    {
                        "oopz": {
                            "login_phone": "",
                            "login_password": "",
                            "base_url": "https://gateway.oopz.cn",
                        }
                    },
                    allow_unicode=True,
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            with patch.object(deploy, "ROOT", root):
                deploy.write_login("13800000000", "secret")

            saved = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["oopz"]["login_phone"], "13800000000")
            self.assertEqual(saved["oopz"]["login_password"], "secret")
            self.assertEqual(saved["oopz"]["base_url"], "https://gateway.oopz.cn")


class SectionAwareConfigWriteTest(unittest.TestCase):
    """cookie / enabled 这类键名多个配置块里都有，写错块是静默的。"""

    SAMPLE: ClassVar[dict[str, Any]] = {
        "oopz": {"proxy": ""},
        "netease": {"cookie": ""},
        "web_player": {
            "enabled": False,
            "url": "",
            "cookie_secure": False,
            "admin_cookie_secure": False,
        },
        "screen_share": {
            "enabled": False,
            "agora_app_id": "",
            "agora_app_certificate": "",
        },
        "onebot_v11": {"enabled": False},
        "admin_uids": [],
    }

    def test_writes_into_the_right_section(self) -> None:
        updated, ok = deploy.set_config_field(self.SAMPLE, "web_player", "enabled", True)

        self.assertTrue(ok)
        self.assertTrue(updated["web_player"]["enabled"])
        self.assertFalse(updated["onebot_v11"]["enabled"])

    def test_cookie_goes_to_netease_not_elsewhere(self) -> None:
        updated, ok = deploy.set_config_field(self.SAMPLE, "netease", "cookie", "MUSIC_U=x")

        self.assertTrue(ok)
        self.assertEqual(updated["netease"]["cookie"], "MUSIC_U=x")

    def test_boolean_field_is_written_as_bool(self) -> None:
        updated, ok = deploy.set_config_field(self.SAMPLE, "web_player", "enabled", True)

        self.assertTrue(ok)
        self.assertIs(updated["web_player"]["enabled"], True)

    def test_unknown_section_is_a_no_op(self) -> None:
        updated, ok = deploy.set_config_field(self.SAMPLE, "no_such_section", "api_key", "x")

        self.assertFalse(ok)
        self.assertEqual(updated, self.SAMPLE, "找不到配置块时不能乱改")

    def test_admin_uids_list_is_rewritten(self) -> None:
        updated, ok = deploy.set_admin_uids(self.SAMPLE, ["uid-1", "uid-2"])

        self.assertTrue(ok)
        self.assertEqual(updated["admin_uids"], ["uid-1", "uid-2"])

    def test_result_is_valid_json(self) -> None:
        import json

        data = self.SAMPLE
        for section, key, value in (
            ("web_player", "enabled", True),
            ("netease", "cookie", 'has "quotes" inside'),
            ("oopz", "proxy", "http://127.0.0.1:7890"),
        ):
            data, ok = deploy.set_config_field(data, section, key, value)
            self.assertTrue(ok, f"{section}.{key} 未写入")

        parsed = json.loads(json.dumps(data, ensure_ascii=False))
        self.assertTrue(parsed["web_player"]["enabled"])
        self.assertEqual(parsed["netease"]["cookie"], 'has "quotes" inside')
        self.assertEqual(parsed["oopz"]["proxy"], "http://127.0.0.1:7890")


class ScreenShareDeployTest(unittest.TestCase):
    CONFIG = SectionAwareConfigWriteTest.SAMPLE

    def test_first_run_writes_complete_screen_share_config(self) -> None:
        import json
        import tempfile

        app_id = "a" * 32
        certificate = "b" * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                patch.object(deploy, "ROOT", root),
                patch.object(
                    deploy,
                    "ask",
                    side_effect=[app_id, "https://bot.example.com/"],
                ),
                patch.object(deploy, "ask_secret", return_value=certificate),
            ):
                updated, enabled = deploy.configure_screen_share(self.CONFIG)

            self.assertTrue(enabled)
            plugin_cfg_path = root / "config" / "plugins" / "screen_share" / "config.json"
            self.assertTrue(plugin_cfg_path.exists())
            plugin_cfg = json.loads(plugin_cfg_path.read_text(encoding="utf-8"))
            self.assertTrue(plugin_cfg["enabled"])
            self.assertEqual(plugin_cfg["agora_app_id"], app_id)
            self.assertEqual(plugin_cfg["agora_app_certificate"], certificate)
            self.assertEqual(updated["web_player"]["url"], "https://bot.example.com")
            self.assertTrue(updated["web_player"]["cookie_secure"])
            self.assertTrue(updated["web_player"]["admin_cookie_secure"])

    def test_invalid_credentials_do_not_write_partial_config(self) -> None:
        with (
            patch.object(
                deploy,
                "ask",
                side_effect=["bad-app-id", "http://public.example.com"],
            ),
            patch.object(deploy, "ask_secret", return_value="bad-certificate"),
            patch.object(deploy, "warn"),
        ):
            updated, enabled = deploy.configure_screen_share(self.CONFIG)

        self.assertFalse(enabled)
        self.assertEqual(updated, self.CONFIG)

    def test_public_url_requires_https_but_allows_localhost(self) -> None:
        self.assertTrue(deploy.valid_screen_share_url("https://bot.example.com"))
        self.assertTrue(deploy.valid_screen_share_url("http://localhost:8080"))
        self.assertTrue(deploy.valid_screen_share_url("http://127.0.0.1:8080"))
        self.assertFalse(deploy.valid_screen_share_url("http://bot.example.com"))
        self.assertFalse(deploy.valid_screen_share_url("not-a-url"))

    def test_committed_assets_do_not_require_node(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            asset_dir = Path(tmp)
            for name in deploy.SCREEN_SHARE_REQUIRED_ASSETS:
                (asset_dir / name).write_text("asset", encoding="utf-8")
            with (
                patch.object(deploy, "SCREEN_SHARE_ASSET_DIR", asset_dir),
                patch.object(deploy, "run_ok") as run_ok,
                patch.object(deploy, "say"),
            ):
                deploy.setup_screen_share_assets(install=True)
            run_ok.assert_not_called()

    def test_missing_assets_rebuild_via_plugin_local_client(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            asset_dir = base / "assets"
            client_dir = base / "client"
            asset_dir.mkdir()
            client_dir.mkdir()
            (client_dir / "package-lock.json").write_text("{}", encoding="utf-8")

            def fake_run_ok(command: list[str], **kwargs: Any) -> bool:
                self.assertEqual(kwargs.get("cwd"), client_dir)
                if command[-1] == "build":
                    for name in deploy.SCREEN_SHARE_REQUIRED_ASSETS:
                        (asset_dir / name).write_text("asset", encoding="utf-8")
                return True

            with (
                patch.object(deploy, "SCREEN_SHARE_ASSET_DIR", asset_dir),
                patch.object(deploy, "SCREEN_SHARE_CLIENT_DIR", client_dir),
                patch.object(deploy.shutil, "which", return_value="/usr/bin/npm"),
                patch.object(deploy, "run_ok", side_effect=fake_run_ok) as run_ok,
                patch.object(deploy, "say"),
                patch.object(deploy, "warn"),
            ):
                deploy.setup_screen_share_assets(install=True)

            npm = "npm.cmd" if deploy.IS_WINDOWS else "npm"
            self.assertEqual(
                [call.args[0] for call in run_ok.call_args_list],
                [
                    [npm, "ci"],
                    [npm, "run", "typecheck"],
                    [npm, "run", "build"],
                ],
            )

    def test_readiness_checks_redis_https_credentials_and_assets(self) -> None:
        import json
        import tempfile

        data, ok = deploy.set_config_field(self.CONFIG, "web_player", "url", "https://bot.example.com")
        self.assertTrue(ok)
        plugin_cfg = {
            "enabled": True,
            "agora_app_id": "a" * 32,
            "agora_app_certificate": "b" * 32,
        }

        import yaml

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            asset_dir = root / "assets"
            asset_dir.mkdir()
            settings_path = root / "config" / "settings.yaml"
            settings_path.parent.mkdir(parents=True)
            settings_path.write_text(
                yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            plugin_path = root / "config" / "plugins" / "screen_share" / "config.json"
            plugin_path.parent.mkdir(parents=True)
            plugin_path.write_text(json.dumps(plugin_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            for name in deploy.SCREEN_SHARE_REQUIRED_ASSETS:
                (asset_dir / name).write_text("asset", encoding="utf-8")
            with (
                patch.object(deploy, "ROOT", root),
                patch.object(deploy, "SCREEN_SHARE_ASSET_DIR", asset_dir),
                patch.object(deploy, "redis_alive", return_value=True),
            ):
                enabled, ready, reasons = deploy.screen_share_readiness()

        self.assertTrue(enabled)
        self.assertTrue(ready)
        self.assertEqual(reasons, [])

    def test_docker_release_uses_multistage_ui_build_without_node_in_runtime(self) -> None:
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
        self.assertIn("AS ui-builder", dockerfile)
        self.assertIn("COPY --from=ui-builder", dockerfile)
        self.assertIn("/build/plugins/*/client", dockerfile)
        self.assertNotIn("screen_share", dockerfile)
        runtime_stage = dockerfile.split("FROM python:", 1)[1]
        self.assertNotIn("npm ", runtime_stage)
        self.assertNotIn("nodejs", runtime_stage)
        self.assertIn("node_modules/", dockerignore)
        self.assertIn("ui/public/admin/bundle/", dockerignore)
        self.assertIn("ui/public/player/bundle/", dockerignore)
        self.assertIn("plugins/*/assets/app.js", dockerignore)


class EnvFileTest(unittest.TestCase):
    """start.sh 的 .env 能力并进来之后不能丢。"""

    def setUp(self) -> None:
        import tempfile

        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self._orig_root = deploy.ROOT
        deploy.ROOT = self.tmp
        self.addCleanup(setattr, deploy, "ROOT", self._orig_root)

    def _write_env(self, text: str) -> None:
        (self.tmp / ".env").write_text(text, encoding="utf-8")

    def test_reads_plain_pairs(self) -> None:
        self._write_env('CLASH_MIXED_PORT=7899\nCLASH_KERNEL_BIN="mihomo"\n')
        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("CLASH_MIXED_PORT", None)
            os.environ.pop("CLASH_KERNEL_BIN", None)
            deploy.load_env_files()
            self.assertEqual(os.environ["CLASH_MIXED_PORT"], "7899")
            self.assertEqual(os.environ["CLASH_KERNEL_BIN"], "mihomo", "引号要去掉")

    def test_existing_env_wins(self) -> None:
        """命令行上临时指定的值不该被 .env 盖掉，文档里就是这么用的。"""
        self._write_env("CLASH_AUTO_START=0\n")
        with patch.dict("os.environ", {"CLASH_AUTO_START": "1"}):
            deploy.load_env_files()
            import os

            self.assertEqual(os.environ["CLASH_AUTO_START"], "1")

    def test_comments_and_blank_lines_are_ignored(self) -> None:
        self._write_env("# 注释\n\nFOO_BAR=1\n")
        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("FOO_BAR", None)
            deploy.load_env_files()
            self.assertEqual(os.environ["FOO_BAR"], "1")

    def test_missing_file_is_fine(self) -> None:
        deploy.load_env_files()  # 不该抛异常


class ClashFlagTest(unittest.TestCase):
    def test_flag_accepts_common_truthy_spellings(self) -> None:
        for value in ("1", "true", "TRUE", "yes", "on"):
            with patch.dict("os.environ", {"X": value}):
                self.assertTrue(deploy.env_flag("X"), value)

    def test_flag_rejects_others(self) -> None:
        for value in ("0", "false", "no", ""):
            with patch.dict("os.environ", {"X": value}):
                self.assertFalse(deploy.env_flag("X"), value)

    def test_kernel_lookup_prefers_configured_binary(self) -> None:
        with (
            patch.dict("os.environ", {"CLASH_KERNEL_BIN": "my-clash"}),
            patch.object(deploy.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}"),
        ):
            self.assertEqual(deploy.find_clash_kernel(), "/usr/bin/my-clash")

    def test_kernel_lookup_falls_back_to_known_names(self) -> None:
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(
                deploy.shutil, "which",
                side_effect=lambda n: "/usr/bin/mihomo" if n == "mihomo" else None,
            ),
        ):
            self.assertEqual(deploy.find_clash_kernel(), "/usr/bin/mihomo")

    def test_kernel_missing_returns_none(self) -> None:
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(deploy.shutil, "which", return_value=None),
        ):
            self.assertIsNone(deploy.find_clash_kernel())


class StartShRemovedTest(unittest.TestCase):
    def test_start_sh_is_gone_and_unreferenced(self) -> None:
        self.assertFalse((REPO_ROOT / "start.sh").exists())
        for name in ("README.md", "docs/quickstart.md"):
            self.assertNotIn(
                "start.sh",
                (REPO_ROOT / name).read_text(encoding="utf-8"),
                f"{name} still points at the removed script",
            )


class DeadUpstreamTest(unittest.TestCase):
    """上游 git 仓库已因版权清空，不能再靠 clone 装网易云 API。"""

    def test_does_not_clone_the_dead_repo(self) -> None:
        source = (REPO_ROOT / "deploy.py").read_text(encoding="utf-8")

        self.assertNotIn(
            "Binaryify/NeteaseCloudMusicApi.git",
            source,
            "该仓库已清空，clone 下来只有一个 README，装不出可用的服务",
        )

    def test_uses_the_fork_the_docs_use(self) -> None:
        """脚本装的必须和文档教用户装的是同一个，否则两条路会跑偏。"""
        docs = (REPO_ROOT / "docs" / "quickstart.md").read_text(encoding="utf-8")

        self.assertIn("api-enhanced", deploy.NETEASE_REPO)
        self.assertIn("api-enhanced", docs)


class UiAssetsTest(unittest.TestCase):
    """Web 前端产物就绪时不依赖 Node.js，缺失时可自动从 ui/ 源码恢复。"""

    def test_repo_ui_public_assets_are_ready(self) -> None:
        self.assertTrue(deploy.ui_assets_ready())

    def test_setup_ui_assets_skips_npm_when_ready(self) -> None:
        with (
            patch.object(deploy, "ui_assets_ready", return_value=True),
            patch.object(deploy, "run_ok") as run_ok,
        ):
            deploy.setup_ui_assets(install=True)
        run_ok.assert_not_called()

    def test_setup_ui_assets_rebuilds_when_missing(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            ui_dir = Path(tmp) / "ui"
            public_dir = ui_dir / "public"
            ui_dir.mkdir(parents=True)
            (ui_dir / "package-lock.json").write_text("{}", encoding="utf-8")

            def fake_run_ok(cmd: list[str], **kwargs: Any) -> bool:
                if cmd[-1] == "build":
                    for rel in deploy.UI_REQUIRED_ASSETS:
                        target = public_dir / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text("ok", encoding="utf-8")
                return True

            with (
                patch.object(deploy, "IS_WINDOWS", False),
                patch.object(deploy, "UI_DIR", ui_dir),
                patch.object(deploy, "UI_PUBLIC_DIR", public_dir),
                patch.object(deploy.shutil, "which", return_value="/usr/bin/npm"),
                patch.object(deploy, "run_ok", side_effect=fake_run_ok) as run_ok,
            ):
                deploy.setup_ui_assets(install=True)
                self.assertTrue(deploy.ui_assets_ready())

            cmds = [c.args[0] for c in run_ok.call_args_list]
            self.assertEqual(
                cmds,
                [
                    ["npm", "ci"],
                    ["npm", "run", "typecheck"],
                    ["npm", "run", "build"],
                ],
            )

    def test_setup_ui_assets_rebuilds_when_source_is_newer_than_bundle(self) -> None:
        import os
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as tmp:
            ui_dir = Path(tmp) / "ui"
            public_dir = ui_dir / "public"
            src_dir = ui_dir / "src" / "admin"
            src_dir.mkdir(parents=True)
            (ui_dir / "package-lock.json").write_text("{}", encoding="utf-8")
            src_file = src_dir / "App.tsx"
            src_file.write_text("export const v = 2;", encoding="utf-8")

            old_time = time.time() - 120
            for rel in deploy.UI_REQUIRED_ASSETS:
                target = public_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("old-bundle", encoding="utf-8")
                os.utime(target, (old_time, old_time))

            new_time = time.time() + 10
            os.utime(src_file, (new_time, new_time))

            def fake_run_ok(cmd: list[str], **kwargs: Any) -> bool:
                if cmd[-1] == "build":
                    rebuilt_time = new_time + 10
                    for rel in deploy.UI_COMPILED_ASSETS:
                        target = public_dir / rel
                        target.write_text("new-bundle", encoding="utf-8")
                        os.utime(target, (rebuilt_time, rebuilt_time))
                return True

            with (
                patch.object(deploy, "IS_WINDOWS", False),
                patch.object(deploy, "UI_DIR", ui_dir),
                patch.object(deploy, "UI_PUBLIC_DIR", public_dir),
                patch.object(deploy.shutil, "which", return_value="/usr/bin/npm"),
                patch.object(deploy, "run_ok", side_effect=fake_run_ok) as run_ok,
            ):
                self.assertTrue(deploy.ui_assets_stale())
                self.assertFalse(deploy.ui_assets_ready())
                deploy.setup_ui_assets(install=True)
                self.assertFalse(deploy.ui_assets_stale())
                self.assertTrue(deploy.ui_assets_ready())

            self.assertEqual(
                [c.args[0] for c in run_ok.call_args_list],
                [["npm", "ci"], ["npm", "run", "typecheck"], ["npm", "run", "build"]],
            )

    def test_setup_screen_share_assets_rebuilds_when_client_source_is_newer(self) -> None:
        import os
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            asset_dir = base / "assets"
            client_dir = base / "client"
            (client_dir / "src").mkdir(parents=True)
            asset_dir.mkdir(parents=True)
            (client_dir / "package-lock.json").write_text("{}", encoding="utf-8")
            src_file = client_dir / "src" / "main.ts"
            src_file.write_text("export const x = 2;", encoding="utf-8")

            old_time = time.time() - 120
            for name in deploy.SCREEN_SHARE_REQUIRED_ASSETS:
                p = asset_dir / name
                p.write_text("old", encoding="utf-8")
                os.utime(p, (old_time, old_time))

            new_time = time.time() + 10
            os.utime(src_file, (new_time, new_time))

            def fake_run_ok(cmd: list[str], **kwargs: Any) -> bool:
                if cmd[-1] == "build":
                    rebuilt_time = new_time + 10
                    out = asset_dir / "app.js"
                    out.write_text("new", encoding="utf-8")
                    os.utime(out, (rebuilt_time, rebuilt_time))
                return True

            with (
                patch.object(deploy, "IS_WINDOWS", False),
                patch.object(deploy, "SCREEN_SHARE_ASSET_DIR", asset_dir),
                patch.object(deploy, "SCREEN_SHARE_CLIENT_DIR", client_dir),
                patch.object(deploy.shutil, "which", return_value="/usr/bin/npm"),
                patch.object(deploy, "run_ok", side_effect=fake_run_ok) as run_ok,
            ):
                self.assertTrue(deploy.screen_share_assets_stale())
                self.assertFalse(deploy.screen_share_assets_ready())
                deploy.setup_screen_share_assets(install=True)
                self.assertFalse(deploy.screen_share_assets_stale())
                self.assertTrue(deploy.screen_share_assets_ready())

            self.assertEqual(
                [c.args[0] for c in run_ok.call_args_list],
                [["npm", "ci"], ["npm", "run", "typecheck"], ["npm", "run", "build"]],
            )

    def test_sealos_dockerfile_matches_multistage_ui_and_json_config_if_present(self) -> None:
        sealos_df = REPO_ROOT / ".sealos" / "Dockerfile.bot"
        if not sealos_df.is_file():
            self.skipTest(".sealos/Dockerfile.bot not present in workspace")
        content = sealos_df.read_text(encoding="utf-8")
        self.assertNotIn("config.example.py", content)
        self.assertNotIn("private_key.example.py", content)
        self.assertIn("AS ui-builder", content)
        self.assertIn("COPY --from=ui-builder", content)
        self.assertIn("/build/plugins/*/client", content)
        self.assertIn("settings.example.yaml", content)


class LegacyConfigMigrationDeployTest(unittest.TestCase):
    """升级用户有旧 config.py 时必须用虚拟环境跑迁移，迁移失败不能用空白模板覆盖现场。"""

    def _prepare_root(self, tmp: str, *, with_legacy: bool = True) -> Path:
        root = Path(tmp)
        (root / "config").mkdir(parents=True)
        (root / "config" / "settings.example.yaml").write_text(
            'oopz:\n  default_area: ""\n',
            encoding="utf-8",
        )
        if with_legacy:
            (root / "config.py").write_text(
                "OOPZ_CONFIG = {'default_area': 'legacy-area-99', 'person_uid': 'u-old'}\n",
                encoding="utf-8",
            )
        return root

    def test_migrates_legacy_config_using_venv_python_subprocess(self) -> None:
        import tempfile

        import yaml

        with tempfile.TemporaryDirectory() as tmp:
            root = self._prepare_root(tmp, with_legacy=True)
            real_run = deploy.subprocess.run
            used_interpreters: list[str] = []

            def spy_run(cmd: list[str], *args: Any, **kwargs: Any):
                used_interpreters.append(cmd[0])
                return real_run(cmd, *args, **kwargs)

            venv_py = Path(sys.executable)
            with (
                patch.object(deploy, "ROOT", root),
                patch.object(deploy.subprocess, "run", side_effect=spy_run),
                patch.object(deploy, "say"),
                patch.object(deploy, "warn"),
            ):
                created = deploy.ensure_config_files(venv_py)

            self.assertEqual(used_interpreters, [str(venv_py)])
            self.assertIn("config/settings.yaml", created)
            migrated = yaml.safe_load((root / "config" / "settings.yaml").read_text(encoding="utf-8"))
            self.assertEqual(migrated["oopz"]["default_area"], "legacy-area-99")
            self.assertEqual(migrated["oopz"]["person_uid"], "u-old")

    def test_failed_legacy_migration_preserves_scene_without_copying_template(self) -> None:
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = self._prepare_root(tmp, with_legacy=True)
            fake_python = root / ".venv" / "python"
            fake_python.parent.mkdir(parents=True)
            fake_python.write_text("", encoding="utf-8")
            failed_proc = subprocess.CompletedProcess(
                args=[str(fake_python)],
                returncode=1,
                stdout="",
                stderr="ModuleNotFoundError: No module named 'cryptography'",
            )
            with (
                patch.object(deploy, "ROOT", root),
                patch.object(deploy.subprocess, "run", return_value=failed_proc),
                patch.object(deploy, "warn"),
                self.assertRaises(deploy.LegacyConfigMigrationError),
            ):
                deploy.ensure_config_files(fake_python)

            # 迁移失败必须保留现场：不能生成空白模板 config/settings.yaml，旧 config.py 原样保留
            self.assertFalse((root / "config" / "settings.yaml").exists())
            self.assertTrue((root / "config.py").exists())

    def test_fresh_install_without_legacy_config_copies_template(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = self._prepare_root(tmp, with_legacy=False)
            with (
                patch.object(deploy, "ROOT", root),
                patch.object(deploy, "say"),
            ):
                created = deploy.ensure_config_files(Path(sys.executable))

            self.assertEqual(created, ["config/settings.yaml"])
            self.assertTrue((root / "config" / "settings.yaml").exists())

    def test_reads_and_updates_settings_yaml_from_template(self) -> None:
        import shutil
        import tempfile

        import yaml

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "config" / "settings.yaml"
            target.parent.mkdir(parents=True)
            shutil.copy(REPO_ROOT / "config" / "settings.example.yaml", target)
            with patch.object(deploy, "ROOT", root):
                self.assertEqual(deploy.config_section_string("oopz", "base_url"), "https://gateway.oopz.cn")
                deploy.write_login("13800000000", "secret")

            saved = yaml.safe_load(target.read_text(encoding="utf-8"))
            self.assertEqual(saved["oopz"]["login_phone"], "13800000000")
            self.assertEqual(saved["oopz"]["base_url"], "https://gateway.oopz.cn")


if __name__ == "__main__":
    unittest.main()
