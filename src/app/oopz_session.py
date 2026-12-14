from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from oopz_sdk import HeartbeatConfig, OopzBot, OopzConfig, ProxyConfig
from oopz_sdk.auth import OopzLoginCredentials, login_with_password
from oopz_sdk.auth.manager import DEFAULT_REFRESH_THRESHOLD_SECONDS, AuthManager
from oopz_sdk.config.settings import (
    OneBotV11Config,
    RateLimitConfig,
    RequestConfig,
    RetryConfig,
)
from oopz_sdk.exceptions import OopzAuthError
from oopz_sdk.models import Message

from app.task_supervisor import TaskSupervisor
from core.logger import get_logger
from core.paths import PROJECT_ROOT_PATH
from core.settings import DEFAULT_HEADERS, OOPZ_CONFIG, load_private_key
from music.audio_playback import AudioPlayback
from oopz.connection import install_project_transports
from oopz.sender_gateway import SenderGateway
from storage.onebot_migration import migrate_onebot_v11_database
from storage.proxy import ProxySettings, resolve_proxy_settings_with_env

logger = get_logger("OopzSession")

_VOICE_CHAT_POLL_SECONDS = 1
_VOICE_CHAT_CONCURRENCY = 4
_VOICE_CHAT_RETRY_SECONDS = 15.0
_SESSION_READY_TIMEOUT = 30.0


def _message_position(message: Message) -> tuple[int, str]:
    try:
        ts = int(message.timestamp or "0")
    except (TypeError, ValueError):
        ts = 0
    return ts, str(message.message_id or "")


@dataclass
class _VoiceChatHistory:
    area: str
    cursor: tuple[int, str]
    dispatched: set[tuple[int, str]] = field(default_factory=set)

    def accept(self, message: Message) -> bool:
        position = _message_position(message)
        if position <= self.cursor or position in self.dispatched:
            return False
        self.dispatched.add(position)
        return True

    def advance(self, latest: tuple[int, str]) -> None:
        self.cursor = max(self.cursor, latest)
        self.dispatched = {position for position in self.dispatched if position > self.cursor}


def _load_private_key() -> Any:
    try:
        return load_private_key()
    except Exception:
        logger.warning("无法读取 config/private_key.pem，将由 SDK 在校验凭据时报告具体错误")
        return None


def _login_account() -> tuple[str, str]:
    phone = os.environ.get("OOPZ_PHONE") or OOPZ_CONFIG.get("login_phone") or OOPZ_CONFIG.get("phone") or ""
    password = os.environ.get("OOPZ_PASSWORD") or OOPZ_CONFIG.get("login_password") or OOPZ_CONFIG.get("password") or ""
    return str(phone).strip(), str(password or "")


async def _persist_credentials(
    credentials: OopzLoginCredentials,
    *,
    login_phone: str = "",
) -> None:
    # SDK 负责登录；项目仅把结果写回既有 config.py/private_key.py 格式。
    from oopz.credentials import persist_credentials

    await persist_credentials(credentials, login_phone=login_phone)


