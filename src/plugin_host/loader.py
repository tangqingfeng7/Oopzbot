from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
from typing import Any

from core.logger import get_logger
from plugin_host.market import check_local_plugin_compatibility
from plugin_host.module_tools import (
    PROJECT_ROOT,
    discover_plugin_names,
    ensure_src_on_path,
    find_plugin_class,
    load_plugin_module,
    plugin_dir_path,
    plugin_file_path,
)
from plugin_host.module_tools import (
    unload_plugin_sys_modules as purge_plugin_modules,
)
from plugin_host.plugin_config import PluginConfig, PluginConfigValidationError
from plugin_host.plugin_operation import PluginOperationCode, PluginOperationResult
from plugin_host.registry import PluginRegistry

DEFAULT_PLUGIN_CONFIG_DIR = "config/plugins"

logger = get_logger("PluginLoader")
_PROJECT_ROOT = PROJECT_ROOT
_SRC_DIR = os.path.join(_PROJECT_ROOT, "src")


def plugin_config_path(plugin_name: str, config_dir: str = DEFAULT_PLUGIN_CONFIG_DIR) -> str:
    return os.path.join(_PROJECT_ROOT, config_dir, plugin_name, "config.json")


def plugin_config_schema_path(plugin_name: str, config_dir: str = DEFAULT_PLUGIN_CONFIG_DIR) -> str:
    return os.path.join(_PROJECT_ROOT, config_dir, plugin_name, "schema.json")


