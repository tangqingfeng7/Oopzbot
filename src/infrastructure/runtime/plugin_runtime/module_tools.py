from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from domain.plugins.base import BotModule
from infrastructure.config.constants import PLUGINS_DIR_NAME
from infrastructure.config.paths import PROJECT_ROOT


def resolve_plugins_dir(
    plugins_dir: str | os.PathLike[str] | None = None,
    project_root: str = PROJECT_ROOT,
) -> str:
    """解析插件存放目录，支持配置覆盖、相对路径、绝对路径与 ``~`` 展开。"""
    raw: str
    if plugins_dir is not None and str(plugins_dir).strip():
        raw = str(plugins_dir).strip()
    else:
        from infrastructure.config.settings import PLUGIN_MARKET_CONFIG

        configured = str(PLUGIN_MARKET_CONFIG.get("plugins_dir", "") or "").strip()
        raw = configured or PLUGINS_DIR_NAME
    expanded = os.path.expanduser(raw)
    if os.path.isabs(expanded):
        return os.path.normpath(expanded)
    return os.path.normpath(os.path.join(project_root, expanded))


def ensure_src_on_path(project_root: str = PROJECT_ROOT) -> None:
    """确保 ``src/`` 已加入导入路径。"""
    src_dir = os.path.join(project_root, "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)


def ensure_plugins_namespace_package(resolved_plugins_dir: str) -> ModuleType:
    """确保虚拟 ``plugins`` 命名空间包存在，使外部目录插件能按 ``plugins.<name>`` 正常导入。"""
    existing = sys.modules.get("plugins")
    if existing is not None:
        search_paths = getattr(existing, "__path__", None)
        if isinstance(search_paths, list):
            if resolved_plugins_dir not in search_paths:
                search_paths.insert(0, resolved_plugins_dir)
            return existing
        if search_paths is not None:
            current = list(search_paths)
            if resolved_plugins_dir not in current:
                existing.__path__ = [resolved_plugins_dir, *current]
            return existing

    pkg = ModuleType("plugins")
    pkg.__path__ = [resolved_plugins_dir]
    pkg.__package__ = "plugins"
    sys.modules["plugins"] = pkg
    return pkg


def plugin_dir_path(
    plugin_name: str,
    plugins_dir: str | os.PathLike[str] | None = None,
    project_root: str = PROJECT_ROOT,
) -> str:
    """返回插件所在目录路径（包形式插件）。"""
    return os.path.join(resolve_plugins_dir(plugins_dir, project_root), plugin_name)


def plugin_file_path(
    plugin_name: str,
    plugins_dir: str | os.PathLike[str] | None = None,
    project_root: str = PROJECT_ROOT,
) -> str:
    """返回插件源码入口文件路径。"""
    plugins_path = resolve_plugins_dir(plugins_dir, project_root)
    flat_path = os.path.join(plugins_path, f"{plugin_name}.py")
    if os.path.isfile(flat_path):
        return flat_path
    return os.path.join(plugins_path, plugin_name, "__init__.py")


def discover_plugin_names(
    plugins_dir: str | os.PathLike[str] | None = None,
    project_root: str = PROJECT_ROOT,
) -> list[str]:
    """扫描目录中可加载的插件名。"""
    path = resolve_plugins_dir(plugins_dir, project_root)
    if not os.path.isdir(path):
        return []

    names: list[str] = []
    for name in sorted(os.listdir(path)):
        if name.startswith(("_", ".")):
            continue
        item_path = os.path.join(path, name)
        if name.endswith(".py") and os.path.isfile(item_path):
            names.append(name[:-3])
            continue
        if os.path.isdir(item_path) and os.path.isfile(os.path.join(item_path, "__init__.py")):
            names.append(name)
    return names


def unload_plugin_sys_modules(
    plugin_name: str,
    private_modules: tuple[str, ...] = (),
) -> None:
    """清理插件主模块、全部子模块及显式声明的私有模块缓存。"""
    root_name = f"plugins.{plugin_name}"
    prefix = f"{root_name}."
    to_remove = [
        key for key in list(sys.modules)
        if key == root_name or key.startswith(prefix)
    ]
    for mod_name in private_modules:
        if isinstance(mod_name, str) and mod_name and mod_name not in to_remove:
            to_remove.append(mod_name)
    for mod_name in to_remove:
        sys.modules.pop(mod_name, None)


def load_plugin_module(
    plugin_name: str,
    plugins_dir: str | os.PathLike[str] | None = None,
    project_root: str = PROJECT_ROOT,
) -> tuple[ModuleType, str]:
    """按插件名加载模块对象。"""
    ensure_src_on_path(project_root)
    resolved_dir = resolve_plugins_dir(plugins_dir, project_root)
    filepath = plugin_file_path(plugin_name, resolved_dir, project_root)
    if not os.path.isfile(filepath):
        raise FileNotFoundError(f"插件不存在: {plugin_name}")

    ensure_plugins_namespace_package(resolved_dir)

    module_name = f"plugins.{plugin_name}"
    spec_kwargs: dict[str, Any] = {}
    if os.path.basename(filepath) == "__init__.py":
        spec_kwargs["submodule_search_locations"] = [os.path.dirname(filepath)]
    spec = importlib.util.spec_from_file_location(module_name, filepath, **spec_kwargs)
    if not spec or not spec.loader:
        raise ImportError(f"无法创建模块 spec: {plugin_name}")

    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        unload_plugin_sys_modules(plugin_name)
        raise
    return module, module_name


def find_plugin_class(module: Any) -> type[BotModule] | None:
    """在模块中查找 ``BotModule`` 子类。"""
    for attr_name in dir(module):
        try:
            obj = getattr(module, attr_name)
            if isinstance(obj, type) and issubclass(obj, BotModule) and obj is not BotModule:
                return obj
        except (TypeError, AttributeError):
            continue
    return None


def build_plugin_instance(
    plugin_name: str,
    plugins_dir: str | os.PathLike[str] | None = None,
    project_root: str = PROJECT_ROOT,
) -> BotModule:
    """按插件名实例化插件对象。"""
    module, _module_name = load_plugin_module(plugin_name, plugins_dir, project_root)
    plugin_class = find_plugin_class(module)
    if not plugin_class:
        raise TypeError(f"插件未定义 BotModule 子类: {plugin_name}")
    return plugin_class()


def is_safe_subpath(root: Path, candidate: Path) -> bool:
    """校验 candidate 解析后位于 root 之内，防止路径穿越。"""
    try:
        resolved_root = root.resolve()
        resolved_candidate = candidate.resolve()
        return resolved_candidate.is_relative_to(resolved_root)
    except (OSError, ValueError):
        return False


def resolve_plugin_admin_ui_file(
    plugin_name: str,
    rel_path: str,
    plugins_dir: str | os.PathLike[str] | None = None,
    project_root: str = PROJECT_ROOT,
) -> Path | None:
    """安全解析插件 assets/admin/ 下的静态前端文件，拒绝路径穿越与软链逃逸。"""
    clean_rel = str(rel_path or "").strip().lstrip("/")
    if not clean_rel or "\\" in clean_rel or "\x00" in clean_rel:
        return None
    parts = [part for part in clean_rel.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        return None

    ui_root = Path(plugin_dir_path(plugin_name, plugins_dir, project_root)) / "assets" / "admin"
    if not ui_root.is_dir():
        return None
    candidate = ui_root.joinpath(*parts)
    if not is_safe_subpath(ui_root, candidate) or not candidate.is_file():
        return None
    return candidate.resolve()
