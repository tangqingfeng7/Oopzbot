import inspect
import time
from collections.abc import Mapping
from typing import cast

from domain.playback import AreaWebCommand, GlobalWebCommand, WebCommand
from infrastructure.config.logger import get_logger

logger = get_logger("MusicWebControl")


class WebControlExecutor:
    """执行来自 Web 面板的控制命令。"""

    def __init__(self, handler):
        self.h = handler

    async def execute(self, command: WebCommand, queue=None) -> bool | dict[str, object]:
        logger.info("Web 控制命令: scope=%s action=%s", command.scope, command.action)
        notify_next: dict | None = None
        result: bool | dict[str, object] = True
        try:
            if isinstance(command, GlobalWebCommand):
                return await self._handle_volume(cast(int, command.payload["value"]))
            if not isinstance(command, AreaWebCommand) or queue is None:
                return False
            if command.action == "next":
                result, notify_next = await self._execute_next(queue, command.area)
                if isinstance(result, dict):
                    if not result.get("ok"):
                        return result
                elif not result:
                    return False
            else:
                async with self.h._playback_lock:
                    session = self.h._playback_snapshot_locked()
                    if session.area != command.area:
                        return False
                    if command.action == "stop":
                        result = await self._handle_stop(queue)
                    elif command.action == "pause":
                        return await self._handle_pause(queue)
                    elif command.action == "resume":
                        return await self._handle_resume(queue)
                    elif command.action == "seek":
                        return await self._handle_seek(queue, cast(float, command.payload["time"]))
                    elif command.action == "notify":
                        await self._handle_notify(queue, command.payload, command.area.value)
                    else:
                        return False
        except Exception as e:
            logger.warning("执行 Web 命令异常 (%s): %s", command.action, e)
            return False

        if notify_next is not None:
            try:
                attachments = await self.h.playback.ensure_notify_attachments(notify_next)
                text = await self.h.playback.build_now_playing_text("切换到下一首", notify_next)
                await self.h.sender.send_message(
                    text=text,
                    attachments=attachments,
                    channel=notify_next["channel"],
                    area=notify_next["area"],
                )
            except Exception as e:
                logger.warning(f"Web 切歌通知发送失败: {e}")
        return result

    async def _stop_voice_audio(self, context: str):
        if not (self.h.voice and self.h.voice.available):
            return
        try:
            self.h.voice.set_playing(False)
            await self.h.voice.service.stop()
        except Exception as e:
            logger.debug(f"{context} 停止音频失败: {e}")

    async def _execute_next(self, queue, area_id) -> tuple[bool | dict[str, object], dict | None]:
        """Web 端切歌：避免在持有播放锁时同步等待自动续播的外网请求。"""
        h = self.h
        area = area_id.value
        pending_session = None
        async with h._playback_lock:
            session = h._playback_snapshot_locked()
            if session.area != area_id:
                return False, None
            channel = session.channel
            next_song = None
            source = ""
            if channel:
                try:
                    next_song, source = await h._dequeue_manual_next(
                        queue=queue,
                        allow_autoplay=True,
                        defer_autoplay=True,
                    )
                except Exception as e:
                    logger.warning(f"Web next 取下一首失败，保持当前播放不变: {e}")
                    return False, None
            if next_song is None and source == "autoplay":
                pending_session = session
            else:
                return await self._commit_next_locked(queue, area, session, next_song, source)

        try:
            autoplay_song = await h._build_autoplay_song(None)
        except Exception as e:
            logger.warning(f"Web next 自动续播取歌失败，保持当前播放不变: {e}")
            return False, None

        async with h._playback_lock:
            if not h._playback_snapshot_is_current_locked(pending_session):
                return False, None
            # 锁外拉取推荐歌期间若有新歌入队，优先播放用户新点的队列歌曲。
            if await queue.get_queue_length() > 0:
                try:
                    queued_song, queued_source = await h._dequeue_manual_next(
                        queue=queue,
                        allow_autoplay=False,
                    )
                except Exception as e:
                    logger.warning(f"Web next 复查队列失败，保持当前播放不变: {e}")
                    return False, None
                if queued_song is not None:
                    return await self._commit_next_locked(
                        queue, area, pending_session, queued_song, queued_source
                    )
            return await self._commit_next_locked(queue, area, pending_session, autoplay_song, "autoplay")

    async def _handle_next(self, queue, area: str, session) -> tuple[bool | dict[str, object], dict | None]:
        """Web 端用户主动切下一首：共用手动切歌逻辑，取歌失败时保持当前播放不变。"""
        h = self.h
        channel = session.channel

        next_song = None
        source = ""
        if channel:
            try:
                next_song, source = await h._dequeue_manual_next(
                    queue=queue,
                    allow_autoplay=True,
                )
            except Exception as e:
                logger.warning(f"Web next 取下一首失败，保持当前播放不变: {e}")
                return False, None

        return await self._commit_next_locked(queue, area, session, next_song, source)

    async def _commit_next_locked(
        self,
        queue,
        area: str,
        session,
        next_song: dict | None,
        source: str,
    ) -> tuple[bool | dict[str, object], dict | None]:
        h = self.h
        channel = session.channel
        session = h._advance_playback_generation_locked()
        await self._stop_voice_audio("执行 next 时")

        if not next_song:
            if h.voice is not None:
                h.voice.cancel_preloads()
            cleaned = await h.playback.clear_current_playback(area, queue)
            h.playback.notify_playing_state_stopped()
            return {
                "ok": True,
                "switched": False,
                "empty": True,
                "cleaned": cleaned,
                "message": "队列已空，已停止播放" if cleaned else "队列已空，已停止播放（旧状态清理待重试）",
            }, None

        next_song["channel"] = next_song.get("channel") or channel
        next_song["area"] = area

        try:
            await h.playback.set_current_song(next_song, area, queue)
        except Exception as exc:
            logger.warning("Web next 写入当前曲目失败 area=%s: %s", area, exc)
            requeued = False
            if source == "queue":
                try:
                    await queue.requeue_front(next_song)
                    requeued = True
                except Exception as requeue_exc:
                    logger.warning("Web next 失败后回退待播歌曲失败 area=%s: %s", area, requeue_exc)
            h.playback.notify_playing_state_stopped()
            h.notify_state_changed(area)
            return {
                "ok": False,
                "switched": False,
                "requeued": requeued,
                "error": "切换下一首失败，请稍后重试",
            }, None

        h.playback.start_stream_task(next_song, session)
        await h.playback.preload_next_song_if_any(queue=queue)
        return {
            "ok": True,
            "switched": True,
            "empty": False,
            "cleaned": True,
            "message": "已切换下一首",
        }, next_song

    async def _handle_stop(self, queue) -> dict[str, object]:
        area = str(getattr(queue, "area", "") or getattr(self.h, "_voice_channel_area", "") or "").strip()
        self.h._advance_playback_generation_locked()
        if self.h.voice is not None:
            self.h.voice.cancel_preloads()
        await self._stop_voice_audio("执行 stop 时")
        cleaned = await self.h.playback.clear_current_playback(area, queue)
        left_voice = True
        try:
            await self.h._leave_current_voice_channel()
        except Exception as exc:
            left_voice = False
            logger.warning("停止播放后退出语音频道失败 area=%s: %s", area, exc)
        self.h.playback.notify_playing_state_stopped()
        queue_cleared = True
        try:
            await queue.clear_queue()
        except Exception as exc:
            queue_cleared = False
            logger.warning("停止播放后清空待播队列失败 area=%s: %s", area, exc)

        if not left_voice or not queue_cleared:
            failures: list[str] = []
            if not left_voice:
                failures.append("退出语音频道失败")
            if not queue_cleared:
                failures.append("队列清空失败")
            return {
                "ok": False,
                "stopped": True,
                "left_voice": left_voice,
                "queue_cleared": queue_cleared,
                "cleaned": cleaned,
                "error": f"播放已停止，{'且'.join(failures)}",
            }
        return {
            "ok": True,
            "stopped": True,
            "left_voice": True,
            "queue_cleared": True,
            "cleaned": cleaned,
            "message": "已停止播放并清空队列",
        }

    async def _handle_pause(self, queue) -> bool:
        if self.h.voice and self.h.voice.available and await self.h.voice.service.pause():
            area = str(getattr(queue, "area", "") or getattr(self.h, "_voice_channel_area", "") or "").strip()
            self.h.voice.set_playing(False)
            elapsed = max(0.0, time.time() - self.h._play_start_time)
            self.h.playback.mark_paused(area, elapsed)
            await self.h._update_play_state_redis(
                queue=queue,
                loading=False,
                paused=True,
                pause_elapsed=elapsed,
            )
            self.h.playback.notify_playing_state_paused()
            return True
        return False

    async def _handle_resume(self, queue) -> bool:
        if not (self.h.voice and self.h.voice.available):
            return False
        area = str(getattr(queue, "area", "") or getattr(self.h, "_voice_channel_area", "") or "").strip()
        backend = getattr(self.h.voice.service, "backend", None)
        raw_before = getattr(backend, "recovery_count", None)
        recovery_before = raw_before if isinstance(raw_before, int) and not isinstance(raw_before, bool) else None
        resumed = await self.h.voice.service.resume()
        if not resumed:
            raw_after = getattr(backend, "recovery_count", None)
            recovery_after = raw_after if isinstance(raw_after, int) and not isinstance(raw_after, bool) else None
            track_lost = (
                recovery_before is not None
                and recovery_after is not None
                and recovery_after > recovery_before
            )
            if not track_lost:
                get_state = getattr(self.h.voice.service, "get_state", None)
                if callable(get_state):
                    try:
                        state = get_state()
                        if inspect.isawaitable(state):
                            state = await state
                        if isinstance(state, str) and state.strip().lower() not in {"playing", "paused"}:
                            track_lost = True
                    except Exception as exc:
                        logger.debug("执行 resume 失败后检查浏览器状态失败: %s", exc)
            if track_lost:
                logger.warning("恢复播放时语音浏览器已重启且原音轨已丢失，清理当前曲目状态 area=%s", area)
                self.h.voice.set_playing(False)
                self.h._advance_playback_generation_locked()
                await self.h.playback.clear_current_playback(area, queue)
                self.h.playback.notify_playing_state_stopped()
                self.h.notify_state_changed(area)
            return False
        self.h.voice.set_playing(True)
        self.h.playback.notify_playing_state_resumed()
        raw_active = self.h.playback.active_play_state(area)
        ps: Mapping[str, object] | None = raw_active if isinstance(raw_active, Mapping) else None
        if ps is None:
            try:
                redis_ps = await queue.get_play_state()
                if isinstance(redis_ps, Mapping):
                    ps = redis_ps
            except Exception as e:
                logger.debug(f"执行 resume 时读取 play_state 失败: {e}")
        if not ps:
            self.h.playback.mark_resumed(area, start_time=self.h._play_start_time)
            return True
        raw_elapsed = ps.get("pause_elapsed")
        elapsed = float(raw_elapsed) if isinstance(raw_elapsed, (int, float, str)) and not isinstance(raw_elapsed, bool) else 0.0
        self.h._play_start_time = time.time() - elapsed
        self.h.playback.mark_resumed(area, start_time=self.h._play_start_time)
        await self.h._update_play_state_redis(
            queue=queue,
            start_time=self.h._play_start_time,
            loading=False,
            paused=False,
            pause_elapsed=None,
        )
        return True

    async def _handle_seek(self, queue, seek_time: float) -> bool:
        if not (self.h.voice and self.h.voice.available):
            return False
        if not await self.h.voice.service.seek(seek_time):
            return False
        area = str(getattr(queue, "area", "") or getattr(self.h, "_voice_channel_area", "") or "").strip()
        was_paused = False
        active_ps = self.h.playback.active_play_state(area)
        if isinstance(active_ps, Mapping):
            was_paused = bool(active_ps.get("paused"))
        else:
            try:
                ps = await queue.get_play_state()
                if ps:
                    was_paused = bool(ps.get("paused"))
            except Exception as e:
                logger.debug(f"seek 时读取 play_state 失败: {e}")
        self.h._play_start_time = time.time() - seek_time
        self.h.playback.mark_seeked(
            area,
            start_time=self.h._play_start_time,
            paused=was_paused,
            pause_elapsed=seek_time if was_paused else None,
        )
        await self.h._update_play_state_redis(
            queue=queue,
            start_time=self.h._play_start_time,
            loading=False,
            paused=was_paused,
            pause_elapsed=seek_time if was_paused else None,
        )
        return True

    async def _handle_volume(self, vol: int) -> bool:
        """已连接语音频道时实时调节 SDK 音量并返回实际结果；未连接时仅允许保存预设。"""
        if self.h.voice and self.h.voice.available and getattr(self.h, "_voice_channel_id", None):
            return bool(await self.h.voice.service.set_volume(vol))
        return True

    async def _handle_notify(self, queue, info: Mapping[str, object], area: str):
        ch = self.h._voice_channel_id
        if not ch:
            return

        name = info.get("name", "未知")
        artists = info.get("artists", "未知")
        pos = info.get("position", "?")
        pos_int = pos if isinstance(pos, int) and not isinstance(pos, bool) else 1
        has_current = False
        try:
            has_current = await queue.get_current() is not None
        except Exception as e:
            logger.debug(f"读取当前播放状态失败，按队列位置展示: {e}")
        if not has_current:
            try:
                has_current = bool(await self.h.playback.is_playing(queue=queue))
            except Exception as e:
                logger.debug(f"读取播放状态失败，按队列位置展示: {e}")
        actual = max(1, pos_int + (1 if has_current else 0))
        text = f"[Web 点歌] {name} - {artists}\n已加入队列 (位置: {actual})"
        try:
            await self.h.sender.send_message(text, channel=ch, area=area)
        except Exception as e:
            logger.warning(f"Web 通知消息发送失败: {e}")
