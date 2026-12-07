"""云端插件市场、安全校验、热升级回滚与动态 UI 宿主全链路测试。"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from domain.plugins.plugin_operation import PluginOperationCode  # noqa: E402
from infrastructure.config import settings as settings_store  # noqa: E402
from infrastructure.runtime.bot_runtime import PluginRuntime  # noqa: E402
from infrastructure.runtime.plugin_runtime.loader import get_plugin_config_schema  # noqa: E402
from infrastructure.runtime.plugin_runtime.market import (  # noqa: E402
    INSTALL_META_FILENAME,
    PluginMarketService,
    check_plugin_compatibility,
    check_python_dependencies,
    read_install_meta,
    rewrite_github_url,
    validate_market_settings,
)
from interfaces.web.plugin_routes import (  # noqa: E402
    AdminNavItem,
    admin_navigation_for_base,
    register_web,
)


def _make_plugin_zip(
    plugin_id: str,
    version: str,
    *,
    extra_files: dict[str, bytes | str] | None = None,
    manifest_overrides: dict | None = None,
    on_load_body: str = "return None",
    require_api_key: bool = False,
) -> tuple[bytes, str]:
    manifest = {
        "id": plugin_id,
        "name": f"Demo {plugin_id}",
        "version": version,
        "description": f"{plugin_id} v{version}",
        "author": "Test",
        "min_bot_version": "1.0.0",
        "python_dependencies": [],
        "tags": ["test"],
        "commands": [f"/{plugin_id}"],
        "has_admin_ui": False,
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)

    config_field_code = (
        """
        return PluginConfigSpec((
            PluginConfigField(
                "api_key",
                default="",
                required=True,
                description="必填密钥",
            ),
        ))
        """
        if require_api_key
        else """
        return PluginConfigSpec((
            PluginConfigField("enabled", default=True, description="是否启用"),
        ))
        """
    )

    init_code = f'''from domain.plugins.base import (
    BotModule,
    PluginCommandCapabilities,
    PluginConfigField,
    PluginConfigSpec,
    PluginMetadata,
)
from infrastructure.runtime.plugin_runtime.sdk import PluginCommandMixin

VERSION_MARKER = "{version}"


class DemoMarketPlugin(PluginCommandMixin, BotModule):
    @property
    def metadata(self) -> PluginMetadata:
        return PluginMetadata("{plugin_id}", "{plugin_id} v{version}", version="{version}")

    @property
    def command_capabilities(self) -> PluginCommandCapabilities:
        return PluginCommandCapabilities(slash_commands=("/{plugin_id}",))

    @property
    def config_spec(self) -> PluginConfigSpec:
{config_field_code}

    async def on_load(self, handler, config=None) -> None:
        {on_load_body}

    async def dispatch_command(self, command_text, channel, area, user, handler) -> None:
        await self._send(handler, VERSION_MARKER, channel, area)
'''

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{plugin_id}/__init__.py", init_code.encode("utf-8"))
        zf.writestr(f"{plugin_id}/plugin.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
        for rel, content in (extra_files or {}).items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(rel, raw)
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest()


class _MemoryFetcher:
    def __init__(self, json_map: dict[str, object], bytes_map: dict[str, bytes]):
        self.json_map = dict(json_map)
        self.bytes_map = dict(bytes_map)
        self.json_calls: list[str] = []
        self.bytes_calls: list[str] = []

    def publish(self, url: str, releases: dict[str, str], *, note: str = "") -> None:
        entries = []
        for name, version in releases.items():
            package, sha = _make_plugin_zip(name, version, extra_files={f"{name}/release.txt": note})
            download = f"{url.rsplit('/', 1)[0]}/{name}-{version}.zip"
            self.bytes_map[download] = package
            entries.append({"id": name, "version": version, "download_url": download, "sha256": sha})
        self.json_map[url] = {"plugins": entries}

    async def fetch_json(self, url: str):
        self.json_calls.append(url)
        val = self.json_map[url]
        if isinstance(val, Exception):
            raise val
        return copy.deepcopy(val)

    async def fetch_bytes(self, url: str) -> bytes:
        self.bytes_calls.append(url)
        val = self.bytes_map[url]
        if isinstance(val, Exception):
            raise val
        return val


class PluginMarketCoreTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.plugins_dir = self.root / "data" / "plugins"
        self.state_path = self.root / "data" / "plugin_runtime_state.json"
        self.settings_path = self.root / "config" / "settings.yaml"
        self._orig_market = copy.deepcopy(settings_store.PLUGIN_MARKET_CONFIG)
        self._orig_locked = settings_store.get_env_locked_fields()
        self.addCleanup(self._restore_market_config)

    def _restore_market_config(self) -> None:
        settings_store.PLUGIN_MARKET_CONFIG.clear()
        settings_store.PLUGIN_MARKET_CONFIG.update(self._orig_market)
        settings_store.set_env_locked_fields(self._orig_locked)

    def _configure_sources(self, sources: list[dict], *, mirror: str = "", cache_ttl: int = 300) -> None:
        settings_store.PLUGIN_MARKET_CONFIG.clear()
        settings_store.PLUGIN_MARKET_CONFIG.update(
            {
                "plugins_dir": str(self.plugins_dir),
                "proxy": "",
                "github_mirror": mirror,
                "cache_ttl_seconds": cache_ttl,
                "sources": sources,
            }
        )

    def test_github_mirror_rewrite_only_touches_github_hosts(self) -> None:
        gh = "https://github.com/tangqingfeng7/Oopzbot-plugins/releases/latest/download/registry.json"
        rewritten = rewrite_github_url(gh, "https://gh-proxy.com/")
        self.assertEqual(rewritten, f"https://gh-proxy.com/{gh}")
        # 不重复叠加前缀
        self.assertEqual(rewrite_github_url(rewritten, "https://gh-proxy.com/"), rewritten)
        # 非 GitHub 地址保持原样
        other = "https://plugins.example.com/registry.json"
        self.assertEqual(rewrite_github_url(other, "https://gh-proxy.com/"), other)

    def test_dependency_and_version_compatibility_checks(self) -> None:
        self.assertEqual(check_python_dependencies(["pydantic>=2.0"]), ())
        missing = check_python_dependencies(["nonexistent_pkg_xyz_999>=1.0"])
        self.assertEqual(missing, ("nonexistent_pkg_xyz_999>=1.0",))

        compat_bad_bot = check_plugin_compatibility({"min_bot_version": "99.0.0"})
        self.assertFalse(compat_bad_bot.compatible)
        self.assertIn("99.0.0", compat_bad_bot.version_error)

        compat_bad_ui = check_plugin_compatibility({"ui_api_version": 99})
        self.assertFalse(compat_bad_ui.compatible)
        self.assertIn("v99", compat_bad_ui.ui_api_error)

    def test_validate_market_settings_rejects_bad_inputs(self) -> None:
        with self.assertRaises(ValueError):
            validate_market_settings({"plugins_dir": ""})
        with self.assertRaises(ValueError):
            validate_market_settings({"github_mirror": "ftp://bad"})
        with self.assertRaises(ValueError):
            validate_market_settings({"cache_ttl_seconds": -1})
        with self.assertRaises(ValueError):
            validate_market_settings({"sources": [{"id": "bad id!", "name": "x", "url": "https://a.com/r.json", "enabled": True}]})
        with self.assertRaises(ValueError):
            validate_market_settings({"sources": [{"id": "a", "name": "x", "url": "file:///etc/passwd", "enabled": True}]})

    async def test_install_auto_loads_and_preserves_install_on_missing_required_config(self) -> None:
        zip_ok, sha_ok = _make_plugin_zip("demo_ok", "1.0.0")
        zip_cfg, sha_cfg = _make_plugin_zip("demo_cfg", "1.0.0", require_api_key=True)
        reg_url = "https://registry.example.test/registry.json"
        dl_ok = "https://registry.example.test/demo_ok-1.0.0.zip"
        dl_cfg = "https://registry.example.test/demo_cfg-1.0.0.zip"

        self._configure_sources([{"id": "official", "name": "官方", "url": reg_url, "enabled": True}])
        fetcher = _MemoryFetcher(
            {
                reg_url: {
                    "schema_version": 1,
                    "plugins": [
                        {
                            "id": "demo_ok",
                            "name": "Demo OK",
                            "version": "1.0.0",
                            "description": "正常插件",
                            "author": "Test",
                            "download_url": dl_ok,
                            "sha256": sha_ok,
                            "size": len(zip_ok),
                        },
                        {
                            "id": "demo_cfg",
                            "name": "Demo CFG",
                            "version": "1.0.0",
                            "description": "需配置插件",
                            "author": "Test",
                            "download_url": dl_cfg,
                            "sha256": sha_cfg,
                            "size": len(zip_cfg),
                        },
                    ],
                }
            },
            {dl_ok: zip_ok, dl_cfg: zip_cfg},
        )
        market = PluginMarketService(
            plugins_dir=self.plugins_dir,
            project_root=str(self.root),
            settings_path=str(self.settings_path),
            http_fetcher=fetcher,
        )
        runtime = PluginRuntime(plugins_dir=str(self.plugins_dir), state_path=self.state_path, market=market)
        self.addAsyncCleanup(runtime.stop)

        res_ok = await market.install("demo_ok", runtime=runtime, handler=SimpleNamespace())
        self.assertTrue(res_ok.ok)
        self.assertTrue(res_ok.installed)
        self.assertTrue(res_ok.loaded)
        self.assertTrue((self.plugins_dir / "demo_ok" / INSTALL_META_FILENAME).is_file())
        self.assertIn("demo_ok", runtime.enabled_plugin_names())
        schema = get_plugin_config_schema("demo_ok", registry=runtime.registry, plugins_dir=self.plugins_dir)
        self.assertIsNotNone(schema)

        # 缺必填配置时：下载安装保留在磁盘，同时清晰给出未自动启用的提示
        res_cfg = await market.install("demo_cfg", runtime=runtime, handler=SimpleNamespace())
        self.assertTrue(res_cfg.ok)
        self.assertTrue(res_cfg.installed)
        self.assertFalse(res_cfg.loaded)
        self.assertIn("api_key", res_cfg.load_error)
        self.assertTrue((self.plugins_dir / "demo_cfg" / "__init__.py").is_file())

    async def test_checksum_mismatch_zip_slip_and_local_conflict_are_blocked(self) -> None:
        zip_v1, sha_v1 = _make_plugin_zip("demo_sec", "1.0.0")
        bad_zip_buf = io.BytesIO()
        with zipfile.ZipFile(bad_zip_buf, "w") as zf:
            zf.writestr("../escape.py", b"print('evil')")
            zf.writestr("demo_slip/__init__.py", b"")
        bad_zip = bad_zip_buf.getvalue()
        bad_sha = hashlib.sha256(bad_zip).hexdigest()

        reg_url = "https://registry.example.test/registry.json"
        self._configure_sources([{"id": "official", "name": "官方", "url": reg_url, "enabled": True}])
        fetcher = _MemoryFetcher(
            {
                reg_url: {
                    "schema_version": 1,
                    "plugins": [
                        {
                            "id": "demo_sec",
                            "name": "Bad SHA",
                            "version": "1.0.0",
                            "download_url": "https://registry.example.test/sec.zip",
                            "sha256": "0" * 64,
                            "size": len(zip_v1),
                        },
                        {
                            "id": "demo_slip",
                            "name": "Zip Slip",
                            "version": "1.0.0",
                            "download_url": "https://registry.example.test/slip.zip",
                            "sha256": bad_sha,
                            "size": len(bad_zip),
                        },
                        {
                            "id": "local_only",
                            "name": "Local Conflict",
                            "version": "1.0.0",
                            "download_url": "https://registry.example.test/local.zip",
                            "sha256": sha_v1,
                            "size": len(zip_v1),
                        },
                    ],
                }
            },
            {
                "https://registry.example.test/sec.zip": zip_v1,
                "https://registry.example.test/slip.zip": bad_zip,
                "https://registry.example.test/local.zip": zip_v1,
            },
        )
        market = PluginMarketService(plugins_dir=self.plugins_dir, project_root=str(self.root), http_fetcher=fetcher)

        # 1. SHA-256 不匹配
        res_sha = await market.install("demo_sec")
        self.assertFalse(res_sha.ok)
        self.assertEqual(res_sha.code, PluginOperationCode.CHECKSUM_MISMATCH)
        self.assertFalse((self.plugins_dir / "demo_sec").exists())

        # 2. Zip Slip 路径穿越被拦截
        res_slip = await market.install("demo_slip")
        self.assertFalse(res_slip.ok)
        self.assertIn("路径穿越", res_slip.message)
        self.assertFalse((self.plugins_dir / "escape.py").exists())

        # 3. 手动放置的本地插件禁止云端覆盖安装或升级
        local_dir = self.plugins_dir / "local_only"
        local_dir.mkdir(parents=True, exist_ok=True)
        (local_dir / "__init__.py").write_text("# local\n", encoding="utf-8")
        res_conflict = await market.install("local_only")
        self.assertFalse(res_conflict.ok)
        self.assertEqual(res_conflict.code, PluginOperationCode.LOCAL_CONFLICT)
        res_upd_local = await market.update("local_only")
        self.assertFalse(res_upd_local.ok)
        self.assertEqual(res_upd_local.code, PluginOperationCode.LOCAL_CONFLICT)

    async def test_hot_upgrade_and_automatic_rollback_on_broken_release(self) -> None:
        zip_v1, sha_v1 = _make_plugin_zip("demo_up", "1.0.0")
        zip_v2, sha_v2 = _make_plugin_zip("demo_up", "1.1.0")
        zip_v3_bad, sha_v3_bad = _make_plugin_zip(
            "demo_up",
            "1.2.0",
            on_load_body='raise RuntimeError("新版本启动崩了")',
        )
        reg_url = "https://registry.example.test/registry.json"
        self._configure_sources([{"id": "official", "name": "官方", "url": reg_url, "enabled": True}], cache_ttl=0)
        fetcher = _MemoryFetcher(
            {
                reg_url: {
                    "schema_version": 1,
                    "plugins": [
                        {
                            "id": "demo_up",
                            "name": "Demo Up",
                            "version": "1.0.0",
                            "download_url": "https://registry.example.test/v1.zip",
                            "sha256": sha_v1,
                            "size": len(zip_v1),
                        }
                    ],
                }
            },
            {
                "https://registry.example.test/v1.zip": zip_v1,
                "https://registry.example.test/v2.zip": zip_v2,
                "https://registry.example.test/v3.zip": zip_v3_bad,
            },
        )
        market = PluginMarketService(plugins_dir=self.plugins_dir, project_root=str(self.root), http_fetcher=fetcher)
        runtime = PluginRuntime(plugins_dir=str(self.plugins_dir), state_path=self.state_path, market=market)
        self.addAsyncCleanup(runtime.stop)

        # 安装 1.0.0 并运行
        inst = await market.install("demo_up", runtime=runtime, handler=SimpleNamespace())
        self.assertTrue(inst.ok and inst.loaded)
        loaded_v1 = runtime.registry.get("demo_up")
        assert loaded_v1 is not None
        self.assertEqual(loaded_v1.metadata.version, "1.0.0")

        # 升级到 1.1.0 成功热替换
        fetcher.json_map[reg_url] = {
            "schema_version": 1,
            "plugins": [
                {
                    "id": "demo_up",
                    "name": "Demo Up",
                    "version": "1.1.0",
                    "download_url": "https://registry.example.test/v2.zip",
                    "sha256": sha_v2,
                    "size": len(zip_v2),
                }
            ],
        }
        up_ok = await market.update("demo_up", runtime=runtime, handler=SimpleNamespace())
        self.assertTrue(up_ok.ok)
        self.assertEqual(up_ok.version, "1.1.0")
        loaded_v2 = runtime.registry.get("demo_up")
        assert loaded_v2 is not None
        self.assertEqual(loaded_v2.metadata.version, "1.1.0")

        # 升级到损坏的 1.2.0 -> 自动回滚到 1.1.0 且重新运行
        fetcher.json_map[reg_url] = {
            "schema_version": 1,
            "plugins": [
                {
                    "id": "demo_up",
                    "name": "Demo Up",
                    "version": "1.2.0",
                    "download_url": "https://registry.example.test/v3.zip",
                    "sha256": sha_v3_bad,
                    "size": len(zip_v3_bad),
                }
            ],
        }
        up_fail = await market.update("demo_up", runtime=runtime, handler=SimpleNamespace())
        self.assertFalse(up_fail.ok)
        self.assertTrue(up_fail.rolled_back)
        self.assertEqual(up_fail.version, "1.1.0")
        restored = runtime.registry.get("demo_up")
        assert restored is not None
        self.assertEqual(restored.metadata.version, "1.1.0")

        # 删除插件：默认保留配置文件，传 purge_config=True 时清理
        cfg_file = self.root / "config" / "plugins" / "demo_up" / "config.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text('{"enabled": true}\n', encoding="utf-8")

        rm_keep = await market.remove("demo_up", runtime=runtime, handler=SimpleNamespace(), purge_config=False)
        self.assertTrue(rm_keep.ok)
        self.assertFalse((self.plugins_dir / "demo_up").exists())
        self.assertTrue(cfg_file.is_file())
        self.assertNotIn("demo_up", runtime.desired_plugin_names())

        # 重装后再带 purge_config=True 删除
        fetcher.json_map[reg_url] = {
            "schema_version": 1,
            "plugins": [
                {
                    "id": "demo_up",
                    "name": "Demo Up",
                    "version": "1.1.0",
                    "download_url": "https://registry.example.test/v2.zip",
                    "sha256": sha_v2,
                    "size": len(zip_v2),
                }
            ],
        }
        await market.install("demo_up", runtime=runtime, handler=SimpleNamespace())
        rm_purge = await market.remove("demo_up", runtime=runtime, handler=SimpleNamespace(), purge_config=True)
        self.assertTrue(rm_purge.ok)
        self.assertFalse(cfg_file.exists())

    def _market_with_sources(self, sources: dict[str, str]) -> tuple[PluginMarketService, PluginRuntime, _MemoryFetcher]:
        self._configure_sources([{"id": name, "url": url} for name, url in sources.items()], cache_ttl=0)
        fetcher = _MemoryFetcher({}, {})
        market = PluginMarketService(plugins_dir=self.plugins_dir, project_root=str(self.root), http_fetcher=fetcher)
        runtime = PluginRuntime(plugins_dir=str(self.plugins_dir), state_path=self.state_path, market=market)
        self.addAsyncCleanup(runtime.stop)
        return market, runtime, fetcher

    async def _prepare_upgrade(self, *names: str) -> tuple[PluginMarketService, PluginRuntime]:
        url = "https://registry.example.test/registry.json"
        market, runtime, fetcher = self._market_with_sources({"official": url})
        fetcher.publish(url, dict.fromkeys(names, "1.0.0"))
        for name in names:
            installed = await market.install(name, runtime=runtime, handler=SimpleNamespace())
            self.assertTrue(installed.loaded, installed.message)
        fetcher.publish(url, dict.fromkeys(names, "2.0.0"))
        return market, runtime

    async def test_catalog_and_bulk_upgrade_follow_installed_source(self) -> None:
        first, origin = "https://a.test/index.json", "https://b.test/index.json"
        market, runtime, fetcher = self._market_with_sources({"a": first, "b": origin})
        fetcher.publish(first, {"demo_up": "9.0.0"})
        fetcher.publish(origin, {"demo_up": "1.0.0"})
        self.assertTrue((await market.install("demo_up", source_id="b", runtime=runtime)).ok)
        for sources in ((first, origin), (origin, first)):
            self._configure_sources([{"id": "a" if url == first else "b", "url": url} for url in sources])
            item, = (await market.fetch_catalog(force_refresh=True))["plugins"]
            self.assertEqual((item["source_id"], item["update_available"]), ("b", False))
        other, = (await market.fetch_catalog(source_id="a"))["plugins"]
        self.assertFalse(other["update_available"])
        self.assertEqual((other["source_id"], other["installed_source_id"], other["version"]), ("a", "b", "9.0.0"))

        result = await market.update_all(runtime=runtime)
        self.assertEqual((result["checked"], result["updatable"], result["updated"]), (1, 0, 0))
        self._configure_sources([{"id": "a", "url": first}, {"id": "b", "url": origin}], cache_ttl=0)
        fetcher.publish(origin, {"demo_up": "1.1.0"})
        fetcher.json_calls.clear()
        fetcher.bytes_calls.clear()
        result = await market.update_all(runtime=runtime)
        self.assertEqual((result["ok"], result["updatable"], result["updated"]), (True, 1, 1))
        self.assertCountEqual(fetcher.json_calls, [first, origin])
        self.assertEqual(fetcher.bytes_calls, ["https://b.test/demo_up-1.1.0.zip"])
        meta = read_install_meta(self.plugins_dir / "demo_up")
        assert meta is not None
        self.assertEqual((meta.source_id, meta.version), ("b", "1.1.0"))

    async def test_busy_plugin_directory_restores_instance_and_continues_batch(self) -> None:
        market, runtime = await self._prepare_upgrade("busy_plugin", "other_plugin")
        target = self.plugins_dir / "busy_plugin"
        replace = os.replace

        def fail_backup(src, dst):
            if src == target:
                raise PermissionError("旧目录被占用")
            return replace(src, dst)

        with patch("os.replace", fail_backup):
            summary = await market.update_all(runtime=runtime, handler=SimpleNamespace())

        self.assertEqual((summary["failed"], summary["updated"]), (1, 1))
        failed = next(r for r in summary["results"] if r["plugin_id"] == "busy_plugin")
        self.assertTrue(failed["rolled_back"] and failed["installed"] and failed["loaded"])
        self.assertIn("旧目录被占用", failed["message"])
        self.assertEqual(self._installed_version(target), "1.0.0")
        busy, other = runtime.registry.get("busy_plugin"), runtime.registry.get("other_plugin")
        assert busy is not None and other is not None
        self.assertEqual(busy.metadata.version, "1.0.0")
        self.assertEqual(other.metadata.version, "2.0.0")
        self.assertCountEqual(runtime.desired_plugin_names(), ["busy_plugin", "other_plugin"])
        self.assertFalse(list(self.plugins_dir.glob(".staging_*")))

    @staticmethod
    def _installed_version(target: Path) -> str:
        meta = read_install_meta(target)
        assert meta is not None, f"缺少安装记录 {target}"
        return meta.version

    async def test_admin_ui_asset_hosting_and_custom_admin_path_rewrite(self) -> None:
        from fastapi import APIRouter
        from fastapi.testclient import TestClient

        import interfaces.web.web_player as web_player
        import interfaces.web.web_rate_limit as web_rate_limit
        from interfaces.web.runtime import WebRuntimeState

        # 写入模拟插件的动态前端模块
        ui_file = self.plugins_dir / "demo_ui" / "assets" / "admin" / "index.mjs"
        ui_file.parent.mkdir(parents=True, exist_ok=True)
        ui_file.write_text("export const uiApiVersion = 1; export default function Page() { return null; }\n", encoding="utf-8")

        market = PluginMarketService(plugins_dir=self.plugins_dir, project_root=str(self.root))
        plugin_runtime = PluginRuntime(plugins_dir=str(self.plugins_dir), state_path=self.state_path, market=market)
        web_runtime = WebRuntimeState()
        web_runtime.bind(music=SimpleNamespace(), plugins=plugin_runtime, plugin_host=SimpleNamespace())
        self.addAsyncCleanup(web_runtime.close)
        web_rate_limit.reset_all()
        app = web_player.create_web_app(web_runtime)

        unregister = register_web(
            app,
            APIRouter(),
            admin_nav=AdminNavItem(
                "demo-ui",
                "/admin/demo-ui",
                "演示页",
                ui_module="/admin/api/plugins/demo_ui/ui/index.mjs",
                ui_api_version=1,
                plugin_name="demo_ui",
                plugin_version="1.2.3",
            ),
        )
        self.addCleanup(unregister)

        # 自定义 admin_path 时，href 和 ui_module 都正确改写且附带版本参数
        rewritten = admin_navigation_for_base("/secret-ops", app=app)
        self.assertEqual(len(rewritten), 1)
        self.assertEqual(rewritten[0]["href"], "/secret-ops/demo-ui")
        self.assertEqual(
            rewritten[0]["ui_module"],
            "/secret-ops/api/plugins/demo_ui/ui/index.mjs?v=1.2.3",
        )

        client = TestClient(app, client=("127.0.0.1", 50000))
        with (
            patch.object(web_player.cfg, "admin_enabled", return_value=True),
            patch.object(web_player, "is_admin_authorized", return_value=True),
        ):
            ok_resp = client.get("/admin/api/plugins/demo_ui/ui/index.mjs")
            self.assertEqual(ok_resp.status_code, 200)
            self.assertIn("text/javascript", ok_resp.headers["content-type"])
            self.assertIn("uiApiVersion", ok_resp.text)

            # 越界路径必须返回 404
            traversal = client.get("/admin/api/plugins/demo_ui/ui/../../__init__.py")
            self.assertEqual(traversal.status_code, 404)

    async def test_real_oopzbot_plugins_dist_end_to_end_install(self) -> None:
        """如果旁边已生成 Oopzbot-plugins/dist/registry.json，直接走真实打包产物跑端到端安装验证。"""
        dist_dir = REPO_ROOT.parent / "Oopzbot-plugins" / "dist"
        registry_file = dist_dir / "registry.json"
        if not registry_file.is_file():
            self.skipTest("未生成 Oopzbot-plugins/dist/registry.json")

        registry_doc = json.loads(registry_file.read_text(encoding="utf-8"))
        bytes_map = {}
        for item in registry_doc["plugins"]:
            zip_name = item["download_url"].rsplit("/", 1)[-1]
            bytes_map[item["download_url"]] = (dist_dir / zip_name).read_bytes()

        reg_url = "https://github.com/tangqingfeng7/Oopzbot-plugins/releases/latest/download/registry.json"
        self._configure_sources([{"id": "official", "name": "官方插件仓库", "url": reg_url, "enabled": True}])
        fetcher = _MemoryFetcher({reg_url: registry_doc}, bytes_map)
        market = PluginMarketService(plugins_dir=self.plugins_dir, project_root=str(self.root), http_fetcher=fetcher)
        runtime = PluginRuntime(plugins_dir=str(self.plugins_dir), state_path=self.state_path, market=market)
        self.addAsyncCleanup(runtime.stop)

        catalog = await market.fetch_catalog(force_refresh=True, runtime=runtime)
        self.assertEqual(len(catalog["plugins"]), 11)
        self.assertEqual(catalog["source_errors"], [])

        # 安装无 UI 的 daily_speech 和带动态 UI 的 keyword_reply
        for pid in ("daily_speech", "keyword_reply"):
            res = await market.install(pid, runtime=runtime, handler=None)
            self.assertTrue(res.ok, res.message)
            self.assertTrue(res.installed)
            self.assertTrue(res.loaded)

        # 验证 keyword_reply 的动态前端产物已一并解出且可安全解析
        self.assertIsNotNone(market.resolve_admin_ui_asset("keyword_reply", "index.mjs"))
        self.assertIsNotNone(get_plugin_config_schema("keyword_reply", registry=runtime.registry, plugins_dir=self.plugins_dir))

    async def test_remove_failure_preserves_state_and_distinguishes_config_purge(self) -> None:
        import shutil as shutil_mod

        market, runtime = await self._prepare_upgrade("demo_rm")
        self.assertIsNotNone(runtime.registry.get("demo_rm"))

        # 1. 已启用插件删除失败：保留状态并恢复运行实例
        with patch.object(shutil_mod, "rmtree", side_effect=PermissionError("locked")):
            res = await market.remove("demo_rm", runtime=runtime)
        self.assertFalse(res.ok)
        self.assertTrue(res.installed)
        self.assertTrue(res.loaded)
        self.assertTrue(res.rolled_back)
        self.assertIsNotNone(runtime.registry.get("demo_rm"))
        self.assertIn("demo_rm", runtime.desired_plugin_names())

        # 2. 手动停用后删除失败：重启 load_all 不能重新自动启用它
        unload_res = await runtime.unload("demo_rm")
        self.assertTrue(unload_res.ok)
        with patch.object(shutil_mod, "rmtree", side_effect=PermissionError("locked")):
            res_disabled = await market.remove("demo_rm", runtime=runtime)
        self.assertFalse(res_disabled.ok)
        self.assertTrue(res_disabled.installed)
        self.assertFalse(res_disabled.loaded)
        restarted = PluginRuntime(plugins_dir=str(self.plugins_dir), state_path=self.state_path)
        self.addAsyncCleanup(restarted.stop)
        loaded_after_restart = await restarted.load_all()
        self.assertNotIn("demo_rm", loaded_after_restart)
        self.assertNotIn("demo_rm", restarted.desired_plugin_names())

        # 3. 插件文件删除成功，但清理配置目录失败：明确区分两个结果
        cfg_dir = self.root / "config" / "plugins" / "demo_rm"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "config.json").write_text('{"k": 1}\n', encoding="utf-8")
        real_rmtree = shutil_mod.rmtree

        def fail_on_config(path, *args, **kwargs):
            if Path(path) == cfg_dir:
                raise PermissionError("config locked")
            return real_rmtree(path, *args, **kwargs)

        with patch.object(shutil_mod, "rmtree", side_effect=fail_on_config):
            res_partial = await market.remove("demo_rm", runtime=runtime, purge_config=True)
        payload = res_partial.to_dict()
        self.assertFalse(res_partial.ok)
        self.assertFalse(res_partial.installed)
        self.assertTrue(payload["plugin_removed"])
        self.assertFalse(payload["config_purged"])
        self.assertIn("config locked", payload["config_purge_error"])
        self.assertFalse((self.plugins_dir / "demo_rm").exists())
        self.assertTrue(cfg_dir.is_dir())

        # 4. 正常删除后重装按全新安装自动加载
        res_reinstall = await market.install("demo_rm", runtime=runtime)
        self.assertTrue(res_reinstall.ok, res_reinstall.message)
        self.assertTrue(res_reinstall.loaded)

    async def test_update_settings_does_not_persist_env_locked_values_to_yaml(self) -> None:
        import yaml

        from application.runtime import apply_runtime_overrides

        yaml_path = self.root / "settings.yaml"
        yaml_path.write_text(
            yaml.safe_dump(
                {
                    "plugin_market": {
                        "plugins_dir": "disk/plugins",
                        "proxy": "http://disk-proxy:8080",
                        "github_mirror": "https://disk-mirror.test/",
                        "cache_ttl_seconds": 300,
                        "sources": [
                            {
                                "id": "official",
                                "name": "官方源",
                                "url": "https://example.test/registry.json",
                                "enabled": True,
                            }
                        ],
                    }
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        saved_locked = settings_store.get_env_locked_fields()
        try:
            settings_store.load_settings(path=str(yaml_path))
            with patch.dict(
                "os.environ",
                {
                    "BOT_PLUGINS_DIR": "runtime-dir",
                    "BOT_PLUGIN_MARKET_PROXY": "http://env-proxy:7890",
                },
                clear=False,
            ):
                apply_runtime_overrides()
                self.assertEqual(settings_store.PLUGIN_MARKET_CONFIG["plugins_dir"], "runtime-dir")
                market = PluginMarketService(project_root=str(self.root), settings_path=str(yaml_path))

                # 1. 仅修改缓存时间
                updated = market.update_settings({"cache_ttl_seconds": 60})
                self.assertEqual(updated["cache_ttl_seconds"], 60)
                self.assertEqual(updated["plugins_dir"], "runtime-dir")
                self.assertEqual(settings_store.PLUGIN_MARKET_CONFIG["plugins_dir"], "runtime-dir")

                # 2. 提交含锁定字段的完整表单
                full_form = {
                    "plugins_dir": updated["plugins_dir"],
                    "proxy": updated["proxy"],
                    "github_mirror": updated["github_mirror"],
                    "cache_ttl_seconds": 90,
                    "sources": updated["sources"],
                }
                updated2 = market.update_settings(full_form)
                self.assertEqual(updated2["cache_ttl_seconds"], 90)
                self.assertEqual(settings_store.PLUGIN_MARKET_CONFIG["proxy"], "http://env-proxy:7890")

                # 3. 修改锁定字段为不同值必须拒绝
                with self.assertRaisesRegex(ValueError, "BOT_PLUGINS_DIR"):
                    market.update_settings({"plugins_dir": "other-dir"})

            # 移除环境变量后重新从磁盘加载：原目录、代理、镜像必须原样保留
            disk_doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_doc["plugin_market"]["plugins_dir"], "disk/plugins")
            self.assertEqual(disk_doc["plugin_market"]["proxy"], "http://disk-proxy:8080")
            self.assertEqual(disk_doc["plugin_market"]["github_mirror"], "https://disk-mirror.test/")
            self.assertEqual(disk_doc["plugin_market"]["cache_ttl_seconds"], 90)

            settings_store.load_settings(path=str(yaml_path))
            self.assertEqual(settings_store.PLUGIN_MARKET_CONFIG["plugins_dir"], "disk/plugins")
            self.assertEqual(settings_store.PLUGIN_MARKET_CONFIG["proxy"], "http://disk-proxy:8080")
            self.assertEqual(settings_store.PLUGIN_MARKET_CONFIG["cache_ttl_seconds"], 90)
        finally:
            settings_store.set_env_locked_fields(saved_locked)

    async def test_update_all_rechecks_running_state_after_download_and_serializes_with_toggle(self) -> None:
        import asyncio

        zip_v1, sha_v1 = _make_plugin_zip("demo_race", "1.0.0")
        zip_v2, sha_v2 = _make_plugin_zip("demo_race", "2.0.0")
        zip_v3, sha_v3 = _make_plugin_zip("demo_race", "3.0.0")
        reg_url = "https://registry.example.test/race.json"
        dl_v1 = "https://registry.example.test/demo_race-1.0.0.zip"
        dl_v2 = "https://registry.example.test/demo_race-2.0.0.zip"
        dl_v3 = "https://registry.example.test/demo_race-3.0.0.zip"

        self._configure_sources([{"id": "official", "name": "官方", "url": reg_url, "enabled": True}])
        registry_doc: dict[str, object] = {
            "schema_version": 1,
            "plugins": [
                {
                    "id": "demo_race",
                    "name": "Demo Race",
                    "version": "1.0.0",
                    "description": "v1",
                    "author": "Test",
                    "download_url": dl_v1,
                    "sha256": sha_v1,
                    "size": len(zip_v1),
                }
            ],
        }
        fetcher = _MemoryFetcher({reg_url: registry_doc}, {dl_v1: zip_v1, dl_v2: zip_v2, dl_v3: zip_v3})
        market = PluginMarketService(
            plugins_dir=self.plugins_dir,
            project_root=str(self.root),
            settings_path=str(self.settings_path),
            http_fetcher=fetcher,
        )
        runtime = PluginRuntime(plugins_dir=str(self.plugins_dir), state_path=self.state_path, market=market)
        self.addAsyncCleanup(runtime.stop)

        res_install = await market.install("demo_race", runtime=runtime)
        self.assertTrue(res_install.ok, res_install.message)
        res_unload = await runtime.unload("demo_race")
        self.assertTrue(res_unload.ok, res_unload.message)
        self.assertIsNone(runtime.registry.get("demo_race"))

        # 1) 停用状态下点批量升级，下载期间手动启用旧版 -> 升级后必须重载为 v2.0.0
        plugins_list = registry_doc["plugins"]
        assert isinstance(plugins_list, list)
        plugins_list[0].update(version="2.0.0", download_url=dl_v2, sha256=sha_v2, size=len(zip_v2))
        orig_stage = market._stage_entry
        download_started = asyncio.Event()
        allow_finish = asyncio.Event()

        async def _paused_stage(entry, *, installed_at=None):
            download_started.set()
            await allow_finish.wait()
            return await orig_stage(entry, installed_at=installed_at)

        with patch.object(market, "_stage_entry", side_effect=_paused_stage):
            update_task = asyncio.create_task(market.update_all(runtime=runtime))
            await download_started.wait()
            load_res = await runtime.load("demo_race")
            self.assertTrue(load_res.ok, load_res.message)
            loaded_v1 = runtime.registry.get("demo_race")
            assert loaded_v1 is not None
            self.assertEqual(loaded_v1.metadata.version, "1.0.0")

            allow_finish.set()
            summary = await update_task

        self.assertTrue(summary["ok"], summary)
        self.assertEqual(summary["updated"], 1)
        loaded_v2 = runtime.registry.get("demo_race")
        assert loaded_v2 is not None
        self.assertEqual(loaded_v2.metadata.version, "2.0.0")

        # 2) 运行状态下升级，下载期间手动停用 -> 升级后磁盘是 v3.0.0，内存保持停用
        plugins_list[0].update(version="3.0.0", download_url=dl_v3, sha256=sha_v3, size=len(zip_v3))
        download_started.clear()
        allow_finish.clear()

        with patch.object(market, "_stage_entry", side_effect=_paused_stage):
            update_task2 = asyncio.create_task(market.update("demo_race", runtime=runtime))
            await download_started.wait()
            unload_res = await runtime.unload("demo_race")
            self.assertTrue(unload_res.ok, unload_res.message)
            self.assertIsNone(runtime.registry.get("demo_race"))

            allow_finish.set()
            res_v3 = await update_task2

        self.assertTrue(res_v3.ok, res_v3.message)
        self.assertFalse(res_v3.loaded)
        self.assertIsNone(runtime.registry.get("demo_race"))
        meta = read_install_meta(self.plugins_dir / "demo_race")
        assert meta is not None
        self.assertEqual(meta.version, "3.0.0")


if __name__ == "__main__":
    unittest.main()
