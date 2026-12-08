import asyncio
import os

from application.services.runtime import CommandRuntimeView, sender_of
from infrastructure.config.constants import Msg
from infrastructure.config.logger import LOG_FILE, get_logger
from infrastructure.config.settings import AUTO_RECALL_CONFIG
from infrastructure.storage.database import SongCache

logger = get_logger("RecallService")



class MessageLookupService:
    """负责从本地缓存和远程接口查询消息元数据。"""

    def __init__(self, runtime: CommandRuntimeView):
        self._runtime = runtime
        self._sender = sender_of(runtime)

    async def resolve_timestamp(self, message_id: str, channel: str, area: str) -> str | None:
        """从内存记录或远程 API 查找消息时间戳。"""
        for message in reversed(self._runtime.recent_messages):
            if message.get("messageId") == message_id and message.get("timestamp"):
                return message["timestamp"]

        for message in await self._sender.bot.messages.get_channel_messages(area, channel):
            if message.message_id == message_id:
                return message.timestamp or None
        return None


class RecallService:
    """处理消息撤回、自动撤回和历史清理。"""

    def __init__(self, runtime: CommandRuntimeView):
        self._runtime = runtime
        self._sender = sender_of(runtime)

    def _forget_recent_message(self, message_id: str) -> None:
        target = str(message_id or "").strip()
        if not target:
            return
        recent_messages = getattr(self._runtime, "recent_messages", None)
        if recent_messages is None:
            return
        remove_by_id = getattr(recent_messages, "remove_by_id", None)
        if callable(remove_by_id):
            remove_by_id(target)
            return
        if isinstance(recent_messages, list):
            recent_messages[:] = [
                message for message in recent_messages
                if str(message.get("messageId") or "") != target
            ]
            return
        if hasattr(recent_messages, "clear") and hasattr(recent_messages, "extend"):
            kept = [
                message for message in list(recent_messages)
                if str(message.get("messageId") or "") != target
            ]
            recent_messages.clear()
            recent_messages.extend(kept)

    @staticmethod
    def _timestamp_sort_key(message: dict) -> tuple[int, str]:
        raw = str(message.get("timestamp") or "").strip()
        return (int(raw), raw) if raw.isdigit() else (0, raw)

    _RECALL_HISTORY_BUFFER = 10

    async def _collect_channel_messages(
        self,
        channel: str,
        area: str,
        count: int,
        *,
        exclude_message_id: str = "",
        before_timestamp: str = "",
    ) -> list[dict] | None:
        """从服务端读取撤回命令之前的频道消息。"""
        excluded = str(exclude_message_id or "")
        cutoff_ts = str(before_timestamp or "").strip()
        fetch_count = count + (self._RECALL_HISTORY_BUFFER if (excluded or cutoff_ts) else 0)
        try:
            remote_messages = await self._sender.bot.messages.get_channel_messages(area, channel, fetch_count)
        except Exception as exc:
            await self._sender.send_message(f"{Msg.ERR} 查询历史消息失败: {exc}", channel=channel, area=area)
            return None

        ordered: list[dict] = []
        known_ids: set[str] = set()
        for remote in remote_messages:
            remote_id = str(remote.message_id)
            if not remote_id or remote_id in known_ids:
                continue
            known_ids.add(remote_id)
            ordered.append({
                "messageId": remote.message_id,
                "channel": remote.channel,
                "area": remote.area,
                "content": remote.content[:50],
                "timestamp": remote.timestamp,
            })

        # 服务端可能按时间倒序返回；先统一成从旧到新，确保同毫秒消息的先后顺序稳定。
        if len(ordered) >= 2 and self._timestamp_sort_key(ordered[0]) > self._timestamp_sort_key(ordered[-1]):
            ordered.reverse()
        ordered.sort(key=self._timestamp_sort_key)

        if excluded:
            cmd_index = next((idx for idx, item in enumerate(ordered) if str(item["messageId"]) == excluded), None)
            if cmd_index is not None:
                return ordered[:cmd_index]

        if cutoff_ts:
            cutoff_key = self._timestamp_sort_key({"timestamp": cutoff_ts})
            return [
                item for item in ordered
                if str(item["messageId"]) != excluded and self._timestamp_sort_key(item) <= cutoff_key
            ]

        if excluded:
            return [item for item in ordered if str(item["messageId"]) != excluded]
        return ordered

    async def recall_message(
        self,
        message_id: str | None,
        channel: str,
        area: str,
        *,
        exclude_message_id: str = "",
        before_timestamp: str = "",
    ) -> None:
        """撤回指定消息。"""
        content_preview = ""
        recent = None

        if not message_id or message_id.lower() in ("last", "最后", "最后一条", "上一条"):
            candidates = await self._collect_channel_messages(
                channel,
                area,
                1,
                exclude_message_id=exclude_message_id,
                before_timestamp=before_timestamp,
            )
            if candidates is None:
                return
            if candidates:
                recent = candidates[-1]

            if not recent:
                await self._sender.send_message(
                    f"{Msg.ERR} 在当前频道没有找到可撤回的消息\n请使用 /recall <消息ID> 或 @bot 撤回 <消息ID>",
                    channel=channel,
                    area=area,
                )
                return

            message_id = recent["messageId"]
            content_preview = recent.get("content", "")[:30]

        if not message_id:
            await self._sender.send_message(
                f"{Msg.ERR} 消息记录缺少有效的消息 ID",
                channel=channel,
                area=area,
            )
            return

        try:
            timestamp = (
                recent.get("timestamp")
                if recent and recent.get("timestamp")
                else await self._runtime.services.safety.message_lookup.resolve_timestamp(message_id, channel, area)
            )
            result = await self._sender.bot.messages.recall_message(message_id, channel=channel, timestamp=timestamp, area=area)
            if not result.ok:
                raise RuntimeError(result.message or "撤回被拒绝")
            self._forget_recent_message(message_id)
        except Exception as exc:
            error = str(exc)
            hint = ""
            if "record not found" in error.lower() or "服务异常" in error:
                hint = "\n提示: 该消息可能已撤回/过期，或消息 ID 无效（请用长按消息复制得到的完整 ID）。"
            mid_preview = (message_id[:24] + "...") if len(message_id) > 24 else message_id
            await self._sender.send_message(
                f"{Msg.ERR} 撤回失败: {error}\n消息ID: {mid_preview}{hint}",
                channel=channel,
                area=area,
            )
            return

        preview = f" ({content_preview}...)" if content_preview else ""
        await self._sender.send_message(
            f"{Msg.OK} 消息已撤回{preview}\n消息ID: {message_id[:20]}...",
            channel=channel,
            area=area,
        )

    async def recall_multiple(
        self,
        count: int,
        channel: str,
        area: str,
        *,
        exclude_message_id: str = "",
        before_timestamp: str = "",
    ) -> None:
        """批量撤回多条消息。"""
        if count <= 0:
            await self._sender.send_message(f"{Msg.ERR} 撤回数量必须大于 0", channel=channel, area=area)
            return

        if count > 100:
            await self._sender.send_message(f"{Msg.ERR} 最多只能一次撤回 100 条消息", channel=channel, area=area)
            return

        channel_messages = await self._collect_channel_messages(
            channel,
            area,
            count,
            exclude_message_id=exclude_message_id,
            before_timestamp=before_timestamp,
        )
        if channel_messages is None:
            return

        if not channel_messages:
            await self._sender.send_message(f"{Msg.ERR} 在当前频道没有找到可撤回的消息", channel=channel, area=area)
            return

        to_recall = channel_messages[-count:]
        success_count = 0
        fail_count = 0

        await self._sender.send_message(f"{Msg.SYNC} 正在撤回 {len(to_recall)} 条消息...", channel=channel, area=area)

        for message in reversed(to_recall):
            try:
                timestamp = message.get("timestamp") or await self._runtime.services.safety.message_lookup.resolve_timestamp(
                    message["messageId"], channel, area
                )
                result = await self._sender.bot.messages.recall_message(message["messageId"], channel=channel, timestamp=timestamp, area=area)
                if not result.ok:
                    raise RuntimeError(result.message or "撤回被拒绝")
            except Exception:
                fail_count += 1
            else:
                self._forget_recent_message(message["messageId"])
                success_count += 1
            await asyncio.sleep(0.3)

        result_message = f"{Msg.OK} 批量撤回完成:\n成功: {success_count} 条"
        if fail_count > 0:
            result_message += f"\n失败: {fail_count} 条"
        await self._sender.send_message(result_message, channel=channel, area=area)

    async def configure_auto_recall(self, arg: str, channel: str, area: str) -> None:
        """管理自动撤回功能。"""
        arg = arg.strip()

        if not arg:
            enabled = AUTO_RECALL_CONFIG.get("enabled", False)
            delay = AUTO_RECALL_CONFIG.get("delay", 30)
            status = "开启" if enabled else "关闭"
            await self._sender.send_message(
                f"自动撤回状态\n---\n"
                f"  状态: {status}\n"
                f"  延迟: {delay} 秒\n"
                f"---\n"
                f"用法:\n"
                f"  自动撤回 开 [秒数]  开启（可选设置延迟）\n"
                f"  自动撤回 关        关闭",
                channel=channel,
                area=area,
            )
            return

        lowered = arg.lower()
        if lowered in ("关", "关闭", "off"):
            AUTO_RECALL_CONFIG["enabled"] = False
            services = getattr(self._runtime, "services", None)
            safety = getattr(services, "safety", None)
            scheduler = getattr(safety, "recall_scheduler", None)
            canceller = getattr(scheduler, "cancel_all", None)
            if callable(canceller):
                result = canceller()
                if asyncio.iscoroutine(result):
                    await result
            await self._sender.send_message(f"{Msg.OK} 自动撤回已关闭", channel=channel, area=area)
            return

        for prefix in ("开启", "开", "on"):
            if not lowered.startswith(prefix):
                continue
            raw_rest = arg[len(prefix):]
            if prefix == "on" and raw_rest and not raw_rest[0].isspace():
                continue
            rest = raw_rest.strip()
            if rest:
                if not rest.isdigit() or int(rest) <= 0:
                    await self._sender.send_message(
                        f"{Msg.ERR} 延迟秒数必须为大于 0 的整数",
                        channel=channel,
                        area=area,
                    )
                    return
                delay = int(rest)
                AUTO_RECALL_CONFIG["delay"] = delay
            else:
                try:
                    delay = int(AUTO_RECALL_CONFIG.get("delay", 30) or 0)
                except (TypeError, ValueError):
                    delay = 0
                if delay <= 0:
                    await self._sender.send_message(
                        f"{Msg.ERR} 当前延迟无效，请指定大于 0 的延迟秒数（例如: 自动撤回 开 30）",
                        channel=channel,
                        area=area,
                    )
                    return
            AUTO_RECALL_CONFIG["enabled"] = True
            await self._sender.send_message(f"{Msg.OK} 自动撤回已开启，延迟 {delay} 秒", channel=channel, area=area)
            return

        if arg.isdigit():
            seconds = int(arg)
            if seconds <= 0:
                await self._sender.send_message(f"{Msg.ERR} 延迟秒数必须大于 0", channel=channel, area=area)
                return
            AUTO_RECALL_CONFIG["delay"] = seconds
            await self._sender.send_message(f"{Msg.OK} 自动撤回延迟已设为 {seconds} 秒", channel=channel, area=area)
            return

        await self._sender.send_message(
            "用法: 自动撤回 开/关/秒数",
            channel=channel,
            area=area,
        )

    async def clear_history(self, channel: str, area: str) -> None:
        """清理播放历史记录和日志文件。"""
        results = []

        try:
            count = await SongCache.clear_play_history()
            results.append(f"{Msg.OK} 播放历史记录: 已删除 {count} 条")
        except Exception as exc:
            logger.error("清理播放历史记录失败: %s", exc)
            results.append(f"{Msg.ERR} 播放历史记录: 清理失败")

        try:
            log_count = await asyncio.to_thread(self._clear_log_file)
            if log_count is not None:
                results.append(f"{Msg.OK} 日志文件: 已清空 ({log_count} 行)")
            else:
                results.append(f"{Msg.INFO} 日志文件: 不存在")
        except Exception as exc:
            logger.error("清理日志文件失败: %s", exc)
            results.append(f"{Msg.ERR} 日志文件: 清理失败")

        message_count = self._runtime.recent_messages.clear()
        results.append(f"{Msg.OK} 消息历史记录: 已清空 ({message_count} 条)")

        message = "清理完成:\n" + "\n".join(results)
        await self._sender.send_message(message, channel=channel, area=area)

    @staticmethod
    def _clear_log_file() -> int | None:
        if not os.path.exists(LOG_FILE):
            return None
        import logging

        target_path = os.path.abspath(LOG_FILE)
        matched_handlers: list[logging.FileHandler] = []
        seen: set[int] = set()
        for logger_obj in (logging.getLogger(), logging.getLogger("oopz_sdk")):
            for handler in list(logger_obj.handlers):
                if id(handler) in seen or not isinstance(handler, logging.FileHandler):
                    continue
                if os.path.abspath(getattr(handler, "baseFilename", "")) == target_path:
                    seen.add(id(handler))
                    matched_handlers.append(handler)

        for handler in matched_handlers:
            handler.acquire()
        try:
            for handler in matched_handlers:
                handler.flush()
                if handler.stream is not None:
                    handler.stream.close()
                    handler.stream = None
            with open(LOG_FILE, encoding="utf-8", errors="replace") as file:
                count = sum(1 for _line in file)
            with open(LOG_FILE, "w", encoding="utf-8"):
                pass
            for handler in matched_handlers:
                handler.stream = handler._open()
            return count
        finally:
            for handler in reversed(matched_handlers):
                handler.release()
