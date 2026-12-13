from __future__ import annotations

import asyncio
import copy
import json
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

from oopz_sdk.models import ImageAttachment
from oopz_sdk.models.segment import Image as ImageSegment

from core.logger import get_logger
from core.settings import WEB_PLAYER_CONFIG
from music.audio_playback import PlaybackAbortedError
from music.web_command import PlaybackSessionSnapshot
from storage.database import SongCache
from storage.redis_client import is_degraded, register_state_sync_hook
from storage.redis_keys import (
    CURRENT as KEY_CURRENT,
)
from storage.redis_keys import (
    PLAY_STATE as KEY_PLAY_STATE,
)
from storage.redis_keys import (
    area_key as _area_key,
)

if TYPE_CHECKING:
    from music.platform import PlatformRegistry
    from storage.music_queue import QueueManager

logger = get_logger("MusicPlayback")

_AUTO_PLAY_CHECK_INTERVAL = 10
_PLAY_FADE_DELAY = 5
_DEFAULT_PLAY_DURATION = 300
_PLAY_MODE_STOP = "stop"


class PlaybackHost(Protocol):
    """PlaybackEngine 对 MusicHandler 所需的显式协作契约。"""

    voice: Any
    sender: Any
    platforms: PlatformRegistry
    netease: Any
    _playback_lock: asyncio.Lock
    _service_stop_event: asyncio.Event
    _voice_channel_id: str | None
    _voice_channel_area: str | None
    _voice_enter_time: float
    _play_start_time: float
    _play_duration: float
    _stream_tasks: set[asyncio.Task[Any]]

    def _create_task(self, awaitable: Any, *, name: str) -> asyncio.Task[Any]: ...

    @property
    def queue(self) -> QueueManager: ...

    def _get_queue(self, area: str) -> QueueManager: ...

    def _resolve_background_area(self) -> str: ...

    async def _mark_web_active_area(
        self,
        area: str = "",
        queue: QueueManager | None = None,
    ) -> None: ...

    async def _get_web_link(self, area: str = "", *, mark_active: bool = True) -> str: ...

    async def _leave_current_voice_channel(self) -> None: ...

    async def _release_idle_voice_browser(self) -> None: ...

    async def _release_web_link_if_needed(self, queue: QueueManager, *, idle: bool) -> None: ...

    def _playback_snapshot_locked(self) -> PlaybackSessionSnapshot: ...

    def _playback_snapshot_is_current_locked(
        self,
        snapshot: PlaybackSessionSnapshot,
    ) -> bool: ...

    def _advance_playback_generation_locked(self) -> PlaybackSessionSnapshot: ...

    async def _dequeue_next_song(
        self,
        natural_end: bool,
        current_song: dict | None,
        queue: QueueManager,
        *,
        defer_autoplay: bool = False,
    ) -> tuple[dict | None, str]: ...

    async def _build_autoplay_song(self, current_song: dict | None) -> dict | None: ...

    async def get_play_mode(self, queue: QueueManager | None = None) -> str: ...


@dataclass
class _ActivePlaybackState:
    """进程内活动播放会话，用于在 Redis 降级与恢复时保真同步状态。"""

    area: str
    song: dict[str, Any]
    start_time: float
    duration: float
    loading: bool = True
    paused: bool = False
    pause_elapsed: float | None = None

    def to_play_state(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "start_time": self.start_time,
            "duration": self.duration,
            "loading": self.loading,
        }
        if self.paused:
            payload["paused"] = True
            payload["pause_elapsed"] = self.pause_elapsed
        else:
            payload["paused"] = False
            payload["pause_elapsed"] = None
        return payload


