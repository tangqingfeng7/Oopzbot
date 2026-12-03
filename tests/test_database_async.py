import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from infrastructure.storage import database  # noqa: E402
from infrastructure.storage.database import (  # noqa: E402
    SCHEMA_VERSION,
    ImageCache,
    SongCache,
    Statistics,
    close_database,
    db_connection,
    get_schema_version,
    init_database,
)


class AsyncDatabaseTestCase(unittest.IsolatedAsyncioTestCase):
    """每个用例独占一个临时库文件，避免污染开发数据。"""

    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(
            database, "DB_PATH", os.path.join(self._tmpdir.name, "test_cache.db")
        )
        patcher.start()
        self.addCleanup(self._tmpdir.cleanup)
        self.addCleanup(patcher.stop)
        self.addAsyncCleanup(close_database)
        await init_database()

    @staticmethod
    async def _table_names() -> set[str]:
        async with (
            db_connection() as conn,
            conn.execute("SELECT name FROM sqlite_master WHERE type='table'") as cursor,
        ):
            return {row["name"] for row in await cursor.fetchall()}


class DatabaseSchemaTest(AsyncDatabaseTestCase):
    async def test_init_database_creates_only_core_tables_and_sets_schema_version(self) -> None:
        """启动路径直接 await 建表，仅初始化核心表，不掺杂插件表。"""
        tables = await self._table_names()
        self.assertLessEqual(
            {
                "image_cache",
                "song_cache",
                "play_history",
                "statistics",
                "area_invite_requests",
            },
            tables,
        )
        self.assertFalse(
            {"message_stats", "scheduled_messages", "reminders"} & tables,
            "插件表应由各自插件初始化，不应留在核心 init_database 中",
        )
        self.assertEqual(await get_schema_version(), SCHEMA_VERSION)

    async def test_connection_pool_reuses_persistent_connection_and_closes_cleanly(self) -> None:
        async with db_connection() as first:
            first_conn = first
        async with db_connection() as second:
            second_conn = second
        self.assertIs(first_conn, second_conn)

        await close_database()
        async with db_connection() as third:
            third_conn = third
        self.assertIsNot(first_conn, third_conn)

    async def test_init_database_is_idempotent(self) -> None:
        await init_database()
        self.assertIn("statistics", await self._table_names())

    async def test_init_database_drops_core_indexes_left_by_old_versions(self) -> None:
        legacy = {
            "idx_play_history_played_at": "play_history (played_at)",
            "idx_play_history_user": "play_history (user_id, played_at)",
        }
        async with db_connection() as conn:
            for name, target in legacy.items():
                await conn.execute(f"CREATE INDEX {name} ON {target}")
            await conn.execute("PRAGMA user_version = 0")

        await init_database()

        self.assertEqual(await get_schema_version(), SCHEMA_VERSION)
        async with (
            db_connection() as conn,
            conn.execute("SELECT name FROM sqlite_master WHERE type='index'") as cursor,
        ):
            indexes = {row["name"] for row in await cursor.fetchall()}
        self.assertFalse(indexes & legacy.keys())


class TransactionBoundaryTest(AsyncDatabaseTestCase):
    async def test_connection_commits_on_success(self) -> None:
        async with db_connection() as conn:
            await conn.execute("INSERT INTO statistics (date, total_plays) VALUES ('2026-01-01', 2)")
        async with (
            db_connection() as conn,
            conn.execute("SELECT total_plays FROM statistics WHERE date = '2026-01-01'") as cursor,
        ):
            row = await cursor.fetchone()
        assert row is not None
        self.assertEqual(row["total_plays"], 2)

    async def test_connection_rolls_back_on_exception(self) -> None:
        with self.assertRaises(RuntimeError):
            async with db_connection() as conn:
                await conn.execute("INSERT INTO statistics (date, total_plays) VALUES ('2026-01-02', 5)")
                raise RuntimeError("模拟事务中途失败")
        async with (
            db_connection() as conn,
            conn.execute("SELECT COUNT(1) AS c FROM statistics WHERE date = '2026-01-02'") as cursor,
        ):
            row = await cursor.fetchone()
        assert row is not None
        self.assertEqual(row["c"], 0)

    async def test_failed_transaction_does_not_leak_to_later_writes(self) -> None:
        with self.assertRaises(RuntimeError):
            async with db_connection() as conn:
                await conn.execute("INSERT INTO statistics (date) VALUES ('2026-01-01')")
                raise RuntimeError("模拟事务中途失败")
        await Statistics.update_today("netease")
        today = await Statistics.get_today()
        self.assertIsNotNone(today)
        assert today is not None
        self.assertEqual(today["total_plays"], 1)


