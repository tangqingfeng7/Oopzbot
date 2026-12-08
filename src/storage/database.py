from __future__ import annotations

import asyncio
import atexit
import json
import os
import threading
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from core.logger import get_logger
from core.paths import DATA_DIR

logger = get_logger("Database")

DB_PATH = os.path.join(DATA_DIR, "oopz_cache.db")
CN_TZ = timezone(timedelta(hours=8))
SCHEMA_VERSION = 2


def safe_json_loads(raw: str | None, fallback: Any = None) -> Any:
    """json.loads 安全包装，解析失败返回 fallback。"""
    if not raw:
        return fallback if fallback is not None else {}
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError, TypeError):
        return fallback if fallback is not None else {}


def required_database_id(value: object, *, operation: str) -> int:
    """校验 SQLite 主键结果，避免把失败的 ``lastrowid=None`` 传到业务层。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuntimeError(f"{operation} 未返回有效数据库主键")
    return value


def cn_now() -> str:
    """返回当前中国时间字符串。"""
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def cn_today() -> str:
    """返回当前中国日期字符串。"""
    return datetime.now(CN_TZ).strftime("%Y-%m-%d")


@dataclass
class _PooledConnection:
    path: str
    loop: asyncio.AbstractEventLoop
    conn: aiosqlite.Connection
    lock: asyncio.Lock
    closed: bool = False


_pool_entry: _PooledConnection | None = None
_pool_init_lock_loop: asyncio.AbstractEventLoop | None = None
_pool_init_lock: asyncio.Lock | None = None


def _get_init_lock(loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
    global _pool_init_lock_loop, _pool_init_lock
    if _pool_init_lock is None or _pool_init_lock_loop is not loop:
        _pool_init_lock_loop = loop
        _pool_init_lock = asyncio.Lock()
    return _pool_init_lock


def _resolved_db_path(path: str | None = None) -> str:
    return os.path.abspath(path or DB_PATH)


async def _open_configured_connection(path: str) -> aiosqlite.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA busy_timeout=5000")
    await conn.execute("PRAGMA synchronous=NORMAL")
    cursor = await conn.execute("PRAGMA journal_mode=WAL")
    try:
        await cursor.fetchone()
    finally:
        await cursor.close()
    return conn


async def get_connection(path: str | None = None) -> aiosqlite.Connection:
    """创建独立的已配置异步 SQLite 连接（供需要独立连接生命周期的调用方使用）。"""
    return await _open_configured_connection(_resolved_db_path(path))


def _stop_connection_sync(conn: aiosqlite.Connection) -> None:
    """在旧事件循环已关闭或进程退出时同步关闭底层连接并停止工作线程。"""
    with suppress(Exception):
        conn.stop()
    worker = getattr(conn, "_thread", conn)
    if isinstance(worker, threading.Thread):
        with suppress(Exception):
            if worker.is_alive():
                worker.join(timeout=2.0)


def _close_pool_at_exit() -> None:
    global _pool_entry
    entry = _pool_entry
    _pool_entry = None
    if entry is not None:
        _stop_connection_sync(entry.conn)


atexit.register(_close_pool_at_exit)


async def _acquire_pooled(path: str) -> _PooledConnection:
    global _pool_entry
    loop = asyncio.get_running_loop()
    init_lock = _get_init_lock(loop)
    async with init_lock:
        entry = _pool_entry
        if entry is not None:
            same_target = (
                entry.loop is loop
                and entry.path == path
                and not entry.closed
                and entry.conn._running
                and entry.conn._connection is not None
            )
            if same_target:
                return entry
            _pool_entry = None
            entry.closed = True
            if entry.loop is loop and not entry.loop.is_closed():
                with suppress(Exception):
                    await entry.conn.close()
            else:
                await asyncio.to_thread(_stop_connection_sync, entry.conn)
        conn = await _open_configured_connection(path)
        entry = _PooledConnection(path=path, loop=loop, conn=conn, lock=asyncio.Lock())
        _pool_entry = entry
        return entry


async def close_database(path: str | None = None) -> None:
    """关闭持久 SQLite 连接并释放后台工作线程与文件句柄。"""
    global _pool_entry
    entry = _pool_entry
    if entry is None:
        return
    if path is not None and entry.path != _resolved_db_path(path):
        return
    _pool_entry = None
    loop = asyncio.get_running_loop()
    if entry.loop is loop and not loop.is_closed():
        async with entry.lock:
            entry.closed = True
            with suppress(Exception):
                await entry.conn.close()
    else:
        entry.closed = True
        await asyncio.to_thread(_stop_connection_sync, entry.conn)


@asynccontextmanager
async def db_connection() -> AsyncIterator[aiosqlite.Connection]:
    """复用事件循环内持久连接并通过异步锁保证事务串行提交与异常回滚。"""
    target_path = _resolved_db_path()
    while True:
        entry = await _acquire_pooled(target_path)
        await entry.lock.acquire()
        if entry.closed or not entry.conn._running or entry.conn._connection is None:
            entry.lock.release()
            continue
        break
    try:
        conn = entry.conn
        try:
            yield conn
            await conn.commit()
        except BaseException:
            with suppress(Exception):
                await conn.rollback()
            raise
    finally:
        entry.lock.release()


async def fetchone(
    conn: aiosqlite.Connection,
    sql: str,
    parameters: Iterable[Any] = (),
) -> aiosqlite.Row | None:
    cursor = await conn.execute(sql, tuple(parameters))
    try:
        return await cursor.fetchone()
    finally:
        await cursor.close()


async def fetchall(
    conn: aiosqlite.Connection,
    sql: str,
    parameters: Iterable[Any] = (),
) -> list[aiosqlite.Row]:
    cursor = await conn.execute(sql, tuple(parameters))
    try:
        return list(await cursor.fetchall())
    finally:
        await cursor.close()


async def query_int(sql: str, parameters: Iterable[Any] = ()) -> int:
    """执行单值聚合查询；不带 GROUP BY 的聚合总会返回一行。"""
    async with db_connection() as conn:
        row = await fetchone(conn, sql, parameters)
    assert row is not None
    return int(row[0])


# 按版本号顺序执行的核心表迁移脚本（插件表由各自插件在 on_load 中独立管理）。
_CORE_MIGRATIONS: tuple[tuple[int, str], ...] = (
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS image_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_url TEXT,
            file_key TEXT,
            oopz_url TEXT,
            attachment_data TEXT,
            width INTEGER DEFAULT 0,
            height INTEGER DEFAULT 0,
            use_count INTEGER DEFAULT 1,
            created_at TEXT,
            last_used_at TEXT,
            UNIQUE(source_id, source_type)
        );

        CREATE TABLE IF NOT EXISTS song_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            song_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            song_name TEXT,
            artist TEXT,
            album TEXT,
            play_count INTEGER DEFAULT 1,
            image_cache_id INTEGER,
            created_at TEXT,
            last_played_at TEXT,
            UNIQUE(song_id, platform)
        );

        CREATE TABLE IF NOT EXISTS play_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            song_cache_id INTEGER,
            platform TEXT,
            channel_id TEXT,
            user_id TEXT,
            played_at TEXT
        );

        CREATE TABLE IF NOT EXISTS statistics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT UNIQUE NOT NULL,
            total_plays INTEGER DEFAULT 0,
            cache_hits INTEGER DEFAULT 0,
            cache_misses INTEGER DEFAULT 0,
            platform_breakdown TEXT DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS area_invite_requests (
            code TEXT PRIMARY KEY,
            sender_id TEXT NOT NULL DEFAULT '',
            sender_name TEXT NOT NULL DEFAULT '',
            message_id TEXT NOT NULL DEFAULT '',
            message_timestamp TEXT NOT NULL DEFAULT '',
            invite_status TEXT NOT NULL DEFAULT '',
            area_id TEXT NOT NULL DEFAULT '',
            area_name TEXT NOT NULL DEFAULT '',
            area_avatar TEXT NOT NULL DEFAULT '',
            banner TEXT NOT NULL DEFAULT '',
            channel_id TEXT NOT NULL DEFAULT '',
            channel_name TEXT NOT NULL DEFAULT '',
            channel_type TEXT NOT NULL DEFAULT '',
            is_area_invite INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'pending',
            received_at TEXT NOT NULL,
            processed_at TEXT NOT NULL DEFAULT ''
        );

        DROP INDEX IF EXISTS idx_play_history_played_at;
        DROP INDEX IF EXISTS idx_play_history_user;
        CREATE INDEX IF NOT EXISTS idx_area_invite_requests_state_received
            ON area_invite_requests (state, received_at DESC);
        """,
    ),
    (
        2,
        """
        CREATE INDEX IF NOT EXISTS idx_play_history_song_played
            ON play_history (song_cache_id, played_at DESC);
        CREATE INDEX IF NOT EXISTS idx_play_history_played_desc
            ON play_history (played_at DESC);
        """,
    ),
)


