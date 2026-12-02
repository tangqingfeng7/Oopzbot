from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from threading import Lock
from typing import TYPE_CHECKING, Annotated, Any, cast

from fastapi import Depends, Request

import interfaces.web.web_player_config as cfg
from application.services.playback import PlaybackControlService
from domain.playback import WebCommand
from infrastructure.config.logger import get_logger
from infrastructure.music.netease import NeteaseCloud
from infrastructure.music.platform import MusicPlatform, PlatformRegistry
from infrastructure.redis.client import get_redis_client
from infrastructure.redis.protocol import PlaybackCommandStore, RedisDataStore

if TYPE_CHECKING:
    from infrastructure.oopz.sender_gateway import SenderGateway

logger = get_logger("WebRuntime")

_UNSET = object()
_LYRIC_CACHE_MAX = 200
_GROUP_TO_PLATFORM = {
    "netease": "netease",
    "qq_music": "qq",
    "bilibili_music": "bilibili",
}


@dataclass
class WebRuntimeState:
    """挂在 FastAPI ``app.state.runtime`` 上的显式运行时状态容器。"""

    started_at: float = field(default_factory=time.time)
    sender: SenderGateway | None = None
    oopz_client: Any = None
    music: Any = None
    plugins: Any = None
    plugin_host: Any = None
    redis: RedisDataStore | None = None
    redis_override: RedisDataStore | None = None
    lyric_cache: dict[str, dict[str, Any]] = field(default_factory=dict)
    lyric_lock: Lock = field(default_factory=Lock)

    _fallback_platforms: PlatformRegistry | None = field(default=None, repr=False)
    _fallback_liked_ids: list[Any] = field(default_factory=list, repr=False)
    _liked_details_cache: tuple[tuple[Any, ...], list[Any]] = field(
        default_factory=lambda: ((), []),
        repr=False,
    )
    _playback_waiters: dict[asyncio.Event, asyncio.AbstractEventLoop] = field(
        default_factory=dict,
        repr=False,
    )
    _waiters_lock: Lock = field(default_factory=Lock, repr=False)
    _closing: bool = field(default=False, repr=False)

    def bind(
        self,
        *,
        sender: Any = _UNSET,
        oopz_client: Any = _UNSET,
        music: Any = _UNSET,
        plugins: Any = _UNSET,
        plugin_host: Any = _UNSET,
    ) -> None:
        """批量绑定运行时依赖，并在切换 music 时自动维护状态变更订阅。"""
        if sender is not _UNSET:
            self.sender = sender
        if oopz_client is not _UNSET:
            self.oopz_client = oopz_client
        if music is not _UNSET:
            old_music = self.music
            if old_music is not None and old_music is not music:
                remover = getattr(old_music, "remove_state_listener", None)
                if callable(remover):
                    remover(self.notify_playback_changed)
            self.music = music
            if music is not None:
                adder = getattr(music, "add_state_listener", None)
                if callable(adder):
                    adder(self.notify_playback_changed)
        if plugins is not _UNSET:
            self.plugins = plugins
        if plugin_host is not _UNSET:
            self.plugin_host = plugin_host

    # ------------------------------------------------------------------
    # Redis
    # ------------------------------------------------------------------

    async def get_redis(self) -> RedisDataStore:
        """始终对齐全局客户端：Redis 从内存降级中恢复后自动切回。"""
        if self.redis_override is not None:
            return self.redis_override
        client = await get_redis_client()
        if client is not self.redis:
            self.redis = client
        return client

    async def reset_redis(self, force: bool = False) -> None:
        if self.redis_override is not None:
            return
        self.redis = await get_redis_client(force_reset=True) if force else None

    # ------------------------------------------------------------------
    # 音乐平台共享注册表
    # ------------------------------------------------------------------

    def _ensure_fallback_registry(self) -> PlatformRegistry:
        if self._fallback_platforms is None:
            self._fallback_platforms = PlatformRegistry()
        return self._fallback_platforms

    def get_netease(self) -> NeteaseCloud:
        """优先复用 Bot 持有的共享网易云客户端，无 Bot 时才懒初始化回退实例。"""
        shared = getattr(self.music, "netease", None)
        if shared is not None:
            return cast(NeteaseCloud, shared)
        registry = self._ensure_fallback_registry()
        cached = registry.get("netease")
        if cached is None:
            cached = cast(MusicPlatform, NeteaseCloud())
            registry.register(cached)
        return cast(NeteaseCloud, cached)

    def resolve_platform(self, name: str = "netease") -> MusicPlatform:
        """优先从 Bot 共享的 ``PlatformRegistry`` 解析平台，避免双实例漂移。"""
        normalized = (name or "netease").strip().lower() or "netease"
        if normalized == "netease":
            return cast(MusicPlatform, self.get_netease())

        shared_registry = getattr(self.music, "platforms", None)
        if isinstance(shared_registry, PlatformRegistry):
            platform = shared_registry.get(normalized)
            if platform is not None:
                return platform
            if normalized in {"qq", "bilibili"}:
                raise ValueError(f"音乐平台 {normalized} 未启用，请先在配置中开启")
            return cast(MusicPlatform, self.get_netease())

        # 独立 Web 模式或隔离单测：使用容器自管的回退注册表，并在 close() 时统一释放
        registry = self._ensure_fallback_registry()
        cached = registry.get(normalized)
        if cached is not None:
            return cached
        if normalized == "qq":
            from infrastructure.music.qq import QQMusic

            inst = cast(MusicPlatform, QQMusic())
            registry.register(inst)
            return inst
        if normalized == "bilibili":
            from infrastructure.music.bilibili import BilibiliMusic

            inst = cast(MusicPlatform, BilibiliMusic())
            registry.register(inst)
            return inst
        return cast(MusicPlatform, self.get_netease())

    async def refresh_music_platforms(self, changed_groups: Any = None) -> dict[str, Any]:
        """配置热更新后仅刷新实际变化的平台实例，并关闭旧客户端。"""
        groups = (
            set(_GROUP_TO_PLATFORM)
            if changed_groups is None
            else (set(changed_groups) & set(_GROUP_TO_PLATFORM))
        )
        if not groups:
            return {"available": self.music is not None, "refreshed": False}

        if "netease" in groups:
            self.clear_liked_cache()

        old_fallbacks: list[Any] = []
        if self._fallback_platforms is not None:
            for group in groups:
                old = self._fallback_platforms.unregister(_GROUP_TO_PLATFORM[group])
                if old is not None:
                    old_fallbacks.append(old)
        for client in old_fallbacks:
            closer = getattr(client, "close", None)
            if closer is not None:
                await closer()

        refresher: Any = getattr(self.music, "refresh_platforms", None)
        if refresher is not None and callable(refresher):
            return cast(dict[str, Any], await cast(Any, refresher)(groups))
        return {"available": False, "reason": "music 未注册"}

    # ------------------------------------------------------------------
    # 共享喜欢歌单缓存
    # ------------------------------------------------------------------

    def get_liked_ids_cache(self) -> list[Any]:
        getter = getattr(self.music, "get_liked_ids_cache", None)
        if callable(getter):
            return cast(list[Any], getter())
        return self._fallback_liked_ids

    def set_liked_ids_cache(self, ids: list[Any]) -> None:
        setter = getattr(self.music, "set_liked_ids_cache", None)
        if callable(setter):
            setter(ids)
        else:
            self._fallback_liked_ids = list(ids)
        if not ids:
            self._liked_details_cache = ((), [])

    def clear_liked_cache(self) -> None:
        clearer = getattr(self.music, "clear_liked_cache", None)
        if callable(clearer):
            clearer()
        self._fallback_liked_ids = []
        self._liked_details_cache = ((), [])

    def get_liked_details_cache(self) -> tuple[tuple[Any, ...], list[Any]]:
        return self._liked_details_cache

    def set_liked_details_cache(self, key: tuple[Any, ...], songs: list[Any]) -> None:
        self._liked_details_cache = (key, songs)

    # ------------------------------------------------------------------
    # 歌词缓存
    # ------------------------------------------------------------------

    def get_cached_lyric(self, cache_key: str) -> dict[str, Any] | None:
        with self.lyric_lock:
            return self.lyric_cache.get(cache_key)

    def set_cached_lyric(self, cache_key: str, value: dict[str, Any]) -> None:
        with self.lyric_lock:
            if len(self.lyric_cache) >= _LYRIC_CACHE_MAX:
                oldest = next(iter(self.lyric_cache))
                del self.lyric_cache[oldest]
            self.lyric_cache[cache_key] = value

    # ------------------------------------------------------------------
    # 进程内音乐控制分派
    # ------------------------------------------------------------------

    def has_music_dispatcher(self) -> bool:
        return callable(getattr(self.music, "dispatch_web_command", None))

    async def dispatch_music_command(self, command: WebCommand) -> bool:
        dispatcher: Any = getattr(self.music, "dispatch_web_command", None)
        if dispatcher is None or not callable(dispatcher):
            return False
        return bool(await cast(Any, dispatcher)(command))

    def control_service(
        self,
        redis_client: PlaybackCommandStore,
        *,
        use_live_redis_provider: bool = False,
    ) -> PlaybackControlService:
        return PlaybackControlService(
            redis_client,
            redis_provider=self.get_redis if use_live_redis_provider else None,
            platform_resolver=self.resolve_platform,
            command_dispatcher=(
                self.dispatch_music_command if self.has_music_dispatcher() else None
            ),
            on_change=self.notify_playback_changed,
            default_volume=cfg.default_music_volume(),
        )

    async def execute_control_action(
        self,
        action: str,
        body: dict[str, Any],
        redis_client: PlaybackCommandStore,
        area: str = "",
    ) -> dict[str, Any]:
        return await self.control_service(redis_client).control(
            action=action,
            payload=body,
            area=area,
        )

    async def execute_queue_action(
        self,
        action: str,
        index: object,
        redis_client: PlaybackCommandStore,
        area: str,
    ) -> dict[str, Any]:
        return await self.control_service(redis_client).mutate_queue(
            action=action,
            index=index,
            area=area,
        )

    async def add_song_to_queue(
        self,
        body: dict[str, Any],
        area: str = "",
    ) -> dict[str, Any]:
        redis_client = await self.get_redis()
        return await self.control_service(
            redis_client,
            use_live_redis_provider=True,
        ).add_song(body=body, area=area)

    # ------------------------------------------------------------------
    # 播放状态变更事件中心（供 Web 播放器 /api/stream SSE 实时推送）
    # ------------------------------------------------------------------

    @contextmanager
    def subscribe_playback(self) -> Iterator[asyncio.Event]:
        event = asyncio.Event()
        loop = asyncio.get_running_loop()
        with self._waiters_lock:
            self._playback_waiters[event] = loop
        try:
            yield event
        finally:
            with self._waiters_lock:
                self._playback_waiters.pop(event, None)

    def notify_playback_changed(self, _area: str = "") -> None:
        with self._waiters_lock:
            waiters = list(self._playback_waiters.items())
        if not waiters:
            return
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        for event, loop in waiters:
            if loop.is_closed():
                continue
            if current_loop is loop:
                event.set()
            else:
                loop.call_soon_threadsafe(event.set)

    @property
    def closing(self) -> bool:
        return self._closing

    def mark_open(self) -> None:
        self._closing = False

    async def close(self) -> None:
        """停止服务时释放容器自管的回退平台连接并唤醒所有 SSE 等待者。"""
        self._closing = True
        self.notify_playback_changed("")
        registry = self._fallback_platforms
        self._fallback_platforms = None
        if registry is not None:
            try:
                await registry.close()
            except Exception as exc:
                logger.warning("关闭 Web 回退音乐平台会话失败: %s", exc)