def _sdk_proxy(settings: ProxySettings) -> ProxyConfig:
    if not settings.enabled or str(settings.scheme or "").startswith("socks"):
        return ProxyConfig()
    return ProxyConfig(
        http=settings.server,
        https=settings.server,
        websocket=settings.server,
    )


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _resolve_db_path(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return str(PROJECT_ROOT_PATH / "data" / "onebot_v11.sqlite3")
    path = Path(raw)
    if not path.is_absolute():
        path = PROJECT_ROOT_PATH / path
    return str(path)


async def _onebot_v11_config() -> OneBotV11Config:
    try:
        import core.settings as app_config
        raw = getattr(app_config, "ONEBOT_V11_CONFIG", {}) or {}
    except Exception:
        raw = {}

    env_enabled = os.environ.get("ONEBOT_V11_ENABLED")
    enabled = _as_bool(env_enabled, _as_bool(raw.get("enabled"), False))

    db_path = _resolve_db_path(raw.get("db_path"))
    cfg = OneBotV11Config(
        auto_start_server=True,
        platform="oopz",
        enabled=enabled,
        host=str(raw.get("host") or "127.0.0.1"),
        port=int(raw.get("port") or 6700),
        access_token=str(raw.get("access_token") or ""),
        secret=str(raw.get("secret") or ""),
        db_path=db_path,
        enable_http=_as_bool(raw.get("enable_http"), True),
        enable_ws=_as_bool(raw.get("enable_ws"), True),
        enable_http_post=_as_bool(raw.get("enable_http_post"), False),
        enable_ws_reverse=_as_bool(raw.get("enable_ws_reverse"), False),
        http_post_urls=_as_list(raw.get("http_post_urls")),
        http_post_timeout=float(raw.get("http_post_timeout") or 0.0),
        ws_reverse_url=str(raw.get("ws_reverse_url") or ""),
        ws_reverse_api_url=str(raw.get("ws_reverse_api_url") or ""),
        ws_reverse_event_url=str(raw.get("ws_reverse_event_url") or ""),
        ws_reverse_reconnect_interval=float(raw.get("ws_reverse_reconnect_interval") or 3.0),
        send_connect_event=_as_bool(raw.get("send_connect_event"), True),
        enable_area_scoped_group_ban=_as_bool(raw.get("enable_area_scoped_group_ban"), False),
        enable_set_group_kick_as_area_kick=_as_bool(raw.get("enable_set_group_kick_as_area_kick"), False),
        enable_set_group_leave_as_area_leave=_as_bool(raw.get("enable_set_group_leave_as_area_leave"), False),
    )
    cfg.http_post_timeout = max(0.0, cfg.http_post_timeout) or 10.0
    if cfg.enabled:
        await migrate_onebot_v11_database(db_path)
    return cfg


def _startup_login_needed(config: OopzConfig) -> bool:
    """启动时是否需要用账号密码重登。

    只在凭据缺失或已进入临期窗口时才重登。无条件重登有两个代价：登录端点通常带
    风控/限流，容器重启循环会反复打它；而且每次都要重写 config.py 与 private_key.py，
    白白制造一次原子写事务被打断的窗口。临期判断复用 SDK 的续期阈值，与运行期
    ``AuthManager`` 的口径保持一致。
    """
    if not config.has_credentials():
        return True
    remaining = AuthManager(config).seconds_until_expiry()
    if remaining is None:
        # 没有 exp 就无从判断新鲜度，保守地沿用旧行为重登一次。
        return True
    return remaining <= DEFAULT_REFRESH_THRESHOLD_SECONDS



def _resolve_agora_app_id() -> str:
    """解析 Agora App ID；环境变量禁用语音或显式留空时不再填回默认值。"""
    from app.runtime import env_flag

    if env_flag("BOT_DISABLE_VOICE"):
        return ""
    raw = OOPZ_CONFIG.get("agora_app_id")
    if raw is None:
        return "358eebceadb94c2a9fd91ecd7b341602"
    return str(raw).strip()


async def build_bot_config(
    credentials: OopzLoginCredentials | None = None,
    *,
    login_account: tuple[str, str] | None = None,
) -> tuple[OopzConfig, ProxySettings, object]:
    """构建 SDK 配置，并在配置了账号密码时刷新和原子保存凭据。"""

    raw_proxy = OOPZ_CONFIG.get("proxy")
    proxy = resolve_proxy_settings_with_env(raw_proxy)
    onebot_v11 = await _onebot_v11_config()
    config = OopzConfig(
        device_id=str(OOPZ_CONFIG.get("device_id") or ""),
        person_uid=str(OOPZ_CONFIG.get("person_uid") or ""),
        jwt_token=str(OOPZ_CONFIG.get("jwt_token") or ""),
        private_key=_load_private_key(),
        base_url=str(OOPZ_CONFIG.get("base_url") or "https://gateway.oopz.cn"),
        ws_url=str(OOPZ_CONFIG.get("ws_url") or ""),
        app_version=str(OOPZ_CONFIG.get("app_version") or OopzConfig.app_version),
        channel=str(OOPZ_CONFIG.get("channel") or "Web"),
        platform=str(OOPZ_CONFIG.get("platform") or "windows"),
        web=bool(OOPZ_CONFIG.get("web", True)),
        use_announcement_style=bool(OOPZ_CONFIG.get("use_announcement_style", False)),
        agora_app_id=_resolve_agora_app_id(),
        voice_backend="native",
        headers=dict(DEFAULT_HEADERS),
        retry=RetryConfig(max_attempts=3),
        request_config=RequestConfig(timeout=(10, 60)),
        rate_limit=RateLimitConfig(interval=0.35),
        heartbeat=HeartbeatConfig(
            interval=10.0,
            reconnect_interval=2.0,
            max_reconnect_interval=120.0,
        ),
        proxy=_sdk_proxy(proxy),
        auto_subscribe_joined_areas=True,
        ignore_self_messages=True,
        onebot_v11=onebot_v11,
    )

    if credentials is not None:
        config._apply_login_credentials(credentials)

    if login_account is not None:
        phone = str(login_account[0] or "").strip()
        password = str(login_account[1] or "")
    else:
        phone, password = _login_account()
    if phone and password:

        async def _login_once(*, check_uid: bool, reuse_device_id: bool = True) -> OopzLoginCredentials:
            expected_uid = str(config.person_uid or "").strip()
            refreshed = await login_with_password(
                phone,
                password,
                device_id=(config.device_id or None) if reuse_device_id else None,
                timeout=20,
            )
            refreshed_uid = str(refreshed.person_uid or "").strip()
            if check_uid and expected_uid and refreshed_uid and refreshed_uid != expected_uid:
                raise OopzAuthError(
                    f"续期登录返回了其他账号 ({refreshed_uid} != {expected_uid})，已阻止覆盖当前会话"
                )
            await _persist_credentials(refreshed, login_phone=phone)
            return refreshed

        async def _relogin() -> OopzLoginCredentials:
            return await _login_once(check_uid=True)

        saved_phone = str(OOPZ_CONFIG.get("credential_phone") or "").strip()
        # 归属未知（老配置或抓包写入）或与配置账号不一致时，不能直接复用旧 JWT。
        account_mismatch = bool(credentials is None and saved_phone != phone)
        bind_relogin = True

        if credentials is None and (account_mismatch or _startup_login_needed(config)):
            try:
                credentials = await _login_once(
                    check_uid=False,
                    reuse_device_id=not account_mismatch,
                )
            except Exception as exc:
                if account_mismatch:
                    bind_relogin = False
                    logger.warning(
                        "已保存凭据归属账号与配置自动登录账号不一致且启动重登失败，本轮暂不启用自动续期: %s",
                        exc,
                    )
                else:
                    # 刷新失败时允许仍有效的已有凭据继续启动；凭据本就不可用的话，
                    # 下面的 ensure_credentials() 会给出明确的致命错误。
                    logger.warning("SDK 账号密码刷新失败，尝试继续使用已有凭据: %s", exc)
            else:
                config._apply_login_credentials(credentials)
                logger.info("已通过 Oopz-SDK 刷新并保存登录凭据")

        if bind_relogin:
            config._auth_relogin = _relogin

    try:
        config.ensure_credentials()
    except OopzAuthError:
        # 保留 SDK 的明确异常类型，启动层据此给出致命错误而非无限重连。
        raise
    return config, proxy, raw_proxy


class OopzSession:
    """管理 SDK 实例、事件、启动停止和凭据更新。"""

    def __init__(
        self,
        *,
        on_chat_message: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_private_message: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_other_event: Callable[[int, dict[str, Any]], Awaitable[None]] | None = None,
        on_raw_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.bot: OopzBot
        self.sender: SenderGateway
        self.voice: AudioPlayback | None = None
        self.on_voice_disconnect: Callable[[], Awaitable[None]] | None = None
        self._on_chat_message = on_chat_message
        self._on_private_message = on_private_message
        self._on_other_event = on_other_event
        self._on_raw_event = on_raw_event
        self._proxy_value: object = None
        self._ready = asyncio.Event()
        self._run_task: asyncio.Task[None] | None = None
        self._voice_chat_task: asyncio.Task[None] | None = None
        self._voice_chat_enabled = _as_bool(OOPZ_CONFIG.get("voice_chat"), True)
        # 已发现的全部语音频道；发送网关据此决定语音频道消息走 v2。
        self._voice_chat_history: dict[str, _VoiceChatHistory] = {}
        self._voice_chat_active: set[str] = set()
        self._voice_chat_areas_pending: set[str] = set()
        self._voice_chat_areas_need_reload = False
        self._voice_chat_loaded_once = False
        self._voice_chat_retry_at = 0.0
        self._voice_chat_since: tuple[int, str] = (time.time_ns() // 1000, "")
        self._accepting_ingress = True
        self._task_supervisor: TaskSupervisor | None = None
        self._rebuild_lock = asyncio.Lock()
        self._pending_start: asyncio.Task[None] | None = None
        self._stop_requested = False

    @classmethod
    async def create(
        cls,
        *,
        on_chat_message: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_private_message: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_other_event: Callable[[int, dict[str, Any]], Awaitable[None]] | None = None,
        on_raw_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> OopzSession:
        config, proxy, proxy_value = await build_bot_config()
        gateway = cls(
            on_chat_message=on_chat_message,
            on_private_message=on_private_message,
            on_other_event=on_other_event,
            on_raw_event=on_raw_event,
        )
        gateway.bot = gateway._create_bot(config, proxy)
        gateway._proxy_value = proxy_value
        gateway.sender = SenderGateway(
            gateway.bot, proxy_value=proxy_value, rebuild_credentials=gateway.rebuild_credentials,
        )
        gateway.sender.voice_channels = gateway._voice_chat_history
        return gateway

    async def _handle_sdk_message(self, message: Message, _ctx) -> None:
        if not self._accepting_ingress:
            return
        if self._on_chat_message is not None:
            history = self._voice_chat_history.get(message.channel)
            if history is not None and not history.accept(message):
                return
            await self._on_chat_message(message.model_dump(by_alias=True, exclude_none=True))

    def _track_voice_channel(self, area: str, channel: str, persons: list[str]) -> None:
        self._voice_chat_history.setdefault(channel, _VoiceChatHistory(area, self._voice_chat_since))
        if any(person != self.bot.config.person_uid for person in persons):
            self._voice_chat_active.add(channel)

    async def _handle_voice_enter(self, _ctx, event) -> None:
        if self._accepting_ingress and event.area and event.channel:
            self._track_voice_channel(event.area, event.channel, event.persons)

    async def _handle_voice_leave(self, _ctx, event) -> None:
        # activeNum 是离开后频道剩余人数。
        if self._accepting_ingress and event.active_num == 0:
            self._voice_chat_active.discard(event.channel)

    async def _handle_channel_delete(self, _ctx, event) -> None:
        if not self._accepting_ingress:
            return
        self._voice_chat_active.discard(event.channel)
        self._voice_chat_history.pop(event.channel, None)

    def forget_voice_channels(self, area: str) -> None:
        """退域后停止拉取该域的语音频道消息。"""
        self._voice_chat_areas_pending.discard(area)
        for channel, history in list(self._voice_chat_history.items()):
            if history.area == area:
                self._voice_chat_active.discard(channel)
                del self._voice_chat_history[channel]

    async def _load_voice_channels(self, area_ids: list[str] | None = None) -> None:
        """启动时取一次各语音频道成员，按域容错并在后续轮询中重试失败域。"""
        if area_ids is None:
            try:
                joined = await self.bot.areas.get_joined_areas()
            except Exception as exc:
                self._voice_chat_areas_need_reload = True
                self._voice_chat_retry_at = time.monotonic() + _VOICE_CHAT_RETRY_SECONDS
                logger.warning("读取已加入域列表失败，将稍后重试语音频道登记: %s", exc)
                return
            self._voice_chat_areas_need_reload = False
            target_areas = [area.area_id for area in joined if getattr(area, "area_id", None)]
        else:
            target_areas = list(area_ids)

        failed: set[str] = set()
        for area_id in target_areas:
            try:
                members = await self.bot.channels.get_voice_channel_members(area_id)
            except Exception as exc:
                failed.add(area_id)
                logger.warning("读取域 %s 语音频道成员失败，将稍后重试: %s", area_id[:8], exc)
                continue
            self._voice_chat_areas_pending.discard(area_id)
            occupied_in_area: set[str] = set()
            for channel, people in members.channel_members.items():
                person_uids = [person.uid for person in people]
                self._track_voice_channel(area_id, channel, person_uids)
                if any(person != self.bot.config.person_uid for person in person_uids):
                    occupied_in_area.add(channel)
            for channel in list(self._voice_chat_active):
                history = self._voice_chat_history.get(channel)
                if history is not None and history.area == area_id and channel not in occupied_in_area:
                    self._voice_chat_active.discard(channel)

        self._voice_chat_loaded_once = True
        if failed:
            self._voice_chat_areas_pending.update(failed)
            self._voice_chat_retry_at = time.monotonic() + _VOICE_CHAT_RETRY_SECONDS

    async def _poll_voice_chat(self, channel: str, history: _VoiceChatHistory) -> None:
        messages = await self.bot.messages.get_channel_messages(history.area, channel)
        pending = [msg for msg in messages if _message_position(msg) > history.cursor]
        if not pending:
            return
        pending.sort(key=_message_position)
        for message in pending:
            if message.sender_id != self.bot.config.person_uid:
                # 语音频道历史消息的 area 为空，命令路由需要所属域。
                await self._handle_sdk_message(message.model_copy(update={"area": history.area}), None)
        history.advance(_message_position(pending[-1]))

    async def _run_voice_chat_history(self) -> None:
        await self._load_voice_channels()
        logger.info("已开始读取语音频道文字消息: %d 个语音频道", len(self._voice_chat_history))
        slots = asyncio.Semaphore(_VOICE_CHAT_CONCURRENCY)

        async def poll(channel: str) -> None:
            async with slots:
                history = self._voice_chat_history.get(channel)
                if history is None or channel not in self._voice_chat_active:
                    return
                try:
                    await self._poll_voice_chat(channel, history)
                except Exception as exc:
                    logger.warning("读取语音频道文字消息失败 channel=%s: %s", channel, exc)

        while True:
            if (
                self._voice_chat_areas_need_reload or self._voice_chat_areas_pending
            ) and time.monotonic() >= self._voice_chat_retry_at:
                if self._voice_chat_areas_need_reload:
                    await self._load_voice_channels()
                else:
                    await self._load_voice_channels(list(self._voice_chat_areas_pending))
            if self._voice_chat_active:
                await asyncio.gather(*(poll(channel) for channel in self._voice_chat_active))
            await asyncio.sleep(_VOICE_CHAT_POLL_SECONDS)

    async def _handle_sdk_private_message(self, message: Message, _ctx) -> None:
        if not self._accepting_ingress:
            return
        if self._on_private_message is not None:
            await self._on_private_message(message.model_dump(by_alias=True, exclude_none=True))

    async def _handle_sdk_ready(self, _ctx) -> None:
        self._ready.set()
        logger.info("Oopz-SDK WebSocket ready")
        if self._voice_chat_enabled and self._voice_chat_loaded_once:
            self._voice_chat_areas_need_reload = True
            self._voice_chat_retry_at = 0.0
        sender = getattr(self, "sender", None)
        playing_state = getattr(sender, "playing_state", None)
        if playing_state is not None:
            playing_state.on_session_ready()

    async def _handle_sdk_raw(self, _ctx, event) -> None:
        if not self._accepting_ingress:
            return
        raw = dict(getattr(event, "raw", {}) or {})
        if self._on_raw_event is not None:
            await self._on_raw_event(raw)
        if self._on_other_event is not None and getattr(event, "event_name", "") not in {
            "message",
            "message.private",
            "message.edit",
            "message.private.edit",
        }:
            await self._on_other_event(int(getattr(event, "event_type", 0)), raw)

    async def _handle_sdk_error(self, _ctx, error) -> None:
        logger.error("Oopz-SDK 事件错误: %s", error)

    def _create_bot(self, config, proxy, *, on_ready=None) -> OopzBot:
        relogin = config._get_auth_relogin()

        async def active_relogin():
            if self.bot is not bot:
                raise OopzAuthError("仅当前 SDK 会话可以刷新登录凭据")
            return await relogin()

        bot = OopzBot(
            config,
            on_message=self._handle_sdk_message,
            on_ready=on_ready or self._handle_sdk_ready,
            on_raw_event=self._handle_sdk_raw,
            on_error=self._handle_sdk_error,
            auth_relogin=active_relogin if relogin else None,
        )
        bot.on_private_message(self._handle_sdk_private_message)
        bot.on("voice.enter")(self._handle_voice_enter)
        bot.on("voice.leave")(self._handle_voice_leave)
        bot.on("channel.delete")(self._handle_channel_delete)
        install_project_transports(bot, proxy)
        return bot

    async def rebuild_credentials(
        self, credentials: OopzLoginCredentials, *,
        persist: Callable[[OopzLoginCredentials], Awaitable[list[str]]] | None = None,
        login_account: tuple[str, str] | None = None,
    ) -> list[str]:
        """新会话就绪后保存凭据并接管消息，启动或保存失败时恢复旧会话。"""
        async with self._rebuild_lock:
            if self._stop_requested:
                raise RuntimeError("Oopz 会话正在关闭")
            if login_account is not None:
                config, proxy, proxy_value = await build_bot_config(credentials, login_account=login_account)
            else:
                config, proxy, proxy_value = await build_bot_config(credentials)
            old_bot = self.bot
            was_running = self._run_task is not None and not self._run_task.done()
            connected, committed = asyncio.Event(), asyncio.Event()

            async def on_ready(ctx: Any) -> None:
                if self.bot is not candidate:
                    connected.set()
                    # 首次 ready 回调返回后 SDK 才开始分发该连接的消息。
                    await committed.wait()
                await self._handle_sdk_ready(ctx)

            candidate = self._create_bot(config, proxy, on_ready=on_ready)
            task = None
            saved: list[str] = []
            cancelled = False
            try:
                if self.voice is not None:
                    if self.on_voice_disconnect is not None:
                        await self.on_voice_disconnect()
                    await self.voice.destroy()
                await self._stop_ingress()
                await self._close_bot()
                if self._stop_requested:
                    raise RuntimeError("Oopz 会话正在关闭")
                if was_running:
                    task = asyncio.create_task(candidate.start(), name="oopz-sdk")
                    self._pending_start = task
                    try:
                        await self._wait_candidate_ready(task, connected)
                    finally:
                        self._pending_start = None
                if self._stop_requested or (
                    self._task_supervisor is not None and self._task_supervisor.closing
                ):
                    raise RuntimeError("Oopz 会话正在关闭")
                if persist is not None:
                    # 文件写入在线程中完成。请求取消时仍要把已提交的凭据和会话一起切换。
                    writing = asyncio.ensure_future(persist(credentials))
                    try:
                        saved = await asyncio.shield(writing)
                    except asyncio.CancelledError:
                        saved = await writing
                        cancelled = True
            except BaseException:
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                with contextlib.suppress(BaseException):
                    await candidate.stop()
                if not self._stop_requested:
                    if self.voice is not None:
                        self.voice.bind_service(old_bot.voice, proxy_value=self._proxy_value)
                    if was_running:
                        await self.start()
                raise

            self.bot = self.sender.bot = candidate
            self._proxy_value = self.sender._proxy_value = proxy_value
            if self.voice is not None:
                self.voice.bind_service(candidate.voice, proxy_value=proxy_value)
            if old_bot.config.person_uid != config.person_uid:
                self._voice_chat_history.clear()
                self._voice_chat_active.clear()
                self._voice_chat_areas_pending.clear()
                self._voice_chat_since = (time.time_ns() // 1000, "")
            if task is not None:
                self._run_task = task
                if self._task_supervisor is not None:
                    self._task_supervisor.adopt(task)
                self._accepting_ingress = True
                self._ready.set()
                self._start_voice_chat()
            committed.set()
            if cancelled:
                raise asyncio.CancelledError
            return saved

    @staticmethod
    async def _wait_candidate_ready(task: asyncio.Task[None], connected: asyncio.Event) -> None:
        ready = asyncio.create_task(connected.wait())
        try:
            done, _ = await asyncio.wait({task, ready}, timeout=_SESSION_READY_TIMEOUT,
                                         return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                await task
                raise RuntimeError("Oopz SDK 在 WebSocket 就绪前退出")
            if ready not in done:
                raise TimeoutError("等待新 Oopz WebSocket 就绪超时")
        finally:
            ready.cancel()
            await asyncio.gather(ready, return_exceptions=True)

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    async def wait_ready(self, timeout: float = 30.0) -> None:
        await asyncio.wait_for(self._ready.wait(), timeout=max(0.1, timeout))

    async def start(self, supervisor: TaskSupervisor | None = None) -> None:
        if self._run_task is not None and not self._run_task.done():
            return
        if supervisor is not None:
            self._task_supervisor = supervisor
        self._stop_requested = False
        self._accepting_ingress = True
        self._ready.clear()
        if self._task_supervisor is None:
            task = asyncio.create_task(self.bot.start(), name="oopz-sdk")
        else:
            task = self._task_supervisor.create(
                self.bot.start(),
                name="oopz-sdk",
            )
        self._run_task = task
        await asyncio.sleep(0)
        if task.done():
            await task
        self._start_voice_chat()

    def _start_voice_chat(self) -> None:
        if self._voice_chat_enabled and self._on_chat_message is not None:
            poll = self._run_voice_chat_history()
            if self._task_supervisor is None:
                self._voice_chat_task = asyncio.create_task(poll, name="oopz-voice-chat")
            else:
                self._voice_chat_task = self._task_supervisor.create(poll, name="oopz-voice-chat")

    async def run(self) -> None:
        await self.start()
        assert self._run_task is not None
        await self._run_task

    async def stop_ingress(self, timeout: float = 2.0) -> None:
        """停止接收新消息（WS 与语音频道轮询），同时保留 REST 与语音服务供在途命令排空。"""
        self._stop_requested = True
        if self._pending_start is not None:
            self._pending_start.cancel()
        async with self._rebuild_lock:
            await self._stop_ingress(timeout)

    async def _stop_ingress(self, timeout: float = 2.0) -> None:
        self._accepting_ingress = False
        poll, self._voice_chat_task = self._voice_chat_task, None
        if poll is not None:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)
        task = self._run_task
        self._run_task = None
        ws = getattr(self.bot, "ws", None)
        ws_was_running = bool(getattr(ws, "_is_running", False))
        ws_stop: Any = getattr(ws, "stop", None)
        try:
            if callable(ws_stop):
                res = ws_stop()
                if asyncio.iscoroutine(res) or isinstance(res, asyncio.Future):
                    await res
        finally:
            if task is not None and not task.done():
                wait_budget = max(0.0, timeout) if ws_was_running else 0.0
                if wait_budget > 0:
                    try:
                        await asyncio.wait_for(asyncio.shield(task), timeout=wait_budget)
                    except asyncio.TimeoutError:
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        logger.debug("Oopz-SDK 入口任务退出时出现异常", exc_info=True)
                else:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            self._ready.clear()

    async def stop(self) -> None:
        await self.stop_ingress()
        await self._close_bot()

    async def _close_bot(self) -> None:
        sender = getattr(self, "sender", None)
        playing_state = getattr(sender, "playing_state", None)
        if playing_state is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(playing_state.close(), timeout=2.0)
        try:
            await self.bot.stop()
        finally:
            self._ready.clear()
