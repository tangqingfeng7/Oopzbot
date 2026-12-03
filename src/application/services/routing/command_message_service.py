import math
import time
from collections.abc import Callable
from dataclasses import dataclass

from application.services.runtime import CommandRuntimeView
from domain.routing.command_registry import requires_global_admin
from infrastructure.config.constants import Msg
from infrastructure.config.logger import get_logger

logger = get_logger("CommandMessageService")


@dataclass(frozen=True)
class MessageContext:
    raw: dict
    content: str
    channel: str
    area: str
    user: str
    message_id: str
    timestamp: str

    @classmethod
    def from_message(cls, msg_data: dict) -> "MessageContext":
        return cls(
            raw=msg_data,
            content=(msg_data.get("content") or "").strip(),
            channel=msg_data.get("channel") or "",
            area=msg_data.get("area") or "",
            user=msg_data.get("person") or "",
            message_id=msg_data.get("messageId") or "",
            timestamp=msg_data.get("timestamp") or "",
        )

    def is_slash_command(self) -> bool:
        return self.content.startswith("/")

    def is_mention_command(self, bot_mention: str) -> bool:
        return bool(bot_mention and bot_mention in self.content)

    def is_command(self, bot_mention: str) -> bool:
        return self.is_mention_command(bot_mention) or self.is_slash_command()

    def mention_text(self, bot_mention: str) -> str:
        if not self.is_mention_command(bot_mention):
            return ""
        return self.content.replace(bot_mention, "").strip()

    def requires_global_admin(self, bot_mention: str) -> bool:
        text = self.mention_text(bot_mention) if self.is_mention_command(bot_mention) else self.content
        return requires_global_admin(text)


class CommandMessageService:
    # 冷却记录超过这个数量时顺手清掉已过期的，防止长期运行越积越多。
    _COOLDOWN_PRUNE_THRESHOLD = 1024

    def __init__(self, runtime: CommandRuntimeView, *, clock: Callable[[], float] = time.monotonic):
        self._runtime = runtime
        self._sender = runtime.sender
        self._clock = clock
        # (域, 用户) -> (上次放行的时间, 本轮是否已提醒过)
        self._cooldowns: dict[tuple[str, str], tuple[float, bool]] = {}

    def build_context(self, msg_data: dict) -> MessageContext:
        return MessageContext.from_message(msg_data)

    def remember_message(self, ctx: MessageContext) -> None:
        if not ctx.message_id:
            return

        self._runtime.recent_messages.append(
            {
                "messageId": str(ctx.message_id),
                "channel": ctx.channel,
                "area": ctx.area,
                # 保留短预览就够用了，也能避免缓存膨胀。
                "content": ctx.content[:50],
                "user": ctx.user,
                "timestamp": ctx.timestamp,
            }
        )

    async def reject_unauthorized_command(self, ctx: MessageContext) -> bool:
        if not ctx.is_command(self._runtime.bot_mention):
            return False

        global_only = ctx.requires_global_admin(self._runtime.bot_mention)
        if (
            self._runtime.services.routing.access.is_admin(ctx.user, "" if global_only else ctx.area)
            or self._runtime.services.routing.access.is_public_command(ctx.content, ctx.area)
        ):
            return False

        logger.info("Non-admin user %s attempted command: %s", ctx.user, ctx.content[:40])
        await self._sender.send_message(
            f"{Msg.ERR} 无权限，仅{'全局' if global_only else ''}管理员可使用该指令",
            channel=ctx.channel,
            area=ctx.area,
        )
        return True

    @staticmethod
    def _cooldown_settings() -> tuple[bool, float, bool]:
        from infrastructure.config.settings import COMMAND_COOLDOWN_CONFIG

        enabled = bool(COMMAND_COOLDOWN_CONFIG.get("enabled", False))
        try:
            seconds = float(COMMAND_COOLDOWN_CONFIG.get("default_seconds", 0) or 0)
        except (TypeError, ValueError):
            seconds = 0.0
        exempt_admins = bool(COMMAND_COOLDOWN_CONFIG.get("exempt_admins", True))
        return enabled, seconds, exempt_admins

    def _prune_cooldowns(self, now: float, seconds: float) -> None:
        if len(self._cooldowns) < self._COOLDOWN_PRUNE_THRESHOLD:
            return
        self._cooldowns = {
            key: value for key, value in self._cooldowns.items() if now - value[0] < seconds
        }

    async def reject_cooldown(self, ctx: MessageContext) -> bool:
        """命令冷却：同一用户在同一个域里冷却期内再发命令就拦下，只提醒一次。"""
        bot_mention = self._runtime.bot_mention
        if not ctx.is_command(bot_mention):
            return False
        if ctx.is_mention_command(bot_mention) and not ctx.mention_text(bot_mention):
            return False
        enabled, seconds, exempt_admins = self._cooldown_settings()
        if not enabled or seconds <= 0:
            return False
        admin_area = "" if ctx.requires_global_admin(bot_mention) else ctx.area
        if exempt_admins and self._runtime.services.routing.access.is_admin(ctx.user, admin_area):
            return False

        now = self._clock()
        key = (ctx.area, ctx.user)
        last = self._cooldowns.get(key)
        if last is None or now - last[0] >= seconds:
            self._prune_cooldowns(now, seconds)
            self._cooldowns[key] = (now, False)
            return False

        started_at, warned = last
        if not warned:
            self._cooldowns[key] = (started_at, True)
            remaining = max(1, math.ceil(seconds - (now - started_at)))
            await self._sender.send_message(
                f"{Msg.ERR} 操作太快了，请 {remaining} 秒后再试",
                channel=ctx.channel,
                area=ctx.area,
            )
        logger.info("用户 %s 命令冷却中，已忽略: %s", ctx.user, ctx.content[:40])
        return True
