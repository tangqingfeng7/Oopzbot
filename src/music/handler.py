from __future__ import annotations

import asyncio
import copy
import random
import time
from collections.abc import Callable
from typing import Any, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from oopz_sdk.exceptions import OopzError
from oopz_sdk.models import ImageAttachment
from oopz_sdk.models.segment import Image as ImageSegment

from core.logger import get_logger
from core.settings import OOPZ_CONFIG, WEB_PLAYER_CONFIG
from music import PlaybackAreaResolver
from music.audio_playback import (
    _web_player_link,
    reset_web_player_url_cache,  # noqa: F401 — re-export
)
from music.netease import NeteaseCloud
from music.platform import PlatformRegistry
from music.playback_engine import PlaybackEngine
from music.web_command import (
    AreaId,
    AreaWebCommand,
    GlobalWebCommand,
    PlaybackSessionSnapshot,
    WebCommand,
)
from music.web_control import WebControlExecutor
from oopz.name_resolver import NameResolver
from oopz.sender_gateway import SenderGateway
from storage.database import ImageCache
from storage.music_queue import QueueManager
from storage.redis_client import get_redis_client
from storage.redis_keys import (
    VOLUME as KEY_VOLUME,
)
from storage.redis_protocol import redis_int
from web.link_token import (
    clear_token,
    get_active_area,
    get_token,
    seconds_since_access,
    set_active_area,
)

logger = get_logger("Music")

_LIKED_PER_PAGE = 20
_PLATFORM_NETEASE = "netease"
PLAY_MODE_LIST = "list"
PLAY_MODE_SINGLE = "single"
PLAY_MODE_SHUFFLE = "shuffle"
PLAY_MODE_STOP = "stop"
# autoplay 不再作为可选播放模式，仅作为「队列播完按配置自动续播」时的来源标识。
PLAY_MODE_AUTOPLAY = "autoplay"
_VALID_PLAY_MODES = {
    PLAY_MODE_LIST,
    PLAY_MODE_SINGLE,
    PLAY_MODE_SHUFFLE,
    PLAY_MODE_STOP,
}


_PLATFORM_PREFIX_MAP = {
    "qq:": "qq",
    "QQ:": "qq",
    "qq\uff1a": "qq",
    "QQ\uff1a": "qq",
    "b\u7ad9:": "bilibili",
    "B\u7ad9:": "bilibili",
    "bili:": "bilibili",
    "BILI:": "bilibili",
    "b\u7ad9\uff1a": "bilibili",
    "B\u7ad9\uff1a": "bilibili",
    "bili\uff1a": "bilibili",
    "\u7f51\u6613:": "netease",
    "\u7f51\u6613\uff1a": "netease",
    "netease:": "netease",
    "netease\uff1a": "netease",
}


def parse_platform_prefix(keyword: str) -> tuple[str, str]:
    """从关键词中解析平台前缀，返回 (platform, clean_keyword)。"""
    for prefix, platform in _PLATFORM_PREFIX_MAP.items():
        if keyword.startswith(prefix):
            return platform, keyword[len(prefix):].strip()
    return "", keyword


def _music_auto_play_enabled() -> bool:
    try:
        from web.config import MUSIC_CONFIG
        return bool(MUSIC_CONFIG.get("auto_play_enabled", True))
    except Exception:
        return True


def _music_default_volume() -> int:
    try:
        from web.config import default_music_volume
        return default_music_volume()
    except Exception:
        return 50


