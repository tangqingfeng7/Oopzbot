from __future__ import annotations

import json
import math
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast
from urllib.parse import urlsplit

from core.logger import get_logger
from music.area_resolution import PlaybackAreaUnavailable
from music.netease import NeteaseCloud
from music.web_command import (
    AreaAction,
    AreaId,
    AreaWebCommand,
    GlobalWebCommand,
    WebCommand,
)
from storage.music_queue import (
    atomic_queue_move_to_front_checked,
    atomic_queue_remove_at_checked,
)
from storage.redis_keys import (
    CURRENT,
    PLAY_MODE,
    QUEUE,
    VOLUME,
    area_key,
)
from storage.redis_protocol import PlaybackCommandStore, redis_int

logger = get_logger("PlaybackControl")

_AREA_COMMAND_ACTIONS = frozenset({"next", "stop", "pause", "resume", "seek"})
_AREA_DIRECT_ACTIONS = frozenset({"clear", "mode"})
_VALID_PLAY_MODES = frozenset({"list", "single", "shuffle", "stop"})

CommandDispatchResult = bool | Mapping[str, object]
CommandDispatcher = Callable[[WebCommand], Awaitable[CommandDispatchResult]]


def _sanitize_cover_url(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return text


def playback_area_unavailable_result() -> dict[str, object]:
    return {
        "ok": False,
        "code": PlaybackAreaUnavailable.code,
        "error": PlaybackAreaUnavailable.message,
    }


class PlaybackControlService:
    """统一承载进程内播放控制、队列原子变更和 Web 点歌。"""

    def __init__(
        self,
        redis_client: PlaybackCommandStore,
        *,
        redis_provider: Callable[[], Awaitable[PlaybackCommandStore]] | None = None,
        platform_resolver: Callable[[str], Any] | None = None,
        command_dispatcher: CommandDispatcher | None = None,
        on_change: Callable[[str], None] | None = None,
        default_volume: int = 50,
    ) -> None:
        async def _fixed_client() -> PlaybackCommandStore:
            return redis_client

        # provider 统一为异步：未显式提供时退化为返回构造时传入的客户端。
        self._redis_provider = redis_provider or _fixed_client
        self._platform_resolver = platform_resolver
        self._command_dispatcher = command_dispatcher
        self._on_change = on_change
        self._default_volume = max(0, min(100, int(default_volume)))

    @staticmethod
    def _area(value: str) -> AreaId | None:
        normalized = str(value or "").strip()
        return AreaId(normalized) if normalized else None

    def _notify_change(self, area: str = "") -> None:
        if self._on_change is not None:
            try:
                self._on_change(area)
            except Exception:
                logger.debug("广播播放状态变更事件失败", exc_info=True)

    async def control(
        self,
        *,
        action: str,
        payload: Mapping[str, object],
        area: str = "",
    ) -> dict[str, object]:
        """执行一项播放控制；只有音量允许不带域。"""
        normalized_action = str(action or "").strip()
        redis_client = await self._redis_provider()
        if normalized_action == "volume":
            volume = self._normalize_volume(payload.get("value"))
            if self._command_dispatcher is not None:
                applied = await self._command_dispatcher(
                    GlobalWebCommand("volume", {"value": volume})
                )
                if not applied:
                    getter: Callable[[str], Awaitable[object | None]] | None = getattr(redis_client, "get", None)
                    current_raw = await getter(VOLUME) if getter is not None else None
                    current_volume = self._normalize_volume(current_raw)
                    return {
                        "ok": False,
                        "error": "音量调节失败，请检查当前语音连接",
                        "volume": current_volume,
                    }
            await redis_client.set(VOLUME, str(volume))
            self._notify_change("")
            return {"ok": True, "volume": volume}

        if normalized_action not in _AREA_COMMAND_ACTIONS | _AREA_DIRECT_ACTIONS:
            return {"ok": False, "error": f"未知操作: {normalized_action}"}

        area_id = self._area(area)
        if area_id is None:
            return playback_area_unavailable_result()

        if normalized_action == "clear":
            await redis_client.delete(area_key(QUEUE, area_id.value))
            self._notify_change(area_id.value)
            return {"ok": True}
        if normalized_action == "mode":
            mode = payload.get("value") or payload.get("mode")
            if not isinstance(mode, str) or mode not in _VALID_PLAY_MODES:
                return {"ok": False, "error": f"未知播放模式: {mode}"}
            await redis_client.set(area_key(PLAY_MODE, area_id.value), mode)
            self._notify_change(area_id.value)
            return {"ok": True, "mode": mode}

        command_payload: dict[str, object] = {}
        if normalized_action == "seek":
            command_payload = {"time": payload.get("time", 0)}
        try:
            command = AreaWebCommand(
                area_id,
                cast(AreaAction, normalized_action),
                command_payload,
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if self._command_dispatcher is None:
            return {"ok": False, "error": "音乐播放服务未就绪"}
        applied = await self._command_dispatcher(command)
        if isinstance(applied, Mapping):
            result_dict = dict(applied)
            if result_dict.get("ok") or result_dict.get("stopped"):
                self._notify_change(area_id.value)
            if not result_dict.get("ok") and not result_dict.get("error"):
                result_dict["error"] = "播放控制未执行，请检查当前域的语音连接和播放状态"
            return result_dict
        if not applied:
            return {"ok": False, "error": "播放控制未执行，请检查当前域的语音连接和播放状态"}
        self._notify_change(area_id.value)
        if normalized_action == "next":
            getter: Callable[[str], Awaitable[object | None]] | None = getattr(redis_client, "get", None)
            if getter is not None:
                current_after = await getter(area_key(CURRENT, area_id.value))
                switched = current_after is not None
                return {
                    "ok": True,
                    "switched": switched,
                    "empty": not switched,
                    "message": "已切换下一首" if switched else "队列已空，已停止播放",
                }
        return {"ok": True}

    async def mutate_queue(
        self,
        *,
        action: str,
        index: object,
        area: str,
        expected_token: str = "",
    ) -> dict[str, object]:
        """原子删除队列项或将队列项置顶；传入 expected_token 时同时校验目标条目未变。"""
        if action not in {"remove", "top"}:
            return {"ok": False, "error": f"未知操作: {action}"}
        if isinstance(index, bool) or not isinstance(index, int):
            return {"ok": False, "error": "索引无效"}
        parsed_index = index

        area_id = self._area(area)
        if area_id is None:
            return playback_area_unavailable_result()
        key = area_key(QUEUE, area_id.value)
        token = str(expected_token or "").strip()
        if not token:
            return {
                "ok": False,
                "code": "missing_item_token",
                "error": "缺少队列条目标识 item_token，请刷新队列后重试",
            }
        mutation = (
            atomic_queue_remove_at_checked
            if action == "remove"
            else atomic_queue_move_to_front_checked
        )
        status = await mutation(
            await self._redis_provider(),
            key,
            parsed_index,
            expected_fingerprint=token,
        )
        if status == "ambiguous":
            return {
                "ok": False,
                "code": "queue_changed",
                "error": "队列条目缺少独立标识，请刷新队列后重试",
            }
        if status == "mismatch" or status == "invalid_index":
            return {
                "ok": False,
                "code": "queue_changed",
                "error": "队列已变动，请刷新队列后重试",
            }
        if status != "ok":
            return {"ok": False, "error": "索引无效"}
        self._notify_change(area_id.value)
        return {"ok": True}

    async def add_song(
        self,
        *,
        body: Mapping[str, object],
        area: str,
    ) -> dict[str, object]:
        """解析歌曲、原子写入域队列并直接进程内通知音乐处理器。"""
        area_id = self._area(area)
        if area_id is None:
            return playback_area_unavailable_result()
        if self._platform_resolver is None:
            raise RuntimeError("播放控制服务未配置音乐平台解析器")

        song_id = body.get("id")
        if not song_id:
            return {"ok": False, "error": "缺少歌曲 ID"}
        platform_name = str(body.get("platform") or "netease")
        platform = self._platform_resolver(platform_name)
        name = str(body.get("name") or "")[:200]
        artists = str(body.get("artists") or "")[:200]
        album = str(body.get("album") or "")[:200]
        cover = _sanitize_cover_url(body.get("cover"))
        raw_duration = body.get("duration", 0)
        if raw_duration is None or raw_duration == "":
            duration_ms = 0
        elif isinstance(raw_duration, bool) or not isinstance(raw_duration, (int, float, str)):
            return {"ok": False, "error": "歌曲时长格式无效"}
        else:
            try:
                parsed_duration = float(raw_duration)
            except (TypeError, ValueError):
                return {"ok": False, "error": "歌曲时长格式无效"}
            if not math.isfinite(parsed_duration) or parsed_duration < 0:
                return {"ok": False, "error": "歌曲时长格式无效"}
            duration_ms = int(parsed_duration)
        duration_text = str(body.get("durationText") or "")[:64]
        if isinstance(platform, NeteaseCloud):
            try:
                song_id = int(str(song_id))
            except ValueError:
                return {"ok": False, "error": "网易云歌曲 ID 无效"}
            platform.prefetch_lyrics(song_id)
            url = await platform.get_song_url(
                song_id,
                expected_duration_ms=duration_ms or 0,
                song_name=name,
            )
        else:
            url = await platform.get_song_url(song_id)
        if not url:
            detail = (
                getattr(platform, "last_song_url_error", "")
                or "无法获取播放链接，可能需要 VIP"
            )
            return {"ok": False, "error": detail}

        song_data = {
            "platform": platform_name,
            "song_id": str(song_id),
            "queue_item_id": uuid.uuid4().hex,
            "name": name,
            "artists": artists,
            "album": album,
            "url": url,
            "cover": cover,
            "duration": duration_text,
            "duration_ms": duration_ms,
            "attachments": [],
            "channel": "",
            "area": area_id.value,
            "user": "web",
        }
        # 平台解析可能包含数秒网络请求；期间全局 Redis 可能已从内存降级恢复。
        # 真正提交前再取一次客户端，避免把成功响应对应的数据写进已经退役的 fallback。
        redis_client = await self._redis_provider()
        queue_key = area_key(QUEUE, area_id.value)
        queue_length = redis_int(
            await redis_client.rpush(queue_key, json.dumps(song_data, ensure_ascii=False)),
            field="点歌入队返回值",
        )
        self._notify_change(area_id.value)
        if self._command_dispatcher is not None:
            try:
                notify_command = AreaWebCommand(
                    area_id,
                    "notify",
                    {
                        "name": name,
                        "artists": artists,
                        "position": queue_length,
                    },
                )
                await self._command_dispatcher(notify_command)
            except Exception as exc:
                logger.debug("进程内发送 Web 点歌通知失败: %s", exc)
        return {"ok": True, "position": queue_length, "name": name}

    def _normalize_volume(self, raw: object) -> int:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="ignore")
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            return self._default_volume
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = self._default_volume
        return max(0, min(100, value))


__all__ = [
    "PlaybackControlService",
    "playback_area_unavailable_result",
]
