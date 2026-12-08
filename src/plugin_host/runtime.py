import asyncio
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.file_store import config_file_write_lock, replace_text_files_atomically
from core.logger import get_logger
from core.paths import DATA_DIR
from oopz.sender_gateway import SenderGateway
from plugin_host import (
    PluginMarketService,
    PluginRegistry,
    discover_plugins,
    load_plugin,
    reload_plugin_config,
    resolve_plugins_dir,
    unload_plugin,
)
from plugin_host.base import PluginDescriptor, PluginHelpTopic
from plugin_host.plugin_operation import PluginOperationCode, PluginOperationResult

if TYPE_CHECKING:
    from fastapi import APIRouter, FastAPI

    from web.plugin_routes import AdminNavItem

_DEFAULT_PLUGIN_STATE_PATH = os.path.join(DATA_DIR, "plugin_runtime_state.json")
logger = get_logger("PluginRuntime")


class MusicGateway:
    """延迟创建音乐处理器，隔离命令层对具体实现的直接依赖。"""

    def __init__(self, sender: SenderGateway, voice_client=None, supervisor=None):
        self._sender = sender
        self._voice_client = voice_client
        self._supervisor = supervisor
        self._handler = None

    @property
    def handler(self):
        if self._handler is None:
            # 只有真正用到音乐命令时才导入并创建处理器。
            from music.handler import MusicHandler

            self._handler = MusicHandler(
                self._sender,
                voice=self._voice_client,
                supervisor=self._supervisor,
            )
        return self._handler

    def __getattr__(self, name: str):
        return getattr(self.handler, name)

    async def refresh_platforms(self, changed_groups=None) -> dict:
        """配置热更新时刷新已创建的音乐平台实例。"""
        if self._handler is None:
            return {"available": True, "refreshed": False, "reason": "音乐处理器尚未初始化"}
        return await self._handler.refresh_platforms(changed_groups)


