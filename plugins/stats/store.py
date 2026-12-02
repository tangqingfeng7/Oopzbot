"""消息活跃统计插件的持久化存储与异步批处理写入（共享项目 SQLite 库文件）。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from infrastructure.config.logger import get_logger
from infrastructure.storage.database import CN_TZ, cn_today, db_connection, fetchall, query_int

logger = get_logger("StatsStore")


async def init_stats_tables() -> None:
    """初始化消息统计表及索引（幂等）。"""
    async with db_connection() as conn:
        await conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS message_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                area_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                message_count INTEGER NOT NULL DEFAULT 0,
                UNIQUE(date, channel_id, area_id, user_id)
            );

            DROP INDEX IF EXISTS idx_message_stats_date;
            CREATE INDEX IF NOT EXISTS idx_message_stats_area_date
                ON message_stats (area_id, date);
            """
        )


class _MessageStatsBatcher:
    """在事件循环内缓冲并异步批量写入高频消息统计。"""

    _FLUSH_INTERVAL = 30.0
    _MAX_BUFFER_SIZE = 500

    def __init__(self) -> None:
        self._buffer: dict[tuple[str, str, str, str], int] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def _ensure_started(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(
            self._flush_loop(), name="message-stats-batcher"
        )

    async def increment(
        self,
        date: str,
        channel_id: str,
        area_id: str,
        user_id: str,
    ) -> None:
        key = (date, channel_id, area_id, user_id)
        self._buffer[key] = self._buffer.get(key, 0) + 1
        self._ensure_started()
        if len(self._buffer) >= self._MAX_BUFFER_SIZE:
            await self.flush()

    async def flush(self) -> None:
        if not self._buffer:
            return
        snapshot = self._buffer
        self._buffer = {}
        try:
            async with db_connection() as conn:
                await conn.executemany(
                    """INSERT INTO message_stats
                       (date, channel_id, area_id, user_id, message_count)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(date, channel_id, area_id, user_id)
                       DO UPDATE SET message_count = message_count + ?""",
                    [
                        (date, channel, area, user, count, count)
                        for (date, channel, area, user), count in snapshot.items()
                    ],
                )
        except BaseException as exc:
            for key, count in snapshot.items():
                self._buffer[key] = self._buffer.get(key, 0) + count
            if isinstance(exc, asyncio.CancelledError):
                raise
            logger.exception("MessageStats 批量刷入失败，数据已回填缓冲区")

    async def _flush_loop(self) -> None:
        try:
            while True:
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self._FLUSH_INTERVAL
                    )
                except asyncio.TimeoutError:
                    await self.flush()
                    continue
                break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("MessageStats 异步批处理任务异常")
        finally:
            await self.flush()

    async def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is None:
            await asyncio.wait_for(self.flush(), timeout=max(0.001, timeout))
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=max(0.001, timeout))
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            logger.warning("服务停止超时: MessageStatsBatcher，任务已取消")


_msg_stats_batcher = _MessageStatsBatcher()


async def _query_message_stats(
    aggregate: str,
    date_clause: str,
    date: str,
    area_id: str | None,
) -> int:
    sql = f"SELECT {aggregate} FROM message_stats WHERE {date_clause}"
    if area_id:
        return await query_int(sql + " AND area_id=?", (date, area_id))
    return await query_int(sql, (date,))


class MessageStatsDB:
    """频道消息统计（按日、频道、用户聚合）。"""

    @staticmethod
    async def increment(date: str, channel_id: str, area_id: str, user_id: str) -> None:
        await _msg_stats_batcher.increment(date, channel_id, area_id, user_id)

    @staticmethod
    async def flush() -> None:
        await _msg_stats_batcher.flush()

    @staticmethod
    async def stop(timeout: float = 3.0) -> None:
        await _msg_stats_batcher.stop(timeout=timeout)

    @staticmethod
    async def get_channel_daily(
        channel_id: str, area_id: str, days: int = 14
    ) -> list[dict]:
        cutoff = (datetime.now(CN_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")
        async with db_connection() as conn:
            rows = await fetchall(
                conn,
                """SELECT date, SUM(message_count) AS total
                   FROM message_stats
                   WHERE channel_id=? AND area_id=? AND date >= ?
                   GROUP BY date ORDER BY date""",
                (channel_id, area_id, cutoff),
            )
        return [dict(row) for row in rows]

    @staticmethod
    async def get_area_daily(area_id: str, days: int = 14) -> list[dict]:
        cutoff = (datetime.now(CN_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")
        async with db_connection() as conn:
            rows = await fetchall(
                conn,
                """SELECT date, SUM(message_count) AS total
                   FROM message_stats
                   WHERE area_id=? AND date >= ?
                   GROUP BY date ORDER BY date""",
                (area_id, cutoff),
            )
        return [dict(row) for row in rows]

    @staticmethod
    async def get_all_daily(days: int = 14) -> list[dict]:
        cutoff = (datetime.now(CN_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")
        async with db_connection() as conn:
            rows = await fetchall(
                conn,
                """SELECT date, SUM(message_count) AS total
                   FROM message_stats
                   WHERE date >= ?
                   GROUP BY date ORDER BY date""",
                (cutoff,),
            )
        return [dict(row) for row in rows]

    @staticmethod
    async def get_user_ranking(
        area_id: str, days: int = 7, limit: int = 10
    ) -> list[dict]:
        cutoff = (datetime.now(CN_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")
        async with db_connection() as conn:
            if area_id:
                rows = await fetchall(
                    conn,
                    """SELECT user_id, SUM(message_count) AS total
                       FROM message_stats
                       WHERE area_id=? AND date >= ?
                       GROUP BY user_id ORDER BY total DESC LIMIT ?""",
                    (area_id, cutoff, limit),
                )
            else:
                rows = await fetchall(
                    conn,
                    """SELECT user_id, SUM(message_count) AS total
                       FROM message_stats
                       WHERE date >= ?
                       GROUP BY user_id ORDER BY total DESC LIMIT ?""",
                    (cutoff, limit),
                )
        return [dict(row) for row in rows]

    @staticmethod
    async def get_user_total(area_id: str, user_id: str, days: int = 7) -> int:
        cutoff = (datetime.now(CN_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")
        return await query_int(
            "SELECT COALESCE(SUM(message_count), 0) FROM message_stats "
            "WHERE area_id=? AND user_id=? AND date >= ?",
            (area_id, user_id, cutoff),
        )

    @staticmethod
    async def get_today_total(area_id: str | None = None) -> int:
        return await _query_message_stats("COALESCE(SUM(message_count), 0)", "date=?", cn_today(), area_id)

    @staticmethod
    async def get_active_users_today(area_id: str | None = None) -> int:
        return await _query_message_stats("COUNT(DISTINCT user_id)", "date=?", cn_today(), area_id)

    @staticmethod
    async def get_week_total(area_id: str | None = None) -> int:
        cutoff = (datetime.now(CN_TZ) - timedelta(days=7)).strftime("%Y-%m-%d")
        return await _query_message_stats("COALESCE(SUM(message_count), 0)", "date >= ?", cutoff, area_id)


__all__ = ["MessageStatsDB", "init_stats_tables"]