default_runtime = WebRuntimeState()
_current_runtime_var: ContextVar[WebRuntimeState] = ContextVar(
    "oopz_web_runtime",
    default=default_runtime,
)


def current_runtime() -> WebRuntimeState:
    """获取当前请求上下文绑定的运行时（脱离请求上下文时返回进程默认容器）。"""
    return _current_runtime_var.get()


@contextmanager
def bind_request_runtime(runtime: WebRuntimeState) -> Iterator[WebRuntimeState]:
    token: Token[WebRuntimeState] = _current_runtime_var.set(runtime)
    try:
        yield runtime
    finally:
        _current_runtime_var.reset(token)


def get_web_runtime(request: Request) -> WebRuntimeState:
    """FastAPI Depends 依赖：从 ``request.app.state.runtime`` 获取当前应用运行时。"""
    runtime = getattr(request.app.state, "runtime", None)
    if isinstance(runtime, WebRuntimeState):
        return runtime
    return default_runtime


WebRuntimeDep = Annotated[WebRuntimeState, Depends(get_web_runtime)]


async def is_admin_authorized(
    request: Request,
    runtime: WebRuntimeState | None = None,
) -> bool:
    if not cfg.admin_enabled():
        return False
    cookie_token = request.cookies.get(cfg.admin_cookie_name(), "")
    if not cookie_token:
        return False
    rt = runtime or get_web_runtime(request)
    try:
        active_token = await (await rt.get_redis()).get(cfg.admin_session_key(cookie_token))
    except Exception:
        active_token = None
    return bool(active_token)


__all__ = [
    "WebRuntimeDep",
    "WebRuntimeState",
    "bind_request_runtime",
    "current_runtime",
    "default_runtime",
    "get_web_runtime",
    "is_admin_authorized",
]