class PluginRuntime:
    """插件注册、查询、动态装卸与云端市场门面。"""

    def __init__(
        self,
        plugins_dir: str | None = None,
        state_path=None,
        market: PluginMarketService | None = None,
    ):
        if plugins_dir is None and market is not None:
            self._plugins_dir = market.plugins_dir
        else:
            self._plugins_dir = resolve_plugins_dir(plugins_dir)
        self._registry = PluginRegistry()
        self._state_path = os.fspath(state_path) if state_path else _DEFAULT_PLUGIN_STATE_PATH
        self._capabilities: dict[str, object] = {}
        # 管理员希望启用的插件；None 表示还没从状态文件读过。
        self._desired: list[str] | None = None
        self._market = market
        self._plugin_locks: dict[str, asyncio.Lock] = {}

    def plugin_lock(self, plugin_name: str) -> asyncio.Lock:
        """按插件名返回互斥锁，保证手动启停与市场升级/卸载串行执行。"""
        lock = self._plugin_locks.get(plugin_name)
        if lock is None:
            lock = asyncio.Lock()
            self._plugin_locks[plugin_name] = lock
        return lock

    @property
    def plugins_dir(self) -> str:
        return self._plugins_dir

    @property
    def market(self) -> PluginMarketService:
        if self._market is None:
            self._market = PluginMarketService(plugins_dir=self._plugins_dir)
        return self._market

    def register_capability(self, name: str, provider: object) -> Callable[[], None]:
        """由插件注册命名的可选运行时能力（如 message_stats），返回注销函数。"""
        key = str(name or "").strip()
        if not key:
            raise ValueError("capability name 不能为空")
        self._capabilities[key] = provider

        def unregister() -> None:
            if self._capabilities.get(key) is provider:
                self._capabilities.pop(key, None)

        return unregister

    def get_capability(self, name: str):
        """按名称查询插件提供的可选运行时能力，插件未加载时返回 None。"""
        return self._capabilities.get(str(name or "").strip())

    def list_help_topics(self, area: str = "") -> list[PluginHelpTopic]:
        return self._registry.list_help_topics(area)

    async def notify_message_observed(
        self,
        channel: str,
        area: str,
        user: str,
        text: str,
        handler,
    ) -> None:
        await self._registry.notify_message_observed(channel, area, user, text, handler)

    @property
    def registry(self) -> PluginRegistry:
        return self._registry

    @property
    def state_path(self) -> str:
        return self._state_path

    def list_descriptors(self) -> list[PluginDescriptor]:
        return self._registry.list_descriptors()

    def list_command_descriptors(self, public_only: bool = False, area: str = "") -> list[PluginDescriptor]:
        return self._registry.list_command_descriptors(public_only=public_only, area=area)

    def has_public_mention_prefix(self, text: str, area: str = "") -> bool:
        return self._registry.has_public_mention_prefix(text, area)

    def has_public_slash_command(self, command: str, area: str = "") -> bool:
        return self._registry.has_public_slash_command(command, area)

    def has_admin_only_mention_prefix(self, text: str, area: str = "") -> bool:
        return self._registry.has_admin_only_mention_prefix(text, area)

    def has_admin_only_slash_command(self, command: str, area: str = "") -> bool:
        return self._registry.has_admin_only_slash_command(command, area)

    async def try_dispatch_mention(
        self,
        text: str,
        channel: str,
        area: str,
        user: str,
        handler,
    ) -> bool:
        return await self._registry.try_dispatch_mention(text, channel, area, user, handler)

    async def try_dispatch_slash(
        self,
        command: str,
        subcommand: str | None,
        arg: str | None,
        channel: str,
        area: str,
        user: str,
        handler,
    ) -> bool:
        return await self._registry.try_dispatch_slash(command, subcommand, arg, channel, area, user, handler)

    async def try_dispatch_message(self, text: str, channel: str, area: str, user: str, handler) -> bool:
        return await self._registry.try_dispatch_message(text, channel, area, user, handler)

    def discover(self) -> list[str]:
        return discover_plugins(self._plugins_dir)

    def _forget_plugin_sync(self, plugin_name: str) -> str | None:
        try:
            with config_file_write_lock():
                enabled = [name for name in self._ensure_desired_sync() if name != plugin_name]
                known = (self._read_state_sync()[1] | set(self.enabled_plugin_names())) - {plugin_name}
                payload = {"enabled_plugins": enabled, "known_plugins": sorted(known)}
                os.makedirs(os.path.dirname(self._state_path) or ".", exist_ok=True)
                replace_text_files_atomically(
                    [(self._state_path, json.dumps(payload, ensure_ascii=False, indent=2))]
                )
                self._desired = enabled
            return None
        except Exception as exc:
            return str(exc)

    async def forget_plugin(self, plugin_name: str) -> str | None:
        """插件从磁盘删除后，清理自启与已识别记录。"""
        return await asyncio.to_thread(self._forget_plugin_sync, plugin_name)

    async def unload_for_upgrade(self, plugin_name: str, handler=None) -> PluginOperationResult:
        """升级前卸载运行实例，不修改自启持久化状态。"""
        return await unload_plugin(self._registry, plugin_name, handler=handler)

    async def load_for_upgrade(self, plugin_name: str, handler=None) -> PluginOperationResult:
        """升级后重新加载实例，不修改自启持久化状态。"""
        return await load_plugin(self._registry, plugin_name, self._plugins_dir, handler=handler)

    def enabled_plugin_names(self) -> list[str]:
        """本次运行实际加载成功的插件。"""
        return [descriptor.name for descriptor in self.list_descriptors()]

    def desired_plugin_names(self) -> list[str]:
        """管理员希望启用的插件（下次启动会尝试加载），不受本次加载失败影响。"""
        if self._desired is None:
            return self.enabled_plugin_names()
        return list(self._desired)

    def _read_state_sync(self) -> tuple[list[str] | None, set[str]]:
        """返回 (已启用插件, 已加载或手动停用过的插件)；状态文件缺失或损坏时启用列表为 None。"""
        if not os.path.isfile(self._state_path):
            return None, set()
        try:
            with open(self._state_path, encoding="utf-8") as file:
                payload = json.load(file)
        except Exception:
            return None, set()
        enabled = payload.get("enabled_plugins")
        if not isinstance(enabled, list):
            return None, set()
        names = [str(name) for name in enabled if str(name).strip()]
        known = payload.get("known_plugins")
        # 旧格式只有启用列表，此时把未启用的插件都当作新插件。
        if not isinstance(known, list):
            return names, set(names)
        return names, {str(name) for name in known if str(name).strip()}

    def _ensure_desired_sync(self) -> list[str]:
        """第一次改启停前从状态文件补齐“希望启用”的名单，避免覆盖掉没加载成功的插件。"""
        if self._desired is None:
            enabled, _known = self._read_state_sync()
            desired = list(enabled or [])
            for name in self.enabled_plugin_names():
                if name not in desired:
                    desired.append(name)
            self._desired = desired
        return self._desired

    def _persist_enabled_plugins_sync(self, *, enable: str = "", disable: str = "") -> str | None:
        try:
            with config_file_write_lock():
                enabled = list(self._ensure_desired_sync())
                known = self._read_state_sync()[1] | set(self.enabled_plugin_names())
                if enable and enable not in enabled:
                    enabled.append(enable)
                if disable:
                    known.add(disable)
                    enabled = [name for name in enabled if name != disable]
                payload = {"enabled_plugins": enabled, "known_plugins": sorted(known)}
                os.makedirs(os.path.dirname(self._state_path) or ".", exist_ok=True)
                replace_text_files_atomically([(self._state_path, json.dumps(payload, ensure_ascii=False, indent=2))])
                self._desired = enabled
            return None
        except Exception as exc:
            return str(exc)

    async def load(self, plugin_name: str, handler=None) -> PluginOperationResult:
        async with self.plugin_lock(plugin_name):
            desired = await asyncio.to_thread(self._ensure_desired_sync)
            if plugin_name not in desired and self._registry.get(plugin_name) and not self._registry.is_builtin(plugin_name):
                result = PluginOperationResult.success(f"已开启自启: {plugin_name}", plugin_name)
            else:
                result = await load_plugin(self._registry, plugin_name, self._plugins_dir, handler=handler)
                if not result.ok:
                    return result
            error = await asyncio.to_thread(self._persist_enabled_plugins_sync, enable=plugin_name)
            if error:
                return PluginOperationResult.failure(
                    f"持久化失败: {error}",
                    plugin_name=plugin_name,
                    code=PluginOperationCode.LOAD_FAILED,
                )
            return result

    async def unload(self, plugin_name: str, handler=None) -> PluginOperationResult:
        async with self.plugin_lock(plugin_name):
            result = await unload_plugin(self._registry, plugin_name, handler=handler)
            if result.code == PluginOperationCode.NOT_LOADED:
                desired = await asyncio.to_thread(self._ensure_desired_sync)
                if plugin_name not in desired:
                    return result
                result = PluginOperationResult.success(f"已取消插件 {plugin_name} 的下次启动", plugin_name)
            elif not result.ok:
                return result
            error = await asyncio.to_thread(self._persist_enabled_plugins_sync, disable=plugin_name)
            if error:
                return PluginOperationResult.failure(
                    f"持久化失败: {error}",
                    plugin_name=plugin_name,
                    code=PluginOperationCode.LOAD_FAILED,
                )
            return result

    async def reload_config_unlocked(self, plugin_name: str, handler=None) -> PluginOperationResult:
        """在调用方已持有 ``plugin_lock(plugin_name)`` 时重载插件配置。"""
        return await reload_plugin_config(self._registry, plugin_name, handler=handler)

    async def reload_config(self, plugin_name: str, handler=None) -> PluginOperationResult:
        async with self.plugin_lock(plugin_name):
            return await self.reload_config_unlocked(plugin_name, handler=handler)

    async def stop(self, timeout: float = 5.0) -> None:
        """在调用方预算内停止全部插件，不改写下次启用状态。"""
        if not self._registry.list_descriptors():
            return
        try:
            await asyncio.wait_for(self._registry.stop_all(), timeout=max(0.0, timeout))
        except asyncio.TimeoutError:
            logger.warning("服务停止超时: PluginShutdown，插件仍在停止")

    async def load_all(self, handler=None) -> list[str]:
        discovered = await asyncio.to_thread(self.discover)
        enabled, known = await asyncio.to_thread(self._read_state_sync)
        # 管理员启用过的插件保持启用；从没成功加载过的新插件默认启用；手动卸载过的保持卸载。
        if enabled is None:
            desired = list(discovered)
        else:
            desired = list(enabled)
            desired.extend(name for name in discovered if name not in known and name not in desired)
        self._desired = desired
        wanted = set(desired)
        loaded: list[str] = []
        for name in discovered:
            if name not in wanted:
                continue
            result = await load_plugin(self._registry, name, self._plugins_dir, handler=handler)
            if result.ok:
                loaded.append(name)
            else:
                # 加载失败只影响本次运行，不改管理员的启用意图，修好后重启会再试。
                logger.warning("插件 %s 本次加载失败，仍保留启用状态: %s", name, result.message)
        await asyncio.to_thread(self._persist_enabled_plugins_sync)
        return loaded


