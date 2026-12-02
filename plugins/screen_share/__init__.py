"""网页屏幕共享插件。"""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from domain.plugins.base import (
    BotModule,
    PluginCommandCapabilities,
    PluginHelpTopic,
    PluginMetadata,
)
from domain.plugins.plugin_config import (
    PluginConfigField,
    PluginConfigSpec,
    parse_bool,
    parse_int,
    validate_range,
)
from interfaces.web.plugin_routes import AdminNavItem
from plugins._shared.background import IntervalWorker
from plugins._shared.command_mixin import PluginCommandMixin

from . import admin, web
from .commands import ScreenShareCommandService
from .service import ScreenShareError, ScreenShareService, get_screen_share_service

_START = ("屏幕共享", "共享屏幕")
_STOP = ("停止屏幕共享", "结束屏幕共享")
_COMMANDS = _START + _STOP


def _parse_trimmed_str(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _parse_quality(value: Any) -> str:
    return str(value or "1080p").strip().lower()


def _validate_max_len(limit: int) -> Callable[[Any], bool]:
    def _check(value: Any) -> bool:
        return isinstance(value, str) and len(value) <= limit

    return _check


class ScreenShareWatchdog(IntervalWorker):
    _NAME = "screen-share-watchdog"

    def __init__(self, service: ScreenShareService):
        super().__init__(interval=5)
        self._service = service

    async def _tick(self) -> None:
        if not self._service.accepting:
            return
        try:
            async with self._service.creation():
                expired = await self._service.expire_stale(heartbeat_timeout=60)
                for session in expired:
                    await web.announce_ended(session)
        except ScreenShareError as exc:
            if exc.code not in {"redis_required", "plugin_unloading"}:
                raise


class ScreenSharePlugin(PluginCommandMixin, BotModule):
    command_error_prefix = "屏幕共享暂时不可用"
    command_log_name = "ScreenShare"

    def __init__(self):
        self._service = get_screen_share_service()
        self._watchdog = ScreenShareWatchdog(self._service)
        self._unregister_web: Callable[[], None] | None = None

    @property
    def metadata(self) -> PluginMetadata:
        return PluginMetadata("screen_share", "通过网页发起、观看和管理屏幕共享")

    @property
    def command_capabilities(self) -> PluginCommandCapabilities:
        return PluginCommandCapabilities(mention_prefixes=_COMMANDS)

    @property
    def config_spec(self) -> PluginConfigSpec:
        return PluginConfigSpec((
            PluginConfigField(
                "enabled",
                default=False,
                cast=parse_bool,
                description="启用网页屏幕共享",
            ),
            PluginConfigField(
                "agora_app_id",
                default="",
                cast=_parse_trimmed_str,
                validator=_validate_max_len(32),
                description="声网 App ID（32 位十六进制）",
                constraint="32 位十六进制字符串",
            ),
            PluginConfigField(
                "agora_app_certificate",
                default="",
                cast=_parse_trimmed_str,
                validator=_validate_max_len(32),
                description="声网 App Certificate（32 位十六进制）",
                constraint="32 位十六进制字符串",
            ),
            PluginConfigField(
                "presenter_link_ttl_seconds",
                default=600,
                cast=parse_int,
                validator=validate_range(60, 3600),
                description="发起链接有效期（秒）",
                constraint="60 - 3600",
            ),
            PluginConfigField(
                "session_max_seconds",
                default=14400,
                cast=parse_int,
                validator=validate_range(300, 86400),
                description="最长共享时长（秒）",
                constraint="300 - 86400",
            ),
            PluginConfigField(
                "rtc_token_ttl_seconds",
                default=3600,
                cast=parse_int,
                validator=validate_range(300, 86400),
                description="RTC Token 有效期（秒）",
                constraint="300 - 86400",
            ),
            PluginConfigField(
                "default_quality",
                default="1080p",
                cast=_parse_quality,
                choices=("2k", "1080p", "720p"),
                description="默认画质",
                constraint="2k | 1080p | 720p",
            ),
        ))

    @property
    def help_topics(self) -> tuple[PluginHelpTopic, ...]:
        return (
            PluginHelpTopic(
                key="screen_share",
                title="屏幕共享",
                description="通过临时网页链接发起和观看屏幕共享。",
                aliases=("屏幕共享", "共享屏幕", "投屏"),
                menu_label="共享",
                menu_blurb="网页屏幕共享",
                lines=(
                    "@bot 屏幕共享  私信获取单次发起链接",
                    "@bot 停止屏幕共享  停止当前频道共享",
                    "发起权限由后台域配置中的身份组控制",
                    "推流成功后 Bot 会在原频道发送观看链接",
                ),
            ),
        )

    @property
    def private_modules(self) -> tuple[str, ...]:
        return tuple(
            f"{__name__}.{name}"
            for name in ("admin", "web", "commands", "service", "agora_token", "labels", "messages")
        )

    async def handle_mention(self, text, channel, area, user, handler) -> bool:
        if text not in _COMMANDS:
            return False
        await self._run_plugin_command(text, channel, area, user, handler)
        return True

    async def dispatch_command(self, command_text, channel, area, user, handler) -> None:
        commands = ScreenShareCommandService(handler, self._service)
        if command_text in _START:
            await commands.start(channel, area, user)
        else:
            await commands.stop(channel, area, user)

    async def on_load(self, handler, config=None) -> None:
        self._service.apply_config(config)
        if self._unregister_web is not None:
            return
        router = APIRouter()
        router.include_router(web.router)
        router.include_router(admin.router)
        self._unregister_web = handler.register_web(
            router,
            admin_nav=AdminNavItem("screen-share", "/admin/screen-share", "屏幕共享"),
        )
        self._watchdog._start_task()

    async def on_config_reload(self, handler, config) -> None:
        self._service.apply_config(config)

    async def on_disable(self) -> None:
        await self._service.disable(web.announce_ended)

    async def on_unload(self) -> None:
        if self._unregister_web is not None:
            self._unregister_web()
            self._unregister_web = None
        await self._watchdog.stop()
        self._service.apply_config(None)