async def get_schema_version() -> int:
    """读取当前 SQLite 数据库的 PRAGMA user_version。"""
    async with db_connection() as conn:
        row = await fetchone(conn, "PRAGMA user_version")
    return int(row[0]) if row is not None else 0


async def init_database() -> None:
    """基于 PRAGMA user_version 顺序执行核心表结构迁移。"""
    async with db_connection() as conn:
        row = await fetchone(conn, "PRAGMA user_version")
        current_version = int(row[0]) if row is not None else 0
        for version, script in _CORE_MIGRATIONS:
            if version <= current_version:
                continue
            await conn.executescript(script)
            await conn.execute(f"PRAGMA user_version = {version}")
            current_version = version
    logger.info("数据库已初始化 (v%d): %s", current_version, DB_PATH)


class ImageCache:
    """图片缓存管理。"""

    @staticmethod
    async def get_by_source(source_id: str, source_type: str) -> dict | None:
        async with db_connection() as conn:
            row = await fetchone(
                conn,
                "SELECT * FROM image_cache WHERE source_id=? AND source_type=?",
                (str(source_id), source_type),
            )
        if row:
            result = dict(row)
            if result.get("attachment_data"):
                result["attachment_data"] = safe_json_loads(result["attachment_data"])
            return result
        return None

    @staticmethod
    async def save(
        source_id: str,
        source_type: str,
        source_url: str,
        attachment: dict,
    ) -> int:
        now = cn_now()
        async with db_connection() as conn:
            cursor = await conn.execute(
                """INSERT INTO image_cache
                   (source_id, source_type, source_url, file_key, oopz_url,
                    attachment_data, width, height, use_count, created_at, last_used_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT(source_id, source_type) DO UPDATE SET
                       source_url=excluded.source_url,
                       file_key=excluded.file_key,
                       oopz_url=excluded.oopz_url,
                       attachment_data=excluded.attachment_data,
                       width=excluded.width,
                       height=excluded.height,
                       use_count=use_count+1,
                       last_used_at=excluded.last_used_at""",
                (
                    str(source_id),
                    source_type,
                    source_url,
                    attachment.get("fileKey", ""),
                    attachment.get("url", ""),
                    json.dumps(attachment, ensure_ascii=False),
                    attachment.get("width", 0),
                    attachment.get("height", 0),
                    now,
                    now,
                ),
            )
            await cursor.close()
            # SQLite 在 ON CONFLICT DO UPDATE 路径不会刷新 last_insert_rowid，
            # 复用单连接时 cursor.lastrowid 可能是其他表之前的 rowid，必须按唯一键回查。
            row = await fetchone(
                conn,
                "SELECT id FROM image_cache WHERE source_id=? AND source_type=?",
                (str(source_id), source_type),
            )
            row_id = row["id"] if row else None
        return required_database_id(row_id, operation="保存图片缓存")

    @staticmethod
    async def increment_use(source_id: str, source_type: str) -> None:
        async with db_connection() as conn:
            await conn.execute(
                "UPDATE image_cache SET use_count=use_count+1, last_used_at=? "
                "WHERE source_id=? AND source_type=?",
                (cn_now(), str(source_id), source_type),
            )


