from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import TYPE_CHECKING, Any, Protocol

from oopz_sdk.models import ImageAttachment
from oopz_sdk.models.segment import Image as ImageSegment

from domain.playback import PlaybackSessionSnapshot
from infrastructure.config.logger import get_logger
from infrastructure.music.audio_playback import PlaybackAbortedError
from infrastructure.storage.database import SongCache

if TYPE_CHECKING:
    from infrastructure.music.platform import PlatformRegistry
    from infrastructure.redis.music_queue import QueueManager

logger = get_logger("MusicPlayback")

_AUTO_PLAY_CHECK_INTERVAL = 10
_PLAY_FADE_DELAY = 5
_DEFAULT_PLAY_DURATION = 300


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

    async def _release_web_link_if_needed(self, queue: QueueManager | None = None) -> None: ...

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
    ) -> tuple[dict | None, str]: ...


class PlaybackEngine:
    """负责自动续播监控、音频预加载、Agora 推流与播放状态通知。"""

    def __init__(self, host: PlaybackHost) -> None:
        self._host = host

    async def auto_play_monitor(self, stop_event: asyncio.Event | None = None) -> None:
        """定期检查播放状态，自动播放下一首（基于播放事件与时长判定）。"""
        h = self._host
        if stop_event is None:
            candidate = getattr(h, "_service_stop_event", None)
            stop_event = candidate if isinstance(candidate, asyncio.Event) else asyncio.Event()
        while not stop_event.is_set():
            wait_seconds = _AUTO_PLAY_CHECK_INTERVAL
            ended = getattr(h.voice, "playback_ended", None)
            if isinstance(ended, asyncio.Event):
                ended.clear()
            try:
                area = h._resolve_background_area()
                if not area:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=wait_seconds)
                        return
                    except asyncio.TimeoutError:
                        continue

                stream_song: dict | None = None
                stream_session: PlaybackSessionSnapshot | None = None
                record_song: dict | None = None
                record_channel = ""
                notify_song: dict | None = None
                notify_source = ""
                queue = None
                is_playing = False

                async with h._playback_lock:
                    session = h._playback_snapshot_locked()
                    if session.area is not None and session.area.value != area:
                        logger.debug(
                            "自动播放跳过已切换的域: resolved=%s current=%s generation=%d",
                            area[:8],
                            session.area.value[:8],
                            session.generation,
                        )
                        wait_seconds = _PLAY_FADE_DELAY
                    else:
                        queue = h._get_queue(area)
                        is_playing = await self.is_playing(queue=queue)

                    if queue is not None and not is_playing:
                        current = await queue.get_current()
                        finished_song = None

                        if current is not None:
                            logger.info("自动播放监控: 歌曲已播完，清理 current 状态")
                            finished_song = current
                            await queue.clear_current()
                            try:
                                await queue.clear_play_state()
                            except Exception as e:
                                logger.debug("自动播放监控清理 play_state 失败: %s", e)
                            current = None
                            session = h._advance_playback_generation_locked()

                        queue_length = await queue.get_queue_length()
                        if (queue_length > 0 or finished_song is not None) and current is None:
                            if session.area is None or session.channel is None:
                                wait_seconds = 2
                            else:
                                next_song, source = await h._dequeue_next_song(
                                    natural_end=finished_song is not None,
                                    current_song=finished_song,
                                    queue=queue,
                                )
                                if next_song:
                                    if finished_song is None:
                                        session = h._advance_playback_generation_locked()
                                    ch = next_song.get("channel") or session.channel
                                    next_song["channel"] = ch
                                    next_song["area"] = area

                                    if not ch:
                                        logger.warning("自动播放: 未获取到消息频道，歌曲保留在队列")
                                        try:
                                            await (await queue.client()).lpush(
                                                queue._qkey(),
                                                json.dumps(next_song, ensure_ascii=False),
                                            )
                                        except Exception as e:
                                            logger.error("自动播放回退入队失败，歌曲可能丢失: %s", e)
                                        wait_seconds = 2
                                    else:
                                        await self.set_current_song(next_song, area, queue)

                                        stream_song = next_song
                                        stream_session = session
                                        record_song = next_song
                                        record_channel = ch
                                        notify_song = next_song
                                        notify_source = source
                                        wait_seconds = _PLAY_FADE_DELAY
                                        logger.info("自动播放: %s", next_song.get("name"))

                        elif queue_length == 0 and current is None and session.channel:
                            grace = time.time() - h._voice_enter_time < 30
                            if not grace:
                                logger.info("队列已空，Bot 自动退出语音频道")
                                await h._leave_current_voice_channel()

                    if queue is not None:
                        await h._release_web_link_if_needed(queue=queue)

                if record_song is not None:
                    await self.record_play(record_song, record_channel, str(record_song.get("user") or ""))
                if stream_song is not None and stream_session is not None:
                    self.start_stream_task(stream_song, stream_session)
                    await self.preload_next_song_if_any(queue=queue)
                elif not is_playing and queue is not None and record_song is None:
                    self.notify_playing_state_stopped()
                if notify_song is not None and notify_source != "autoplay":
                    text = await self.build_now_playing_text("自动播放", notify_song)
                    await h.sender.send_message(
                        text=text,
                        attachments=notify_song.get("attachments", []),
                        channel=record_channel,
                        area=area,
                    )

            except Exception as e:
                logger.error("自动播放监控出错: %s", e)
                wait_seconds = _PLAY_FADE_DELAY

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
                h.voice.preload_audio(
                    next_item["url"],
                    headers=self.stream_request_headers(
                        str(next_item.get("platform") or "netease"),
                        str(next_item.get("song_id") or ""),
                    ),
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
        task = h._create_task(
            self.stream_to_voice_channel(
                str(song["url"]),
                str(song.get("name") or "music"),
                session,
                str(song.get("song_id") or ""),
                str(song.get("platform") or "netease"),
            ),
            name=f"music-stream-{session.generation}",
        )
        h._stream_tasks.add(task)
        task.add_done_callback(h._stream_tasks.discard)

    async def stream_to_voice_channel(
        self,
        url: str,
        name: str,
        session: PlaybackSessionSnapshot,
        song_id: str = "",
        platform_name: str = "netease",
    ) -> None:
        """后台任务：仅在捕获的播放会话仍有效时向 Agora 提交推流。"""
        h = self._host
        if session.area is None:
            logger.warning("推流快照缺少播放域，已拒绝")
            return
        area_id = session.area.value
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
                h._play_start_time = 0
                h._play_duration = 0
                await q.clear_current()
                try:
                    await q.clear_play_state()
                except Exception as e:
                    logger.debug("推流前清理 play_state 失败: %s", e)
                self.notify_playing_state_stopped()
                self._emit_state_changed(area_id)
                return

        async def _on_audio_started():
            async with h._playback_lock:
                if not h._playback_snapshot_is_current_locked(session):
                    return
                self.notify_playing_state_started({"name": name, "platform": platform_name})
                h._play_start_time = time.time()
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
                    refetch = p or h.netease
                    new_url = await refetch.get_song_url(song_id)
                    if new_url:
                        async with h._playback_lock:
                            if not h._playback_snapshot_is_current_locked(session):
                                return
                        await voice.play_audio(
                            new_url,
                            on_started=_on_audio_started,
                            headers=stream_headers,
                            prefer_remote=platform_name == "netease",
                            should_play=_session_is_current,
                        )
                        logger.info("重新获取URL后推流成功: %s", name)
                        return
                except PlaybackAbortedError as exc:
                    logger.info("重试阶段推流任务已中止: %s (%s)", name, exc)
                    return
                except Exception as inner_e:
                    logger.debug("重新获取音频 URL 失败: %s", inner_e)
            logger.warning("Agora 推流失败: %s", e)

            async with h._playback_lock:
                if not h._playback_snapshot_is_current_locked(session):
                    return
                h._play_start_time = 0
                h._play_duration = 0
                await q.clear_current()
                try:
                    await q.clear_play_state()
                except Exception as clear_e:
                    logger.debug("推流失败后清理 play_state 失败: %s", clear_e)
                self.notify_playing_state_stopped()
                self._emit_state_changed(session.area.value)

    def _emit_state_changed(self, area: str = "") -> None:
        notifier = getattr(self._host, "notify_state_changed", None)
        if callable(notifier):
            notifier(area)

    async def set_current_song(self, song: dict, area: str, queue: QueueManager) -> None:
        """调用方须持有播放锁：给歌曲分配新的 play_uuid 并写为当前播放。"""
        song["play_uuid"] = str(uuid.uuid4())
        await self._host._mark_web_active_area(area, queue=queue)
        await self.start_playing(song.get("duration_ms", 0), area=area)
        await queue.set_current(song)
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
        try:
            await SongCache.record_play(
                str(song.get("song_id") or ""),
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
        h._play_duration = duration_ms / 1000 if duration_ms else _DEFAULT_PLAY_DURATION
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
        """根据状态与时间判断当前歌曲是否还在播放（暂停也算播放中）。"""
        h = self._host
        if h._play_start_time <= 0:
            return False
        try:
            ps = await (queue or h.queue).get_play_state()
            if ps:
                if ps.get("paused"):
                    return True
                if ps.get("loading") is True:
                    elapsed = time.time() - h._play_start_time
                    return elapsed < h._play_duration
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
        elapsed = time.time() - h._play_start_time
        return elapsed < h._play_duration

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