class PluginHost:
    """提供给插件的受控宿主上下文。"""

    def __init__(
        self,
        infrastructure: "BotInfrastructure",
        services_getter,
        *,
        web_app: "FastAPI | None" = None,
    ):
        self._infrastructure = infrastructure
        self._services_getter = services_getter
        self._web_app: FastAPI | None = web_app

    def bind_web_app(self, web_app: "FastAPI | None") -> None:
        """绑定插件路由与导航挂载的目标 FastAPI 应用实例。"""
        self._web_app = web_app

    @property
    def sender(self) -> SenderGateway:
        return self._infrastructure.sender

    @property
    def music(self) -> MusicGateway:
        return self._infrastructure.music

    @property
    def services(self):
        return self._services_getter()

    def register_web(
        self, router: "APIRouter", *, admin_nav: "AdminNavItem | None" = None
    ) -> Callable[[], None]:
        """在绑定的 Web 应用实例注册插件路由与导航，返回注销函数。"""
        from web.plugin_routes import register_web

        target_app = self._web_app
        if target_app is None:
            from web.runtime import current_runtime

            target_app = getattr(current_runtime(), "app", None)
        if target_app is None:
            from web.player import app as default_app

            target_app = default_app

        return register_web(target_app, router, admin_nav=admin_nav)

    def register_capability(self, name: str, provider: object) -> Callable[[], None]:
        """向运行时注册插件可选能力，卸载时调用返回函数注销。"""
        return self._infrastructure.plugins.register_capability(name, provider)


@dataclass(frozen=True)
class BotInfrastructure:
    """命令处理链路使用的外部依赖集合。"""

    sender: SenderGateway
    music: MusicGateway
    plugins: PluginRuntime


def build_bot_infrastructure(sender: SenderGateway, voice_client=None, supervisor=None) -> BotInfrastructure:
    """构建命令处理链路需要的基础设施对象。"""
    return BotInfrastructure(
        sender=sender,
        music=MusicGateway(sender, voice_client=voice_client, supervisor=supervisor),
        plugins=PluginRuntime(),
    )