async def _bump_statistics(conn: aiosqlite.Connection, platform: str, cache_hit: bool) -> None:
    hit = 1 if cache_hit else 0
    platform_path = json.dumps(platform, ensure_ascii=False)
    await conn.execute(
        """INSERT INTO statistics
           (date, total_plays, cache_hits, cache_misses, platform_breakdown)
           VALUES (?, 1, ?, ?, json_object(?, 1))
           ON CONFLICT(date) DO UPDATE SET
               total_plays=total_plays+1,
               cache_hits=cache_hits+excluded.cache_hits,
               cache_misses=cache_misses+excluded.cache_misses,
               platform_breakdown=json_set(
                   platform_breakdown, '$.' || ?,
                   COALESCE(json_extract(platform_breakdown, '$.' || ?), 0) + 1
               )""",
        (cn_today(), hit, 1 - hit, platform, platform_path, platform_path),
    )


class SongCache:
    """歌曲缓存与播放统计。"""

    @staticmethod
    async def record_play(
        song_id: str,
        platform: str,
        data: dict,
        image_cache_id: int | None = None,
        channel_id: str | None = None,
        user_id: str | None = None,
        *,
        cache_hit: bool = False,
    ) -> int:
        """记录一次播放：歌曲缓存、播放流水和当日统计在同一事务内落库。"""
        now = cn_now()
        async with db_connection() as conn:
            await conn.execute(
                """INSERT INTO song_cache
                   (song_id, platform, song_name, artist, album, play_count,
                    image_cache_id, created_at, last_played_at)
                   VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                   ON CONFLICT(song_id, platform) DO UPDATE SET
                       song_name=excluded.song_name,
                       artist=excluded.artist,
                       album=excluded.album,
                       play_count=play_count+1,
                       image_cache_id=COALESCE(excluded.image_cache_id, image_cache_id),
                       last_played_at=excluded.last_played_at""",
                (
                    str(song_id),
                    platform,
                    data.get("name", ""),
                    data.get("artists", ""),
                    data.get("album", ""),
                    image_cache_id,
                    now,
                    now,
                ),
            )
            row = await fetchone(
                conn,
                "SELECT id FROM song_cache WHERE song_id=? AND platform=?",
                (str(song_id), platform),
            )
            song_cache_id = required_database_id(row["id"] if row else None, operation="记录歌曲缓存")
            await conn.execute(
                "INSERT INTO play_history "
                "(song_cache_id, platform, channel_id, user_id, played_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (song_cache_id, platform, channel_id, user_id, now),
            )
            await _bump_statistics(conn, platform, cache_hit)
        return song_cache_id

    @staticmethod
    async def update_image_cache(
        song_id: str,
        platform: str,
        image_cache_id: int | None,
    ) -> None:
        """在播放记账之后仅回填封面缓存关联，不增加播放次数或历史记录。"""
        normalized_id = str(song_id or "").strip()
        if not image_cache_id or not normalized_id:
            return
        async with db_connection() as conn:
            await conn.execute(
                "UPDATE song_cache SET image_cache_id=? "
                "WHERE song_id=? AND platform=? AND (image_cache_id IS NULL OR image_cache_id != ?)",
                (image_cache_id, normalized_id, platform, image_cache_id),
            )

    @staticmethod
    async def get_top_songs(limit: int = 10) -> list[dict]:
        async with db_connection() as conn:
            rows = await fetchall(
                conn,
                """
                SELECT
                    sc.id AS id,
                    sc.song_id AS song_id,
                    COALESCE(sc.platform, ph.platform, '') AS platform,
                    COALESCE(sc.song_name, '') AS song_name,
                    COALESCE(sc.artist, '') AS artist,
                    COALESCE(sc.album, '') AS album,
                    sc.image_cache_id AS image_cache_id,
                    COUNT(ph.id) AS play_count,
                    MAX(ph.played_at) AS last_played_at
                FROM play_history ph
                JOIN song_cache sc ON sc.id = ph.song_cache_id
                GROUP BY ph.song_cache_id
                ORDER BY play_count DESC, last_played_at DESC, MAX(ph.id) DESC
                LIMIT ?
                """,
                (limit,),
            )
        return [dict(row) for row in rows]

    @staticmethod
    async def get_recent_songs(limit: int = 10) -> list[dict]:
        async with db_connection() as conn:
            rows = await fetchall(
                conn,
                """
                SELECT
                    sc.id AS id,
                    sc.song_id AS song_id,
                    COALESCE(sc.platform, ph.platform, '') AS platform,
                    COALESCE(sc.song_name, '') AS song_name,
                    COALESCE(sc.artist, '') AS artist,
                    COALESCE(sc.album, '') AS album,
                    sc.image_cache_id AS image_cache_id,
                    COUNT(ph.id) AS play_count,
                    MAX(ph.played_at) AS last_played_at
                FROM play_history ph
                JOIN song_cache sc ON sc.id = ph.song_cache_id
                GROUP BY ph.song_cache_id
                ORDER BY last_played_at DESC, MAX(ph.id) DESC
                LIMIT ?
                """,
                (limit,),
            )
        return [dict(row) for row in rows]

    @staticmethod
    async def clear_play_history() -> int:
        async with db_connection() as conn:
            cursor = await conn.execute("DELETE FROM play_history")
            count = cursor.rowcount
            await cursor.close()
        logger.info("已清理播放历史记录: %d 条", count)
        return count


