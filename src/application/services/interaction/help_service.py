from application.services.plugins.plugin_capability_formatter import format_plugin_command_summary
from application.services.runtime import CommandRuntimeView, plugins_of, sender_of
from domain.plugins.base import PluginHelpTopic

from .help_catalog import (
    HELP_TOPICS,
    HelpTopic,
    merge_help_topics,
    overview_lines,
    resolve_help_topic,
    suggest_command_usages,
    suggest_help_topics,
)


class HelpService:
    """负责组织和发送帮助说明。"""

    def __init__(self, runtime: CommandRuntimeView):
        self._runtime = runtime
        self._sender = sender_of(runtime)
        self._plugins = plugins_of(runtime)

    def _plugin_help_topics(self, area: str) -> list[PluginHelpTopic]:
        lister = getattr(self._plugins, "list_help_topics", None)
        if not callable(lister):
            return []
        raw = lister(area=area)
        if not isinstance(raw, (list, tuple)):
            return []
        return [item for item in raw if isinstance(item, PluginHelpTopic)]

    def _merged_catalog(self, area: str = "") -> tuple[dict[str, HelpTopic], frozenset[str], list[PluginHelpTopic]]:
        plugin_topics = self._plugin_help_topics(area)
        topics, _order, admin_only = merge_help_topics(plugin_topics)
        return topics, admin_only, plugin_topics

    def resolve_topic(self, raw_topic: str) -> str | None:
        topics, _, _ = self._merged_catalog()
        return resolve_help_topic(raw_topic, topics=topics)

    def suggest_topics(self, raw_topic: str, limit: int = 3) -> list[str]:
        topics, _, _ = self._merged_catalog()
        return suggest_help_topics(raw_topic, limit=limit, topics=topics)

    def suggest_commands(self, raw_text: str, limit: int = 3, *, area: str = "") -> list[str]:
        suggestions = suggest_command_usages(raw_text, limit=limit)
        for item in self._plugins.list_command_descriptors(area=area):
            if len(suggestions) >= limit:
                break
            if item.capabilities.mention_prefixes:
                mention = item.capabilities.mention_prefixes[0]
                candidate = f"@bot {mention}"
                if candidate not in suggestions:
                    suggestions.append(candidate)
            elif item.capabilities.slash_commands:
                slash = item.capabilities.slash_commands[0]
                if slash not in suggestions:
                    suggestions.append(slash)
        return suggestions[:limit]

    def _overview_lines(
        self,
        is_admin: bool,
        plugin_topics: list[PluginHelpTopic] | None = None,
    ) -> list[str]:
        role_label = "管理员" if is_admin else "普通用户"
        overview = HELP_TOPICS["overview"]
        topic_lines = overview_lines(is_admin, plugin_topics=plugin_topics or ())
        lines = [
            f"**Oopz Bot 帮助** [{role_label}]",
            "",
            f"**{overview.title}**",
            overview.description,
            *topic_lines,
        ]

        if is_admin:
            lines += [
                "",
                "**管理操作**",
                "@bot 禁言<用户> [分钟]  禁言  |  @bot 解禁<用户>  解除  |  @bot 禁麦  @bot 解麦",
                "@bot 撤回<消息ID>  撤回最后/撤回N条  |  /recall <ID|last|数量>",
                "@bot 自动撤回  查看/开 [秒]/关  |  /autorecall",
                "@bot 清理历史  清理历史日志  |  /clear history",
                "",
                "**插件扩展**",
                "@bot 插件列表  @bot 插件市场 [关键词]  |  @bot 安装插件 <名>  @bot 更新插件 <名|all>",
                "/plugins  /pluginmarket  /installplugin <名>  /loadplugin <名>  /unloadplugin <名>",
            ]
        return lines

    def _topic_lines(
        self,
        topic_key: str,
        is_admin: bool,
        topics: dict[str, HelpTopic],
    ) -> list[str]:
        topic = topics[topic_key]
        lines = [
            f"**帮助 - {topic.title}**",
            topic.description,
            "",
            *topic.lines,
        ]
        if topic_key == "admin" and not is_admin:
            lines += [
                "",
                "提示: 管理类命令通常仅管理员可用",
            ]
        return lines

    async def show_help(self, channel: str, area: str, user: str = "", topic: str = "") -> None:
        """发送当前用户可见的帮助命令列表。"""
        is_admin = self._runtime.services.routing.access.is_admin(user, area)
        plugin_caps = self._plugins.list_command_descriptors(public_only=not is_admin, area=area)
        topics, admin_only_topics, plugin_topics = self._merged_catalog(area)

        topic_key = resolve_help_topic(topic, topics=topics)
        if topic and not topic_key:
            suggested = suggest_help_topics(topic, topics=topics)
            lines = [
                f"未找到帮助主题: {topic}",
                "可用示例: 帮助 音乐 / 帮助 管理 / 帮助 插件",
            ]
            if suggested:
                lines.append(f"你是不是想看: {', '.join(suggested)}")
        elif topic_key and topic_key != "overview" and not is_admin and topic_key in admin_only_topics:
            lines = [f"帮助主题「{topics[topic_key].title}」仅管理员可查看"]
        elif topic_key and topic_key != "overview":
            lines = self._topic_lines(topic_key, is_admin, topics)
        else:
            lines = self._overview_lines(is_admin, plugin_topics)

        lines += [
            "",
            "**个人信息**",
            "@bot 个人信息  个人基本信息  |  @bot 我的资料  自身详细资料",
            "/me  |  /myinfo",
        ]

        if plugin_caps:
            lines += ["", "**已加载扩展命令**"]
            for item in plugin_caps:
                summary = format_plugin_command_summary(item, empty_text="（无）")
                lines.append(f"{item.name}: {summary}")

        lines += [
            "",
            "提示: 可用 `帮助 <主题>` 继续查看分层帮助",
        ]

        await self._sender.send_message(
            "\n".join(lines),
            channel=channel,
            area=area,
        )


class ChatInteractionService:
    """负责未知命令提示。"""

    def __init__(self, runtime: CommandRuntimeView):
        self._sender = sender_of(runtime)

    async def send_unknown_mention_command(
        self,
        text: str,
        channel: str,
        area: str,
        suggestions: list[str] | None = None,
    ) -> None:
        """发送未知 @bot 命令提示。"""
        lines = [f"未识别的命令: {text}", "输入 @bot 帮助 查看分类帮助"]
        if suggestions:
            lines.append("你是不是想用:")
            for item in suggestions:
                lines.append(f"  {item}")
        await self._sender.send_message("\n".join(lines), channel=channel, area=area)

    async def send_unknown_command(
        self,
        command: str,
        channel: str,
        area: str,
        suggestions: list[str] | None = None,
    ) -> None:
        """发送未知斜杠命令提示。"""
        lines = [f"未知命令: {command}", "输入 /help 查看帮助"]
        if suggestions:
            lines.append("你是不是想用:")
            for item in suggestions:
                lines.append(f"  {item}")
        await self._sender.send_message("\n".join(lines), channel=channel, area=area)
