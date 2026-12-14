from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from oopz_sdk.exceptions import OopzAuthError

from app.message_dispatcher import MessageDispatcher
from app.oopz_session import OopzSession
from app.runtime import env_flag
from app.task_supervisor import TaskSupervisor
from bot.area_invite_inbox import capture_private_area_invites
from bot.area_join_notifier import (
    AreaJoinNotifier,
    clear_area_channel_cache,
    make_onebot_member_change_callback,
    read_area_join_notify_spec,
    start_area_join_notifier,
)
from bot.command_handler import CommandHandler
from core.logger import get_logger
from music.audio_playback import AudioPlayback
from oopz.name_resolver import get_resolver
from oopz.sender_gateway import SenderGateway, SensitiveContentError
from storage.database import init_database

logger = get_logger("AppContext")



@dataclass(slots=True)
class AppContext:
    """保存单一事件循环中的长生命周期服务。"""

    sender: SenderGateway
    handler: CommandHandler
    client: OopzSession
    notifier_callback: Any | None = None
    voice: Any | None = None
    dispatcher: Any | None = None
    supervisor: Any | None = None
    member_change_callback: Any | None = None
    _notifier_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    async def reconcile_area_join_notifier(self) -> dict[str, Any]:
        """按当前 AREA_JOIN_NOTIFY 配置启停或重建域成员通知服务。"""
        async with self._notifier_lock:
            spec = read_area_join_notify_spec()
            existing = self.notifier_callback
            if spec is None:
                if existing is None:
                    return {"enabled": False, "running": False, "action": "unchanged"}
                self.notifier_callback = None
                await existing.stop(timeout=5.0)
                return {"enabled": False, "running": False, "action": "stopped"}

            if (
                existing is not None
                and getattr(existing, "is_running", False)
                and getattr(existing, "config_spec", None) == spec
            ):
                return {"enabled": True, "running": True, "action": "unchanged"}

            if existing is not None:
                self.notifier_callback = None
                await existing.stop(timeout=5.0)

            clear_area_channel_cache()
            callback = (
                self.member_change_callback
                if self.member_change_callback is not None
                else make_onebot_member_change_callback(self.sender)
            )
            self.member_change_callback = callback
            created = start_area_join_notifier(
                sender=self.sender,
                on_member_change=callback,
                supervisor=self.supervisor,
            )
            self.notifier_callback = created
            return {
                "enabled": True,
                "running": bool(created is not None and getattr(created, "is_running", False)),
                "action": "restarted" if existing is not None else "started",
            }


@dataclass(frozen=True, slots=True)
class StartupResources:
    database_ready: bool = True


class StartupResourceBuilder:
    async def build(self) -> StartupResources:
        await init_database()
        return StartupResources()


class AppContextBuilder:
    """在当前事件循环组装 SDK 会话、应用发送器和命令服务。"""

    async def build(self, supervisor: TaskSupervisor) -> AppContext:
        dispatcher = MessageDispatcher(workers=4, maxsize=512)
        dispatcher.start()

        # 回调在会话创建时传入，届时处理器与通知器尚未组装完成；闭包按引用
        # 读取下面的局部变量，因此启动期的事件会命中 None 分支而不是空指针。
        gateway: SenderGateway | None = None
        session: OopzSession | None = None
        handler: CommandHandler | None = None
        notifier: AreaJoinNotifier | None = None
        app_context: AppContext | None = None

        async def dispatch_chat(message: dict) -> None:
            current = handler
            if current is None:
                logger.warning("命令处理器尚未就绪，忽略一条启动期消息")
                return
            key = f"{message.get('area') or ''}:{message.get('channel') or ''}"
            enqueued = time.monotonic()

            async def handle() -> None:
                started = time.monotonic()
                try:
                    await current.handle_message(message)
                except SensitiveContentError:
                    logger.debug("回复被平台风控拦截，已忽略（发送层已记录）")
                finally:
                    ended = time.monotonic()
                    if ended - enqueued >= 1:
                        logger.debug(
                            "消息处理较慢 channel=%s 排队=%.2fs 处理=%.2fs",
                            message.get("channel"), started - enqueued, ended - started,
                        )

            dispatcher.submit(key, handle)

        async def dispatch_private_message(message: dict) -> None:
            current = gateway
            if current is None:
                logger.warning("SDK 网关尚未就绪，忽略一条启动期私信")
                return

            async def handle() -> None:
                await capture_private_area_invites(current, message)

            sender_id = str(message.get("person") or "")
            dispatcher.submit(f"__private_invite__:{sender_id}", handle)

        async def dispatch_other_event(event: int, data: dict) -> None:
            current = app_context.notifier_callback if app_context is not None else notifier
            if current is not None:
                dispatcher.submit("__other_events__", current, event, data)

        try:
            session = await OopzSession.create(
                on_chat_message=dispatch_chat,
                on_private_message=dispatch_private_message,
                on_other_event=dispatch_other_event,
            )
            gateway = session.sender
            voice_enabled = (
                not env_flag("BOT_DISABLE_VOICE")
                and bool(str(getattr(gateway.bot.config, "agora_app_id", "") or "").strip())
            )
            if voice_enabled:
                voice: AudioPlayback | None = AudioPlayback(
                    gateway.bot.voice,
                    proxy_value=gateway._proxy_value,
                    supervisor=supervisor,
                )
            else:
                voice = None
                logger.info("语音功能已禁用")
            session.voice = voice
            handler = CommandHandler(
                gateway,
                voice_client=voice,
                supervisor=supervisor,
            )
            if voice is not None:
                session.on_voice_disconnect = handler.infrastructure.music.invalidate_voice_session
            await get_resolver().bind_gateway(gateway)
            await handler.start()
            gateway.bind_auto_recall_scheduler(
                handler.services.safety.recall_scheduler
            )
            await session.start(supervisor)
            resolver = get_resolver()
            try:
                await gateway.bot.areas.populate_names(
                    set_area=resolver.set_area,
                    set_channel=resolver.set_channel,
                )
            except OopzAuthError:
                raise
            except Exception as exc:
                logger.warning("启动预热域和频道名称失败，将继续启动: %s", exc)

            member_change_callback = make_onebot_member_change_callback(gateway)
            notifier = start_area_join_notifier(
                sender=gateway,
                on_member_change=member_change_callback,
                supervisor=supervisor,
            )
            app_context = AppContext(
                sender=gateway,
                handler=handler,
                client=session,
                notifier_callback=notifier,
                voice=voice,
                dispatcher=dispatcher,
                supervisor=supervisor,
                member_change_callback=member_change_callback,
            )
            return app_context
        except BaseException:
            if handler is not None:
                await handler.infrastructure.plugins.stop(timeout=2.0)
            if session is not None:
                await session.stop()
            await dispatcher.stop(timeout=2.0)
            raise