class Statistics:
    """每日点歌统计。"""

    @staticmethod
    async def update_today(platform: str, cache_hit: bool = False) -> None:
        async with db_connection() as conn:
            await _bump_statistics(conn, platform, cache_hit)

    @staticmethod
    async def get_today() -> dict | None:
        async with db_connection() as conn:
            row = await fetchone(
                conn, "SELECT * FROM statistics WHERE date=?", (cn_today(),)
            )
        if not row:
            return None
        result = dict(row)
        result["platform_breakdown"] = safe_json_loads(
            result.get("platform_breakdown"), {}
        )
        return result

    @staticmethod
    async def get_recent(days: int = 7) -> list[dict]:
        window_days = max(1, int(days))
        today = datetime.now(CN_TZ).date()
        start_date = (today - timedelta(days=window_days - 1)).isoformat()
        end_date = today.isoformat()
        async with db_connection() as conn:
            rows = await fetchall(
                conn,
                "SELECT * FROM statistics WHERE date >= ? AND date <= ? ORDER BY date DESC",
                (start_date, end_date),
            )
        results: list[dict] = []
        for row in rows:
            item = dict(row)
            item["platform_breakdown"] = safe_json_loads(
                item.get("platform_breakdown"), {}
            )
            results.append(item)
        return results

    @staticmethod
    async def get_summary() -> dict:
        async with db_connection() as conn:
            row = await fetchone(
                conn,
                "SELECT COALESCE(SUM(total_plays),0) AS total, "
                "COALESCE(SUM(cache_hits),0) AS hits, "
                "COALESCE(SUM(cache_misses),0) AS misses FROM statistics",
            )
        assert row is not None
        total, hits, misses = int(row["total"]), int(row["hits"]), int(row["misses"])
        return {
            "total_plays": total,
            "cache_hits": hits,
            "cache_misses": misses,
            "cache_hit_rate": round(hits / max(total, 1) * 100, 1),
        }


