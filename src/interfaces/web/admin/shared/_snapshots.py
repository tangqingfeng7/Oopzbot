"""后台总览与播放快照辅助：概览载荷、日志尾部、热门歌曲与队列快照。"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections import deque

from infrastructure.config.logger import get_logger
from infrastructure.redis.client import is_degraded
from infrastructure.redis.keys import (
    CURRENT as KEY_CURRENT,
)
from infrastructure.redis.keys import (
    PLAY_STATE as KEY_PLAY_STATE,
)
from infrastructure.redis.keys import (
    QUEUE as KEY_QUEUE,
)
from infrastructure.redis.keys import (
    area_key as _area_key,
)
from infrastructure.redis.music_queue import ensure_queue_item_ids, queue_item_token
from infrastructure.redis.protocol import RedisDataStore, redis_json_object
from infrastructure.storage.database import Statistics, db_connection

from ._area import _music_area_context
from ._runtime import _get_plugin_runtime, _get_redis, _get_started_at

logger = get_logger("WebPlayerAdmin")


async def _overview_payload() -> dict:
    redis_status = "connected"
    queue_len = 0
    playing: dict = {}
    r = await _get_redis()
    area_context = await _music_area_context(r)
    try:
        await r.ping()
        if is_degraded(r):
            redis_status = "degraded_memory"
        area = area_context.get("area", "")
        if area:
            queue_len, current_raw, play_state_raw = await asyncio.gather(
                r.llen(_area_key(KEY_QUEUE, area)),
                r.get(_area_key(KEY_CURRENT, area)),
                r.get(_area_key(KEY_PLAY_STATE, area)),
            )
            playing = {
                "available": True,
                "current": (
                    redis_json_object(current_raw, field="当前播放歌曲")
                    if current_raw
                    else None
                ),
                "play_state": (
                    redis_json_object(play_state_raw, field="播放状态")
                    if play_state_raw
                    else None
                ),
                "area": area,
            }
        else:
            playing = {
                "available": False,
                "code": "playback_area_unavailable",
                "current": None,
                "play_state": None,
                "area": "",
            }
    except Exception as e:
        redis_status = f"error: {e}"

    today, summary = await asyncio.gather(
        Statistics.get_today(),
        Statistics.get_summary(),
    )
    runtime = _get_plugin_runtime()
    stats_db = runtime.get_capability("message_stats") if runtime is not None else None
    today_messages: int | None = None
    active_users: int | None = None
    if stats_db is not None:
        today_messages, active_users = await asyncio.gather(
            stats_db.get_today_total(),
            stats_db.get_active_users_today(),
        )
    return {
        "ok": True,
        "uptime_seconds": int(time.time() - _get_started_at()),
        "redis": redis_status,
        "queue_length": queue_len,
        "playing": playing,
        "music_area": area_context,
        "statistics_today": today or {},
        "statistics_summary": summary,
        "today_messages": today_messages,
        "active_users_today": active_users,
    }


_LOG_HEADER_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+\[([^\]]+)\]\s+(DEBUG|INFO|WARNING|ERROR|CRITICAL):"
)

_NOISY_LOG_SOURCES = frozenset({
    "aiosqlite",
    "urllib3",
    "urllib3.connectionpool",
    "httpcore",
    "httpx",
    "httpx2",
    "uvicorn.access",
    "asyncio",
    "websockets",
    "charset_normalizer",
    "watchfiles",
    "multipart",
    "PIL",
})


def _is_noisy_source(source: str) -> bool:
    if source in _NOISY_LOG_SOURCES:
        return True
    prefix = source.split(".", 1)[0]
    return prefix in _NOISY_LOG_SOURCES


def _should_keep_log_record(source: str, level: str, mode: str) -> bool:
    if mode == "all":
        return True
    if mode == "warn":
        return level in ("WARNING", "ERROR", "CRITICAL")
    # 默认 important 模式：保留核心业务 INFO 及全部 WARNING/ERROR/CRITICAL，过滤 DEBUG 与底层库噪声
    if level == "DEBUG":
        return False
    return not (level == "INFO" and _is_noisy_source(source))


def _tail_file(path: str, lines: int = 200, level: str = "important") -> list[str]:
    if not os.path.exists(path):
        return []
    max_lines = max(1, min(int(lines), 2000))
    mode = level if level in ("important", "warn", "all") else "important"
    dq: deque[str] = deque(maxlen=max_lines)
    keep_current = mode == "all"
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            if mode == "all":
                dq.append(line)
                continue
            m = _LOG_HEADER_RE.match(line)
            if m:
                keep_current = _should_keep_log_record(m.group(1), m.group(2), mode)
            if keep_current:
                dq.append(line)
    return list(dq)


async def _top_songs_from_play_history(page: int = 1, page_size: int = 10) -> tuple[list[dict], int]:
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 10), 100))
    offset = (page - 1) * page_size
    async with db_connection() as conn:
        async with conn.execute(
            """
            SELECT COUNT(DISTINCT ph.song_cache_id) AS c
            FROM play_history ph
            """
        ) as cursor:
            total_row = await cursor.fetchone()
        total = int(total_row["c"] if total_row else 0)
        async with conn.execute(
            """
            SELECT
                sc.song_id AS song_id,
                COALESCE(sc.platform, ph.platform, '') AS platform,
                COALESCE(sc.song_name, '') AS song_name,
                COALESCE(sc.artist, '') AS artist,
                COALESCE(sc.album, '') AS album,
                COUNT(ph.id) AS play_count,
                MAX(ph.played_at) AS last_played_at
            FROM play_history ph
            LEFT JOIN song_cache sc ON sc.id = ph.song_cache_id
            GROUP BY ph.song_cache_id
            ORDER BY play_count DESC, last_played_at DESC, MAX(ph.id) DESC
            LIMIT ? OFFSET ?
            """,
            (page_size, offset),
        ) as cursor:
            rows = await cursor.fetchall()
    return [dict(r) for r in rows], total


async def _top_song_leader_plays() -> int:
    async with (
        db_connection() as conn,
        conn.execute(
            """
            SELECT COUNT(ph.id) AS c
            FROM play_history ph
            GROUP BY ph.song_cache_id
            ORDER BY c DESC
            LIMIT 1
            """
        ) as cursor,
    ):
        row = await cursor.fetchone()
    return int(row["c"] if row else 0)


async def _queue_snapshot(redis_client: RedisDataStore, area: str = "") -> list[dict]:
    if not str(area or "").strip():
        return []
    items = await ensure_queue_item_ids(redis_client, _area_key(KEY_QUEUE, area))
    queue: list[dict] = []
    for i, item in enumerate(items):
        try:
            song = redis_json_object(item, field="队列歌曲")
        except Exception as e:
            logger.debug("解析队列项 %d 失败: %s", i, e)
            song = {}
        queue.append({
            "index": i,
            "id": song.get("song_id") or song.get("id"),
            "name": song.get("name", ""),
            "artists": song.get("artists", ""),
            "album": song.get("album", ""),
            "durationText": song.get("durationText") or song.get("duration", ""),
            "item_token": queue_item_token(item),
        })
    return queue


async def _current_song_snapshot(
    redis_client: RedisDataStore,
    area: str = "",
) -> dict | None:
    if not str(area or "").strip():
        return None
    try:
        raw = await redis_client.get(_area_key(KEY_CURRENT, area))
        if not raw:
            return None
        song = redis_json_object(raw, field="当前播放歌曲")
        return {
            "id": song.get("song_id") or song.get("id"),
            "name": song.get("name", ""),
            "artists": song.get("artists", ""),
            "album": song.get("album", ""),
            "durationText": song.get("durationText") or song.get("duration", ""),
        }
    except Exception:
        logger.debug("读取当前播放信息失败", exc_info=True)
        return None


__all__ = [
    "_current_song_snapshot",
    "_overview_payload",
    "_queue_snapshot",
    "_tail_file",
    "_top_songs_from_play_history",
]