def get_plugin_config_schema(
    plugin_name: str,
    *,
    plugins_dir: str | os.PathLike[str] | None = None,
    registry: PluginRegistry | None = None,
    config_dir: str = DEFAULT_PLUGIN_CONFIG_DIR,
) -> dict[str, Any] | None:
    """优先从已加载插件的 config_spec 动态生成表单 schema，其次读插件包内的 schema.json。"""
    if registry is not None:
        loaded = registry.get(plugin_name)
        if loaded is not None:
            return loaded.config_spec.to_schema(loaded.metadata.name)

    package_schema = Path(plugin_dir_path(plugin_name, plugins_dir, _PROJECT_ROOT)) / "schema.json"
    if package_schema.is_file():
        try:
            data = json.loads(package_schema.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass

    legacy_schema = Path(plugin_config_schema_path(plugin_name, config_dir))
    if legacy_schema.is_file():
        try:
            data = json.loads(legacy_schema.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass

    return None


def load_plugin_config(
    plugin_name: str,
    config_dir: str = DEFAULT_PLUGIN_CONFIG_DIR,
) -> PluginConfig:
    """读取插件配置文件并返回显式配置对象。"""
    path = plugin_config_path(plugin_name, config_dir)
    try:
        with open(path, encoding="utf-8") as file:
            raw = json.load(file)
    except FileNotFoundError:
        return PluginConfig.empty(plugin_name, path)
    except (OSError, ValueError) as exc:
        raise PluginConfigValidationError(f"无法读取 {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise PluginConfigValidationError(f"{path} 的顶层必须是 JSON 对象")

    return PluginConfig.from_mapping(
        plugin_name,
        raw,
        path,
        exists=True,
    )


def get_plugin_config(
    plugin_name: str,
    config_dir: str = DEFAULT_PLUGIN_CONFIG_DIR,
) -> PluginConfig:
    """运行时按插件名重新读取配置。"""
    return load_plugin_config(plugin_name, config_dir)


def discover_plugins(plugins_dir: str | os.PathLike[str] | None = None) -> list[str]:
    """扫描目录中可加载的插件名。"""
    return discover_plugin_names(plugins_dir, _PROJECT_ROOT)


def _validate_async_plugin(plugin_class: type) -> str | None:
    """同步插件会阻塞主事件循环，因此在实例化前明确拒绝。"""
    required = (
        "handle_mention",
        "handle_slash",
        "handle_message",
        "on_message_observed",
        "on_load",
        "on_config_reload",
        "on_disable",
        "on_unload",
    )
    invalid = [name for name in required if not inspect.iscoroutinefunction(getattr(plugin_class, name, None))]
    if invalid:
        return "插件仅支持 async def，以下方法仍为同步实现: " + ", ".join(invalid)
    return None


async def load_plugin(
    registry: PluginRegistry,
    plugin_name: str,
    plugins_dir: str | os.PathLike[str] | None = None,
    handler: Any = None,
) -> PluginOperationResult:
    """加载单个插件并注册到注册表。"""
    ensure_src_on_path(_PROJECT_ROOT)
    filepath = plugin_file_path(plugin_name, plugins_dir, _PROJECT_ROOT)
    if not os.path.isfile(filepath):
        return PluginOperationResult.failure(
            f"插件不存在: {plugin_name}",
            plugin_name=plugin_name,
            code=PluginOperationCode.NOT_FOUND,
        )

    if registry.get(plugin_name):
        return PluginOperationResult.failure(
            f"插件已加载: {plugin_name}",
            plugin_name=plugin_name,
            code=PluginOperationCode.ALREADY_LOADED,
        )

    plugin_dir = plugin_dir_path(plugin_name, plugins_dir, _PROJECT_ROOT)
    if os.path.isdir(plugin_dir):
        compat_error, compat_code = check_local_plugin_compatibility(plugin_dir)
        if compat_error:
            return PluginOperationResult.failure(
                compat_error,
                plugin_name=plugin_name,
                code=compat_code or PluginOperationCode.INCOMPATIBLE_VERSION,
            )

    try:
        module, _module_name = load_plugin_module(plugin_name, plugins_dir, _PROJECT_ROOT)
    except ImportError as exc:
        logger.warning("PluginLoader: 模块 spec 无效 %s: %s", plugin_name, exc)
        return PluginOperationResult.failure(
            f"无法创建模块 spec: {plugin_name}",
            plugin_name=plugin_name,
            code=PluginOperationCode.INVALID_SPEC,
        )
    except FileNotFoundError:
        return PluginOperationResult.failure(
            f"插件不存在: {plugin_name}",
            plugin_name=plugin_name,
            code=PluginOperationCode.NOT_FOUND,
        )
    except Exception as exc:
        logger.exception("PluginLoader: 加载 %s 失败", plugin_name)
        return PluginOperationResult.failure(
            f"加载失败: {exc!s}",
            plugin_name=plugin_name,
            code=PluginOperationCode.LOAD_FAILED,
        )

    plugin_class = find_plugin_class(module)
    if not plugin_class:
        purge_plugin_modules(plugin_name)
        return PluginOperationResult.failure(
            f"插件未定义 BotModule 子类: {plugin_name}",
            plugin_name=plugin_name,
            code=PluginOperationCode.INVALID_MODULE,
        )

    async_error = _validate_async_plugin(plugin_class)
    if async_error:
        purge_plugin_modules(plugin_name)
        return PluginOperationResult.failure(
            async_error,
            plugin_name=plugin_name,
            code=PluginOperationCode.INVALID_MODULE,
        )

    try:
        instance = plugin_class()
        declared_name = str(getattr(getattr(instance, "metadata", None), "name", "") or "").strip()
        if declared_name and declared_name != plugin_name:
            purge_plugin_modules(
                plugin_name,
                tuple(getattr(instance, "private_modules", ()) or ()),
            )
            return PluginOperationResult.failure(
                f"插件元数据名称 ({declared_name}) 与目录名 ({plugin_name}) 不一致",
                plugin_name=plugin_name,
                code=PluginOperationCode.INVALID_MODULE,
            )
        config = instance.config_spec.apply(load_plugin_config(plugin_name))
        if not await registry.register(instance, builtin=False):
            purge_plugin_modules(plugin_name)
            return PluginOperationResult.failure(
                f"注册失败: {plugin_name}",
                plugin_name=plugin_name,
                code=PluginOperationCode.REGISTER_FAILED,
            )
        if handler:
            try:
                await instance.on_load(handler, config)
            except PluginConfigValidationError as exc:
                logger.warning("PluginLoader: %s 配置校验失败: %s", plugin_name, exc)
                await registry.unregister(plugin_name)
                purge_plugin_modules(
                    plugin_name,
                    tuple(getattr(instance, "private_modules", ()) or ()),
                )
                return PluginOperationResult.failure(
                    f"插件配置无效: {exc}",
                    plugin_name=plugin_name,
                    code=PluginOperationCode.INVALID_CONFIG,
                )
            except Exception as exc:
                logger.exception("PluginLoader: %s on_load 异常", plugin_name)
                await registry.unregister(plugin_name)
                purge_plugin_modules(
                    plugin_name,
                    tuple(getattr(instance, "private_modules", ()) or ()),
                )
                return PluginOperationResult.failure(
                    f"on_load 失败: {exc!s}",
                    plugin_name=plugin_name,
                    code=PluginOperationCode.ON_LOAD_FAILED,
                )

        return PluginOperationResult.success(
            f"已加载: {plugin_name}",
            plugin_name=plugin_name,
        )
    except PluginConfigValidationError as exc:
        logger.warning("PluginLoader: %s 配置校验失败: %s", plugin_name, exc)
        purge_plugin_modules(plugin_name)
        return PluginOperationResult.failure(
            f"插件配置无效: {exc}",
            plugin_name=plugin_name,
            code=PluginOperationCode.INVALID_CONFIG,
        )
    except Exception as exc:
        logger.exception("PluginLoader: 实例化 %s 失败", plugin_name)
        purge_plugin_modules(plugin_name)
        return PluginOperationResult.failure(
            f"实例化失败: {exc!s}",
            plugin_name=plugin_name,
            code=PluginOperationCode.INSTANTIATION_FAILED,
        )


async def reload_plugin_config(
    registry: PluginRegistry,
    plugin_name: str,
    handler: Any = None,
) -> PluginOperationResult:
    """重新读取插件配置并通知插件实例，不重新加载代码。"""
    module = registry.get(plugin_name)
    if not module:
        return PluginOperationResult.failure(
            f"插件未加载: {plugin_name}",
            plugin_name=plugin_name,
            code=PluginOperationCode.NOT_LOADED,
        )

    try:
        config = module.config_spec.apply(load_plugin_config(plugin_name))
    except PluginConfigValidationError as exc:
        return PluginOperationResult.failure(
            f"配置校验失败: {exc}",
            plugin_name=plugin_name,
            code=PluginOperationCode.INVALID_CONFIG,
        )
    except Exception as exc:
        logger.exception("PluginLoader: %s 读取配置失败", plugin_name)
        return PluginOperationResult.failure(
            f"读取配置失败: {exc!s}",
            plugin_name=plugin_name,
            code=PluginOperationCode.LOAD_FAILED,
        )

    try:
        await module.on_config_reload(handler, config)
    except PluginConfigValidationError as exc:
        return PluginOperationResult.failure(
            f"热重载配置校验失败: {exc}",
            plugin_name=plugin_name,
            code=PluginOperationCode.INVALID_CONFIG,
        )
    except Exception as exc:
        logger.exception("PluginLoader: %s on_config_reload 异常", plugin_name)
        return PluginOperationResult.failure(
            f"热重载失败: {exc!s}",
            plugin_name=plugin_name,
            code=PluginOperationCode.ON_LOAD_FAILED,
        )

    logger.info("插件配置已热重载: %s", plugin_name)
    return PluginOperationResult.success(
        f"已重载配置: {plugin_name}",
        plugin_name=plugin_name,
    )


async def unload_plugin(
    registry: PluginRegistry,
    plugin_name: str,
    handler: Any = None,
) -> PluginOperationResult:
    """卸载插件，仅允许卸载非内置插件。"""
    if registry.is_builtin(plugin_name):
        return PluginOperationResult.failure(
            f"内置模块不可卸载: {plugin_name}",
            plugin_name=plugin_name,
            code=PluginOperationCode.BUILTIN_FORBIDDEN,
        )

    module = registry.get(plugin_name)
    if not module:
        return PluginOperationResult.failure(
            f"插件未加载: {plugin_name}",
            plugin_name=plugin_name,
            code=PluginOperationCode.NOT_LOADED,
        )

    try:
        await module.on_disable()
    except Exception as exc:
        logger.warning("PluginLoader: %s on_disable 异常: %s", plugin_name, exc)
        return PluginOperationResult.failure(
            f"卸载失败: {exc}",
            plugin_name=plugin_name,
            code=PluginOperationCode.UNLOAD_FAILED,
        )

    private_modules = tuple(getattr(module, "private_modules", ()) or ())
    await registry.unregister(plugin_name, handler)
    purge_plugin_modules(plugin_name, private_modules)

    return PluginOperationResult.success(
        f"已卸载: {plugin_name}",
        plugin_name=plugin_name,
    )


async def load_plugins_dir(
    registry: PluginRegistry,
    plugins_dir: str | os.PathLike[str] | None = None,
    handler: Any = None,
) -> list[str]:
    """扫描目录并加载所有可用插件。"""
    loaded: list[str] = []
    for name in discover_plugins(plugins_dir):
        result = await load_plugin(registry, name, plugins_dir, handler)
        if result.ok:
            loaded.append(name)
        else:
            logger.debug("PluginLoader: 跳过 %s: %s", name, result.message)
    return loaded
