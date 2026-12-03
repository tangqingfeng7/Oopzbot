"""定时消息与用户提醒插件的持久化存储（共享项目 SQLite 库文件）。"""

from __future__ import annotations

from datetime import datetime, timedelta

from infrastructure.storage.database import (
    CN_TZ,
    cn_now,
    db_connection,
    fetchall,
    fetchone,
    query_int,
    required_database_id,
)


def normalize_weekdays(value: str) -> str:
    days = {part.strip() for part in str(value).split(",")}
    if not days.issubset({"0", "1", "2", "3", "4", "5", "6"}):
        raise ValueError("星期需填写 0 至 6 的数字，用逗号分隔")
    return ",".join(sorted(days))


def _target_id(value: str) -> str:
    target = str(value or "").strip()
    if not target:
        raise ValueError("channel_id/area_id 不能为空")
    return target


async def init_scheduler_tables() -> None:
    """初始化定时消息与提醒表及索引（幂等）。"""
    async with db_connection() as conn:
        await conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scheduled_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                cron_hour INTEGER NOT NULL,
                cron_minute INTEGER NOT NULL,
                weekdays TEXT NOT NULL DEFAULT '0,1,2,3,4,5,6',
                channel_id TEXT NOT NULL,
                area_id TEXT NOT NULL,
                message_text TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_fired_date TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                area_id TEXT NOT NULL,
                message_text TEXT NOT NULL,
                fire_at TEXT NOT NULL,
                fired INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            DROP INDEX IF EXISTS idx_reminders_fire_at;
            CREATE INDEX IF NOT EXISTS idx_reminders_fired_fire_at
                ON reminders (fired, fire_at);
            """
        )


class ScheduledMessageDB:
    """管理员定时消息 CRUD。"""

    @staticmethod
    async def create(
        name: str,
        cron_hour: int,
        cron_minute: int,
        channel_id: str,
        area_id: str,
        message_text: str,
        weekdays: str = "0,1,2,3,4,5,6",
    ) -> int:
        channel_id = _target_id(channel_id)
        area_id = _target_id(area_id)
        weekdays = normalize_weekdays(weekdays)
        now = cn_now()
        async with db_connection() as conn:
            cursor = await conn.execute(
                """INSERT INTO scheduled_messages
                   (name, cron_hour, cron_minute, weekdays, channel_id, area_id,
                    message_text, enabled, last_fired_date, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 1, '', ?, ?)""",
                (name, cron_hour, cron_minute, weekdays, channel_id, area_id, message_text, now, now),
            )
            row_id = cursor.lastrowid
            await cursor.close()
        return required_database_id(row_id, operation="创建定时消息")

    @staticmethod
    async def update(task_id: int, *, in_area: str | None = None, **fields) -> bool:
        allowed = {"name", "cron_hour", "cron_minute", "weekdays", "channel_id", "area_id", "message_text", "enabled"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return False
        async with db_connection() as conn:
            row = await fetchone(
                conn,
                "SELECT channel_id, area_id FROM scheduled_messages WHERE id=? AND (? IS NULL OR area_id=?)",
                (task_id, in_area, in_area),
            )
            if not row:
                return False
            for key in ("channel_id", "area_id"):
                updates[key] = _target_id(updates.get(key, row[key]))
            if "weekdays" in updates:
                updates["weekdays"] = normalize_weekdays(updates["weekdays"])
            updates["updated_at"] = cn_now()
            set_clause = ", ".join(f"{k}=?" for k in updates)
            values = [*updates.values(), task_id, in_area, in_area]
            cursor = await conn.execute(
                f"UPDATE scheduled_messages SET {set_clause} WHERE id=? AND (? IS NULL OR area_id=?)",
                values,
            )
            updated = cursor.rowcount > 0
            await cursor.close()
        return updated

    @staticmethod
    async def delete(task_id: int, *, in_area: str | None = None) -> bool:
        async with db_connection() as conn:
            cursor = await conn.execute(
                "DELETE FROM scheduled_messages WHERE id=? AND (? IS NULL OR area_id=?)",
                (task_id, in_area, in_area),
            )
            deleted = cursor.rowcount > 0
            await cursor.close()
        return deleted

    @staticmethod
    async def toggle(task_id: int) -> bool | None:
        async with db_connection() as conn:
            row = await fetchone(
                conn,
                "SELECT enabled FROM scheduled_messages WHERE id=?",
                (task_id,),
            )
            if not row:
                return None
            new_value = 0 if row["enabled"] else 1
            await conn.execute(
                "UPDATE scheduled_messages SET enabled=?, updated_at=? WHERE id=?",
                (new_value, cn_now(), task_id),
            )
        return bool(new_value)

    @staticmethod
    async def get_all(*, in_area: str | None = None) -> list[dict]:
        async with db_connection() as conn:
            rows = await fetchall(
                conn,
                "SELECT * FROM scheduled_messages WHERE (? IS NULL OR area_id=?) ORDER BY cron_hour, cron_minute",
                (in_area, in_area),
            )
        return [dict(row) for row in rows]

    @staticmethod
    async def get_by_id(task_id: int) -> dict | None:
        async with db_connection() as conn:
            row = await fetchone(
                conn, "SELECT * FROM scheduled_messages WHERE id=?", (task_id,)
            )
        return dict(row) if row else None

    @staticmethod
    async def get_due_tasks(
        hour: int,
        minute: int,
        weekday: int,
        today_str: str,
    ) -> list[dict]:
        current_minutes = hour * 60 + minute
        async with db_connection() as conn:
            rows = await fetchall(
                conn,
                """SELECT * FROM scheduled_messages
                   WHERE enabled=1
                     AND (cron_hour * 60 + cron_minute) <= ?
                     AND created_at <= printf('%s %02d:%02d:00', ?, cron_hour, cron_minute)
                     AND last_fired_date != ?""",
                (current_minutes, today_str, today_str),
            )
        due = []
        for row in rows:
            try:
                weekdays = normalize_weekdays(row["weekdays"])
            except ValueError:
                continue
            if str(weekday) in weekdays.split(","):
                due.append(dict(row))
        return due

    @staticmethod
    async def mark_fired(task_id: int, date_str: str) -> None:
        async with db_connection() as conn:
            await conn.execute(
                "UPDATE scheduled_messages SET last_fired_date=?, updated_at=? "
                "WHERE id=?",
                (date_str, cn_now(), task_id),
            )


class ReminderDB:
    """用户定时提醒。"""

    @staticmethod
    async def create(
        user_id: str,
        channel_id: str,
        area_id: str,
        message_text: str,
        fire_at: str,
    ) -> int:
        async with db_connection() as conn:
            cursor = await conn.execute(
                """INSERT INTO reminders
                   (user_id, channel_id, area_id, message_text, fire_at, fired, created_at)
                   VALUES (?, ?, ?, ?, ?, 0, ?)""",
                (user_id, channel_id, area_id, message_text, fire_at, cn_now()),
            )
            row_id = cursor.lastrowid
            await cursor.close()
        return required_database_id(row_id, operation="创建提醒")

    @staticmethod
    async def get_pending(now_str: str) -> list[dict]:
        async with db_connection() as conn:
            rows = await fetchall(
                conn,
                "SELECT * FROM reminders WHERE fired=0 AND fire_at <= ? "
                "ORDER BY fire_at",
                (now_str,),
            )
        return [dict(row) for row in rows]

    @staticmethod
    async def mark_fired(reminder_id: int) -> None:
        async with db_connection() as conn:
            await conn.execute(
                "UPDATE reminders SET fired=1 WHERE id=?", (reminder_id,)
            )

    @staticmethod
    async def get_user_pending(user_id: str) -> list[dict]:
        async with db_connection() as conn:
            rows = await fetchall(
                conn,
                "SELECT * FROM reminders WHERE user_id=? AND fired=0 ORDER BY fire_at",
                (user_id,),
            )
        return [dict(row) for row in rows]

    @staticmethod
    async def count_user_pending(user_id: str) -> int:
        return await query_int(
            "SELECT COUNT(*) FROM reminders WHERE user_id=? AND fired=0", (user_id,),
        )

    @staticmethod
    async def delete_user_reminder(reminder_id: int, user_id: str) -> bool:
        async with db_connection() as conn:
            cursor = await conn.execute(
                "DELETE FROM reminders WHERE id=? AND user_id=? AND fired=0",
                (reminder_id, user_id),
            )
            deleted = cursor.rowcount > 0
            await cursor.close()
        return deleted

    @staticmethod
    async def cleanup_old(days: int = 7) -> int:
        cutoff = (datetime.now(CN_TZ) - timedelta(days=days)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        async with db_connection() as conn:
            cursor = await conn.execute(
                "DELETE FROM reminders WHERE fired=1 AND fire_at < ?", (cutoff,)
            )
            deleted = cursor.rowcount
            await cursor.close()
        return deleted

    @staticmethod
    async def get_all_pending() -> list[dict]:
        async with db_connection() as conn:
            rows = await fetchall(
                conn, "SELECT * FROM reminders WHERE fired=0 ORDER BY fire_at"
            )
        return [dict(row) for row in rows]


__all__ = ["ReminderDB", "ScheduledMessageDB", "init_scheduler_tables"]
