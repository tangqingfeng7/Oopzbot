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

    async def execute(self, command: WebCommand, queue=None) -> bool:
        logger.info("Web 控制命令: scope=%s action=%s", command.scope, command.action)
        notify_next: dict | None = None
        try:
            if isinstance(command, GlobalWebCommand):
                return await self._handle_volume(cast(int, command.payload["value"]))
            if not isinstance(command, AreaWebCommand) or queue is None:
                return False
            async with self.h._playback_lock:
                session = self.h._playback_snapshot_locked()
                if session.area != command.area:
                    return False
                if command.action == "next":
                    ok, notify_next = await self._handle_next(queue, command.area.value, session)
                    if not ok:
                        return False
                elif command.action == "stop":
                    await self._handle_stop(queue)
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
        return True

    async def _stop_voice_audio(self, context: str):
        if not (self.h.voice and self.h.voice.available):
            return
        try:
            self.h.voice.set_playing(False)
            await self.h.voice.service.stop()
        except Exception as e:
            logger.debug(f"{context} 停止音频失败: {e}")

    async def _handle_next(self, queue, area: str, session) -> tuple[bool, dict | None]:
        """Web 端用户主动切下一首：共用手动切歌逻辑，取歌失败时保持当前播放不变。"""
        h = self.h
        channel = session.channel

        next_song = None
        if channel:
            try:
                next_song, _source = await h._dequeue_manual_next(
                    queue=queue,
                    allow_autoplay=True,
                )
            except Exception as e:
                logger.warning(f"Web next 取下一首失败，保持当前播放不变: {e}")
                return False, None

        session = h._advance_playback_generation_locked()
        await self._stop_voice_audio("执行 next 时")

        if not next_song:
            if h.voice is not None:
                h.voice.cancel_preloads()
            await h.playback.clear_current_playback(area, queue)
            h.playback.notify_playing_state_stopped()
            return True, None

        next_song["channel"] = next_song.get("channel") or channel
        next_song["area"] = area

        await h.playback.set_current_song(next_song, area, queue)

        h.playback.start_stream_task(next_song, session)
        await h.playback.preload_next_song_if_any(queue=queue)
        return True, next_song

    async def _handle_stop(self, queue):
        area = str(getattr(queue, "area", "") or getattr(self.h, "_voice_channel_area", "") or "").strip()
        self.h._advance_playback_generation_locked()
        await self.h.playback.clear_current_playback(area, queue)
        await queue.clear_queue()
        if self.h.voice is not None:
            self.h.voice.cancel_preloads()
        await self._stop_voice_audio("执行 stop 时")
        await self.h._leave_current_voice_channel()
        self.h.playback.notify_playing_state_stopped()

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
        if not (self.h.voice and self.h.voice.available and await self.h.voice.service.resume()):
            return False
        area = str(getattr(queue, "area", "") or getattr(self.h, "_voice_channel_area", "") or "").strip()
        self.h.voice.set_playing(True)
        self.h.playback.notify_playing_state_resumed()
        ps: dict | None = None
        try:
            ps = await queue.get_play_state()
        except Exception as e:
            logger.debug(f"执行 resume 时读取 play_state 失败: {e}")
        if not ps:
            ps = self.h.playback.active_play_state(area)
        if not ps:
            self.h.playback.mark_resumed(area, start_time=self.h._play_start_time)
            return True
        elapsed = float(ps.get("pause_elapsed") or 0)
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
        if active_ps is not None:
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