class MusicCacheTest(AsyncDatabaseTestCase):
    async def test_record_play_updates_song_and_history(self) -> None:
        song = {"name": "夜曲", "artists": "周杰伦", "album": "十一月的萧邦"}
        await SongCache.record_play("1001", "netease", song, None, "channel-1", "user-1")
        await SongCache.record_play("1001", "netease", song, None, "channel-1", "user-1")

        top = await SongCache.get_top_songs(10)
        self.assertEqual(len(top), 1)
        self.assertEqual(top[0]["song_name"], "夜曲")
        self.assertEqual(top[0]["play_count"], 2)
        self.assertEqual(len(await SongCache.get_recent_songs(10)), 1)
        today = await Statistics.get_today()
        assert today is not None
        self.assertEqual(today["total_plays"], 2)
        self.assertEqual(today["platform_breakdown"], {"netease": 2})

        self.assertEqual(await SongCache.clear_play_history(), 2)
        async with (
            db_connection() as conn,
            conn.execute("SELECT COUNT(1) AS c FROM play_history") as cursor,
        ):
            row = await cursor.fetchone()
        assert row is not None
        self.assertEqual(row["c"], 0)
        self.assertEqual(len(await SongCache.get_recent_songs(10)), 1)

    async def test_image_cache_round_trip(self) -> None:
        attachment = {"fileKey": "k1", "url": "https://example.com/a.webp", "width": 300, "height": 300}
        cache_id = await ImageCache.save("1001", "netease", "https://example.com/src.jpg", attachment)
        self.assertGreater(cache_id, 0)

        cached = await ImageCache.get_by_source("1001", "netease")
        assert cached is not None
        self.assertEqual(cached["attachment_data"], attachment)
        self.assertEqual(cached["use_count"], 1)

        await ImageCache.increment_use("1001", "netease")
        refreshed = await ImageCache.get_by_source("1001", "netease")
        assert refreshed is not None
        self.assertEqual(refreshed["use_count"], 2)

    async def test_statistics_track_platform_and_cache_hits(self) -> None:
        await Statistics.update_today("netease")
        await Statistics.update_today("netease", cache_hit=True)
        await Statistics.update_today("qq")

        today = await Statistics.get_today()
        assert today is not None
        self.assertEqual(today["total_plays"], 3)
        self.assertEqual(today["cache_hits"], 1)
        self.assertEqual(today["cache_misses"], 2)
        self.assertEqual(today["platform_breakdown"], {"netease": 2, "qq": 1})
        self.assertEqual(len(await Statistics.get_recent(days=7)), 1)
        self.assertEqual((await Statistics.get_summary())["total_plays"], 3)

    async def test_admin_top_songs_snapshot_reads_play_history(self) -> None:
        from interfaces.web.admin.shared._snapshots import _top_songs_from_play_history

        song = {"name": "夜曲", "artists": "周杰伦", "album": "十一月的萧邦"}
        await SongCache.record_play("1001", "netease", song, None, "channel-1", "user-1")
        await SongCache.record_play("1002", "netease", {"name": "晴天"}, None, "channel-1", "user-1")

        items, total = await _top_songs_from_play_history(page=1, page_size=10)
        self.assertEqual(total, 2)
        self.assertEqual({item["song_id"] for item in items}, {"1001", "1002"})


if __name__ == "__main__":
    unittest.main()