class PlaybackEngine:
    """负责自动续播监控、音频预加载、Agora 推流与播放状态通知。"""

    def __init__(self, host: PlaybackHost) -> None:
        self._host = host
        self._active_state: _ActivePlaybackState | None = None
        self._cleared_areas: set[str] = set()
        self._pending_clear_retry_areas: set[str] = set()
        # key=play_uuid, value=False 表示记账进行中、True 表示已落库
        self._recorded_play_uuids: OrderedDict[str, bool] = OrderedDict()
        self._pending_cover_meta: dict[str, tuple[int | None, bool]] = {}
        self._late_cover_image: dict[str, int] = {}
        self._unregister_redis_sync: Callable[[], None] | None = register_state_sync_hook(
            self._sync_state_on_redis_switch
        )

    def close_sync_hook(self) -> None:
        """注销 Redis 切换同步钩子（在音乐服务停机时调用）。"""
        unregister, self._unregister_redis_sync = self._unregister_redis_sync, None
        if unregister is not None:
            unregister()

    def active_play_state(self, area: str = "") -> dict[str, Any] | None:
        active = self._active_state
        if active is None:
            return None
        target = str(area or "").strip()
        if target and active.area != target:
            return None
        return active.to_play_state()

    def mark_paused(self, area: str, elapsed: float) -> None:
        target = str(area or "").strip()
        active = self._active_state
        if active is not None and (not target or active.area == target):
            active.paused = True
            active.pause_elapsed = elapsed
            active.loading = False

    def mark_resumed(self, area: str, *, start_time: float) -> None:
        target = str(area or "").strip()
        active = self._active_state
        if active is not None and (not target or active.area == target):
            active.start_time = start_time
            active.paused = False
            active.pause_elapsed = None
            active.loading = False

    def mark_seeked(
        self,
        area: str,
        *,
        start_time: float,
        paused: bool,
        pause_elapsed: float | None,
    ) -> None:
        target = str(area or "").strip()
        active = self._active_state
        if active is not None and (not target or active.area == target):
            active.start_time = start_time
            active.paused = paused
            active.pause_elapsed = pause_elapsed
            active.loading = False

    async def clear_current_playback(self, area: str, queue: QueueManager) -> bool:
        """清除当前曲目和进度，保留待播队列。首次访问就断线时也要在恢复后清理旧键。

        返回 Redis 清理是否已成功完成。
        """
        target = str(area or "").strip()
        active = self._active_state
        if active is not None and (not target or active.area == target):
            target = target or active.area
            self._active_state = None
        self._host._play_start_time = 0
        self._host._play_duration = 0
        if target:
            self._cleared_areas.add(target)
        cleaned = True
        try:
            await queue.clear_current()
        except Exception as exc:
            cleaned = False
            logger.warning("清理当前曲目失败，恢复 Redis 时重试 area=%s: %s", target, exc)
        try:
            await queue.clear_play_state()
        except Exception as exc:
            cleaned = False
            logger.warning("清理播放进度失败，恢复 Redis 时重试 area=%s: %s", target, exc)
        if cleaned and target:
            self._pending_clear_retry_areas.discard(target)
            if not is_degraded():
                self._cleared_areas.discard(target)
        elif not cleaned and target:
            self._pending_clear_retry_areas.add(target)
        return cleaned

    async def _sync_state_on_redis_switch(self, target: Any, is_recovery: bool) -> None:
        """Redis 降级或恢复时，把当前域的活动播放会话和离线停止记录同步到目标客户端。"""
        active = self._active_state
        cleared = tuple(self._cleared_areas)

        if is_recovery:
            for area in cleared:
                if active is not None and active.area == area:
                    continue
                await target.delete(_area_key(KEY_CURRENT, area), _area_key(KEY_PLAY_STATE, area))
                self._cleared_areas.discard(area)
                self._pending_clear_retry_areas.discard(area)

        if active is not None and active.area:
            await target.set(
                _area_key(KEY_CURRENT, active.area),
                json.dumps(active.song, ensure_ascii=False),
            )
            await target.set(
                _area_key(KEY_PLAY_STATE, active.area),
                json.dumps(active.to_play_state(), ensure_ascii=False),
            )
            if is_recovery:
                self._cleared_areas.discard(active.area)
                self._pending_clear_retry_areas.discard(active.area)

    async def auto_play_monitor(self, stop_event: asyncio.Event | None = None) -> None:
        """定期检查播放状态，自动播放下一首（基于播放事件与时长判定）。"""
        h = self._host
        if stop_event is None:
            candidate = getattr(h, "_service_stop_event", None)
            stop_event = candidate if isinstance(candidate, asyncio.Event) else asyncio.Event()
        while not stop_event.is_set():
            wait_seconds = _AUTO_PLAY_CHECK_INTERVAL
            finished_ended_area = ""
            ended = getattr(h.voice, "playback_ended", None)
            if isinstance(ended, asyncio.Event):
                ended.clear()
            try:
                connected_area = str(getattr(h, "_voice_channel_area", "") or "").strip()
                if not connected_area:
                    await h._release_idle_voice_browser()
                area = connected_area or h._resolve_background_area()
                if not area:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=wait_seconds)
                        return
                    except asyncio.TimeoutError:
                        continue

                stream_song: dict | None = None
                stream_session: PlaybackSessionSnapshot | None = None
                notify_channel = ""
                notify_song: dict | None = None
                notify_source = ""
                queue = None
                is_playing = False
                idle = False
                pending_autoplay: tuple[PlaybackSessionSnapshot, dict | None, str, QueueManager] | None = None

                async with h._playback_lock:
                    session = h._playback_snapshot_locked()
                    if session.area is not None:
                        area = session.area.value
                    elif not area:
                        area = h._resolve_background_area()
                    if area:
                        queue = h._get_queue(area)
                        is_playing = await self.is_playing(queue=queue)

                    if queue is not None and not is_playing:
                        finished_song = None
                        if area in self._pending_clear_retry_areas:
                            # 之前主动停止/切空队列时清理当前后端失败：优先重试清理，绝不把残留当成自然播完。
                            cleaned = await self.clear_current_playback(area, queue)
                            if cleaned:
                                self._emit_state_changed(area)
                                current = None
                            else:
                                current = await queue.get_current()
                        else:
                            current = await queue.get_current()
                            if (
                                current is None
                                and self._active_state is not None
                                and self._active_state.area == area
                            ):
                                current = copy.deepcopy(self._active_state.song)

                            if current is not None:
                                logger.info("自动播放监控: 歌曲已播完，清理 current 状态")
                                finished_song = current
                                await self.clear_current_playback(area, queue)
                                finished_ended_area = area
                                current = None
                                session = h._advance_playback_generation_locked()

                        queue_length = await queue.get_queue_length()
                        idle = queue_length == 0 and current is None
                        if (queue_length > 0 or finished_song is not None) and current is None:
                            if session.area is None or session.channel is None:
                                wait_seconds = 2
                            else:
                                next_song, source = await h._dequeue_next_song(
                                    natural_end=finished_song is not None,
                                    current_song=finished_song,
                                    queue=queue,
                                    defer_autoplay=True,
                                )
                                if next_song is None and source == "autoplay":
                                    pending_autoplay = (session, finished_song, area, queue)
                                elif next_song:
                                    if finished_song is None:
                                        session = h._advance_playback_generation_locked()
                                    ch = next_song.get("channel") or session.channel
                                    next_song["channel"] = ch
                                    next_song["area"] = area

                                    if not ch:
                                        logger.warning("自动播放: 未获取到消息频道，歌曲保留在队列")
                                        try:
                                            await queue.requeue_front(next_song)
                                        except Exception as e:
                                            logger.error("自动播放回退入队失败，歌曲可能丢失: %s", e)
                                        wait_seconds = 2
                                    else:
                                        try:
                                            await self.set_current_song(next_song, area, queue)
                                        except (TypeError, ValueError) as data_exc:
                                            logger.warning(
                                                "自动播放跳过异常曲目数据 name=%s: %s",
                                                next_song.get("name"),
                                                data_exc,
                                            )
                                            wait_seconds = 1
                                            continue
                                        except Exception:
                                            if source == "queue":
                                                try:
                                                    await queue.requeue_front(next_song)
                                                except Exception as requeue_exc:
                                                    logger.error(
                                                        "自动播放写 current 失败后回退入队失败: %s",
                                                        requeue_exc,
                                                    )
                                            raise
                                        finished_ended_area = ""
                                        stream_song = next_song
                                        stream_session = session
                                        notify_channel = ch
                                        notify_song = next_song
                                        notify_source = source
                                        wait_seconds = _PLAY_FADE_DELAY
                                        logger.info("自动播放: %s", next_song.get("name"))

                        elif idle and session.channel:
                            grace = time.time() - h._voice_enter_time < 30
                            if not grace:
                                logger.info("队列已空，Bot 自动退出语音频道")
                                await h._leave_current_voice_channel()

                    if queue is not None and pending_autoplay is None:
                        await h._release_web_link_if_needed(queue, idle=idle and stream_song is None)

                if pending_autoplay is not None:
                    ap_session, ap_finished, ap_area, ap_queue = pending_autoplay
                    autoplay_song = await h._build_autoplay_song(ap_finished)
                    async with h._playback_lock:
                        from core.settings import MUSIC_CONFIG

                        ap_mode = await h.get_play_mode(ap_queue)
                        idle = (
                            h._playback_snapshot_is_current_locked(ap_session)
                            and await ap_queue.get_queue_length() == 0
                            and not await self.is_playing(queue=ap_queue)
                            and await ap_queue.get_current() is None
                        )
                        ap_enabled = bool(MUSIC_CONFIG.get("auto_play_enabled", True))
                        if (
                            autoplay_song is not None
                            and ap_enabled
                            and ap_mode != _PLAY_MODE_STOP
                            and idle
                        ):
                            commit_session = (
                                h._advance_playback_generation_locked()
                                if ap_finished is None
                                else ap_session
                            )
                            ch = autoplay_song.get("channel") or commit_session.channel
                            if ch:
                                autoplay_song["channel"] = ch
                                autoplay_song["area"] = ap_area
                                await self.set_current_song(autoplay_song, ap_area, ap_queue)
                                finished_ended_area = ""
                                stream_song = autoplay_song
                                stream_session = commit_session
                                notify_channel = ch
                                notify_song = autoplay_song
                                notify_source = "autoplay"
                                wait_seconds = _PLAY_FADE_DELAY
                                logger.info("自动播放: %s", autoplay_song.get("name"))
                        await h._release_web_link_if_needed(ap_queue, idle=idle and stream_song is None)

                if stream_song is not None and stream_session is not None:
                    self.start_stream_task(stream_song, stream_session)
                    await self.preload_next_song_if_any(queue=queue)
                elif not is_playing and queue is not None and not finished_ended_area:
                    self.notify_playing_state_stopped()
                if notify_song is not None and notify_source != "autoplay":
                    attachments = await self.ensure_notify_attachments(notify_song)
                    text = await self.build_now_playing_text("自动播放", notify_song)
                    await h.sender.send_message(
                        text=text,
                        attachments=attachments,
                        channel=notify_channel,
                        area=area,
                    )

            except Exception as e:
                logger.error("自动播放监控出错: %s", e)
                wait_seconds = _PLAY_FADE_DELAY
            finally:
                if finished_ended_area:
                    self.notify_playing_state_stopped()
                    self._emit_state_changed(finished_ended_area)

            if await self.wait_next_check(stop_event, wait_seconds):
                return

    async def wait_next_check(self, stop_event: asyncio.Event, timeout: float) -> bool:
        """等到下一轮检查，返回 True 表示收到停止信号。"""
        waiters = [asyncio.ensure_future(stop_event.wait())]
        ended = getattr(self._host.voice, "playback_ended", None)
        if isinstance(ended, asyncio.Event):
            waiters.append(asyncio.ensure_future(ended.wait()))
        try:
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
        return stop_event.is_set()

    async def preload_next_song_if_any(self, queue: QueueManager | None = None) -> None:
        """若队列中还有下一首且带 URL，则后台预加载其音频，减少切歌卡顿。"""
        h = self._host
        if not h.voice or not h.voice.available:
            return
        try:
            next_item = await (queue or h.queue).peek_next()
            if next_item and next_item.get("url"):
                next_platform = str(next_item.get("platform") or "netease")
                h.voice.preload_audio(
                    next_item["url"],
                    headers=self.stream_request_headers(
                        next_platform,
                        str(next_item.get("song_id") or ""),
                    ),
                    platform_name=next_platform,
                )
        except Exception as e:
            logger.debug("预加载下一首失败（忽略）: %s", e)

    def stream_request_headers(self, platform_name: str, song_id: str) -> dict[str, str] | None:
        """获取平台音频直链所需的非敏感请求头。"""
        h = self._host
        platform = h.platforms.get(platform_name) if hasattr(h, "platforms") else None
        provider = getattr(platform, "get_stream_headers", None)
        if not callable(provider):
            return None
        headers = provider(song_id)
        if not isinstance(headers, dict):
            return None
        return {str(name): str(value) for name, value in headers.items() if value is not None}

    def _playing_state_manager(self) -> Any | None:
        return getattr(getattr(self._host, "sender", None), "playing_state", None)

    def _schedule_playing_state(self, coro: Any, *, name: str) -> None:
        try:
            self._host._create_task(coro, name=name)
        except Exception:
            coro.close()

    def notify_playing_state_started(self, song: dict) -> None:
        manager = self._playing_state_manager()
        if manager is not None:
            self._schedule_playing_state(
                manager.on_song_started(dict(song)),
                name="playing-state-song-start",
            )

    def notify_playing_state_paused(self) -> None:
        manager = self._playing_state_manager()
        if manager is not None:
            self._schedule_playing_state(
                manager.on_song_paused(),
                name="playing-state-song-pause",
            )

    def notify_playing_state_resumed(self) -> None:
        manager = self._playing_state_manager()
        if manager is not None:
            self._schedule_playing_state(
                manager.on_song_resumed(),
                name="playing-state-song-resume",
            )

    def notify_playing_state_stopped(self) -> None:
        manager = self._playing_state_manager()
        if manager is not None:
            self._schedule_playing_state(
                manager.on_song_stopped(),
                name="playing-state-song-stop",
            )

    def start_stream_task(
        self,
        song: dict,
        session: PlaybackSessionSnapshot,
    ) -> None:
        """只用不可变会话快照启动受监管的异步推流任务。"""
        h = self._host
        song_copy = dict(song)
        if h.voice is not None:
            h.voice.cancel_preloads(keep_url=str(song_copy["url"]).strip())
        task = h._create_task(
            self.stream_to_voice_channel(
                str(song_copy["url"]),
                str(song_copy.get("name") or "music"),
                session,
                str(song_copy.get("song_id") or ""),
                str(song_copy.get("platform") or "netease"),
                song=song_copy,
            ),
            name=f"music-stream-{session.generation}",
        )
        h._stream_tasks.add(task)
        task.add_done_callback(h._stream_tasks.discard)

    async def attach_cover_cache_metadata(
        self,
        song_data: dict,
        *,
        image_cache_id: int | None = None,
        cache_hit: bool = False,
    ) -> None:
        """同步封面缓存信息：开播前暂存随开播记账，已开播则仅回填 song_cache.image_cache_id。"""
        play_uuid = str(song_data.get("play_uuid") or "").strip()
        song_id = str(song_data.get("song_id") or "").strip()
        platform = str(song_data.get("platform") or "netease")
        backfill_now = False
        async with self._host._playback_lock:
            if play_uuid and play_uuid in self._recorded_play_uuids:
                if self._recorded_play_uuids[play_uuid]:
                    backfill_now = bool(image_cache_id)
                elif image_cache_id:
                    self._late_cover_image[play_uuid] = image_cache_id
            elif (
                play_uuid
                and self._active_state is not None
                and self._active_state.loading
                and self._active_state.song.get("play_uuid") == play_uuid
            ):
                self._pending_cover_meta[play_uuid] = (image_cache_id, bool(cache_hit))
        if backfill_now and image_cache_id and song_id:
            try:
                await SongCache.update_image_cache(song_id, platform, image_cache_id)
            except Exception:
                logger.debug("回填歌曲封面缓存 ID 失败", exc_info=True)

    async def stream_to_voice_channel(
        self,
        url: str,
        name: str,
        session: PlaybackSessionSnapshot,
        song_id: str = "",
        platform_name: str = "netease",
        *,
        song: dict | None = None,
    ) -> None:
        """后台任务：仅在捕获的播放会话仍有效时向 Agora 提交推流。"""
        h = self._host
        if session.area is None:
            logger.warning("推流快照缺少播放域，已拒绝")
            return
        area_id = session.area.value
        song_payload = dict(song) if song is not None else {}
        song_payload.setdefault("song_id", song_id)
        song_payload.setdefault("platform", platform_name)
        song_payload.setdefault("name", name)
        play_uuid = str(song_payload.get("play_uuid") or "").strip()
        record_channel = str(song_payload.get("channel") or session.channel or "")
        record_user = str(song_payload.get("user") or "")
        local_recorded = False

        try:
            async with h._playback_lock:
                if not h._playback_snapshot_is_current_locked(session):
                    logger.info(
                        "丢弃过期推流任务: area=%s generation=%d",
                        area_id[:8],
                        session.generation,
                    )
                    return
                q = h._get_queue(area_id)
                voice = h.voice
                if not voice or not voice.available or session.channel is None:
                    logger.warning("语音频道未连接，无法推流")
                    await self.clear_current_playback(area_id, q)
                    self.notify_playing_state_stopped()
                    self._emit_state_changed(area_id)
                    return

            async def _on_audio_started():
                nonlocal local_recorded
                should_record = False
                pending_meta: tuple[int | None, bool] | None = None
                async with h._playback_lock:
                    if not h._playback_snapshot_is_current_locked(session):
                        return
                    self.notify_playing_state_started({"name": name, "platform": platform_name})
                    h._play_start_time = time.time()
                    if self._active_state is not None and self._active_state.area == area_id:
                        self._active_state.start_time = h._play_start_time
                        self._active_state.duration = h._play_duration
                        self._active_state.loading = False
                        self._active_state.paused = False
                        self._active_state.pause_elapsed = None
                    try:
                        await q.set_play_state({
                            "start_time": h._play_start_time,
                            "duration": h._play_duration,
                            "loading": False,
                        })
                        logger.info("音频实际开始播放，已校准 start_time: %s", name)
                    except Exception as e:
                        logger.debug("校准 start_time 写入 Redis 失败: %s", e)
                    self._emit_state_changed(area_id)

                    if str(song_payload.get("song_id") or "").strip():
                        if play_uuid:
                            if play_uuid not in self._recorded_play_uuids:
                                self._recorded_play_uuids[play_uuid] = False
                                self._recorded_play_uuids.move_to_end(play_uuid)
                                while len(self._recorded_play_uuids) > 512:
                                    self._recorded_play_uuids.popitem(last=False)
                                pending_meta = self._pending_cover_meta.pop(play_uuid, None)
                                should_record = True
                        elif not local_recorded:
                            local_recorded = True
                            should_record = True

                if should_record:
                    image_cache_id, cache_hit = pending_meta if pending_meta is not None else (None, False)
                    await self.record_play(
                        song_payload,
                        record_channel,
                        record_user,
                        image_cache_id=image_cache_id,
                        cache_hit=cache_hit,
                    )
                    if play_uuid:
                        late_image_id: int | None = None
                        async with h._playback_lock:
                            self._recorded_play_uuids[play_uuid] = True
                            late_image_id = self._late_cover_image.pop(play_uuid, None)
                        if late_image_id and late_image_id != image_cache_id:
                            try:
                                await SongCache.update_image_cache(
                                    str(song_payload.get("song_id") or ""),
                                    str(song_payload.get("platform") or platform_name),
                                    late_image_id,
                                )
                            except Exception:
                                logger.debug("回填歌曲封面缓存 ID 失败", exc_info=True)

            def _session_is_current() -> bool:
                return h._playback_snapshot_is_current_locked(session)

            stream_headers = self.stream_request_headers(platform_name, song_id)
            try:
                async with h._playback_lock:
                    if not h._playback_snapshot_is_current_locked(session):
                        return
                await voice.play_audio(
                    url,
                    on_started=_on_audio_started,
                    headers=stream_headers,
                    prefer_remote=platform_name == "netease",
                    platform_name=platform_name,
                    allow_retries=True,
                    should_play=_session_is_current,
                )
                logger.info("已提交 Agora 推流任务: %s", name)
                return
            except PlaybackAbortedError as exc:
                logger.info("已中止过期或已关闭的推流任务: %s (%s)", name, exc)
                return
            except Exception as e:
                if song_id:
                    logger.info("推流失败，尝试重新获取音频URL: %s", name)
                    try:
                        p = h.platforms.get(platform_name) if hasattr(h, "platforms") else None
                        refetch = p if p is not None else (h.netease if platform_name == "netease" else None)
                        if refetch is None:
                            new_url = None
                        elif platform_name == "netease":
                            raw_duration_ms = song_payload.get("duration_ms", 0)
                            expected_duration_ms = (
                                int(raw_duration_ms)
                                if isinstance(raw_duration_ms, (int, float))
                                and not isinstance(raw_duration_ms, bool)
                                and raw_duration_ms > 0
                                else 0
                            )
                            new_url = await cast(Any, refetch).get_song_url(
                                song_id,
                                expected_duration_ms=expected_duration_ms,
                                song_name=name,
                            )
                        else:
                            new_url = await refetch.get_song_url(song_id)
                        if new_url and new_url != url:
                            async with h._playback_lock:
                                if not h._playback_snapshot_is_current_locked(session):
                                    return
                            await voice.play_audio(
                                new_url,
                                on_started=_on_audio_started,
                                headers=stream_headers,
                                prefer_remote=platform_name == "netease",
                                platform_name=platform_name,
                                allow_retries=False,
                                should_play=_session_is_current,
                            )
                            async with h._playback_lock:
                                if h._playback_snapshot_is_current_locked(session):
                                    song_payload["url"] = new_url
                                    if (
                                        self._active_state is not None
                                        and self._active_state.area == area_id
                                        and (
                                            not play_uuid
                                            or str(self._active_state.song.get("play_uuid") or "") == play_uuid
                                        )
                                    ):
                                        self._active_state.song["url"] = new_url
                                    try:
                                        await q.set_current(copy.deepcopy(song_payload))
                                    except Exception:
                                        logger.debug("回写刷新后的音频 URL 失败", exc_info=True)
                            logger.info("重新获取URL后推流成功: %s", name)
                            return
                        if new_url == url:
                            logger.debug("重新获取到的音频 URL 与原地址相同，跳过重复下载: %s", name)
                    except PlaybackAbortedError as exc:
                        logger.info("重试阶段推流任务已中止: %s (%s)", name, exc)
                        return
                    except Exception as inner_e:
                        logger.debug("重新获取音频 URL 失败: %s", inner_e)
                logger.warning("Agora 推流失败: %s", e)

                async with h._playback_lock:
                    if not h._playback_snapshot_is_current_locked(session):
                        return
                    await self.clear_current_playback(area_id, q)
                    self.notify_playing_state_stopped()
                    self._emit_state_changed(session.area.value)
        finally:
            if play_uuid:
                self._pending_cover_meta.pop(play_uuid, None)
                self._late_cover_image.pop(play_uuid, None)

    def _emit_state_changed(self, area: str = "") -> None:
        notifier = getattr(self._host, "notify_state_changed", None)
        if callable(notifier):
            notifier(area)

    async def set_current_song(self, song: dict, area: str, queue: QueueManager) -> None:
        """调用方须持有播放锁：给歌曲分配新的 play_uuid 并写为当前播放。

        仅在当前曲目写入 Redis 成功后才确认内存活动会话与加载状态；写入失败时撤销
        本次可能已发布的进度和加载状态，保留原错误，避免后续点歌被卡死。
        """
        song["play_uuid"] = str(uuid.uuid4())
        normalized_area = str(area or "").strip()
        self._cleared_areas.discard(normalized_area)
        self._pending_clear_retry_areas.discard(normalized_area)
        await self._host._mark_web_active_area(area, queue=queue)
        try:
            await queue.set_current(song)
        except Exception:
            if self._active_state is not None and self._active_state.area == normalized_area:
                self._active_state = None
            self._host._play_start_time = 0
            self._host._play_duration = 0
            if normalized_area:
                self._cleared_areas.add(normalized_area)
                self._pending_clear_retry_areas.add(normalized_area)
            cleaned = True
            try:
                await queue.clear_current()
            except Exception:
                cleaned = False
                logger.debug("写 current 失败后清理残留 current 失败，等待监控重试", exc_info=True)
            try:
                await queue.clear_play_state()
            except Exception:
                cleaned = False
                logger.debug("写 current 失败后回滚 play_state 失败", exc_info=True)
            if cleaned and normalized_area:
                self._pending_clear_retry_areas.discard(normalized_area)
                if not is_degraded():
                    self._cleared_areas.discard(normalized_area)
            self._emit_state_changed(area)
            raise
        await self.start_playing(song.get("duration_ms", 0), area=area)
        self._active_state = _ActivePlaybackState(
            area=normalized_area,
            song=copy.deepcopy(song),
            start_time=self._host._play_start_time,
            duration=self._host._play_duration,
            loading=True,
            paused=False,
            pause_elapsed=None,
        )
        self._emit_state_changed(area)

    @staticmethod
    async def record_play(
        song: dict,
        channel: str,
        user: str,
        *,
        image_cache_id: int | None = None,
        cache_hit: bool = False,
    ) -> None:
        """写播放历史与统计；失败只记日志，不能影响已经开始的播放。"""
        song_id = str(song.get("song_id") or "").strip()
        if not song_id:
            return
        try:
            await SongCache.record_play(
                song_id,
                str(song.get("platform") or "netease"),
                song,
                image_cache_id,
                channel,
                user,
                cache_hit=cache_hit,
            )
        except Exception:
            logger.debug("记录播放历史失败", exc_info=True)

    async def start_playing(self, duration_ms: int, area: str | None = None) -> None:
        """记录播放开始时间和时长，同步到 Redis 供 Web 播放器读取。"""
        h = self._host
        h._play_start_time = time.time()
        try:
            numeric_ms = float(duration_ms) if duration_ms and not isinstance(duration_ms, bool) else 0.0
        except (TypeError, ValueError):
            numeric_ms = 0.0
        h._play_duration = numeric_ms / 1000 if numeric_ms > 0 else _DEFAULT_PLAY_DURATION
        try:
            q = h._get_queue(area) if area is not None else h.queue
            await q.set_play_state({
                "start_time": h._play_start_time,
                "duration": h._play_duration,
                "loading": True,
            })
        except Exception as e:
            logger.debug("写入 play_state 到 Redis 失败: %s", e)
        self._emit_state_changed(area or "")

    async def is_playing(self, queue: QueueManager | None = None) -> bool:
        """根据进程内活动会话、Redis 状态与推流标记判断当前歌曲是否还在播放（暂停与加载中均算播放中）。"""
        h = self._host
        target_area = str(getattr(queue, "area", "") or getattr(h, "_voice_channel_area", "") or "").strip()
        play_start = float(getattr(h, "_play_start_time", 0) or 0)
        play_duration = float(getattr(h, "_play_duration", 0) or 0)
        active = self._active_state
        if active is not None and (not target_area or active.area == target_area):
            if active.paused or active.loading:
                return True
            if play_start <= 0:
                return False
        else:
            if play_start <= 0:
                return False
            try:
                ps = await (queue or h.queue).get_play_state()
                if ps and (ps.get("paused") or ps.get("loading") is True):
                    return True
            except Exception as e:
                logger.debug("读取 play_state 失败，按时间判定播放状态: %s", e)
        voice_state = None
        try:
            if h.voice and h.voice.available and h._voice_channel_id:
                voice_state = h.voice.is_playing
        except Exception as e:
            logger.debug("读取语音推流状态失败，回退时间判定: %s", e)
        if voice_state is True:
            return True
        if voice_state is False:
            return False
        elapsed = time.time() - play_start
        return elapsed < play_duration

    async def ensure_notify_attachments(self, song_data: dict) -> list:
        """在播放锁外按需补齐自动播放/切歌通知的封面附件，优先复用已有缓存。"""
        attachments = list(song_data.get("attachments") or [])
        if attachments:
            return attachments
        consume: Any = getattr(self._host, "_consume_cover_prefetch", None)
        resolver: Any = getattr(self._host, "_resolve_song_attachments", None)
        if consume is None and resolver is None:
            return attachments
        try:
            prefetched = await consume(song_data) if consume is not None else None
            image_cache_id: int | None = None
            cache_hit = False
            if prefetched is not None:
                resolved = list(prefetched[0] or [])
                image_cache_id = prefetched[1]
                cache_hit = bool(prefetched[2])
            elif resolver is not None:
                resolved_attachments, image_cache_id, cache_hit = await resolver(song_data)
                resolved = list(resolved_attachments or [])
            else:
                resolved = []
            if image_cache_id is not None or cache_hit:
                await self.attach_cover_cache_metadata(
                    song_data,
                    image_cache_id=image_cache_id,
                    cache_hit=cache_hit,
                )
            if resolved:
                song_data["attachments"] = resolved
                return resolved
        except Exception as exc:
            logger.debug("补齐播放通知封面附件失败（忽略）: %s", exc)
        return attachments

    async def build_now_playing_text(self, prefix: str, song_data: dict) -> str:
        """构建“正在播放”消息文本。"""
        platform_name = {
            "netease": "网易云",
            "qq": "QQ音乐",
            "bilibili": "B站",
        }.get(str(song_data.get("platform") or ""), "未知")

        text = f"{prefix}:\n来自于{platform_name}:\n"
        text += f"歌曲: {song_data['name']}\n"
        text += f"歌手: {song_data.get('artists', '未知')}\n"

        if song_data.get("album"):
            text += f"专辑: {song_data['album']}\n"
        if song_data.get("duration"):
            text += f"时长: {song_data['duration']}\n"

        if bool(WEB_PLAYER_CONFIG.get("send_link_enabled", True)):
            link = await self._host._get_web_link(
                area=str(song_data.get("area") or ""),
                mark_active=False,
            )
            if link:
                text += link

        attachments = song_data.get("attachments", [])
        if attachments:
            image = ImageSegment.from_attachment(ImageAttachment.model_validate(attachments[0]))
            text = image.to_message_text() + text

        return text.rstrip()


__all__ = ["PlaybackEngine", "PlaybackHost"]