class MusicHandler:
    """音乐功能处理器。
    队列按域隔离，每个域拥有独立的 QueueManager。
    语音连接同一时刻只有一个（Agora 限制），通过 _voice_channel_area 标识当前所在域。"""

    def __init__(
        self,
        sender: SenderGateway,
        voice: Any | None = None,
        supervisor=None,
    ):
        self.supports_interactive_selection = True
        self.sender = sender
        self.voice = voice
        self._supervisor = supervisor
        self.netease = NeteaseCloud()
        self._queue_cache: dict[str, QueueManager] = {}
        self.names = NameResolver()
        self._playback_lock = asyncio.Lock()
        self._voice_lock = asyncio.Lock()
        self._playback_generation = 0
        self._service_stop_event = asyncio.Event()
        self._auto_play_task: asyncio.Task[None] | None = None
        self._stream_tasks: set[asyncio.Task[None]] = set()
        self._state_listeners: list[Callable[[str], None]] = []
        self._background_area_cache: tuple[str, float] = ("", 0.0)
        self._liked_cache: list = []
        self._liked_ids_cache: list = []
        # 按 (area, channel) 记录最近一次 /like list 展示时的歌曲 ID 列表快照，
        # 避免 Web 端刷新共享缓存后聊天里仍可见的旧编号错位播到别的歌。
        self._liked_list_snapshots: dict[tuple[str, str], list] = {}
        self._play_start_time: float = 0
        self._play_duration: float = 0
        self._voice_channel_id: str | None = None
        self._voice_channel_area: str | None = None
        self._voice_enter_time: float = 0
        self._playlist_idle_since: float = 0
        self._web_link_released_due_to_idle: bool = False
        self._released_web_token: str = ""
        self.playback = PlaybackEngine(self)
        self._web_control = WebControlExecutor(self)
        self.platforms = PlatformRegistry()
        self.platforms.register(self.netease)
        self._init_extra_platforms()

        # 登录账号"我喜欢的音乐"本地搜索索引：/bf 时优先在这里命中，
        # 命中可省一次 cloudsearch 。索引在后台懒加载，
        # 不阻塞启动；30 分钟过期后下一次 /bf 会触发后台刷新。
        self._liked_search_index: list[dict] = []
        self._liked_search_loaded_at: float = 0.0
        self._liked_search_last_attempt_at: float = 0.0
        self._liked_probe_at: float = 0.0
        self._liked_refresh_task: asyncio.Task[None] | None = self._create_task(
            self._refresh_liked_search_index(),
            name="music-liked-index-refresh",
        )

        # 封面下载+上传 side channel：首次播放某首歌时，封面没缓存
        # 需要 1-3s 的"下载封面 + 申请 OSS 签名 + 上传"同步阻塞；
        # 通过在搜索成功后立即后台预热，使其与 voice 加入/队列写入并行，
        # 真正发消息时直接取结果，能省掉这段串行延迟。
        # song_data 要进 Redis 不能塞 Event，故用 (platform, song_id)
        # 作 key 的进程内注册表承载 future。
        self._cover_prefetch: dict[str, asyncio.Task[tuple[list, int | None, bool]]] = {}
        # 活跃域由异步侧刷新，供同步的 queue 属性读取。
        self._active_area_cache: str = ""

    def _create_task(self, awaitable: Any, *, name: str) -> asyncio.Task[Any]:
        if self._supervisor is not None:
            return self._supervisor.create(awaitable, name=name)
        return asyncio.create_task(awaitable, name=name)

    def _get_queue(self, area: str) -> QueueManager:
        """获取域隔离的 QueueManager（带缓存）。"""
        area = (area or "").strip()
        if not area:
            raise ValueError("播放域不能为空")
        if area not in self._queue_cache:
            self._queue_cache[area] = QueueManager(area=area)
        return self._queue_cache[area]

    def _resolve_background_area(self) -> str:
        """同步解析后台播放域：只读缓存与配置，不做任何 I/O。

        ``queue`` 是属性，无法 await，所以活跃域和已加入域都取异步侧刷新的缓存；
        需要真正探测时用 ``_resolve_background_area_async``。
        """
        cached_joined, cached_at = self._background_area_cache
        joined = cached_joined if cached_joined and time.monotonic() - cached_at < 300 else ""
        return PlaybackAreaResolver(
            active_area_reader=lambda: self._active_area_cache,
            default_area_reader=lambda: str(OOPZ_CONFIG.get("default_area") or ""),
            joined_area_reader=lambda: joined,
        ).admin().value

    async def _resolve_background_area_async(self) -> str:
        """解析后台播放域，并刷新供同步侧使用的缓存。"""
        try:
            self._active_area_cache = await get_active_area(
                redis_client=await get_redis_client()
            )
        except Exception:
            logger.debug("读取 Web 活跃域失败", exc_info=True)

        cached, cached_at = self._background_area_cache
        now = time.monotonic()
        if not cached or now - cached_at >= 300:
            try:
                areas = await self.sender.bot.areas.get_joined_areas()
                area = areas[0].area_id.strip() if areas else ""
                if area:
                    self._background_area_cache = (area, now)
            except Exception:
                logger.debug("后台播放域自动探测失败", exc_info=True)

        return self._resolve_background_area()

    @property
    def queue(self) -> QueueManager:
        """返回当前播放域队列；无域时明确拒绝，绝不落到全局播放键。"""
        area = self._voice_channel_area or self._resolve_background_area()
        if not area:
            from music import PlaybackAreaUnavailable

            raise PlaybackAreaUnavailable(PlaybackAreaUnavailable.message)
        return self._get_queue(area)

    async def _mark_web_active_area(self, area: str = "", queue: QueueManager | None = None) -> None:
        """让 Web 播放器跟随当前真正播放的域。"""
        area = (area or "").strip()
        if not area:
            return
        self._active_area_cache = area
        self._web_link_released_due_to_idle = False
        self._released_web_token = ""
        try:
            q = queue or self._get_queue(area)
            await set_active_area(area, redis_client=await q.client())
        except Exception as e:
            logger.debug(f"写入 Web 播放器活跃域失败: {e}")

    def _init_extra_platforms(self) -> None:
        """初始化并注册 QQ 音乐和 B 站平台（仅在配置启用时）。"""
        try:
            from music.qq import QQMusic
            qq = QQMusic()
            if qq.enabled:
                self.platforms.register(qq)
                logger.info("QQ 音乐平台已注册")
        except Exception as e:
            logger.debug("QQ 音乐平台初始化跳过: %s", e)
        try:
            from music.bilibili import BilibiliMusic
            bili = BilibiliMusic()
            if bili.enabled:
                self.platforms.register(bili)
                logger.info("B 站音乐平台已注册")
        except Exception as e:
            logger.debug("B 站音乐平台初始化跳过: %s", e)

    async def refresh_platforms(self, changed_groups=None) -> dict:
        """后台配置变更后仅刷新实际变化的平台实例，并安全关闭旧客户端。"""
        all_groups = {"netease", "qq_music", "bilibili_music"}
        groups = all_groups if changed_groups is None else (set(changed_groups) & all_groups)
        if not groups:
            return {
                "available": True,
                "refreshed": False,
                "platforms": list(self.platforms.available.keys()),
            }

        old_clients: list[Any] = []
        if "netease" in groups:
            old_netease = getattr(self, "netease", None)
            if old_netease is not None:
                old_clients.append(old_netease)
            old_registered = self.platforms.unregister("netease")
            if old_registered is not None:
                old_clients.append(old_registered)
            self.netease = NeteaseCloud()
            self.platforms.register(self.netease)
            self.clear_liked_cache(clear_snapshots=True)

        if "qq_music" in groups:
            old_qq = self.platforms.unregister("qq")
            if old_qq is not None:
                old_clients.append(old_qq)
            try:
                from music.qq import QQMusic

                qq = QQMusic()
                if qq.enabled:
                    self.platforms.register(qq)
                    logger.info("QQ 音乐平台已注册")
            except Exception as e:
                logger.debug("QQ 音乐平台初始化跳过: %s", e)

        if "bilibili_music" in groups:
            old_bili = self.platforms.unregister("bilibili")
            if old_bili is not None:
                old_clients.append(old_bili)
            try:
                from music.bilibili import BilibiliMusic

                bili = BilibiliMusic()
                if bili.enabled:
                    self.platforms.register(bili)
                    logger.info("B 站音乐平台已注册")
            except Exception as e:
                logger.debug("B 站音乐平台初始化跳过: %s", e)

        seen_ids: set[int] = set()
        for client in old_clients:
            if id(client) in seen_ids:
                continue
            seen_ids.add(id(client))
            closer = getattr(client, "close", None)
            if closer is not None:
                await closer()

        return {
            "available": True,
            "refreshed": True,
            "refreshed_groups": sorted(groups),
            "platforms": list(self.platforms.available.keys()),
        }

    async def _get_web_link(self, area: str = "", *, mark_active: bool = True) -> str:
        """获取 Web 播放器链接（按需生成随机访问令牌）。"""
        q = self._get_queue(area)
        redis_client = await q.client()
        if mark_active:
            await self._mark_web_active_area(area, queue=q)
        link = await _web_player_link(redis_client=redis_client, area=q.area)
        if link:
            self._web_link_released_due_to_idle = False
            self._released_web_token = ""
        return link

    async def _release_web_link_if_needed(self, queue: QueueManager, *, idle: bool) -> None:
        """沿用播放监控在锁内取得的队列状态，空闲超时后释放 Web 访问链接。"""
        timeout = int(WEB_PLAYER_CONFIG.get("link_idle_release_seconds", 1800) or 0)
        if not idle or timeout <= 0:
            self._playlist_idle_since = 0
            self._web_link_released_due_to_idle = False
            self._released_web_token = ""
            return

        if self._playlist_idle_since <= 0:
            self._playlist_idle_since = time.time()
            return
        if time.time() - self._playlist_idle_since < timeout:
            return
        try:
            client = await queue.client()
            token = await get_token(redis_client=client)
            if not token:
                self._web_link_released_due_to_idle = True
                return
            if self._web_link_released_due_to_idle and token == self._released_web_token:
                return
            self._web_link_released_due_to_idle = False
            since_access = await seconds_since_access(redis_client=client)
            if since_access < timeout:
                logger.debug("播放列表空闲但播放器 %.0fs 前仍在使用，暂不释放链接", since_access)
                return
            await clear_token(redis_client=client)
            self._released_web_token = token
            self._web_link_released_due_to_idle = True
            logger.info("播放列表空闲超时且播放器无人使用，已释放 Web 访问链接令牌")
        except Exception as e:
            logger.debug(f"释放 Web 播放器链接令牌失败: {e}")

    # ------------------------------------------------------------------
    # 公共命令
    # ------------------------------------------------------------------

    async def _voice_busy_message(self, target_channel: str, target_area: str) -> str:
        """检查当前语音频道是否正被其他会话占用（播放、加载或暂停中均视为忙碌）。"""
        current_channel = self._voice_channel_id
        current_area = str(self._voice_channel_area or "").strip()
        if not current_channel:
            return ""
        if current_channel == target_channel and current_area == str(target_area or "").strip():
            return ""
        current_queue = self._get_queue(current_area) if current_area else None
        if current_queue is None or await self.playback.is_playing(queue=current_queue):
            return (
                f"Bot 正在 {self.names.channel(current_channel)} 播放中，"
                "请等播完或到该频道使用 /st 停止。"
            )
        return ""

    async def _do_enter_voice(
        self, voice_channel_id: str, area: str, *, check_stale: bool = True,
    ) -> dict:
        """由 SDK Voice 完成 Oopz 进入、Agora 连接及失败回滚。"""
        if not self.voice or not self.voice.available:
            return {"error": "voice_unavailable"}
        area = str(area or "").strip()
        if getattr(self, "_playback_lock", None) is None:
            self._playback_lock = asyncio.Lock()
        async with self._playback_lock, self._voice_lock:
            from_channel = self._voice_channel_id or ""
            from_area = str(self._voice_channel_area or "").strip()
            if self._voice_channel_id and (
                self._voice_channel_id != voice_channel_id
                or from_area != area
            ):
                busy_msg = await self._voice_busy_message(voice_channel_id, area)
                if busy_msg:
                    return {"error": busy_msg, "busy": True}
                await self._leave_current_voice_channel_locked()
                if from_area:
                    await self.playback.clear_current_playback(from_area, self._get_queue(from_area))
                    self.playback.notify_playing_state_stopped()
                    self.notify_state_changed(from_area)
            try:
                if not self._voice_channel_id and check_stale:
                    await self._cleanup_stale_voice_membership(area)
                sign = await self.voice.service.join(
                    area=area,
                    channel=voice_channel_id,
                    from_area=from_area,
                    from_channel=from_channel,
                )
            except Exception as exc:
                logger.warning("Bot 进入语音频道失败: %s", exc)
                return {"error": str(exc)}
            self._voice_channel_id = voice_channel_id
            self._voice_channel_area = area
            self._playback_generation += 1
            self._voice_enter_time = time.time()
            await self._restore_volume_from_redis()
            if area:
                await self._mark_web_active_area(area)
            ended = getattr(self.voice, "playback_ended", None)
            if isinstance(ended, asyncio.Event):
                ended.set()
            logger.info("Bot 已进入语音频道: %s", self.names.channel(voice_channel_id))
            return {"status": True, "sign": sign}

    async def _check_and_enter_voice_channel(self, user: str, channel: str, area: str) -> str | None:
        """返回本次点歌实际进入的语音频道，供歌曲准备完毕后核对。"""
        if not self.voice or not self.voice.available:
            await self.sender.send_message(
                "语音推流功能未启用或初始化失败，无法播放音乐。",
                channel=channel, area=area,
            )
            return None

        try:
            # SDK 的单人查询也会获取全域成员，一次查出点歌人和 Bot 所在的频道。
            members = await self.sender.bot.channels.get_voice_channel_members(area)
            bot_uid = self._current_bot_uid()
            channels = {
                member.uid: channel_id
                for channel_id, people in members.channel_members.items()
                for member in people
                if member.uid in (user, bot_uid)
            }
            voice_ch_id = channels.get(user)
        except Exception as exc:
            logger.warning("查询点歌用户语音频道失败: %s", exc)
            await self.sender.send_message(
                "查询语音频道失败，请稍后再试。", channel=channel, area=area,
            )
            return None
        if not voice_ch_id:
            await self.sender.send_message(
                "请先加入一个语音频道，Bot 会跟随你进入并放歌。",
                channel=channel, area=area,
            )
            return None

        if self._voice_channel_id == voice_ch_id and self._voice_channel_area == area:
            if await self._still_registered_in_voice(voice_ch_id, area, actual=channels.get(bot_uid, "")):
                return voice_ch_id
            logger.info("语音会话已失效，重新进入频道")
            await self._reset_stale_voice_session(
                self._voice_channel_area or area,
                expected_channel=voice_ch_id,
            )
        busy_msg = await self._voice_busy_message(voice_ch_id, area)
        if busy_msg:
            await self.sender.send_message(busy_msg, channel=channel, area=area)
            return None
        data = await self._do_enter_voice(voice_ch_id, area, check_stale=bot_uid in channels)
        if "error" in data:
            error_text = (
                str(data["error"])
                if data.get("busy")
                else f"进入语音频道失败: {data['error']}，请稍后再试。"
            )
            await self.sender.send_message(
                error_text,
                channel=channel, area=area,
            )
            return None
        return voice_ch_id

    async def enter_voice_channel(self, voice_channel_id: str, area: str) -> dict:
        if not self.voice or not self.voice.available:
            return {"error": "voice_unavailable"}

        voice_channel_id = (voice_channel_id or "").strip()
        area = (area or "").strip()
        if not voice_channel_id:
            return {"error": "missing_channel"}
        if not area:
            return {"error": "missing_area"}

        if self._voice_channel_id == voice_channel_id and self._voice_channel_area == area:
            if await self._still_registered_in_voice(voice_channel_id, area):
                await self._mark_web_active_area(area)
                ended = getattr(self.voice, "playback_ended", None)
                if isinstance(ended, asyncio.Event):
                    ended.set()
                return {"status": True}
            logger.info("语音会话已失效，重新进入频道")
            await self._reset_stale_voice_session(
                self._voice_channel_area or area,
                expected_channel=voice_channel_id,
            )

        busy_msg = await self._voice_busy_message(voice_channel_id, area)
        if busy_msg:
            return {"error": busy_msg, "busy": True}

        return await self._do_enter_voice(voice_channel_id, area)

    async def _reset_stale_voice_session(
        self,
        old_area: str,
        *,
        expected_channel: str = "",
    ) -> None:
        """断开失效的语音会话，清理当前曲目和进度，保留待播队列。"""
        if getattr(self, "_playback_lock", None) is None:
            self._playback_lock = asyncio.Lock()
        normalized_area = str(old_area or "").strip()
        expected_ch = str(expected_channel or "").strip()
        reset_done = False
        async with self._playback_lock:
            if expected_ch and (
                self._voice_channel_id != expected_ch
                or str(self._voice_channel_area or "").strip() != normalized_area
            ):
                return
            await self._leave_current_voice_channel()
            if normalized_area:
                self._advance_playback_generation_locked()
                await self.playback.clear_current_playback(
                    normalized_area,
                    self._get_queue(normalized_area),
                )
            reset_done = True
        if reset_done and normalized_area:
            self.playback.notify_playing_state_stopped()
            self.notify_state_changed(normalized_area)

    async def _restore_volume_from_redis(self) -> None:
        if not self.voice or not self.voice.available:
            return
        try:
            raw = await (await get_redis_client()).get(KEY_VOLUME)
        except Exception as e:
            logger.debug(f"读取 {KEY_VOLUME} 失败，跳过音量恢复: {e}")
            return
        if raw is None:
            vol = _music_default_volume()
            source = "默认配置"
        else:
            try:
                vol = redis_int(raw, field="播放音量")
                source = "Redis"
            except (TypeError, ValueError):
                vol = _music_default_volume()
                source = "默认配置"
        vol = max(0, min(100, vol))
        try:
            await self.voice.service.set_volume(vol)
            logger.debug(f"已从{source}应用播放音量: {vol}")
        except Exception as e:
            logger.debug(f"恢复音量失败: {e}")

    def _current_bot_uid(self) -> str:
        bot = getattr(self.sender, "bot", None)
        bot_config = getattr(bot, "config", None)
        uid = getattr(bot_config, "person_uid", None)
        if isinstance(uid, str):
            return uid.strip()
        return str(OOPZ_CONFIG.get("person_uid") or "").strip()

    async def _cleanup_stale_voice_membership(self, area: str) -> None:
        bot_uid = self._current_bot_uid()
        if not bot_uid:
            return
        try:
            stale_ch = await self.sender.bot.channels.get_voice_channel_for_user(area, bot_uid)
        except Exception as e:
            logger.debug(f"查询服务端残留语音状态失败，跳过清理: {e}")
            return
        if not stale_ch:
            return
        logger.info(f"检测到服务端残留: bot 仍登记在语音频道 {stale_ch}，先 leave 清理")
        try:
            result = await self.sender.bot.channels.leave_voice_channel(area, stale_ch, bot_uid)
            if not result.ok:
                raise RuntimeError(result.message or "退出语音频道被拒绝")
        except Exception as e:
            logger.warning(f"清理残留语音状态失败: {e}")

    async def _still_registered_in_voice(
        self, channel: str, area: str, actual: str | None = None,
    ) -> bool:
        if self.voice and await self.voice.service.get_state() == "idle":
            return False
        bot_uid = self._current_bot_uid()
        if not bot_uid:
            return True
        if actual is not None:
            return actual == channel
        try:
            actual = await self.sender.bot.channels.get_voice_channel_for_user(area, bot_uid)
        except Exception as e:
            logger.debug("校验语音成员身份失败，按仍在频道处理: %s", e)
            return True
        return str(actual or "") == channel

    async def _leave_current_voice_channel(self) -> None:
        """退出 Bot 当前所在的语音频道（与进房共用 _voice_lock 串行化）。"""
        async with self._voice_lock:
            await self._leave_current_voice_channel_locked()

    async def _leave_current_voice_channel_locked(self) -> None:
        """调用方须已持有 _voice_lock：退出 Bot 当前所在的语音频道。"""
        if not self._voice_channel_id:
            return

        channel_id = self._voice_channel_id
        self._playback_generation += 1

        try:
            # 先断开 Agora RTC 连接
            if self.voice and self.voice.available:
                self.voice.cancel_preloads()
                self.voice.set_playing(False)
                await self.voice.service.leave()
            logger.info("Bot 已退出语音频道: %s", self.names.channel(channel_id))
        finally:
            # 即使远端退房失败或超时，也清除本地播放会话，阻止自动播放监控继续续播。
            self._voice_channel_id = None
            self._voice_channel_area = None

    async def invalidate_voice_session(self) -> None:
        """语音服务销毁前使当前播放会话失效，避免旧推流任务继续写入旧频道。"""
        async with self._playback_lock:
            area = str(self._voice_channel_area or "").strip()
            self._advance_playback_generation_locked()
            self._play_start_time = 0
            self._play_duration = 0
            tasks = [task for task in tuple(self._stream_tasks) if not task.done()]
            for task in tasks:
                task.cancel()
            if self.voice is not None:
                self.voice.cancel_preloads()
                self.voice.set_playing(False)
            async with self._voice_lock:
                self._voice_channel_id = None
                self._voice_channel_area = None
                self._voice_enter_time = 0
            if area:
                await self.playback.clear_current_playback(area, self._get_queue(area))
            self.playback.notify_playing_state_stopped()
            self.notify_state_changed(area)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def play_netease(self, keyword: str, channel: str, area: str, user: str) -> None:
        """搜索网易云并播放或加入队列"""
        await self.play_song(keyword, "netease", channel, area, user)

    async def search_candidates(self, keyword: str, platform: str = _PLATFORM_NETEASE, limit: int = 5) -> list[dict]:
        """返回歌曲候选列表，用于交互式选择。"""
        resolved_platform = platform or _PLATFORM_NETEASE
        p = self.platforms.get(resolved_platform)
        if not p:
            return []
        return await p.search_many(keyword, limit=max(1, min(limit, 10)))

    async def search_best_candidate(self, keyword: str, platform: str = _PLATFORM_NETEASE) -> dict | None:
        resolved_platform = platform or _PLATFORM_NETEASE
        p = self.platforms.get(resolved_platform)
        if not p:
            return None
        if resolved_platform == _PLATFORM_NETEASE:
            try:
                liked_hit = await self._lookup_liked_song(keyword)
            except Exception as e:
                logger.debug("喜欢列表搜索异常 (%r): %s", keyword, e)
                liked_hit = None
            if liked_hit:
                logger.info(
                    "/bf 命中喜欢列表: keyword=%r → %s - %s (id=%s)",
                    keyword,
                    liked_hit.get("name"),
                    liked_hit.get("artists"),
                    liked_hit.get("id"),
                )
                return liked_hit
        try:
            return await p.search(keyword, limit=1)
        except Exception as e:
            logger.debug("快速搜索候选失败 (%s): %s", resolved_platform, e)
            return None

    @staticmethod
    def _build_song_data_from_platform_data(
        data: dict,
        platform: str,
        song_id,
        channel: str,
        area: str,
        user: str,
    ) -> dict:
        """把平台返回的歌曲信息统一转换为内部 song_data。"""
        duration_ms = data.get("duration", 0) or data.get("duration_ms", 0) or 0
        duration_text = data.get("durationText", "") or data.get("duration", "")
        return {
            "platform": platform,
            "song_id": str(data.get("id") or data.get("mid") or song_id),
            "name": data["name"],
            "artists": data["artists"],
            "album": data.get("album", ""),
            "url": data["url"],
            "cover": data.get("cover"),
            "duration": duration_text,
            "duration_ms": duration_ms,
            "attachments": [],
            "channel": channel,
            "area": area,
            "user": user,
        }

    async def _prepare_netease_choice(
        self, netease: NeteaseCloud, song: dict, song_id: int, channel: str, area: str, user: str,
    ) -> tuple[dict, str, str] | None:
        raw_duration = song.get("duration_ms") or song.get("duration", 0)
        netease.prefetch_lyrics(song_id)

        async def prepare() -> dict | None:
            url = await netease.get_song_url(
                song_id,
                expected_duration_ms=raw_duration if type(raw_duration) is int else 0,
                song_name=str(song["name"]),
            )
            if not url:
                return None
            data = self._build_song_data_from_platform_data(
                dict(song, url=url), _PLATFORM_NETEASE, song_id, channel, area, user,
            )
            self._kickoff_cover_prefetch(data)
            return data

        # 已有会话时先确认歌曲可播，再考虑切换频道。
        if self._voice_channel_id:
            data, name = await asyncio.gather(prepare(), self._requester_name(user))
            voice_channel = await self._check_and_enter_voice_channel(user, channel, area) if data else None
        else:
            generation = self._playback_generation
            data, voice_channel, name = await asyncio.gather(
                prepare(), self._check_and_enter_voice_channel(user, channel, area), self._requester_name(user),
            )
            if not voice_channel:
                return None
            if data is None:
                # 只退出本次新进且还没有开始播放的频道。
                async with self._playback_lock:
                    if (
                        self._playback_generation == generation + 1
                        and self._voice_channel_id == voice_channel
                        and self._voice_channel_area == area
                    ):
                        await self._leave_current_voice_channel()
        if data is None:
            detail = netease.last_song_url_error or "无法获取播放链接"
            await self.sender.send_message(f"错误: {detail}", channel=channel, area=area)
            return None
        return (data, voice_channel, name) if voice_channel else None

    async def play_song_choice(
        self,
        song: dict,
        channel: str,
        area: str,
        user: str,
        *,
        on_committed: Callable[[], None] | None = None,
    ) -> bool:
        """播放用户从候选列表中选中的歌曲，提交成功返回 True。"""
        platform = song.get("platform") or _PLATFORM_NETEASE
        p = self.platforms.get(platform)
        if not p:
            await self.sender.send_message(f"错误: 未知或未启用的音乐平台: {platform}", channel=channel, area=area)
            return False
        song_id = song.get("id") or song.get("song_id") or song.get("mid")
        if not song_id:
            await self.sender.send_message("错误: 无法识别歌曲 ID", channel=channel, area=area)
            return False

        has_metadata = song.get("name") and song.get("artists")
        if platform == _PLATFORM_NETEASE and has_metadata and not song.get("url"):
            try:
                netease_song_id = int(str(song_id))
            except ValueError:
                await self.sender.send_message("错误: 网易云歌曲 ID 无效", channel=channel, area=area)
                return False
            prepared = await self._prepare_netease_choice(
                cast(NeteaseCloud, p), song, netease_song_id, channel, area, user,
            )
            if prepared is None:
                return False
            song_data, voice_channel, user_name = prepared
        else:
            if song.get("url"):
                data = song
            elif has_metadata:
                url = await p.get_song_url(song_id)
                if not url:
                    detail = getattr(p, "last_song_url_error", "") or "无法获取播放链接"
                    await self.sender.send_message(f"错误: {detail}", channel=channel, area=area)
                    return False
                data = dict(song, url=url)
            else:
                result = await p.summarize_by_id(song_id)
                if result["code"] != "success":
                    await self.sender.send_message(f"错误: {result['message']}", channel=channel, area=area)
                    return False
                data = result["data"]

            song_data = self._build_song_data_from_platform_data(data, platform, song_id, channel, area, user)
            self._kickoff_cover_prefetch(song_data)
            voice_channel = await self._check_and_enter_voice_channel(user, channel, area)
            if not voice_channel:
                return False
            user_name = await self._requester_name(user)
        result = await self._commit_song_request(
            song_data, voice_channel, prefix=f"{user_name} 从搜歌结果中选择了"
        )
        committed = result.get("code") == "success"
        if committed and on_committed is not None:
            on_committed()
        await self.sender.send_message(text=result["message"], attachments=result.get("attachments", []), channel=channel, area=area)
        return committed

    async def play_song(self, keyword: str, platform: str, channel: str, area: str, user: str) -> None:
        """通用的多平台点歌入口。"""
        voice_channel, result = await asyncio.gather(
            self._check_and_enter_voice_channel(user, channel, area),
            self._prepare_song_request(keyword, channel, area, user, platform=platform),
        )
        if result["code"] != "success":
            await self.sender.send_message(f"错误: {result['message']}", channel=channel, area=area)
            return

        if not voice_channel:
            return

        result = await self._commit_song_request(result["song_data"], voice_channel)

        text = result["message"]
        attachments = result.get("attachments", [])
        await self.sender.send_message(text=text, attachments=attachments, channel=channel, area=area)

    async def play_next(self, channel: str, area: str, user: str) -> None:
        """播放队列中的下一首"""
        error_reply = ""
        next_song: dict | None = None
        async with self._playback_lock:
            session = self._playback_snapshot_locked()
            if session.area is None or session.channel is None:
                error_reply = "Bot 当前不在语音频道，请先用 /bf 点歌或让 Bot 跟随进入语音频道。"
            elif session.area.value != str(area or "").strip():
                error_reply = "Bot 当前正在其他域播放，已拒绝跨域切歌。"
            else:
                q = self._get_queue(area)
                try:
                    next_song, source = await self._dequeue_manual_next(queue=q, allow_autoplay=False)
                except Exception as exc:
                    logger.warning("切歌读取队列失败: %s", exc)
                    error_reply = "读取队列失败，请稍后重试"
                else:
                    if not next_song:
                        error_reply = "队列为空，没有下一首了"
                    else:
                        next_song["channel"] = channel
                        next_song["area"] = area

                        stopped_old = False
                        try:
                            if self.voice and self.voice.available:
                                await self.voice.service.stop()
                                self.voice.set_playing(False)
                                stopped_old = True
                            session = self._advance_playback_generation_locked()
                            self._play_start_time = 0
                            self._play_duration = 0
                            await self.playback.set_current_song(next_song, area, q)
                        except Exception as exc:
                            logger.warning("聊天切歌失败 area=%s: %s", area, exc)
                            if source == "queue":
                                try:
                                    await q.requeue_front(next_song)
                                except Exception as requeue_exc:
                                    logger.warning(
                                        "聊天切歌失败后回退待播歌曲失败 area=%s: %s",
                                        area,
                                        requeue_exc,
                                    )
                            if stopped_old:
                                await self.playback.clear_current_playback(area, q)
                                self.notify_state_changed(area)
                            self.playback.notify_playing_state_stopped()
                            next_song = None
                            error_reply = "切换下一首失败，请稍后重试"
                        else:
                            self.playback.start_stream_task(next_song, session)
                            await self.playback.preload_next_song_if_any(queue=q)

        if error_reply:
            await self.sender.send_message(error_reply, channel=channel, area=area)
            return
        if next_song is None:
            return

        attachments = await self.playback.ensure_notify_attachments(next_song)
        text = await self.playback.build_now_playing_text("切换到下一首", next_song)
        await self.sender.send_message(text=text, attachments=attachments, channel=channel, area=area)

    async def show_queue(self, channel: str, area: str) -> None:
        """显示当前队列"""
        q = self._get_queue(area)
        queue_list = await q.get_queue(0, 9)
        if queue_list:
            total = await q.get_queue_length()
            lines = [f"{i}. {s['name']} - {s.get('artists', '未知')}" for i, s in enumerate(queue_list, 1)]
            msg = "当前队列（前10首）:\n" + "\n".join(lines) + f"\n\n总计: {total} 首"
            await self.sender.send_message(msg, channel=channel, area=area)
        else:
            await self.sender.send_message("队列为空", channel=channel, area=area)

    async def show_liked_list(self, channel: str, area: str, page: int = 1) -> None:
        """显示喜欢的音乐列表（每页 20 首）"""
        netease = self.netease
        uid = await netease.get_user_id()
        if self.netease is not netease:
            return
        if not uid:
            await self.sender.send_message("无法获取网易云账号信息，请检查 Cookie 是否过期", channel=channel, area=area)
            return

        # 刷新缓存
        if not self._liked_ids_cache:
            fetched_ids = await netease.get_liked_ids(uid)
            if self.netease is not netease:
                return
            self._liked_ids_cache = fetched_ids
            liked_ids = list(fetched_ids)
        else:
            liked_ids = list(self._liked_ids_cache)

        if not liked_ids:
            await self.sender.send_message("你的喜欢列表为空", channel=channel, area=area)
            return

        total = len(liked_ids)
        per_page = _LIKED_PER_PAGE
        total_pages = (total + per_page - 1) // per_page
        page = max(1, min(page, total_pages))

        start = (page - 1) * per_page
        end = min(start + per_page, total)
        page_ids = liked_ids[start:end]

        # 批量获取歌曲详情，按原始 ID 顺序对齐全局编号
        details = await netease.get_song_details_batch(page_ids)
        if self.netease is not netease:
            return
        if not details:
            await self.sender.send_message("获取歌曲信息失败，请稍后再试", channel=channel, area=area)
            return

        details_by_id: dict[str, dict] = {}
        for song in details:
            sid = song.get("id")
            if sid is not None:
                details_by_id[str(sid)] = song

        ordered_details: list[dict] = []
        lines = [f"喜欢的音乐 (第 {page}/{total_pages} 页，共 {total} 首):"]
        for i, raw_id in enumerate(page_ids, start + 1):
            song = details_by_id.get(str(raw_id))
            if song is None:
                lines.append(f"  {i}. [详情不可用] (ID: {raw_id})")
            else:
                ordered_details.append(song)
                lines.append(f"  {i}. {song['name']} - {song['artists']}  [{song['durationText']}]")

        lines.append("\n用法: /like play <编号> 播放指定歌曲")
        lines.append("      /like list <页码> 翻页")

        await self.sender.send_message("\n".join(lines), channel=channel, area=area)

        # 发送期间如果网易云客户端已被热更新替换（切换账号），不能把旧账号的列表写回缓存和快照。
        if self.netease is not netease:
            return

        # 列表消息真正发送成功后再更新当前频道的编号快照；发送失败时保留频道里仍可见的旧编号。
        self._liked_cache = ordered_details
        snapshot_key = (str(area), str(channel))
        if snapshot_key not in self._liked_list_snapshots and len(self._liked_list_snapshots) >= 64:
            self._liked_list_snapshots.pop(next(iter(self._liked_list_snapshots)))
        self._liked_list_snapshots[snapshot_key] = liked_ids

    async def play_liked_by_index(self, index: int, channel: str, area: str, user: str) -> None:
        """通过列表编号播放喜欢的歌曲"""
        voice_channel = await self._check_and_enter_voice_channel(user, channel, area)
        if not voice_channel:
            return
        snapshot = self._liked_list_snapshots.get((str(area), str(channel)))
        if not snapshot:
            await self.sender.send_message("请先使用 /like list 查看列表", channel=channel, area=area)
            return

        total = len(snapshot)
        if index < 1 or index > total:
            await self.sender.send_message(f"编号超出范围，请输入 1-{total}", channel=channel, area=area)
            return

        song_id = snapshot[index - 1]
        song_data = await self._fetch_netease_song_data(song_id, channel, area, user)
        if not song_data:
            await self.sender.send_message("获取歌曲失败，请稍后再试", channel=channel, area=area)
            return
        self._kickoff_cover_prefetch(song_data)

        user_name = await self._requester_name(user)
        result = await self._commit_song_request(
            song_data, voice_channel, prefix=f"{user_name} 从喜欢列表点播了"
        )
        await self.sender.send_message(
            text=result["message"],
            attachments=result.get("attachments", []),
            channel=channel,
            area=area,
        )

    async def play_liked(self, channel: str, area: str, user: str, count: int = 1) -> None:
        """从登录账号的喜欢列表中随机选歌播放"""
        voice_channel = await self._check_and_enter_voice_channel(user, channel, area)
        if not voice_channel:
            return
        uid = await self.netease.get_user_id()
        if not uid:
            await self.sender.send_message("无法获取网易云账号信息，请检查 Cookie 是否过期", channel=channel, area=area)
            return

        liked_ids = await self.netease.get_liked_ids(uid)
        if not liked_ids:
            await self.sender.send_message("你的喜欢列表为空", channel=channel, area=area)
            return

        count = min(count, 20, len(liked_ids))
        selected = random.sample(liked_ids, count)

        success_count = 0
        first_text: str | None = None
        first_attachments: list = []
        session_changed_message = ""
        normalized_area = str(area or "").strip()

        user_name = await self._requester_name(user)
        prefix = f"{user_name} 随机播放了喜欢的音乐"

        for song_id in selected:
            song_data = await self._fetch_netease_song_data(song_id, channel, area, user)
            if not song_data:
                logger.warning(f"喜欢列表歌曲获取失败 (ID: {song_id})")
                continue

            if success_count == 0:
                self._kickoff_cover_prefetch(song_data)
                result = await self._commit_song_request(song_data, voice_channel, prefix=prefix)
                if result.get("code") != "success":
                    session_changed_message = str(
                        result.get("message") or "播放域已发生变化，本次点歌未提交，请重试。"
                    )
                    break
                first_text = result["message"]
                first_attachments = result.get("attachments", [])
                success_count += 1
            else:
                async with self._playback_lock:
                    session = self._playback_snapshot_locked()
                    if (
                        session.area is None
                        or session.area.value != normalized_area
                        or session.channel != voice_channel
                    ):
                        session_changed_message = "播放域或语音频道已切换，剩余歌曲已停止入队。"
                        break
                    await self._get_queue(normalized_area).add_to_queue(song_data)
                success_count += 1

        if success_count == 0:
            await self.sender.send_message(
                session_changed_message or "随机选歌失败，请稍后再试",
                channel=channel,
                area=area,
            )
            return

        if success_count > 1:
            self.notify_state_changed(normalized_area)
            await self.playback.preload_next_song_if_any(queue=self._get_queue(normalized_area))

        if first_text is None:
            raise RuntimeError("喜欢列表首首歌曲提交成功但未生成通知文本")
        if count > 1 and success_count > 1:
            first_text += f"\n(共 {success_count} 首已加入队列)"
        if session_changed_message:
            first_text += f"\n({session_changed_message})"

        await self.sender.send_message(text=first_text, attachments=first_attachments, channel=channel, area=area)

    async def forget_area(self, area: str) -> None:
        """退出域时清掉选域记录和当前播放，保留待播队列。"""
        if self._active_area_cache == area:
            self._active_area_cache = ""
        if self._background_area_cache[0] == area:
            self._background_area_cache = ("", 0.0)
        await self._stop_playback_in_area(area)

    async def _stop_playback_in_area(self, area: str) -> bool:
        async with self._playback_lock:
            session = self._playback_snapshot_locked()
            if session.area is None or session.area.value != str(area or "").strip():
                return False
            self._advance_playback_generation_locked()
            await self.playback.clear_current_playback(area, self._get_queue(area))
            if self.voice and self.voice.available:
                self.voice.cancel_preloads()
                self.voice.set_playing(False)
                try:
                    await self.voice.service.stop()
                except Exception as exc:
                    logger.debug("停止播放时停止音频失败: %s", exc)
            try:
                await self._leave_current_voice_channel()
            except Exception as exc:
                logger.warning("停止播放时退出语音频道失败: %s", exc)
            finally:
                self.playback.notify_playing_state_stopped()
                self.notify_state_changed(area)
            return True

    async def stop_play(self, channel: str, area: str) -> None:
        """停止播放并退出语音频道"""
        if not await self._stop_playback_in_area(area):
            await self.sender.send_message(
                "Bot 当前未在该域播放，已拒绝跨域停止。",
                channel=channel,
                area=area,
            )
            return
        await self.sender.send_message("已停止播放，Bot 已退出语音频道", channel=channel, area=area)

    async def get_play_mode(self, queue=None) -> str:
        """读取当前播放模式；未配置时默认列表循环。"""
        q = queue or self.queue
        mode = await q.get_play_mode()
        return mode if mode in _VALID_PLAY_MODES else PLAY_MODE_LIST

    async def set_play_mode(self, mode: str, queue=None) -> None:
        """设置播放模式。"""
        if mode not in _VALID_PLAY_MODES:
            raise ValueError(f"无效播放模式: {mode}")
        q = queue or self.queue
        await q.set_play_mode(mode)
        self.notify_state_changed(getattr(q, "area", ""))

    async def _build_autoplay_song(self, current_song: dict | None) -> dict | None:
        netease = self.netease
        uid = await netease.get_user_id()
        if not uid or self.netease is not netease:
            return None
        if not self._liked_ids_cache:
            liked_ids = await netease.get_liked_ids(uid)
            if self.netease is not netease:
                return None
            self._liked_ids_cache = liked_ids
        if not self._liked_ids_cache:
            return None
        song_id = random.choice(self._liked_ids_cache)
        result = await netease.summarize_by_id(song_id)
        if self.netease is not netease or result["code"] != "success":
            return None
        data = result["data"]
        inherited = current_song or {}
        return {
            "platform": _PLATFORM_NETEASE,
            "song_id": str(song_id),
            "name": data["name"],
            "artists": data["artists"],
            "album": data.get("album", ""),
            "url": data["url"],
            "cover": data.get("cover"),
            "duration": data.get("durationText", ""),
            "duration_ms": data.get("duration", 0),
            "attachments": [],
            "channel": inherited.get("channel", ""),
            "area": inherited.get("area", ""),
            "user": inherited.get("user", ""),
        }

    _LIKED_SEARCH_TTL = 1800  # 30 分钟
    _LIKED_SEARCH_RETRY_INTERVAL = 60  # 失败或空列表后 60 秒再重试重建

    async def _refresh_liked_search_index(self) -> None:
        """后台刷新喜欢列表索引；失败静默回退到原有全网搜索。"""
        self._liked_search_last_attempt_at = time.time()
        netease = self.netease
        try:
            uid = await netease.get_user_id()
            if self.netease is not netease:
                return
            if not uid:
                logger.debug("未登录或获取 uid 失败，跳过喜欢列表索引加载")
                return
            details = await netease.get_all_liked_song_details(uid)
            if self.netease is not netease:
                return
            if not details:
                logger.debug("喜欢列表为空或拉取失败，跳过索引加载")
                return
            self._liked_search_index = details
            self._liked_search_loaded_at = time.time()
            self._liked_probe_at = self._liked_search_loaded_at
            logger.info(f"喜欢列表索引已加载: {len(details)} 首")
        except Exception as e:
            logger.warning(f"加载喜欢列表索引失败: {e}")

    @staticmethod
    def _match_liked_in(songs: list[dict], keyword: str) -> dict | None:
        if not keyword or not keyword.strip() or not songs:
            return None
        kw = keyword.strip().lower()
        kw_tokens = [t for t in kw.split() if t]

        exact: list[dict] = []
        prefix_name: list[dict] = []
        contains_full: list[dict] = []
        token_match: list[dict] = []
        for song in songs:
            name = (song.get("name") or "").strip().lower()
            artists = (song.get("artists") or "").strip().lower()
            album = (song.get("album") or "").strip().lower()
            if not name:
                continue
            if name == kw:
                exact.append(song)
                continue
            if kw in name:
                prefix_name.append(song)
                continue
            full = f"{name} - {artists}"
            if kw in full:
                contains_full.append(song)
                continue
            haystack = f"{name} {artists} {album}"
            if len(kw_tokens) > 1 and all(tok in haystack for tok in kw_tokens):
                token_match.append(song)

        for bucket in (exact, prefix_name, contains_full, token_match):
            if bucket:
                bucket.sort(key=lambda s: len(s.get("name") or ""))
                return bucket[0]
        return None

    async def _lookup_liked_song(self, keyword: str) -> dict | None:
        if not keyword or not keyword.strip():
            return None

        index = self._liked_search_index
        loaded_at = self._liked_search_loaded_at
        last_attempt_at = getattr(self, "_liked_search_last_attempt_at", 0.0)
        now = time.time()

        # 索引过期或被清空后后台重建（失败/空列表保留重试间隔），同一时刻只允许一个刷新任务在跑
        index_needs_rebuild = (
            not index and (last_attempt_at <= 0 or now - last_attempt_at >= self._LIKED_SEARCH_RETRY_INTERVAL)
        ) or (bool(loaded_at) and now - loaded_at > self._LIKED_SEARCH_TTL)
        refresh_idle = self._liked_refresh_task is None or self._liked_refresh_task.done()
        if index_needs_rebuild and refresh_idle:
            self._liked_refresh_task = self._create_task(
                self._refresh_liked_search_index(),
                name="music-liked-index-refresh",
            )

        hit = self._match_liked_in(index, keyword)
        if hit:
            return hit

        if not index:
            logger.debug("/bf 喜欢列表索引尚未就绪，跳过喜欢列表搜索")
            return None

        # 增量补漏：cache miss 时检查是否有新增 ID 可补；多数 /bf 本就不在喜欢列表里，需节流
        if now - self._liked_probe_at < self._NEW_LIKED_PROBE_INTERVAL:
            return None
        self._liked_probe_at = now
        return await self._lookup_in_new_liked(keyword, {s.get("id") for s in index if s.get("id")})

    _NEW_LIKED_PROBE_LIMIT = 200
    _NEW_LIKED_PROBE_INTERVAL = 60

    async def _lookup_in_new_liked(self, keyword: str, existing_ids: set) -> dict | None:
        """从 likelist 里找 cache 还没收录的新增 ID，按需拉详情匹配。"""
        netease = self.netease
        try:
            uid = await netease.get_user_id()
            if not uid or self.netease is not netease:
                return None
            all_ids = await netease.get_liked_ids(uid)
            new_ids = [i for i in all_ids if i not in existing_ids]
            if not new_ids:
                logger.debug(
                    "/bf 喜欢列表 miss 且无新增 ID，回退全网搜索: keyword=%r 索引大小=%d",
                    keyword, len(existing_ids),
                )
                return None
            # 仅拉前 N 条，避免一次 /bf 触发数百次 API
            probe = new_ids[: self._NEW_LIKED_PROBE_LIMIT]
            details: list[dict] = []
            for i in range(0, len(probe), 50):
                if self.netease is not netease:
                    return None
                chunk = probe[i:i + 50]
                got = await netease.get_song_details_batch(chunk)
                if got:
                    details.extend(got)
            if not details or self.netease is not netease:
                return None

            hit = self._match_liked_in(details, keyword)
            self._liked_search_index.extend(details)
            if not self._liked_search_loaded_at:
                self._liked_search_loaded_at = time.time()
            if hit:
                logger.info(
                    "/bf 喜欢列表增量补漏命中: 新增 %d 首 → %s - %s",
                    len(details), hit.get("name"), hit.get("artists"),
                )
            else:
                logger.debug(
                    "/bf 增量补漏后仍未命中: keyword=%r 新增 %d 首",
                    keyword, len(details),
                )
            return hit
        except Exception as e:
            logger.debug(f"增量喜欢列表查询失败: {e}")
            return None

    async def _dequeue_manual_next(
        self,
        queue=None,
        *,
        allow_autoplay: bool = False,
        defer_autoplay: bool = False,
    ) -> tuple[dict | None, str]:
        """聊天与网页手动切歌共用的出队逻辑。"""
        return await self._dequeue_next_song(
            natural_end=False,
            current_song=None,
            queue=queue,
            allow_autoplay=allow_autoplay,
            defer_autoplay=defer_autoplay,
        )

    async def _dequeue_next_song(
        self,
        natural_end: bool,
        current_song: dict | None,
        queue=None,
        *,
        allow_autoplay: bool | None = None,
        defer_autoplay: bool = False,
    ) -> tuple[dict | None, str]:
        """根据播放模式决定下一首歌。"""
        q = queue or self.queue
        mode = await self.get_play_mode(queue=q)
        if natural_end and mode == PLAY_MODE_STOP and current_song is not None:
            await q.clear_queue()
            self.notify_state_changed(getattr(q, "area", ""))
            return None, PLAY_MODE_STOP
        if natural_end and mode == PLAY_MODE_SINGLE and current_song:
            return copy.deepcopy(current_song), PLAY_MODE_SINGLE
        if mode == PLAY_MODE_SHUFFLE:
            return await q.pop_random(), "queue"
        next_song = await q.play_next()
        if next_song:
            return next_song, "queue"
        can_autoplay = natural_end if allow_autoplay is None else allow_autoplay
        if can_autoplay and mode == PLAY_MODE_LIST and _music_auto_play_enabled():
            if defer_autoplay:
                return None, PLAY_MODE_AUTOPLAY
            return await self._build_autoplay_song(current_song), PLAY_MODE_AUTOPLAY
        return None, mode

    # ------------------------------------------------------------------
    # 自动播放监控（在 main.py 中作为后台线程启动）
    # ------------------------------------------------------------------

    async def _cleanup_stale_playback_on_startup(self) -> None:
        """启动时清理上次进程遗留且无对应语音会话的当前曲目和进度，保留待播队列。"""
        areas: list[str] = []
        try:
            last_active = str(
                await get_active_area(redis_client=await get_redis_client()) or ""
            ).strip()
            if last_active:
                self._active_area_cache = last_active
                areas.append(last_active)
        except Exception:
            logger.debug("启动清理时读取上次活跃域失败", exc_info=True)
        default_area = str(OOPZ_CONFIG.get("default_area") or "").strip()
        if default_area and default_area not in areas:
            areas.append(default_area)
        if not areas:
            return

        async with self._playback_lock:
            connected_area = str(getattr(self, "_voice_channel_area", "") or "").strip()
            has_voice_session = bool(getattr(self, "_voice_channel_id", None) and connected_area)
            for area in areas:
                if has_voice_session and connected_area == area:
                    continue
                q = self._get_queue(area)
                try:
                    current = await q.get_current()
                    play_state = await q.get_play_state()
                except Exception:
                    logger.debug("启动检查旧播放状态失败 area=%s", area, exc_info=True)
                    continue
                if current is not None or play_state is not None:
                    logger.info("启动清理无语音会话的旧播放状态 area=%s", area)
                    await self.playback.clear_current_playback(area, q)
                    self.notify_state_changed(area)

    async def start_auto_play_monitor(self) -> None:
        """幂等启动自动播放监控。"""
        if self._auto_play_task and not self._auto_play_task.done():
            return
        await self._cleanup_stale_playback_on_startup()
        self._service_stop_event.clear()
        self._auto_play_task = self._create_task(
            self.playback.auto_play_monitor(stop_event=self._service_stop_event),
            name="music-auto-play",
        )

    def add_state_listener(self, listener: Callable[[str], None]) -> None:
        """注册播放状态变更回调（供 Web SSE 实时推送使用）。"""
        listeners = getattr(self, "_state_listeners", None)
        if listeners is None:
            listeners = []
            self._state_listeners = listeners
        if listener not in listeners:
            listeners.append(listener)

    def remove_state_listener(self, listener: Callable[[str], None]) -> None:
        listeners = getattr(self, "_state_listeners", None)
        if listeners and listener in listeners:
            listeners.remove(listener)

    def notify_state_changed(self, area: str = "") -> None:
        """向所有已注册监听器广播播放状态/队列变化。"""
        listeners = getattr(self, "_state_listeners", None)
        if not listeners:
            return
        for listener in tuple(listeners):
            try:
                listener(area)
            except Exception:
                logger.debug("播放状态变更回调执行失败", exc_info=True)

    def get_liked_ids_cache(self) -> list:
        return self._liked_ids_cache

    def set_liked_ids_cache(self, ids: list) -> None:
        self._liked_ids_cache = list(ids)

    def clear_liked_cache(self, *, clear_snapshots: bool = False) -> None:
        self._liked_ids_cache = []
        self._liked_cache = []
        self._liked_search_index = []
        self._liked_search_loaded_at = 0.0
        self._liked_search_last_attempt_at = 0.0
        self._liked_probe_at = 0.0
        if clear_snapshots:
            self._liked_list_snapshots.clear()

    async def stop(self, timeout: float = 5.0) -> None:
        """停止音乐后台服务；可重复调用。"""
        self._service_stop_event.set()
        self._playback_generation += 1
        tasks = [
            task
            for task in (
                self._auto_play_task,
                self._liked_refresh_task,
                *tuple(self._stream_tasks),
            )
            if task is not None and not task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=max(0.0, timeout),
                )
            except asyncio.TimeoutError:
                logger.warning("音乐后台任务停止超时")
        self._auto_play_task = None
        self._liked_refresh_task = None
        self._stream_tasks.clear()
        for task in tuple(self._cover_prefetch.values()):
            task.cancel()
        if self._cover_prefetch:
            await asyncio.gather(*self._cover_prefetch.values(), return_exceptions=True)
        self._cover_prefetch.clear()

        areas_to_clear: list[str] = []
        active_state = getattr(self.playback, "_active_state", None)
        for candidate in (
            str(getattr(self, "_voice_channel_area", "") or "").strip(),
            str(getattr(active_state, "area", "") or "").strip(),
            str(getattr(self, "_active_area_cache", "") or "").strip(),
        ):
            if candidate and candidate not in areas_to_clear:
                areas_to_clear.append(candidate)
        self._voice_channel_id = None
        self._voice_channel_area = None
        for area in areas_to_clear:
            try:
                await self.playback.clear_current_playback(area, self._get_queue(area))
            except Exception:
                logger.debug("关停时清理当前播放状态失败 area=%s", area, exc_info=True)

        await self.platforms.close()
        self.playback.close_sync_hook()
        self.playback.notify_playing_state_stopped()
        self.notify_state_changed("")
        if self.voice is not None:
            await self.voice.destroy(timeout=max(0.1, timeout))

    async def dispatch_web_command(self, command: WebCommand) -> bool | dict[str, object]:
        """进程内直接分派类型化 Web 控制命令，不再经 Redis BLPOP 中转。"""
        if not isinstance(command, (AreaWebCommand, GlobalWebCommand)):
            logger.warning("丢弃无效 Web 控制命令类型: %s", type(command).__name__)
            return False
        async with self._playback_lock:
            snapshot = self._playback_snapshot_locked()
            if not self._web_command_applies_here(command, snapshot=snapshot):
                area = command.area.value if isinstance(command, AreaWebCommand) else ""
                logger.info(
                    "跳过不适用于当前播放会话的 Web 控制命令: area=%s action=%s",
                    area[:8],
                    command.action,
                )
                return False
            queue = (
                self._get_queue(snapshot.area.value)
                if isinstance(command, AreaWebCommand) and snapshot.area is not None
                else None
            )
        executed = await self._execute_web_command(command, queue=queue)
        should_notify = (
            bool(executed.get("ok") or executed.get("stopped"))
            if isinstance(executed, dict)
            else bool(executed)
        )
        if should_notify:
            target_area = command.area.value if isinstance(command, AreaWebCommand) else ""
            self.notify_state_changed(target_area)
        return executed

    def _playback_snapshot_locked(self) -> PlaybackSessionSnapshot:
        """在持有 ``_playback_lock`` 时捕获完整播放会话。"""
        current = (self._voice_channel_area or "").strip()
        return PlaybackSessionSnapshot(
            area=AreaId(current) if current else None,
            channel=self._voice_channel_id,
            generation=self._playback_generation,
        )

    def _advance_playback_generation_locked(self) -> PlaybackSessionSnapshot:
        """使旧异步播放任务失效，并返回新播放意图的不可变快照。"""
        self._playback_generation += 1
        return self._playback_snapshot_locked()

    def _playback_snapshot_is_current_locked(
        self,
        snapshot: PlaybackSessionSnapshot,
    ) -> bool:
        """调用方持有播放锁时，验证异步任务是否仍属于当前会话。"""
        return self._playback_snapshot_locked() == snapshot

    def _web_command_applies_here(
        self,
        command,
        snapshot: PlaybackSessionSnapshot | None = None,
    ) -> bool:
        if isinstance(command, GlobalWebCommand):
            return command.action == "volume"
        if not isinstance(command, AreaWebCommand):
            return False
        if snapshot is None:
            snapshot = self._playback_snapshot_locked()
        if snapshot.area is None:
            return False
        return command.area == snapshot.area

    async def _execute_web_command(self, command, queue=None) -> bool | dict[str, object]:
        """执行单条 Web 控制命令"""
        return await self._web_control.execute(command, queue=queue)


    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    async def _fetch_netease_song_data(self, song_id: int, channel: str, area: str, user: str) -> dict | None:
        """通过歌曲 ID 获取详情并构建统一的 song_data 字典，失败返回 None。"""
        result = await self.netease.summarize_by_id(song_id)
        if result["code"] != "success":
            return None
        data = result["data"]
        return {
            "platform": _PLATFORM_NETEASE,
            "song_id": str(song_id),
            "name": data["name"],
            "artists": data["artists"],
            "album": data["album"],
            "url": data["url"],
            "cover": data.get("cover"),
            "duration": data["durationText"],
            "duration_ms": data.get("duration", 0),
            "attachments": [],
            "channel": channel,
            "area": area,
            "user": user,
        }

    async def _prepare_song_request(self, keyword: str, channel: str, area: str, user: str, platform: str = "") -> dict:
        """搜索歌曲并准备播放数据，但不提前进入语音频道。"""
        resolved_platform = platform or _PLATFORM_NETEASE
        p = self.platforms.get(resolved_platform)
        if not p:
            return {"code": "error", "message": f"未知或未启用的音乐平台: {resolved_platform}"}

        if resolved_platform == _PLATFORM_NETEASE:
            liked_hit = await self._lookup_liked_song(keyword)
            if liked_hit:
                summarized = await p.summarize_by_id(liked_hit["id"])
                if summarized["code"] == "success":
                    logger.info(
                        "/bf 命中喜欢列表: keyword=%r → %s - %s (id=%s)",
                        keyword,
                        summarized["data"].get("name"),
                        summarized["data"].get("artists"),
                        liked_hit["id"],
                    )
                    song_data = self._build_song_data_from_platform_data(
                        summarized["data"], resolved_platform, liked_hit["id"],
                        channel, area, user,
                    )
                    self._kickoff_cover_prefetch(song_data)
                    return {"code": "success", "song_data": song_data}
                logger.debug(
                    "喜欢列表命中但取详情失败，回退全网搜索: id=%s err=%s",
                    liked_hit["id"], summarized.get("message"),
                )

        search_result = await p.summarize(keyword)
        if search_result["code"] != "success":
            return search_result

        data = search_result["data"]
        song_data = self._build_song_data_from_platform_data(
            data,
            resolved_platform,
            keyword,
            channel,
            area,
            user,
        )
        self._kickoff_cover_prefetch(song_data)

        return {"code": "success", "song_data": song_data}

    _COVER_PREFETCH_TIMEOUT = 3.0
    _COVER_PREFETCH_TTL = 60.0
    _NETEASE_COVER_SIZE = "300y300"

    def _cover_prefetch_key(self, song_data: dict) -> str | None:
        cover = song_data.get("cover")
        song_id = song_data.get("song_id")
        if not cover or not song_id:
            return None
        platform = song_data.get("platform", _PLATFORM_NETEASE)
        return f"{platform}:{song_id}"

    def _kickoff_cover_prefetch(self, song_data: dict) -> None:
        """后台预热封面下载+上传。可重复调用，相同歌曲只会发起一次。"""
        key = self._cover_prefetch_key(song_data)
        if not key:
            return
        if not hasattr(self, "_cover_prefetch"):
            return
        snapshot = dict(song_data)
        if key in self._cover_prefetch:
            return

        async def _task():
            try:
                return await self._resolve_song_attachments(snapshot)
            except Exception as e:
                logger.debug("封面预热失败 (%s): %s", key, e)
                return ([], None, False)

        task = self._create_task(_task(), name=f"music-cover-{key}")
        self._cover_prefetch[key] = task
        self._create_task(
            self._purge_cover_prefetch_later(key, task),
            name=f"music-cover-purge-{key}",
        )

    async def _consume_cover_prefetch(self, song_data: dict):
        """若该歌曲有正在进行/已完成的封面预热，等结果并取走；否则返回 None。"""
        key = self._cover_prefetch_key(song_data)
        if not key:
            return None
        if not hasattr(self, "_cover_prefetch"):
            return None
        task = self._cover_prefetch.pop(key, None)
        if task is None:
            return None
        try:
            return await asyncio.wait_for(
                asyncio.shield(task),
                timeout=self._COVER_PREFETCH_TIMEOUT,
            )
        except asyncio.TimeoutError:
            # wait_for 外面包了 shield，超时不会自动停掉原任务。
            # 如果返回 None，_commit_song_request 还会同步再上传一次，
            # 导致两个大图上传并行超时，点歌通知被阻塞一分钟以上。
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            logger.debug("封面预热超时，已取消且不重复上传: %s", key)
            return ([], None, False)

    async def _purge_cover_prefetch_later(self, key: str, task: asyncio.Task) -> None:
        await asyncio.sleep(self._COVER_PREFETCH_TTL)
        if self._cover_prefetch.get(key) is task:
            self._cover_prefetch.pop(key, None)

    async def _resolve_song_attachments(self, song_data: dict) -> tuple[list, int | None, bool]:
        """在真正提交播放前再处理封面，避免失败请求也触发上传和写库。"""
        attachments = list(song_data.get("attachments", []))
        image_cache_id = None
        cache_hit = False
        song_id = song_data.get("song_id")
        cover = song_data.get("cover")
        platform = song_data.get("platform", _PLATFORM_NETEASE)

        if not cover or not song_id:
            return attachments, image_cache_id, cache_hit

        cached = await ImageCache.get_by_source(song_id, platform)
        if cached:
            attachments = [cached["attachment_data"]]
            image_cache_id = cached["id"]
            cache_hit = True
            await ImageCache.increment_use(song_id, platform)
            return attachments, image_cache_id, cache_hit

        upload_url = self._cover_upload_url(str(cover), str(platform))
        try:
            image = await self.sender.upload_image_from_url(upload_url)
        except Exception as exc:
            logger.warning("封面上传失败，继续播放: %s", exc)
            return attachments, image_cache_id, cache_hit
        att = image.to_payload()
        attachments = [att]
        image_cache_id = await ImageCache.save(song_id, platform, cover, att)
        return attachments, image_cache_id, cache_hit

    @classmethod
    def _cover_upload_url(cls, cover: str, platform: str) -> str:
        """网易云封面上传使用 CDN 缩略图，避免下载并上传数 MB 原图。"""
        if platform != _PLATFORM_NETEASE:
            return cover
        try:
            parsed = urlsplit(cover)
        except ValueError:
            return cover
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in {"http", "https"} or not (
            host == "music.126.net"
            or host.endswith(".music.126.net")
            or host == "music.163.com"
            or host.endswith(".music.163.com")
        ):
            return cover
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query["param"] = cls._NETEASE_COVER_SIZE
        return urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
        )

    async def _requester_name(self, user: str) -> str:
        if not user:
            return "未知用户"
        try:
            name = (await self.names.ensure_users([user])).get(user)
        except OopzError as exc:
            logger.debug("查询点歌用户昵称失败: %s", exc)
            name = None
        return name or self.names.user(user)

    async def _build_song_request_text(self, song_data: dict, prefix: str = "") -> str:
        """统一构建点歌通知文本。prefix 为空时使用默认的 'XXX 点播了' 格式。"""
        if not prefix:
            user_name = await self._requester_name(song_data.get("user") or "")
            prefix = f"{user_name} 点播了"

        platform_name = {
            "netease": "网易云",
            "qq": "QQ音乐",
            "bilibili": "B站",
        }.get(str(song_data.get("platform") or ""), "网易云")

        text = (
            f"{prefix}:\n"
            f"来自于{platform_name}:\n"
            f"歌曲: {song_data['name']}\n"
            f"歌手: {song_data['artists']}\n"
            f"专辑: {song_data['album']}\n"
            f"时长: {song_data['duration']}"
        )

        if bool(WEB_PLAYER_CONFIG.get("send_link_enabled", True)):
            link = await self._get_web_link(
                area=str(song_data.get("area") or ""),
                mark_active=False,
            )
            if link:
                text += f"\n{link}"

        attachments = song_data.get("attachments", [])
        if attachments:
            image = ImageSegment.from_attachment(ImageAttachment.model_validate(attachments[0]))
            text = image.to_message_text() + text
        return text

    async def _commit_song_request(self, song_data: dict, voice_channel: str, prefix: str = "") -> dict:
        """将已准备好的歌曲请求正式提交为播放或排队。prefix 用于自定义通知前缀。"""
        song_data = dict(song_data)

        area = str(song_data.get("area") or "").strip()
        direct_play = False
        queue_position: int | None = None

        async with self._playback_lock:
            session = self._playback_snapshot_locked()
            if session.area is None or session.area.value != area or session.channel != voice_channel:
                return {
                    "code": "playback_session_changed",
                    "message": "播放域或语音频道已切换，本次点歌未提交，请重试。",
                    "attachments": [],
                }
            q = self._get_queue(area)
            await self._mark_web_active_area(area, queue=q)
            is_playing = await self.playback.is_playing(queue=q)
            if not is_playing and await q.get_current() is not None:
                logger.info("检测到残留状态: 歌曲已播完但 current 存在, 自动清理")
                await self.playback.clear_current_playback(area, q)
                session = self._advance_playback_generation_locked()

            if not is_playing and await q.get_queue_length() == 0:
                session = self._advance_playback_generation_locked()
                await self.playback.set_current_song(song_data, area, q)
                self.playback.start_stream_task(song_data, session)
                direct_play = True
            else:
                queue_position = await q.add_to_queue(song_data)
                if queue_position == 0:
                    await self.playback.preload_next_song_if_any(queue=q)
                self.notify_state_changed(area)

        prefetched = await self._consume_cover_prefetch(song_data)
        if prefetched is not None:
            attachments, image_cache_id, cache_hit = prefetched
        else:
            attachments, image_cache_id, cache_hit = await self._resolve_song_attachments(song_data)
        song_data["attachments"] = attachments

        if direct_play:
            try:
                async with self._playback_lock:
                    if self._playback_snapshot_is_current_locked(session):
                        current = await q.get_current() or {}
                        if current.get("play_uuid") == song_data.get("play_uuid"):
                            await q.set_current(song_data)
            except Exception:
                pass
            await self.playback.attach_cover_cache_metadata(
                song_data,
                image_cache_id=image_cache_id,
                cache_hit=cache_hit,
            )
            text = await self._build_song_request_text(song_data, prefix=prefix)
        else:
            if queue_position is None:
                raise RuntimeError("歌曲未直接播放且未写入队列")
            actual = queue_position + 1 + (1 if is_playing else 0)
            text = await self._build_song_request_text(song_data, prefix=prefix) + f"\n已加入队列 (位置: {actual})"

        return {"code": "success", "message": text, "attachments": attachments}