class AreaInviteRequestDB:
    """私信中识别出的域邀请待审批记录。"""

    @staticmethod
    async def upsert_pending(
        *,
        code: str,
        sender_id: str,
        sender_name: str,
        message_id: str,
        message_timestamp: str,
        detail: dict[str, Any],
    ) -> None:
        now = cn_now()
        async with db_connection() as conn:
            await conn.execute(
                """INSERT INTO area_invite_requests (
                       code, sender_id, sender_name, message_id, message_timestamp,
                       invite_status, area_id, area_name, area_avatar, banner,
                       channel_id, channel_name, channel_type, is_area_invite,
                       state, received_at, processed_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, '')
                   ON CONFLICT(code) DO UPDATE SET
                       sender_id=excluded.sender_id,
                       sender_name=excluded.sender_name,
                       message_id=excluded.message_id,
                       message_timestamp=excluded.message_timestamp,
                       invite_status=excluded.invite_status,
                       area_id=excluded.area_id,
                       area_name=excluded.area_name,
                       area_avatar=excluded.area_avatar,
                       banner=excluded.banner,
                       channel_id=excluded.channel_id,
                       channel_name=excluded.channel_name,
                       channel_type=excluded.channel_type,
                       is_area_invite=excluded.is_area_invite,
                       state='pending',
                       received_at=excluded.received_at,
                       processed_at=''
                   WHERE area_invite_requests.state='pending'""",
                (
                    code,
                    sender_id,
                    sender_name,
                    message_id,
                    message_timestamp,
                    str(detail.get("status") or ""),
                    str(detail.get("area") or ""),
                    str(detail.get("areaName") or ""),
                    str(detail.get("areaAvatar") or ""),
                    str(detail.get("banner") or ""),
                    str(detail.get("channel") or ""),
                    str(detail.get("channelName") or ""),
                    str(detail.get("channelType") or ""),
                    int(bool(detail.get("isAreaInvite"))),
                    now,
                ),
            )

    @staticmethod
    async def list_pending() -> list[dict[str, Any]]:
        async with db_connection() as conn:
            rows = await fetchall(
                conn,
                "SELECT * FROM area_invite_requests "
                "WHERE state='pending' ORDER BY received_at DESC, code ASC",
            )
        return [dict(row) for row in rows]

    @staticmethod
    async def get_pending(code: str) -> dict[str, Any] | None:
        async with db_connection() as conn:
            row = await fetchone(
                conn,
                "SELECT * FROM area_invite_requests WHERE code=? AND state='pending'",
                (code,),
            )
        return dict(row) if row else None

    @staticmethod
    async def update_pending_detail(code: str, detail: dict[str, Any]) -> bool:
        async with db_connection() as conn:
            cursor = await conn.execute(
                """UPDATE area_invite_requests
                   SET invite_status=?, area_id=?, area_name=?, area_avatar=?, banner=?,
                       channel_id=?, channel_name=?, channel_type=?, is_area_invite=?
                   WHERE code=? AND state='pending'""",
                (
                    str(detail.get("status") or ""),
                    str(detail.get("area") or ""),
                    str(detail.get("areaName") or ""),
                    str(detail.get("areaAvatar") or ""),
                    str(detail.get("banner") or ""),
                    str(detail.get("channel") or ""),
                    str(detail.get("channelName") or ""),
                    str(detail.get("channelType") or ""),
                    int(bool(detail.get("isAreaInvite"))),
                    code,
                ),
            )
            updated = cursor.rowcount > 0
            await cursor.close()
        return updated

    @staticmethod
    async def delete_pending(code: str) -> bool:
        async with db_connection() as conn:
            cursor = await conn.execute(
                "DELETE FROM area_invite_requests WHERE code=? AND state='pending'",
                (code,),
            )
            deleted = cursor.rowcount > 0
            await cursor.close()
        return deleted

    @staticmethod
    async def mark_processed(code: str, state: str) -> bool:
        if state not in {"accepted", "rejected"}:
            raise ValueError("invalid area invite state")
        async with db_connection() as conn:
            cursor = await conn.execute(
                "UPDATE area_invite_requests SET state=?, processed_at=? "
                "WHERE code=? AND state='pending'",
                (state, cn_now(), code),
            )
            updated = cursor.rowcount > 0
            await cursor.close()
        return updated


__all__ = [
    "CN_TZ",
    "DB_PATH",
    "SCHEMA_VERSION",
    "AreaInviteRequestDB",
    "ImageCache",
    "SongCache",
    "Statistics",
    "close_database",
    "cn_now",
    "cn_today",
    "db_connection",
    "fetchall",
    "fetchone",
    "get_connection",
    "get_schema_version",
    "init_database",
    "query_int",
    "required_database_id",
    "safe_json_loads",
]
