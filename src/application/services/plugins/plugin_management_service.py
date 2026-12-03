import asyncio

from application.services.runtime import CommandRuntimeView, plugins_of, sender_of
from domain.plugins.base import normalize_plugin_name
from infrastructure.config.constants import Msg

from .plugin_capability_formatter import format_plugin_status_lines
from .plugin_operation_formatter import format_plugin_operation_message


class PluginManagementService:
    """处理插件列表、启停加载与云端插件市场操作。"""

    def __init__(self, runtime: CommandRuntimeView):
        self._runtime = runtime
        self._sender = sender_of(runtime)
        self._plugins = plugins_of(runtime)

    @staticmethod
    def normalize_plugin_name(raw_name: str) -> str | None:
        """规范化插件名，仅允许字母数字下划线。"""
        return normalize_plugin_name(raw_name)

    async def show_plugin_list(self, channel: str, area: str) -> None:
        """展示插件状态：已加载与可加载列表。"""
        loaded = self._plugins.list_descriptors()
        discovered = self._plugins.discover()
        market = getattr(self._plugins, "market", None)
        installed_map = await asyncio.to_thread(market.list_installed) if market is not None else {}

        loaded_names = {item.name for item in loaded}
        available = [name for name in discovered if name not in loaded_names]

        lines = [
            "插件状态",
            "---",
            f"已加载: {len(loaded)}",
            f"可加载: {len(available)}",
            f"**插件** (已加载 {len(loaded)}, 可加载 {len(available)})",
        ]
        if loaded:
            for item in loaded:
                item_lines = format_plugin_status_lines(item)
                disk = installed_map.get(item.name)
                if disk and item_lines:
                    origin_tag = "云端" if disk.get("origin") == "market" else "本地"
                    item_lines[0] = f"{item_lines[0]} [{origin_tag}]"
                lines.extend(item_lines)
        else:
            lines.append("  （无）")

        if available:
            rendered = []
            for name in available:
                disk = installed_map.get(name)
                tag = "[云端]" if disk and disk.get("origin") == "market" else "[本地]"
                rendered.append(f"{name}{tag}" if disk else name)
            lines.append(f"  可加载: {', '.join(rendered)}")

        lines.append("")
        lines.append("用法:")
        lines.append("  /loadplugin <名>  /unloadplugin <名>  /reloadplugin <名>")
        lines.append("  /pluginmarket [关键词]  /installplugin <名>  /updateplugin <名|all>  /removeplugin <名>")
        await self._sender.send_message("\n".join(lines), channel=channel, area=area)

    async def load(self, raw_name: str, channel: str, area: str) -> None:
        """动态加载插件。"""
        name = self.normalize_plugin_name(raw_name)
        if not name:
            await self._sender.send_message(
                f"{Msg.ERR} 插件名不合法，仅支持字母/数字/下划线",
                channel=channel,
                area=area,
            )
            return
        result = await self._plugins.load(name, handler=self._runtime.plugin_host)
        await self._sender.send_message(
            format_plugin_operation_message(result),
            channel=channel,
            area=area,
        )

    async def unload(self, raw_name: str, channel: str, area: str) -> None:
        """动态卸载插件。"""
        name = self.normalize_plugin_name(raw_name)
        if not name:
            await self._sender.send_message(
                f"{Msg.ERR} 插件名不合法，仅支持字母/数字/下划线",
                channel=channel,
                area=area,
            )
            return
        result = await self._plugins.unload(name, handler=self._runtime.plugin_host)
        await self._sender.send_message(
            format_plugin_operation_message(result),
            channel=channel,
            area=area,
        )

    async def reload_config(self, raw_name: str, channel: str, area: str) -> None:
        """热重载插件配置（不重载代码）。"""
        name = self.normalize_plugin_name(raw_name)
        if not name:
            await self._sender.send_message(
                f"{Msg.ERR} 插件名不合法，仅支持字母/数字/下划线",
                channel=channel,
                area=area,
            )
            return
        result = await self._plugins.reload_config(name, handler=self._runtime.plugin_host)
        await self._sender.send_message(
            format_plugin_operation_message(result),
            channel=channel,
            area=area,
        )

    async def show_market(self, keyword: str, channel: str, area: str) -> None:
        """查看云端插件市场列表（支持关键词过滤）。"""
        market = getattr(self._plugins, "market", None)
        if market is None:
            await self._sender.send_message(
                f"{Msg.ERR} 插件市场服务未初始化",
                channel=channel,
                area=area,
            )
            return
        try:
            catalog = await market.fetch_catalog(keyword=(keyword or "").strip(), runtime=self._plugins)
        except Exception as exc:
            await self._sender.send_message(
                f"{Msg.ERR} 拉取插件市场失败: {exc}",
                channel=channel,
                area=area,
            )
            return

        plugins = catalog.get("plugins") or []
        source_errors = catalog.get("source_errors") or []
        lines = [
            f"**云端插件市场**（共 {len(plugins)} 项）"
            + (f" · 搜索: {keyword.strip()}" if (keyword or "").strip() else ""),
            "---",
        ]
        if not plugins:
            lines.append("  （暂无匹配的云端插件）")
        else:
            for item in plugins[:20]:
                badges: list[str] = []
                if item.get("update_available"):
                    badges.append(f"可升级 {item.get('installed_version')}->{item.get('version')}")
                elif item.get("installed"):
                    badges.append("已安装")
                if not item.get("compatible", True):
                    badges.append("不兼容")
                badge_text = f" [{' | '.join(badges)}]" if badges else ""
                desc = item.get("description") or "无简介"
                lines.append(f"  {item['id']} v{item['version']}{badge_text} — {desc}")
            if len(plugins) > 20:
                lines.append(f"  ... 共 {len(plugins)} 个插件，可加关键词缩小范围或在管理后台查看")

        if source_errors:
            err_names = ", ".join(f"{e['source_id']}({e['error']})" for e in source_errors[:3])
            lines.append(f"{Msg.WARN} 部分仓库源拉取失败: {err_names}")

        lines.append("")
        lines.append("用法: /installplugin <名> [源]  |  /updateplugin <名|all>  |  /removeplugin <名>")
        await self._sender.send_message("\n".join(lines), channel=channel, area=area)

    async def install(self, raw_arg: str, channel: str, area: str) -> None:
        """从云端仓库安装插件：支持 `<名> [源id]`。"""
        market = getattr(self._plugins, "market", None)
        if market is None:
            await self._sender.send_message(f"{Msg.ERR} 插件市场服务未初始化", channel=channel, area=area)
            return
        parts = (raw_arg or "").strip().split()
        if not parts:
            await self._sender.send_message("用法: /installplugin <插件名> [源ID]", channel=channel, area=area)
            return
        name = self.normalize_plugin_name(parts[0])
        if not name:
            await self._sender.send_message(
                f"{Msg.ERR} 插件名不合法，仅支持字母/数字/下划线",
                channel=channel,
                area=area,
            )
            return
        source_id = parts[1] if len(parts) > 1 else None
        result = await market.install(
            name,
            source_id=source_id,
            runtime=self._plugins,
            handler=self._runtime.plugin_host,
        )
        prefix = Msg.OK if result.ok else Msg.ERR
        await self._sender.send_message(f"{prefix} {result.message}", channel=channel, area=area)

    async def update(self, raw_arg: str, channel: str, area: str) -> None:
        """升级云端插件：支持 `<名>` 或 `all`。"""
        market = getattr(self._plugins, "market", None)
        if market is None:
            await self._sender.send_message(f"{Msg.ERR} 插件市场服务未初始化", channel=channel, area=area)
            return
        target = (raw_arg or "").strip()
        if not target:
            await self._sender.send_message("用法: /updateplugin <插件名|all>", channel=channel, area=area)
            return
        if target.lower() in {"all", "全部"}:
            summary = await market.update_all(runtime=self._plugins, handler=self._runtime.plugin_host)
            checked = summary["checked"]
            if summary["ok"] and not summary["results"]:
                text = f"已检查 {checked} 个云端插件，均已是最新版本" if checked else "当前没有已安装的云端插件"
                await self._sender.send_message(f"{Msg.OK} {text}", channel=channel, area=area)
                return
            lines = [
                f"{Msg.OK if summary['ok'] else Msg.WARN} 已检查 {checked} 个云端插件，"
                f"可更新 {summary['updatable']}，已升级 {summary['updated']}，失败 {summary['failed']}"
            ]
            for source in summary["source_errors"]:
                lines.append(f"  {Msg.WARN} 仓库 {source['source_id']} 获取失败（{source['error']}）")
            for item in summary.get("results", []):
                tag = Msg.OK if item.get("ok") else Msg.ERR
                lines.append(f"  {tag} {item.get('message', '')}")
            await self._sender.send_message("\n".join(lines), channel=channel, area=area)
            return

        name = self.normalize_plugin_name(target.split()[0])
        if not name:
            await self._sender.send_message(
                f"{Msg.ERR} 插件名不合法，仅支持字母/数字/下划线",
                channel=channel,
                area=area,
            )
            return
        result = await market.update(
            name,
            runtime=self._plugins,
            handler=self._runtime.plugin_host,
        )
        prefix = Msg.OK if result.ok else Msg.ERR
        await self._sender.send_message(f"{prefix} {result.message}", channel=channel, area=area)

    async def remove(self, raw_arg: str, channel: str, area: str) -> None:
        """删除已安装插件：默认保留配置文件，加 `--purge` 一并清理。"""
        market = getattr(self._plugins, "market", None)
        if market is None:
            await self._sender.send_message(f"{Msg.ERR} 插件市场服务未初始化", channel=channel, area=area)
            return
        parts = (raw_arg or "").strip().split()
        if not parts:
            await self._sender.send_message("用法: /removeplugin <插件名> [--purge]", channel=channel, area=area)
            return
        name = self.normalize_plugin_name(parts[0])
        if not name:
            await self._sender.send_message(
                f"{Msg.ERR} 插件名不合法，仅支持字母/数字/下划线",
                channel=channel,
                area=area,
            )
            return
        purge = any(tok.lower() in {"--purge", "-p", "purge"} for tok in parts[1:])
        result = await market.remove(
            name,
            runtime=self._plugins,
            handler=self._runtime.plugin_host,
            purge_config=purge,
        )
        prefix = Msg.OK if result.ok else Msg.ERR
        await self._sender.send_message(f"{prefix} {result.message}", channel=channel, area=area)
