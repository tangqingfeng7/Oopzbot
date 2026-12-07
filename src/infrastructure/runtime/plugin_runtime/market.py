"""云端插件市场：多源索引、兼容校验、安全下载安装、热升级回滚与本地插件管理。"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import importlib.metadata
import json
import os
import re
import secrets
import shutil
import stat
import time
import zipfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp

from domain.plugins.base import normalize_plugin_name
from domain.plugins.plugin_operation import PluginOperationCode
from infrastructure.config.constants import (
    BOT_VERSION,
    DEFAULT_PLUGIN_REGISTRY_URL,
    HTTP_TIMEOUT_DOWNLOAD,
    PLUGIN_UI_API_VERSION,
    PLUGINS_DIR_NAME,
    USER_AGENT,
)
from infrastructure.config.logger import get_logger
from infrastructure.config.paths import PROJECT_ROOT
from infrastructure.config.settings import (
    OOPZ_CONFIG,
    PLUGIN_MARKET_CONFIG,
    get_env_locked_fields,
    persist_plugin_market_config,
)
from infrastructure.http.async_client import ManagedHttpClient

from .module_tools import (
    discover_plugin_names,
    is_safe_subpath,
    resolve_plugin_admin_ui_file,
    resolve_plugins_dir,
)

logger = get_logger("PluginMarket")

DEFAULT_PLUGIN_CONFIG_DIR = "config/plugins"
INSTALL_META_FILENAME = ".install_meta.json"
MANIFEST_FILENAME = "plugin.json"
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_EXTRACTED_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_FILES = 2000

_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SHA256_RE = re.compile(r"^[a-fA-F0-9]{64}$")
_DEP_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?(.*)$")
_SPEC_ITEM_RE = re.compile(r"^(==|!=|>=|<=|~=|===|>|<)\s*([A-Za-z0-9._+-]+)$")
_GITHUB_MIRROR_HOSTS = frozenset(
    {
        "github.com",
        "raw.githubusercontent.com",
        "objects.githubusercontent.com",
        "codeload.github.com",
        "release-assets.githubusercontent.com",
    }
)


@dataclass(frozen=True)
class PluginCompatibility:
    compatible: bool
    missing_dependencies: tuple[str, ...] = ()
    version_error: str = ""
    ui_api_error: str = ""

    def error_summary(self) -> str:
        parts: list[str] = []
        if self.version_error:
            parts.append(self.version_error)
        if self.ui_api_error:
            parts.append(self.ui_api_error)
        if self.missing_dependencies:
            parts.append("缺少 Python 依赖: " + ", ".join(self.missing_dependencies))
        return "；".join(parts)


@dataclass(frozen=True)
class InstallMeta:
    plugin_id: str
    source_id: str
    source_url: str
    version: str
    sha256: str
    download_url: str
    installed_at: str
    updated_at: str


@dataclass(frozen=True)
class MarketPluginEntry:
    id: str
    name: str
    version: str
    description: str
    author: str
    download_url: str
    sha256: str
    size: int
    source_id: str
    source_name: str
    min_bot_version: str = ""
    ui_api_version: int | None = None
    python_dependencies: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    has_admin_ui: bool = False
    homepage: str = ""
    changelog: str = ""


@dataclass(frozen=True)
class MarketActionResult:
    ok: bool
    message: str
    code: PluginOperationCode = PluginOperationCode.SUCCESS
    plugin_id: str = ""
    version: str = ""
    installed: bool = False
    loaded: bool = False
    load_error: str = ""
    rolled_back: bool = False
    previous_version: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "message": self.message,
            "code": self.code.value,
            "plugin_id": self.plugin_id,
            "version": self.version,
            "installed": self.installed,
            "loaded": self.loaded,
            "rolled_back": self.rolled_back,
        }
        if not self.ok:
            payload["error"] = self.message
        if self.load_error:
            payload["load_error"] = self.load_error
        if self.previous_version:
            payload["previous_version"] = self.previous_version
        if self.details:
            payload.update(self.details)
        return payload


def _runtime_plugin_lock(runtime: Any, plugin_name: str) -> contextlib.AbstractAsyncContextManager[Any]:
    """获取运行时插件互斥锁；无锁的轻量测试替身退回空上下文。"""
    lock_getter = getattr(runtime, "plugin_lock", None) if runtime is not None else None
    if callable(lock_getter):
        return lock_getter(plugin_name)  # type: ignore[return-value]
    return contextlib.nullcontext()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_version_tuple(raw: str) -> tuple[int, ...]:
    """解析语义化版本号前缀为整数元组（如 ``1.2.3-beta.1`` -> ``(1, 2, 3)``）。"""
    text = str(raw or "").strip()
    if text.startswith(("v", "V")):
        text = text[1:]
    if not text:
        return ()
    core = re.split(r"[-+]", text, maxsplit=1)[0]
    parts: list[int] = []
    for token in core.split("."):
        match = re.match(r"^(\d+)", token.strip())
        if not match:
            break
        parts.append(int(match.group(1)))
    return tuple(parts)


def compare_versions(left: str, right: str) -> int:
    """比较两个版本号，返回 -1 / 0 / 1。"""
    a = list(parse_version_tuple(left))
    b = list(parse_version_tuple(right))
    if not a and not b:
        return 0
    length = max(len(a), len(b))
    a.extend([0] * (length - len(a)))
    b.extend([0] * (length - len(b)))
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


def _version_matches_spec(installed: str, operator: str, required: str) -> bool:
    cmp_val = compare_versions(installed, required)
    if operator in {"==", "==="}:
        return cmp_val == 0
    if operator == "!=":
        return cmp_val != 0
    if operator == ">=":
        return cmp_val >= 0
    if operator == "<=":
        return cmp_val <= 0
    if operator == ">":
        return cmp_val > 0
    if operator == "<":
        return cmp_val < 0
    if operator == "~=":
        if cmp_val < 0:
            return False
        req_parts = parse_version_tuple(required)
        if len(req_parts) <= 1:
            return True
        upper = list(req_parts[:-1])
        upper[-1] += 1
        upper_str = ".".join(str(x) for x in upper)
        return compare_versions(installed, upper_str) < 0
    return True


def check_python_dependencies(dependencies: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """检查当前 Python 环境是否满足插件声明的依赖列表，返回缺失或不匹配的项。"""
    missing: list[str] = []
    for raw_dep in dependencies:
        dep_text = str(raw_dep or "").strip()
        if not dep_text:
            continue
        # 忽略环境标记后的部分（如 "; python_version >= '3.10'"）
        req_part = dep_text.split(";", 1)[0].strip()
        match = _DEP_NAME_RE.match(req_part)
        if not match:
            missing.append(dep_text)
            continue
        pkg_name = match.group(1).strip()
        spec_part = (match.group(2) or "").strip()
        try:
            installed_ver = importlib.metadata.version(pkg_name)
        except importlib.metadata.PackageNotFoundError:
            missing.append(dep_text)
            continue

        if not spec_part:
            continue

        satisfied = True
        for item in spec_part.split(","):
            clause = item.strip()
            if not clause:
                continue
            spec_match = _SPEC_ITEM_RE.match(clause)
            if not spec_match:
                continue
            op, target_ver = spec_match.group(1), spec_match.group(2)
            if not _version_matches_spec(installed_ver, op, target_ver):
                satisfied = False
                break
        if not satisfied:
            missing.append(f"{dep_text} (当前 {installed_ver})")
    return tuple(missing)


def check_plugin_compatibility(
    manifest_or_entry: Mapping[str, Any] | MarketPluginEntry,
    *,
    bot_version: str = BOT_VERSION,
    host_ui_api_version: int = PLUGIN_UI_API_VERSION,
) -> PluginCompatibility:
    """校验 Bot 最低版本、后台动态 UI 协议版本与 Python 依赖。"""
    if isinstance(manifest_or_entry, MarketPluginEntry):
        min_bot = manifest_or_entry.min_bot_version
        ui_api = manifest_or_entry.ui_api_version
        deps = manifest_or_entry.python_dependencies
    else:
        min_bot = str(manifest_or_entry.get("min_bot_version") or "").strip()
        raw_ui_api = manifest_or_entry.get("ui_api_version")
        ui_api = int(raw_ui_api) if isinstance(raw_ui_api, int) and not isinstance(raw_ui_api, bool) else None
        raw_deps = manifest_or_entry.get("python_dependencies") or ()
        deps = tuple(str(item).strip() for item in raw_deps if str(item).strip()) if isinstance(raw_deps, (list, tuple)) else ()

    version_error = ""
    if min_bot and parse_version_tuple(min_bot) and compare_versions(bot_version, min_bot) < 0:
        version_error = f"需要 Bot 版本 >= {min_bot}（当前 {bot_version}）"

    ui_api_error = ""
    if ui_api is not None and ui_api != host_ui_api_version:
        ui_api_error = f"需要后台 UI 协议 v{ui_api}（当前宿主 v{host_ui_api_version}）"

    missing_deps = check_python_dependencies(deps)
    compatible = not version_error and not ui_api_error and not missing_deps
    return PluginCompatibility(
        compatible=compatible,
        missing_dependencies=missing_deps,
        version_error=version_error,
        ui_api_error=ui_api_error,
    )


def rewrite_github_url(url: str, mirror: str) -> str:
    """若配置了 GitHub 镜像加速前缀且目标属于 GitHub 域名，则改写 URL。"""
    clean_url = str(url or "").strip()
    clean_mirror = str(mirror or "").strip()
    if not clean_url or not clean_mirror:
        return clean_url
    mirror_prefix = clean_mirror.rstrip("/") + "/"
    if clean_url.startswith(mirror_prefix):
        return clean_url
    parsed = urlparse(clean_url)
    host = (parsed.hostname or "").lower()
    if host in _GITHUB_MIRROR_HOSTS:
        return mirror_prefix + clean_url
    return clean_url


def validate_market_settings(raw: Mapping[str, Any]) -> dict[str, Any]:
    """严格校验插件市场配置，返回规范化后的字典；非法时 fail-fast 抛 ValueError。"""
    if not isinstance(raw, Mapping):
        raise ValueError("plugin_market 配置必须是对象")

    plugins_dir = str(raw.get("plugins_dir", PLUGINS_DIR_NAME) or "").strip()
    if not plugins_dir:
        raise ValueError("plugins_dir 不能为空")

    proxy = "" if raw.get("proxy") is None else str(raw.get("proxy")).strip()
    if len(proxy) > 300:
        raise ValueError("proxy 长度不能超过 300 字符")

    github_mirror = "" if raw.get("github_mirror") is None else str(raw.get("github_mirror")).strip()
    if github_mirror:
        if len(github_mirror) > 300:
            raise ValueError("github_mirror 长度不能超过 300 字符")
        parsed_mirror = urlparse(github_mirror)
        if parsed_mirror.scheme not in {"http", "https"} or not parsed_mirror.netloc:
            raise ValueError("github_mirror 必须是合法的 http(s) 地址")

    raw_ttl = raw.get("cache_ttl_seconds", 300)
    if isinstance(raw_ttl, bool):
        raise ValueError("cache_ttl_seconds 必须是整数")
    try:
        cache_ttl = int(raw_ttl)
    except (TypeError, ValueError) as exc:
        raise ValueError("cache_ttl_seconds 必须是整数") from exc
    if cache_ttl < 0 or cache_ttl > 86400:
        raise ValueError("cache_ttl_seconds 必须在 0 到 86400 之间")

    raw_sources = raw.get("sources")
    if raw_sources is None:
        raw_sources = [
            {
                "id": "official",
                "name": "官方插件仓库",
                "url": DEFAULT_PLUGIN_REGISTRY_URL,
                "enabled": True,
            }
        ]
    if not isinstance(raw_sources, list):
        raise ValueError("sources 必须是列表")

    sources: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_sources:
        if not isinstance(item, Mapping):
            raise ValueError("每个仓库源必须是对象")
        source_id = str(item.get("id") or "").strip()
        if not _SOURCE_ID_RE.fullmatch(source_id):
            raise ValueError(f"仓库源 id 不合法: {source_id!r}（仅支持字母/数字/下划线/短横线）")
        if source_id in seen_ids:
            raise ValueError(f"仓库源 id 重复: {source_id}")
        seen_ids.add(source_id)

        source_name = str(item.get("name") or source_id).strip()
        if len(source_name) > 80:
            raise ValueError(f"仓库源 {source_id} 名称过长")

        source_url = str(item.get("url") or "").strip()
        parsed_url = urlparse(source_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            raise ValueError(f"仓库源 {source_id} 的 URL 必须是合法的 http(s) 地址")

        enabled_val = item.get("enabled", True)
        if not isinstance(enabled_val, bool):
            raise ValueError(f"仓库源 {source_id} 的 enabled 必须是布尔值")

        sources.append(
            {
                "id": source_id,
                "name": source_name,
                "url": source_url,
                "enabled": enabled_val,
            }
        )

    return {
        "plugins_dir": plugins_dir,
        "proxy": proxy,
        "github_mirror": github_mirror,
        "cache_ttl_seconds": cache_ttl,
        "sources": sources,
    }


def read_plugin_manifest(plugin_dir: str | os.PathLike[str]) -> dict[str, Any] | None:
    """读取插件目录下的 plugin.json，不存在或非法时返回 None。"""
    manifest_path = Path(plugin_dir) / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        logger.debug("读取插件 manifest 失败: %s", manifest_path, exc_info=True)
        return None
    return data if isinstance(data, dict) else None


def check_local_plugin_compatibility(
    plugin_dir: str | os.PathLike[str],
) -> tuple[str, PluginOperationCode | None]:
    """加载前校验本地插件目录内的 plugin.json 兼容性和依赖。"""
    manifest = read_plugin_manifest(plugin_dir)
    if manifest is None:
        return "", None
    compat = check_plugin_compatibility(manifest)
    if compat.version_error:
        return compat.version_error, PluginOperationCode.INCOMPATIBLE_VERSION
    if compat.ui_api_error:
        return compat.ui_api_error, PluginOperationCode.INCOMPATIBLE_VERSION
    if compat.missing_dependencies:
        deps_text = ", ".join(compat.missing_dependencies)
        return (
            f"缺少 Python 依赖: {deps_text}（请先在运行环境安装后重试）",
            PluginOperationCode.MISSING_DEPENDENCY,
        )
    return "", None


def read_install_meta(plugin_dir: str | os.PathLike[str]) -> InstallMeta | None:
    """读取插件目录下的云端安装元信息；手动放置的本地插件无此文件。"""
    meta_path = Path(plugin_dir) / INSTALL_META_FILENAME
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        logger.debug("读取安装元数据失败: %s", meta_path, exc_info=True)
        return None
    if not isinstance(data, dict):
        return None
    plugin_id = str(data.get("plugin_id") or "").strip()
    if not plugin_id:
        return None
    version = str(data.get("version") or "").strip()
    if not version:
        manifest = read_plugin_manifest(plugin_dir) or {}
        version = str(manifest.get("version") or "").strip()
    return InstallMeta(
        plugin_id=plugin_id,
        source_id=str(data.get("source_id") or "").strip(),
        source_url=str(data.get("source_url") or "").strip(),
        version=version,
        sha256=str(data.get("sha256") or "").strip(),
        download_url=str(data.get("download_url") or "").strip(),
        installed_at=str(data.get("installed_at") or "").strip(),
        updated_at=str(data.get("updated_at") or "").strip(),
    )


def list_installed_plugins(
    plugins_dir: str | os.PathLike[str] | None = None,
    *,
    project_root: str = PROJECT_ROOT,
) -> dict[str, dict[str, Any]]:
    """扫描插件目录，返回每个已安装插件的磁盘来源（market/local）、版本和 manifest 信息。"""
    resolved = resolve_plugins_dir(plugins_dir, project_root)
    result: dict[str, dict[str, Any]] = {}
    for name in discover_plugin_names(resolved, project_root):
        folder = Path(resolved) / name
        meta = read_install_meta(folder) if folder.is_dir() else None
        manifest = read_plugin_manifest(folder) if folder.is_dir() else None
        compat = check_plugin_compatibility(manifest) if manifest else PluginCompatibility(True)
        version = ""
        if meta and meta.version:
            version = meta.version
        elif manifest and manifest.get("version"):
            version = str(manifest["version"]).strip()
        result[name] = {
            "id": name,
            "origin": "market" if meta is not None else "local",
            "version": version,
            "source_id": meta.source_id if meta else "",
            "installed_at": meta.installed_at if meta else "",
            "updated_at": meta.updated_at if meta else "",
            "manifest": manifest,
            "compatible": compat.compatible,
            "compatibility_error": compat.error_summary(),
            "missing_dependencies": list(compat.missing_dependencies),
            "has_admin_ui": bool(manifest.get("has_admin_ui")) if manifest else False,
            "description": str(manifest.get("description") or "").strip() if manifest else "",
            "author": str(manifest.get("author") or "").strip() if manifest else "",
        }
    return result


def _parse_registry_payload(
    payload: Any,
    *,
    source_id: str,
    source_name: str,
) -> list[MarketPluginEntry]:
    if not isinstance(payload, Mapping):
        raise ValueError("索引文件顶层必须是 JSON 对象")
    raw_plugins = payload.get("plugins")
    if not isinstance(raw_plugins, list):
        raise ValueError("索引缺少 plugins 列表")

    entries: list[MarketPluginEntry] = []
    for item in raw_plugins:
        if not isinstance(item, Mapping):
            continue
        plugin_id = normalize_plugin_name(str(item.get("id") or ""))
        if not plugin_id:
            continue
        version = str(item.get("version") or "").strip()
        download_url = str(item.get("download_url") or "").strip()
        sha256 = str(item.get("sha256") or "").strip().lower()
        if not version or not download_url or not _SHA256_RE.fullmatch(sha256):
            logger.warning("忽略索引中字段不完整的插件条目: %s (%s)", plugin_id, source_id)
            continue
        parsed_dl = urlparse(download_url)
        if parsed_dl.scheme not in {"http", "https"} or not parsed_dl.netloc:
            logger.warning("忽略非法的插件下载地址: %s (%s)", plugin_id, download_url)
            continue

        raw_ui_api = item.get("ui_api_version")
        ui_api = int(raw_ui_api) if isinstance(raw_ui_api, int) and not isinstance(raw_ui_api, bool) else None
        raw_size = item.get("size", 0)
        size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else 0
        deps = tuple(
            str(x).strip()
            for x in (item.get("python_dependencies") or ())
            if isinstance(x, str) and x.strip()
        )
        tags = tuple(
            str(x).strip()
            for x in (item.get("tags") or ())
            if isinstance(x, str) and x.strip()
        )
        commands = tuple(
            str(x).strip()
            for x in (item.get("commands") or ())
            if isinstance(x, str) and x.strip()
        )
        entries.append(
            MarketPluginEntry(
                id=plugin_id,
                name=str(item.get("name") or plugin_id).strip(),
                version=version,
                description=str(item.get("description") or "").strip(),
                author=str(item.get("author") or "").strip(),
                download_url=download_url,
                sha256=sha256,
                size=size,
                source_id=source_id,
                source_name=source_name,
                min_bot_version=str(item.get("min_bot_version") or "").strip(),
                ui_api_version=ui_api,
                python_dependencies=deps,
                tags=tags,
                commands=commands,
                has_admin_ui=bool(item.get("has_admin_ui", False)),
                homepage=str(item.get("homepage") or "").strip(),
                changelog=str(item.get("changelog") or "").strip(),
            )
        )
    return entries


def _safe_extract_plugin_zip(
    zip_path: Path,
    extract_dir: Path,
    expected_plugin_id: str,
) -> Path:
    """安全解压插件 zip 包并定位插件根目录，防御 Zip Slip、软链与超大解压。"""
    extract_dir.mkdir(parents=True, exist_ok=True)
    total_size = 0
    file_count = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_FILES:
            raise ValueError(f"插件包内文件数量超过上限 ({MAX_ARCHIVE_FILES})")

        for info in infos:
            raw_name = info.filename
            if not raw_name or raw_name.startswith(("/", "\\")):
                raise ValueError(f"插件包包含非法绝对路径: {raw_name}")
            normalized_name = raw_name.replace("\\", "/") if "\\" in raw_name else raw_name

            parts = [p for p in normalized_name.split("/") if p]
            if any(p in {".", ".."} or ":" in p for p in parts):
                raise ValueError(f"插件包包含非法路径穿越: {raw_name}")

            # 拦截符号链接（Unix mode S_IFLNK）
            unix_mode = info.external_attr >> 16
            if stat.S_ISLNK(unix_mode):
                raise ValueError(f"插件包禁止包含符号链接: {raw_name}")

            if info.is_dir():
                target_dir = extract_dir.joinpath(*parts)
                if not is_safe_subpath(extract_dir, target_dir):
                    raise ValueError(f"插件包目录越界: {raw_name}")
                target_dir.mkdir(parents=True, exist_ok=True)
                continue

            file_count += 1
            if file_count > MAX_ARCHIVE_FILES:
                raise ValueError(f"插件包内文件数量超过上限 ({MAX_ARCHIVE_FILES})")
            if info.file_size < 0 or total_size + info.file_size > MAX_EXTRACTED_BYTES:
                raise ValueError("插件包解压体积超过安全上限")

            target_file = extract_dir.joinpath(*parts)
            if not is_safe_subpath(extract_dir, target_file):
                raise ValueError(f"插件包文件路径越界: {raw_name}")
            target_file.parent.mkdir(parents=True, exist_ok=True)

            with zf.open(info, "r") as src, open(target_file, "wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    total_size += len(chunk)
                    if total_size > MAX_EXTRACTED_BYTES:
                        raise ValueError("插件包实际解压体积超过安全上限")
                    dst.write(chunk)

    # 确定插件根目录：支持包内直接平铺 __init__.py 或单层 <plugin_id>/__init__.py
    if (extract_dir / "__init__.py").is_file():
        plugin_root = extract_dir
    else:
        children = [
            child
            for child in extract_dir.iterdir()
            if child.name not in {"__MACOSX", ".DS_Store"}
        ]
        if len(children) == 1 and children[0].is_dir() and (children[0] / "__init__.py").is_file():
            plugin_root = children[0]
        elif (extract_dir / expected_plugin_id / "__init__.py").is_file():
            plugin_root = extract_dir / expected_plugin_id
        else:
            raise ValueError("插件包结构无效：未找到入口 __init__.py")

    manifest = read_plugin_manifest(plugin_root)
    if manifest is not None:
        manifest_id = normalize_plugin_name(str(manifest.get("id") or ""))
        if manifest_id and manifest_id != expected_plugin_id:
            raise ValueError(
                f"插件包清单 id ({manifest_id}) 与目标插件名 ({expected_plugin_id}) 不一致"
            )
        compat = check_plugin_compatibility(manifest)
        if not compat.compatible:
            raise ValueError(compat.error_summary())

    return plugin_root


def _remove_tree_quietly(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


class _ChecksumMismatchError(ValueError):
    """插件包 SHA-256 摘要校验失败。"""


class PluginMarketService:
    """云端插件仓库服务：多源索引聚合、安装、热升级回滚与配置管理。"""

    def __init__(
        self,
        *,
        plugins_dir: str | os.PathLike[str] | None = None,
        config_dir: str = DEFAULT_PLUGIN_CONFIG_DIR,
        project_root: str = PROJECT_ROOT,
        settings_path: str | None = None,
        http_fetcher: Any = None,
    ) -> None:
        self._explicit_plugins_dir = plugins_dir
        self._active_plugins_dir = resolve_plugins_dir(plugins_dir, project_root)
        self._config_dir = config_dir
        self._project_root = project_root
        self._settings_path = settings_path
        self._http_fetcher = http_fetcher
        self._catalog_cache: tuple[float, dict[str, Any]] | None = None
        self._plugin_locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, plugin_id: str) -> asyncio.Lock:
        lock = self._plugin_locks.get(plugin_id)
        if lock is None:
            lock = asyncio.Lock()
            self._plugin_locks[plugin_id] = lock
        return lock

    @property
    def plugins_dir(self) -> str:
        return self._active_plugins_dir

    def _effective_proxy(self) -> str:
        own_proxy = str(PLUGIN_MARKET_CONFIG.get("proxy", "") or "").strip()
        if own_proxy:
            return own_proxy
        return str(OOPZ_CONFIG.get("proxy", "") or "").strip()

    def _github_mirror(self) -> str:
        return str(PLUGIN_MARKET_CONFIG.get("github_mirror", "") or "").strip()

    def _cache_ttl(self) -> int:
        raw = PLUGIN_MARKET_CONFIG.get("cache_ttl_seconds", 300)
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 300

    def get_settings(self) -> dict[str, Any]:
        """返回当前市场配置、生效目录与环境变量锁定信息。"""
        validated = validate_market_settings(PLUGIN_MARKET_CONFIG)
        locked = get_env_locked_fields().get("plugin_market", {})
        active_plugins_dir = self.plugins_dir
        saved_plugins_dir = resolve_plugins_dir(validated["plugins_dir"], self._project_root)
        restart_required = os.path.normcase(os.path.abspath(saved_plugins_dir)) != os.path.normcase(
            os.path.abspath(active_plugins_dir)
        )
        return {
            **validated,
            "resolved_plugins_dir": active_plugins_dir,
            "active_plugins_dir": active_plugins_dir,
            "saved_plugins_dir": saved_plugins_dir,
            "plugins_dir_restart_required": restart_required,
            "restart_required": restart_required,
            "effective_proxy": self._effective_proxy(),
            "bot_version": BOT_VERSION,
            "ui_api_version": PLUGIN_UI_API_VERSION,
            "env_locked": locked,
        }

    def update_settings(self, updates: Mapping[str, Any]) -> dict[str, Any]:
        """校验并持久化插件市场配置到 settings.yaml，自动清理索引缓存。"""
        current = copy.deepcopy(validate_market_settings(PLUGIN_MARKET_CONFIG))
        locked = get_env_locked_fields().get("plugin_market", {})
        for field_name, env_var in locked.items():
            if field_name in updates and updates[field_name] != current.get(field_name):
                raise ValueError(f"字段 {field_name} 已被环境变量 {env_var} 锁定，无法在后台修改")

        editable_updates: dict[str, Any] = {}
        for key in ("plugins_dir", "proxy", "github_mirror", "cache_ttl_seconds", "sources"):
            if key in updates and key not in locked:
                editable_updates[key] = copy.deepcopy(updates[key])

        validate_market_settings({**current, **editable_updates})
        persist_plugin_market_config(
            editable_updates,
            path=self._settings_path,
            locked_fields=locked,
            validator=validate_market_settings,
        )
        self.invalidate_cache()
        return self.get_settings()

    def invalidate_cache(self) -> None:
        self._catalog_cache = None

    def list_installed(self) -> dict[str, dict[str, Any]]:
        return list_installed_plugins(self.plugins_dir, project_root=self._project_root)

    def resolve_admin_ui_asset(self, plugin_name: str, rel_path: str) -> Path | None:
        """安全解析插件动态后台前端文件（仅限 <plugins_dir>/<plugin>/assets/admin/ 内）。"""
        return resolve_plugin_admin_ui_file(
            plugin_name,
            rel_path,
            plugins_dir=self.plugins_dir,
            project_root=self._project_root,
        )

    async def _fetch_json(self, url: str) -> Any:
        rewritten = rewrite_github_url(url, self._github_mirror())
        if self._http_fetcher is not None:
            return await self._http_fetcher.fetch_json(rewritten)
        client = ManagedHttpClient(
            proxy_value=self._effective_proxy(),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        try:
            _status, payload = await client.request_payload(
                "GET",
                rewritten,
                timeout=HTTP_TIMEOUT_DOWNLOAD,
                raise_for_status=True,
            )
            return payload
        finally:
            await client.close()

    async def _download_file(self, url: str, target_path: Path) -> str:
        """流式下载文件到 target_path 并返回十六进制 SHA-256。"""
        rewritten = rewrite_github_url(url, self._github_mirror())
        if self._http_fetcher is not None:
            raw_bytes = await self._http_fetcher.fetch_bytes(rewritten)
            if len(raw_bytes) > MAX_ARCHIVE_BYTES:
                raise ValueError(f"插件包体积超过限制 ({MAX_ARCHIVE_BYTES // (1024 * 1024)} MB)")
            target_path.write_bytes(raw_bytes)
            return hashlib.sha256(raw_bytes).hexdigest()

        client = ManagedHttpClient(
            proxy_value=self._effective_proxy(),
            headers={"User-Agent": USER_AGENT},
        )
        try:
            session = await client.session()
            hasher = hashlib.sha256()
            total = 0
            async with session.get(
                rewritten,
                proxy=client.request_proxy(rewritten),
                timeout=aiohttp.ClientTimeout(total=max(HTTP_TIMEOUT_DOWNLOAD, 60)),
            ) as response:
                response.raise_for_status()
                content_length = response.content_length
                if content_length is not None and content_length > MAX_ARCHIVE_BYTES:
                    raise ValueError(
                        f"插件包体积超过限制 ({MAX_ARCHIVE_BYTES // (1024 * 1024)} MB)"
                    )
                with open(target_path, "wb") as dst:
                    async for chunk in response.content.iter_chunked(65536):
                        total += len(chunk)
                        if total > MAX_ARCHIVE_BYTES:
                            raise ValueError(
                                f"插件包体积超过限制 ({MAX_ARCHIVE_BYTES // (1024 * 1024)} MB)"
                            )
                        hasher.update(chunk)
                        dst.write(chunk)
            return hasher.hexdigest()
        finally:
            await client.close()

    async def _fetch_raw_sources(self, *, force_refresh: bool = False) -> dict[str, Any]:
        ttl = self._cache_ttl()
        now = time.monotonic()
        if not force_refresh and ttl > 0 and self._catalog_cache is not None:
            cached_at, cached_payload = self._catalog_cache
            if now - cached_at < ttl:
                return copy.deepcopy(cached_payload)

        settings = validate_market_settings(PLUGIN_MARKET_CONFIG)
        sources = settings["sources"]
        enabled_sources = [src for src in sources if src.get("enabled", True)]

        async def _load_one(src: dict[str, Any]) -> tuple[dict[str, Any], list[MarketPluginEntry], str]:
            try:
                payload = await self._fetch_json(src["url"])
                entries = _parse_registry_payload(
                    payload,
                    source_id=src["id"],
                    source_name=src["name"],
                )
                return src, entries, ""
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                logger.warning("拉取插件仓库源失败 %s (%s): %s", src["id"], src["url"], error)
                return src, [], error

        results = await asyncio.gather(*(_load_one(src) for src in enabled_sources))
        entries_by_key: dict[tuple[str, str], MarketPluginEntry] = {}
        source_errors: list[dict[str, str]] = []

        for src, entries, error in results:
            if error:
                source_errors.append(
                    {
                        "source_id": src["id"],
                        "source_name": src["name"],
                        "url": src["url"],
                        "error": error,
                    }
                )
                continue
            for entry in entries:
                key = (entry.source_id, entry.id)
                entries_by_key.setdefault(key, entry)

        snapshot = {
            "entries": entries_by_key,
            "source_errors": source_errors,
            "fetched_at": _utc_now_iso(),
        }
        if ttl > 0 and not source_errors:
            self._catalog_cache = (now, copy.deepcopy(snapshot))
        return snapshot

    async def fetch_catalog(
        self,
        *,
        force_refresh: bool = False,
        source_id: str | None = None,
        keyword: str = "",
        runtime: Any = None,
    ) -> dict[str, Any]:
        """聚合多源插件目录，并叠加本地安装状态、兼容状态与可更新标记。"""
        raw = await self._fetch_raw_sources(force_refresh=force_refresh)
        installed = await asyncio.to_thread(self.list_installed)
        loaded_names = set(runtime.enabled_plugin_names()) if runtime is not None else set()

        filter_source = (source_id or "").strip()
        kw = (keyword or "").strip().lower()

        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for entry in raw["entries"].values():
            if filter_source and entry.source_id != filter_source:
                continue
            local_info = installed.get(entry.id)
            install_origin = local_info["origin"] if local_info else ""
            from_installed_source = (
                local_info is not None and install_origin == "market" and local_info["source_id"] == entry.source_id
            )
            if not filter_source and install_origin == "market" and not from_installed_source:
                continue
            if not filter_source and entry.id in seen_ids:
                continue
            seen_ids.add(entry.id)

            if kw:
                haystack = " ".join(
                    [entry.id, entry.name, entry.description, entry.author, *entry.tags, *entry.commands]
                ).lower()
                if kw not in haystack:
                    continue

            compat = check_plugin_compatibility(entry)
            installed_flag = local_info is not None
            installed_version = local_info["version"] if local_info else ""
            update_available = (
                from_installed_source
                and bool(installed_version)
                and compare_versions(entry.version, installed_version) > 0
            )

            items.append(
                {
                    "id": entry.id,
                    "name": entry.name,
                    "version": entry.version,
                    "description": entry.description,
                    "author": entry.author,
                    "source_id": entry.source_id,
                    "source_name": entry.source_name,
                    "download_url": entry.download_url,
                    "sha256": entry.sha256,
                    "size": entry.size,
                    "min_bot_version": entry.min_bot_version,
                    "ui_api_version": entry.ui_api_version,
                    "python_dependencies": list(entry.python_dependencies),
                    "tags": list(entry.tags),
                    "commands": list(entry.commands),
                    "has_admin_ui": entry.has_admin_ui,
                    "homepage": entry.homepage,
                    "changelog": entry.changelog,
                    "compatible": compat.compatible,
                    "compatibility_error": compat.error_summary(),
                    "missing_dependencies": list(compat.missing_dependencies),
                    "installed": installed_flag,
                    "install_origin": install_origin,
                    "installed_source_id": local_info["source_id"] if local_info else "",
                    "installed_version": installed_version,
                    "loaded": entry.id in loaded_names,
                    "update_available": update_available,
                }
            )

        return {
            "plugins": items,
            "sources": validate_market_settings(PLUGIN_MARKET_CONFIG)["sources"],
            "source_errors": raw["source_errors"],
            "fetched_at": raw["fetched_at"],
            "bot_version": BOT_VERSION,
            "ui_api_version": PLUGIN_UI_API_VERSION,
        }

    async def _find_entry(
        self,
        plugin_id: str,
        *,
        source_id: str | None = None,
        force_refresh: bool = False,
    ) -> tuple[MarketPluginEntry | None, list[dict[str, str]]]:
        raw = await self._fetch_raw_sources(force_refresh=force_refresh)
        target_source = (source_id or "").strip()
        if target_source:
            entry = raw["entries"].get((target_source, plugin_id))
        else:
            entry = next((e for e in raw["entries"].values() if e.id == plugin_id), None)
        return entry, raw["source_errors"]

    async def _stage_entry(
        self,
        entry: MarketPluginEntry,
        *,
        installed_at: str | None = None,
    ) -> tuple[Path, Path]:
        """下载、校验 SHA-256、安全解压并写入安装元数据，返回 (staging_parent, plugin_root)。"""
        plugins_root = Path(self.plugins_dir)
        plugins_root.mkdir(parents=True, exist_ok=True)
        staging_parent = plugins_root / f".staging_{entry.id}_{secrets.token_hex(6)}"
        staging_parent.mkdir(parents=True, exist_ok=True)
        zip_path = staging_parent / "package.zip"
        extract_dir = staging_parent / "extracted"

        try:
            actual_sha256 = await self._download_file(entry.download_url, zip_path)
            if actual_sha256.lower() != entry.sha256.lower():
                raise _ChecksumMismatchError(
                    f"SHA-256 校验失败：期望 {entry.sha256[:12]}...，实际 {actual_sha256[:12]}..."
                )
            plugin_root = await asyncio.to_thread(
                _safe_extract_plugin_zip,
                zip_path,
                extract_dir,
                entry.id,
            )
            now_iso = _utc_now_iso()
            sources_map = {
                src["id"]: src["url"]
                for src in validate_market_settings(PLUGIN_MARKET_CONFIG)["sources"]
            }
            meta = InstallMeta(
                plugin_id=entry.id,
                source_id=entry.source_id,
                source_url=sources_map.get(entry.source_id, ""),
                version=entry.version,
                sha256=entry.sha256,
                download_url=entry.download_url,
                installed_at=installed_at or now_iso,
                updated_at=now_iso,
            )
            meta_path = plugin_root / INSTALL_META_FILENAME
            meta_path.write_text(
                json.dumps(asdict(meta), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return staging_parent, plugin_root
        except Exception:
            await asyncio.to_thread(_remove_tree_quietly, staging_parent)
            raise

    async def install(
        self,
        plugin_id: str,
        *,
        source_id: str | None = None,
        runtime: Any = None,
        handler: Any = None,
    ) -> MarketActionResult:
        """从云端仓库安装插件并自动尝试启用；缺配置时保留安装并提示。"""
        normalized = normalize_plugin_name(plugin_id)
        if not normalized:
            return MarketActionResult(
                ok=False,
                message="插件名不合法，仅支持字母/数字/下划线",
                code=PluginOperationCode.INVALID_SPEC,
                plugin_id=str(plugin_id or ""),
            )

        async with self._lock_for(normalized):
            target_dir = Path(self.plugins_dir) / normalized
            flat_file = Path(self.plugins_dir) / f"{normalized}.py"
            if target_dir.exists() or flat_file.exists():
                existing_meta = read_install_meta(target_dir) if target_dir.is_dir() else None
                if existing_meta is None:
                    return MarketActionResult(
                        ok=False,
                        message=f"本地已存在同名私有插件 {normalized}，已阻止覆盖",
                        code=PluginOperationCode.LOCAL_CONFLICT,
                        plugin_id=normalized,
                    )
                return MarketActionResult(
                    ok=False,
                    message=f"插件 {normalized} 已安装（v{existing_meta.version}），如需新版请执行升级",
                    code=PluginOperationCode.ALREADY_LOADED,
                    plugin_id=normalized,
                    version=existing_meta.version,
                    installed=True,
                )

            entry, source_errors = await self._find_entry(normalized, source_id=source_id)
            if entry is None:
                entry, source_errors = await self._find_entry(
                    normalized,
                    source_id=source_id,
                    force_refresh=True,
                )
            if entry is None:
                err_hint = (
                    f"（源错误: {source_errors[0]['error']}）"
                    if source_errors
                    else ""
                )
                return MarketActionResult(
                    ok=False,
                    message=f"在已启用仓库源中未找到插件: {normalized}{err_hint}",
                    code=PluginOperationCode.NOT_FOUND,
                    plugin_id=normalized,
                )

            compat = check_plugin_compatibility(entry)
            if not compat.compatible:
                code = (
                    PluginOperationCode.MISSING_DEPENDENCY
                    if compat.missing_dependencies
                    else PluginOperationCode.INCOMPATIBLE_VERSION
                )
                return MarketActionResult(
                    ok=False,
                    message=f"无法安装 {normalized}：{compat.error_summary()}",
                    code=code,
                    plugin_id=normalized,
                    version=entry.version,
                )

            staging_parent: Path | None = None
            try:
                try:
                    staging_parent, plugin_root = await self._stage_entry(entry)
                except _ChecksumMismatchError as exc:
                    return MarketActionResult(
                        ok=False,
                        message=str(exc),
                        code=PluginOperationCode.CHECKSUM_MISMATCH,
                        plugin_id=normalized,
                        version=entry.version,
                    )
                except Exception as exc:
                    return MarketActionResult(
                        ok=False,
                        message=f"下载或解压插件 {normalized} 失败: {exc}",
                        code=PluginOperationCode.MARKET_ERROR,
                        plugin_id=normalized,
                        version=entry.version,
                    )
                try:
                    await asyncio.to_thread(os.replace, plugin_root, target_dir)
                except Exception as exc:
                    return MarketActionResult(
                        ok=False,
                        message=f"移动插件 {normalized} 文件到目标目录失败: {exc}",
                        code=PluginOperationCode.MARKET_ERROR,
                        plugin_id=normalized,
                        version=entry.version,
                    )
            finally:
                if staging_parent is not None:
                    await asyncio.to_thread(_remove_tree_quietly, staging_parent)

            if runtime is None:
                return MarketActionResult(
                    ok=True,
                    message=f"已安装插件 {normalized} v{entry.version}",
                    plugin_id=normalized,
                    version=entry.version,
                    installed=True,
                    loaded=False,
                )

            load_result = await runtime.load(normalized, handler=handler)
            if load_result.ok:
                return MarketActionResult(
                    ok=True,
                    message=f"已安装并启用插件 {normalized} v{entry.version}",
                    plugin_id=normalized,
                    version=entry.version,
                    installed=True,
                    loaded=True,
                )

            return MarketActionResult(
                ok=True,
                message=(
                    f"已安装插件 {normalized} v{entry.version}，但尚未自动启用：{load_result.message}。"
                    "请先完善插件配置后再手动启用。"
                ),
                plugin_id=normalized,
                version=entry.version,
                installed=True,
                loaded=False,
                load_error=load_result.message,
            )

    async def update(
        self,
        plugin_id: str,
        *,
        source_id: str | None = None,
        runtime: Any = None,
        handler: Any = None,
    ) -> MarketActionResult:
        """热升级云端插件：先卸载旧实例再原子替换，失败时自动回滚并恢复运行。"""
        normalized = normalize_plugin_name(plugin_id)
        if not normalized:
            return MarketActionResult(
                ok=False,
                message="插件名不合法，仅支持字母/数字/下划线",
                code=PluginOperationCode.INVALID_SPEC,
                plugin_id=str(plugin_id or ""),
            )

        return await self._update_installed(normalized, runtime=runtime, handler=handler, source_id=source_id)

    async def _update_installed(
        self,
        normalized: str,
        *,
        runtime: Any,
        handler: Any,
        source_id: str | None = None,
        catalog: dict[str, Any] | None = None,
    ) -> MarketActionResult:
        async with self._lock_for(normalized):
            target_dir = Path(self.plugins_dir) / normalized
            if not target_dir.is_dir():
                return MarketActionResult(
                    ok=False,
                    message=f"插件尚未安装: {normalized}",
                    code=PluginOperationCode.NOT_FOUND,
                    plugin_id=normalized,
                )

            existing_meta = read_install_meta(target_dir)
            if existing_meta is None:
                return MarketActionResult(
                    ok=False,
                    message=f"{normalized} 为本地手动放置的插件，不支持云端覆盖升级",
                    code=PluginOperationCode.LOCAL_CONFLICT,
                    plugin_id=normalized,
                )

            preferred_source = (source_id or "").strip() or existing_meta.source_id
            if catalog is None:
                catalog = await self._fetch_raw_sources(force_refresh=True)
            entry = catalog["entries"].get((preferred_source, normalized))
            if entry is None:
                source_error = next((e for e in catalog["source_errors"] if e["source_id"] == preferred_source), None)
                if source_error:
                    message = f"无法从仓库 {preferred_source} 检查插件 {normalized}（{source_error['error']}）"
                elif preferred_source:
                    message = f"当前启用的仓库中未找到 {preferred_source} 的插件 {normalized}"
                else:
                    message = f"插件 {normalized} 的安装记录缺少仓库来源，请指定仓库"
                return MarketActionResult(
                    ok=False,
                    message=message,
                    code=PluginOperationCode.MARKET_ERROR if source_error else PluginOperationCode.NOT_FOUND,
                    plugin_id=normalized,
                    installed=True,
                    loaded=bool(runtime and runtime.registry.get(normalized)),
                    version=existing_meta.version,
                    previous_version=existing_meta.version,
                )

            if not existing_meta.version:
                return MarketActionResult(
                    ok=False,
                    message=f"插件 {normalized} 缺少已安装版本，无法比较更新",
                    code=PluginOperationCode.INVALID_SPEC,
                    plugin_id=normalized,
                    installed=True,
                    loaded=bool(runtime and runtime.registry.get(normalized)),
                )
            if compare_versions(entry.version, existing_meta.version) <= 0:
                return MarketActionResult(
                    ok=True,
                    message=f"插件 {normalized} 保留 v{existing_meta.version}，仓库 {preferred_source} 的版本为 v{entry.version}",
                    plugin_id=normalized,
                    version=existing_meta.version,
                    previous_version=existing_meta.version,
                    installed=True,
                    loaded=bool(runtime and runtime.registry.get(normalized)),
                )

            compat = check_plugin_compatibility(entry)
            if not compat.compatible:
                code = (
                    PluginOperationCode.MISSING_DEPENDENCY
                    if compat.missing_dependencies
                    else PluginOperationCode.INCOMPATIBLE_VERSION
                )
                return MarketActionResult(
                    ok=False,
                    message=f"无法升级 {normalized} 至 v{entry.version}：{compat.error_summary()}",
                    code=code,
                    plugin_id=normalized,
                    version=entry.version,
                    previous_version=existing_meta.version,
                )

            staging_parent: Path | None = None
            backup_dir = Path(self.plugins_dir) / f".backup_{normalized}_{secrets.token_hex(6)}"

            try:
                staging_parent, plugin_root = await self._stage_entry(
                    entry,
                    installed_at=existing_meta.installed_at,
                )
            except _ChecksumMismatchError as exc:
                return MarketActionResult(
                    ok=False,
                    message=str(exc),
                    code=PluginOperationCode.CHECKSUM_MISMATCH,
                    plugin_id=normalized,
                    version=entry.version,
                    previous_version=existing_meta.version,
                )
            except Exception as exc:
                return MarketActionResult(
                    ok=False,
                    message=f"下载或准备新版本失败: {exc}",
                    code=PluginOperationCode.MARKET_ERROR,
                    plugin_id=normalized,
                    version=entry.version,
                    previous_version=existing_meta.version,
                )

            try:
                async with _runtime_plugin_lock(runtime, normalized):
                    # 下载完成后再在插件锁内读取运行状态，避免下载期间手动启停导致磁盘与内存版本不一致。
                    loaded_runtime = (
                        runtime
                        if runtime is not None and runtime.registry.get(normalized) is not None
                        else None
                    )
                    if loaded_runtime is not None:
                        unload_res = await loaded_runtime.unload_for_upgrade(normalized, handler=handler)
                        if not unload_res.ok:
                            return MarketActionResult(
                                ok=False,
                                message=f"升级前卸载旧实例失败: {unload_res.message}",
                                code=PluginOperationCode.UNLOAD_FAILED,
                                plugin_id=normalized,
                                version=existing_meta.version,
                                previous_version=existing_meta.version,
                                installed=True,
                                loaded=True,
                            )

                    backed_up = False
                    replaced = False
                    failure = ""
                    load_error = ""
                    failure_code = PluginOperationCode.MARKET_ERROR
                    try:
                        await asyncio.to_thread(os.replace, target_dir, backup_dir)
                        backed_up = True
                        await asyncio.to_thread(os.replace, plugin_root, target_dir)
                        replaced = True
                        if loaded_runtime is not None:
                            reload_res = await loaded_runtime.load_for_upgrade(normalized, handler=handler)
                            if not reload_res.ok:
                                failure_code = reload_res.code
                                load_error = reload_res.message
                                failure = f"新版本 v{entry.version} 加载失败（{load_error}）"
                    except Exception as exc:
                        if replaced:
                            failure_code = PluginOperationCode.LOAD_FAILED
                            load_error = str(exc)
                            failure = f"新版本 v{entry.version} 加载失败（{exc}）"
                        else:
                            operation = "替换插件文件" if backed_up else "备份旧插件目录"
                            failure = f"{operation}失败（{exc}）"

                    if failure:
                        try:
                            # 只撤销已经完成的移动。备份失败时旧文件仍在原位。
                            if replaced:
                                await asyncio.to_thread(os.replace, target_dir, plugin_root)
                            if backed_up:
                                await asyncio.to_thread(os.replace, backup_dir, target_dir)
                            if loaded_runtime is not None:
                                restored = await loaded_runtime.load_for_upgrade(normalized, handler=handler)
                                if not restored.ok:
                                    raise RuntimeError(restored.message)
                        except Exception as exc:
                            backup_hint = f"，旧版备份保留在 {backup_dir}" if backup_dir.is_dir() else ""
                            current_meta = read_install_meta(target_dir)
                            return MarketActionResult(
                                ok=False,
                                message=f"{failure}，恢复旧版本失败（{exc}）{backup_hint}",
                                code=PluginOperationCode.ROLLBACK_FAILED,
                                plugin_id=normalized,
                                version=current_meta.version if current_meta else "",
                                previous_version=existing_meta.version,
                                installed=target_dir.is_dir(),
                                loaded=bool(runtime and runtime.registry.get(normalized)),
                                load_error=load_error,
                            )

                        return MarketActionResult(
                            ok=False,
                            message=f"{failure}，已回滚至 v{existing_meta.version}",
                            code=failure_code,
                            plugin_id=normalized,
                            version=existing_meta.version,
                            previous_version=existing_meta.version,
                            installed=True,
                            loaded=loaded_runtime is not None,
                            load_error=load_error,
                            rolled_back=True,
                        )

                await asyncio.to_thread(_remove_tree_quietly, backup_dir)
                return MarketActionResult(
                    ok=True,
                    message=f"已升级插件 {normalized}: v{existing_meta.version} -> v{entry.version}",
                    plugin_id=normalized,
                    version=entry.version,
                    previous_version=existing_meta.version,
                    installed=True,
                    loaded=loaded_runtime is not None,
                )
            finally:
                if staging_parent is not None:
                    await asyncio.to_thread(_remove_tree_quietly, staging_parent)

    async def update_all(
        self,
        *,
        runtime: Any = None,
        handler: Any = None,
    ) -> dict[str, Any]:
        """批量升级所有有可用更新的云端插件。"""
        catalog = await self._fetch_raw_sources(force_refresh=True)
        installed = await asyncio.to_thread(self.list_installed)
        checked = updatable = 0
        results: list[dict[str, Any]] = []
        for name, item in installed.items():
            if item["origin"] != "market":
                continue
            entry = catalog["entries"].get((item["source_id"], name))
            if entry is not None and item["version"]:
                checked += 1
                if compare_versions(entry.version, item["version"]) <= 0:
                    continue
                updatable += 1
            res = await self._update_installed(name, runtime=runtime, handler=handler, catalog=catalog)
            if res.ok and res.version == res.previous_version:
                continue
            results.append(res.to_dict())
        updated_count = sum(1 for r in results if r.get("ok"))
        failed_count = len(results) - updated_count
        return {
            "ok": failed_count == 0 and not catalog["source_errors"],
            "checked": checked,
            "updatable": updatable,
            "updated": updated_count,
            "failed": failed_count,
            "results": results,
            "source_errors": catalog["source_errors"],
        }

    async def remove(
        self,
        plugin_id: str,
        *,
        runtime: Any = None,
        handler: Any = None,
        purge_config: bool = False,
    ) -> MarketActionResult:
        """卸载并删除已安装插件目录；默认保留 config/plugins/<id>/config.json。"""
        normalized = normalize_plugin_name(plugin_id)
        if not normalized:
            return MarketActionResult(
                ok=False,
                message="插件名不合法，仅支持字母/数字/下划线",
                code=PluginOperationCode.INVALID_SPEC,
                plugin_id=str(plugin_id or ""),
            )

        async with self._lock_for(normalized), _runtime_plugin_lock(runtime, normalized):
            plugins_root = Path(self.plugins_dir)
            target_dir = plugins_root / normalized
            flat_file = plugins_root / f"{normalized}.py"
            if not target_dir.exists() and not flat_file.exists():
                return MarketActionResult(
                    ok=False,
                    message=f"插件未安装: {normalized}",
                    code=PluginOperationCode.NOT_FOUND,
                    plugin_id=normalized,
                )

            loaded_before = runtime is not None and runtime.registry.get(normalized) is not None
            if loaded_before and runtime is not None:
                unload_res = await runtime.unload_for_upgrade(normalized, handler=handler)
                if not unload_res.ok:
                    return MarketActionResult(
                        ok=False,
                        message=f"卸载运行中的插件失败，取消删除: {unload_res.message}",
                        code=unload_res.code,
                        plugin_id=normalized,
                        installed=True,
                        loaded=True,
                    )

            try:
                if target_dir.is_dir():
                    await asyncio.to_thread(shutil.rmtree, target_dir)
                elif flat_file.is_file():
                    await asyncio.to_thread(flat_file.unlink)
            except Exception as exc:
                still_exists = target_dir.is_dir() or flat_file.is_file()
                restored_loaded = False
                restore_error = ""
                if loaded_before and runtime is not None and still_exists:
                    try:
                        restored = await runtime.load_for_upgrade(normalized, handler=handler)
                        if restored.ok:
                            restored_loaded = True
                        else:
                            restore_error = restored.message
                    except Exception as restore_exc:
                        restore_error = str(restore_exc)
                msg = f"删除插件文件失败: {exc}"
                if loaded_before:
                    if restored_loaded:
                        msg += "（已恢复旧实例运行）"
                    elif restore_error:
                        msg += f"（恢复运行失败: {restore_error}）"
                    elif not still_exists:
                        msg += "（插件文件已不完整，未能恢复运行）"
                return MarketActionResult(
                    ok=False,
                    message=msg,
                    code=(
                        PluginOperationCode.ROLLBACK_FAILED
                        if loaded_before and not restored_loaded
                        else PluginOperationCode.MARKET_ERROR
                    ),
                    plugin_id=normalized,
                    installed=still_exists,
                    loaded=restored_loaded,
                    load_error=restore_error,
                    rolled_back=restored_loaded,
                    details={"plugin_removed": False, "config_purged": False},
                )

            state_error = ""
            if runtime is not None:
                err = await runtime.forget_plugin(normalized)
                if err:
                    state_error = str(err)

            config_purged = False
            config_purge_error = ""
            if purge_config:
                cfg_dir = Path(self._project_root) / self._config_dir / normalized
                if cfg_dir.is_dir():
                    try:
                        await asyncio.to_thread(shutil.rmtree, cfg_dir)
                        config_purged = not cfg_dir.exists()
                        if not config_purged:
                            config_purge_error = f"配置目录仍存在: {cfg_dir}"
                    except Exception as exc:
                        config_purge_error = str(exc)

            details: dict[str, Any] = {
                "plugin_removed": True,
                "config_purged": config_purged,
            }
            if config_purge_error:
                details["config_purge_error"] = config_purge_error
            if state_error:
                details["state_error"] = state_error

            if state_error or config_purge_error:
                problems: list[str] = []
                if state_error:
                    problems.append(f"清理运行状态失败: {state_error}")
                if config_purge_error:
                    problems.append(f"清理配置文件失败: {config_purge_error}")
                return MarketActionResult(
                    ok=False,
                    message=f"已删除插件 {normalized}，但" + "；".join(problems),
                    code=PluginOperationCode.MARKET_ERROR,
                    plugin_id=normalized,
                    installed=False,
                    loaded=False,
                    details=details,
                )

            msg = f"已删除插件 {normalized}"
            if config_purged:
                msg += "（并清理了配置文件）"
            else:
                msg += "（配置文件已保留）"
            return MarketActionResult(
                ok=True,
                message=msg,
                plugin_id=normalized,
                installed=False,
                loaded=False,
                details=details,
            )


__all__ = [
    "INSTALL_META_FILENAME",
    "MANIFEST_FILENAME",
    "InstallMeta",
    "MarketActionResult",
    "MarketPluginEntry",
    "PluginCompatibility",
    "PluginMarketService",
    "check_local_plugin_compatibility",
    "check_plugin_compatibility",
    "check_python_dependencies",
    "compare_versions",
    "list_installed_plugins",
    "parse_version_tuple",
    "read_install_meta",
    "read_plugin_manifest",
    "resolve_plugin_admin_ui_file",
    "rewrite_github_url",
    "validate_market_settings",
]
