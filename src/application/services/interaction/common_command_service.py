from application.services.runtime import CommandRuntimeView, music_of, sender_of
from infrastructure.config.constants import Msg
from infrastructure.oopz.name_resolver import get_resolver
from infrastructure.oopz.playing_state import (
    GAME_ICON_PRESETS,
    KNOWN_MUSIC_APPS,
    resolve_game_icon,
    resolve_game_id_token,
    split_text_and_icon_suffix,
)


class CommonCommandService:
    """处理语音频道查看和进入。"""

    def __init__(self, runtime: CommandRuntimeView):
        self._sender = sender_of(runtime)
        self._music = music_of(runtime)

    async def show_voice_channels(self, channel: str, area: str) -> None:
        """查看各语音频道的在线成员。"""
        resolver = get_resolver()

        try:
            channel_members = (await self._sender.bot.channels.get_voice_channel_members(area)).channel_members
        except Exception as exc:
            await self._sender.send_message(f"查询语音频道成员失败: {exc}", channel=channel, area=area)
            return
        if not channel_members:
            await self._sender.send_message("当前没有语音频道在线成员", channel=channel, area=area)
            return

        area_name = resolver.area(area)
        lines = [f"{area_name} - 语音频道在线", "---"]

        total_online = 0
        for channel_id, members in channel_members.items():
            if not members:
                continue
            channel_name = resolver.channel(channel_id)
            lines.append(f"{channel_name} ({len(members)}人):")
            for member in members:
                name = resolver.user(member.uid)
                suffix = " [Bot]" if member.is_bot else ""
                lines.append(f"  - {name}{suffix}")
            total_online += len(members)

        if total_online == 0:
            await self._sender.send_message("当前没有语音频道在线成员", channel=channel, area=area)
            return

        lines.insert(1, f"共 {total_online} 人在线")
        await self._sender.send_message("\n".join(lines), channel=channel, area=area)

    async def enter_channel(self, channel_id: str, channel: str, area: str) -> None:
        """进入指定频道。"""
        resolver = get_resolver()
        channel_name = resolver.channel(channel_id)
        data = await self._music.enter_voice_channel(channel_id, area)
        if "error" in data:
            await self._sender.send_message(f"进入频道失败: {data['error']}", channel=channel, area=area)
            return

        lines = [f"已进入频道: {channel_name}", "---"]

        for label, key in [
            ("语音质量", "voiceQuality"),
            ("语音延迟", "voiceDelay"),
            ("角色排序", "roleSort"),
        ]:
            value = data.get(key)
            if value is not None:
                lines.append(f"  {label}: {value}")

        text_mute = data.get("disableTextTo", 0)
        voice_mute = data.get("disableVoiceTo", 0)
        if text_mute and text_mute > 0:
            lines.append("  文字禁言: 是")
        if voice_mute and voice_mute > 0:
            lines.append("  语音禁言: 是")

        await self._sender.send_message("\n".join(lines), channel=channel, area=area)

    async def configure_playing_state(self, raw: str, channel: str, area: str) -> None:
        """查看或设置 Bot 自身的 Oopz「当前动态」。"""
        manager = getattr(self._sender, "playing_state", None)
        if manager is None:
            await self._sender.send_message(f"{Msg.ERR} 当前运行环境未启用动态管理服务", channel=channel, area=area)
            return

        text = (raw or "").strip()
        if not text:
            snap = manager.snapshot()
            conf = snap["config"]
            default_desc = "未设置"
            if conf["default_display"] == "GAME" and conf["default_text"]:
                gid = int(conf.get("default_game_id") or 0)
                if gid > 0:
                    preset = resolve_game_icon(gid)
                    icon_label = f"{preset.name} #{gid}" if preset else f"#{gid}"
                    default_desc = f"正在玩 {conf['default_text']} [图标: {icon_label}]"
                else:
                    default_desc = f"正在玩 {conf['default_text']}"
            elif conf["default_display"] == "MUSIC":
                default_desc = (
                    f"正在听 {conf['default_text']}（{conf['default_music_app']}）"
                    if conf["default_text"]
                    else f"正在听歌中（{conf['default_music_app']}）"
                )
            lines = [
                "Bot 当前动态",
                "---",
                snap["sync_summary"],
                f"动态总开关: {'开启' if conf['enabled'] else '关闭'}",
                f"放歌自动同步: {'开启' if conf['sync_music'] else '关闭'}",
                f"空闲默认动态: {default_desc}",
                f"默认音乐软件: {conf['default_music_app']}",
                "---",
                "用法:",
                "  /status <文案> [#图标]       设为「正在玩 <文案>」，可选 #游戏名 或 #ID 借用官方图标",
                "  /status icon <游戏名|ID|0>   单独切换借用的官方游戏图标（0 清空）",
                "  /status icons                查看内置官方游戏图标列表",
                "  /status music <歌名>         设为「正在听 <歌名>」",
                "  /status music <软件>|<歌名>  自定义音乐软件与歌名",
                "  /status clear                清空当前动态",
                "  /status on / off             开启或关闭动态显示",
                "  /status sync on / off        开启或关闭放歌联动",
            ]
            await self._sender.send_message("\n".join(lines), channel=channel, area=area)
            return

        parts = text.split(None, 1)
        head = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if head in {"icons", "图标列表", "游戏图标"}:
            keyword = rest.lower()
            matched = [
                preset
                for preset in GAME_ICON_PRESETS
                if not keyword
                or keyword in preset.name.lower()
                or keyword == str(preset.game_id)
                or any(keyword in alias.lower() for alias in preset.aliases)
            ]
            if not matched:
                await self._sender.send_message(
                    f"未找到包含「{rest}」的内置游戏图标，可直接在后台或 data/game_icons.json 查看全部 {len(GAME_ICON_PRESETS)} 个图标。",
                    channel=channel,
                    area=area,
                )
                return
            limit = 40
            shown = matched[:limit]
            title = (
                f"匹配「{rest}」的游戏图标（共 {len(matched)} 个）:"
                if keyword
                else f"热门官方游戏图标（展示前 {len(shown)} / 共 {len(GAME_ICON_PRESETS)} 个，发 /status icons 关键词 可搜索）:"
            )
            lines = [title, "---"]
            for preset in shown:
                lines.append(f"  #{preset.game_id} {preset.name}")
            if len(matched) > limit:
                lines.append(f"  ... 还有 {len(matched) - limit} 个，请加关键词筛选或在后台查看")
            lines.append("---")
            lines.append("示例: /status 24小时点歌中 #原神 或 /status 摸鱼中 #36669")
            await self._sender.send_message("\n".join(lines), channel=channel, area=area)
            return

        patch: dict[str, object]
        prefer_over_song = False
        action_label = ""

        if head in {"clear", "reset", "none", "清空", "清除"}:
            patch = {"default_display": "", "default_text": "", "default_game_id": 0}
            prefer_over_song = True
            action_label = "已清空默认动态"
        elif head in {"on", "enable", "开启", "打开"}:
            patch = {"enabled": True}
            action_label = "已开启 Bot 当前动态"
        elif head in {"off", "disable", "关闭"}:
            patch = {"enabled": False}
            action_label = "已关闭 Bot 当前动态"
        elif head in {"sync", "联动", "同步"}:
            sub = rest.lower()
            if sub in {"on", "1", "true", "开", "开启"}:
                patch = {"sync_music": True}
                action_label = "已开启放歌自动同步动态"
            elif sub in {"off", "0", "false", "关", "关闭"}:
                patch = {"sync_music": False}
                action_label = "已关闭放歌自动同步动态"
            else:
                await self._sender.send_message("用法: /status sync on 或 /status sync off", channel=channel, area=area)
                return
        elif head in {"icon", "图标"}:
            if not rest:
                await self._sender.send_message("用法: /status icon <游戏名或ID|0>（可发 /status icons 查看列表）", channel=channel, area=area)
                return
            gid, err = resolve_game_id_token(rest)
            if err or gid is None:
                await self._sender.send_message(f"{Msg.ERR} {err}", channel=channel, area=area)
                return
            patch = {"default_game_id": gid}
            if gid > 0:
                conf = manager.read_config()
                if conf["default_display"] != "GAME" or not conf["default_text"]:
                    preset = resolve_game_icon(gid)
                    patch["enabled"] = True
                    patch["default_display"] = "GAME"
                    if not conf["default_text"]:
                        patch["default_text"] = preset.name if preset else f"游戏 #{gid}"
            prefer_over_song = True
            action_label = "已清除借用图标" if gid == 0 else f"已切换游戏图标为 #{gid}"
        elif head in {"game", "play", "玩", "游戏"}:
            if not rest:
                await self._sender.send_message("用法: /status game <自定义文案> [#游戏名或ID]", channel=channel, area=area)
                return
            clean_text, explicit_gid, err = split_text_and_icon_suffix(rest)
            if err:
                await self._sender.send_message(f"{Msg.ERR} {err}", channel=channel, area=area)
                return
            matched = resolve_game_icon(clean_text) if explicit_gid is None else None
            resolved_gid = explicit_gid if explicit_gid is not None else (matched.game_id if matched else 0)
            patch = {
                "enabled": True,
                "default_display": "GAME",
                "default_text": clean_text,
                "default_game_id": resolved_gid,
            }
            prefer_over_song = True
            action_label = "已更新自定义动态"
        elif head in {"music", "song", "listen", "听", "音乐", "听歌"}:
            patch = {"enabled": True, "default_display": "MUSIC"}
            if not rest:
                patch["default_text"] = ""
            elif "|" in rest or "\uFF5C" in rest:
                sep = "|" if "|" in rest else "\uFF5C"
                app_part, song_part = (seg.strip() for seg in rest.split(sep, 1))
                if app_part:
                    patch["default_music_app"] = app_part
                patch["default_text"] = song_part
            else:
                tokens = rest.split(None, 1)
                if tokens[0] in KNOWN_MUSIC_APPS:
                    patch["default_music_app"] = tokens[0]
                    patch["default_text"] = tokens[1].strip() if len(tokens) > 1 else ""
                else:
                    patch["default_text"] = rest
            prefer_over_song = True
            action_label = "已更新听歌动态"
        else:
            clean_text, explicit_gid, err = split_text_and_icon_suffix(text)
            if err:
                await self._sender.send_message(f"{Msg.ERR} {err}", channel=channel, area=area)
                return
            matched = resolve_game_icon(clean_text) if explicit_gid is None else None
            resolved_gid = explicit_gid if explicit_gid is not None else (matched.game_id if matched else 0)
            patch = {
                "enabled": True,
                "default_display": "GAME",
                "default_text": clean_text,
                "default_game_id": resolved_gid,
            }
            prefer_over_song = True
            action_label = "已更新自定义动态"

        _applied, errors = await manager.update_and_persist(
            patch,
            persist=True,
            prefer_over_song=prefer_over_song,
            force=True,
        )
        if errors:
            await self._sender.send_message(
                f"{Msg.ERR} 更新当前动态失败: {'；'.join(errors)}",
                channel=channel,
                area=area,
            )
            return
        snap = manager.snapshot()
        message = f"{Msg.OK} {action_label}" if snap["synced"] else "动态配置已保存"
        await self._sender.send_message(
            f"{message}\n{snap['sync_summary']}",
            channel=channel,
            area=area,
        )

