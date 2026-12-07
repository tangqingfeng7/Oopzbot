from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from domain.plugins.plugin_config import (
    PluginConfig,
    PluginConfigField,
    PluginConfigSpec,
    PluginConfigValidationError,
    parse_bool,
    parse_float,
    parse_int,
    parse_string_list,
    validate_hhmm,
    validate_http_url_list,
    validate_min,
    validate_range,
)

# 本模块是插件 SDK 的统一入口：插件只需从 ``domain.plugins.base`` 导入下列符号。
# 这里显式声明公共面，既固定对外契约，也表明 plugin_config 的再导出是有意为之。
__all__ = [
    "BotModule",
    "PluginCommandCapabilities",
    "PluginConfig",
    "PluginConfigField",
    "PluginConfigSpec",
    "PluginConfigValidationError",
    "PluginDescriptor",
    "PluginHelpTopic",
    "PluginMetadata",
    "parse_bool",
    "parse_float",
    "parse_int",
    "parse_string_list",
    "validate_hhmm",
    "validate_http_url_list",
    "validate_min",
    "validate_range",
]


@dataclass(frozen=True)
class PluginHelpTopic:
    """插件自声明的帮助主题，由帮助系统动态合并展示。"""

    key: str
    title: str
    description: str
    aliases: tuple[str, ...]
    lines: tuple[str, ...]
    menu_label: str = ""
    menu_blurb: str = ""
    admin_only: bool = False


@dataclass(frozen=True)
class PluginMetadata:
    """插件元数据。"""

    name: str
    description: str
    version: str = "1.0.0"
    author: str = ""


@dataclass(frozen=True)
class PluginCommandCapabilities:
    """插件命令能力声明。"""

    mention_prefixes: tuple[str, ...] = ()
    slash_commands: tuple[str, ...] = ()
    is_public_command: bool = True


@dataclass(frozen=True)
class PluginDescriptor:
    """插件标准描述对象。"""

    metadata: PluginMetadata
    capabilities: PluginCommandCapabilities
    builtin: bool = False

    @property
    def name(self) -> str:
        return self.metadata.name

    @property
    def description(self) -> str:
        return self.metadata.description

    @property
    def version(self) -> str:
        return self.metadata.version

    @property
    def author(self) -> str:
        return self.metadata.author

    @property
    def mention_prefixes(self) -> tuple[str, ...]:
        return self.capabilities.mention_prefixes

    @property
    def slash_commands(self) -> tuple[str, ...]:
        return self.capabilities.slash_commands

    @property
    def is_public_command(self) -> bool:
        return self.capabilities.is_public_command


class BotModule(ABC):
    """插件抽象基类。"""

    @property
    @abstractmethod
    def metadata(self) -> PluginMetadata:
        """返回插件元数据。"""

    @property
    def name(self) -> str:
        return self.metadata.name

    @property
    def command_capabilities(self) -> PluginCommandCapabilities:
        """返回插件命令能力声明。"""
        return PluginCommandCapabilities()

    @property
    def config_spec(self) -> PluginConfigSpec:
        """返回插件配置规范。"""
        return PluginConfigSpec.empty()

    def validate_config_update(self, config: PluginConfig) -> PluginConfig:
        """校验通过管理接口提交的新配置（默认与 config_spec.apply 一致）。"""
        return self.config_spec.apply(config)

    @property
    def private_modules(self) -> tuple[str, ...]:
        """返回插件私有模块列表，用于卸载时清理缓存。"""
        return ()

    @property
    def help_topics(self) -> tuple[PluginHelpTopic, ...]:
        """返回插件扩展的帮助主题，加载时自动纳入帮助菜单。"""
        return ()

    async def on_message_observed(
        self,
        channel: str,
        area: str,
        user: str,
        text: str,
        handler: Any,
    ) -> None:
        """非阻断消息旁路观察钩子（如消息统计），不影响命令路由。"""
        return None

    async def handle_mention(
        self,
        text: str,
        channel: str,
        area: str,
        user: str,
        handler: Any,
    ) -> bool:
        """处理 mention 指令，返回是否已处理。"""
        return False

    async def handle_slash(
        self,
        command: str,
        subcommand: str | None,
        arg: str | None,
        channel: str,
        area: str,
        user: str,
        handler: Any,
    ) -> bool:
        """处理 slash 命令，返回是否已处理。"""
        return False

    async def handle_message(
        self,
        text: str,
        channel: str,
        area: str,
        user: str,
        handler: Any,
    ) -> bool:
        """处理既不是 @bot 也不是 slash 的普通聊天消息，返回是否已处理。"""
        return False

    async def on_load(self, handler: Any, config: PluginConfig | None = None) -> None:
        """插件加载完成后调用。"""
        return None

    async def on_config_reload(self, handler: Any, config: PluginConfig) -> None:
        """配置热重载时调用。默认行为等同于 on_load，子类可覆盖以实现更精细的重载。"""
        await self.on_load(handler, config)

    async def on_unload(self) -> None:
        """插件卸载前调用。"""
        return None

    async def on_disable(self) -> None:
        """手动卸载前清理业务状态，失败时保留已加载的插件。"""
        return None


PLUGIN_NAME_PATTERN = re.compile(r"[A-Za-z0-9_]+")


def normalize_plugin_name(raw_name: str) -> str | None:
    name = (raw_name or "").strip()
    if not PLUGIN_NAME_PATTERN.fullmatch(name):
        return None
    return name
