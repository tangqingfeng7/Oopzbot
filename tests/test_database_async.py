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

from storage import database  # noqa: E402
from storage.database import (  # noqa: E402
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
        self.assertIn("idx_play_history_song_played", indexes)
        self.assertIn("idx_play_history_played_desc", indexes)

    async def test_init_database_upgrades_v1_to_v2_play_history_indexes(self) -> None:
        async with db_connection() as conn:
            await conn.execute("DROP INDEX IF EXISTS idx_play_history_song_played")
            await conn.execute("DROP INDEX IF EXISTS idx_play_history_played_desc")
            await conn.execute("PRAGMA user_version = 1")

        await init_database()

        self.assertEqual(await get_schema_version(), SCHEMA_VERSION)
        async with (
            db_connection() as conn,
            conn.execute("SELECT name FROM sqlite_master WHERE type='index'") as cursor,
        ):
            indexes = {row["name"] for row in await cursor.fetchall()}
        self.assertIn("idx_play_history_song_played", indexes)
        self.assertIn("idx_play_history_played_desc", indexes)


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
        self.assertEqual(await SongCache.get_recent_songs(10), [])
        self.assertEqual(await SongCache.get_top_songs(10), [])
        # 累计统计与 song_cache 缓存行本身仍保留
        self.assertEqual((await Statistics.get_summary())["total_plays"], 2)
        async with (
            db_connection() as conn,
            conn.execute("SELECT COUNT(1) AS c FROM song_cache") as cursor,
        ):
            cache_row = await cursor.fetchone()
        assert cache_row is not None
        self.assertEqual(cache_row["c"], 1)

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

    async def test_statistics_get_recent_filters_by_cn_date_window(self) -> None:
        from datetime import datetime, timedelta

        from storage.database import CN_TZ, db_connection

        today = datetime.now(CN_TZ).date()
        dates = [
            today.isoformat(),
            (today - timedelta(days=6)).isoformat(),
            (today - timedelta(days=7)).isoformat(),
            (today - timedelta(days=17)).isoformat(),
            (today - timedelta(days=50)).isoformat(),
        ]
        async with db_connection() as conn:
            for d in dates:
                await conn.execute(
                    "INSERT OR REPLACE INTO statistics (date, total_plays, cache_hits, cache_misses, platform_breakdown) "
                    "VALUES (?, 1, 0, 1, '{}')",
                    (d,),
                )
            await conn.commit()

        recent = await Statistics.get_recent(days=7)
        self.assertEqual([item["date"] for item in recent], dates[:2])

    async def test_admin_top_songs_snapshot_reads_play_history(self) -> None:
        from web.admin.shared._snapshots import _top_songs_from_play_history

        song = {"name": "夜曲", "artists": "周杰伦", "album": "十一月的萧邦"}
        await SongCache.record_play("1001", "netease", song, None, "channel-1", "user-1")
        await SongCache.record_play("1002", "netease", {"name": "晴天"}, None, "channel-1", "user-1")

        items, total = await _top_songs_from_play_history(page=1, page_size=10)
        self.assertEqual(total, 2)
        self.assertEqual({item["song_id"] for item in items}, {"1001", "1002"})

    async def test_clear_play_history_empties_recent_and_top_while_preserving_caches_and_stats(self) -> None:
        """清空播放历史后最近播放和排行榜均为空，缓存与累计统计保留，重播一首只出现这一首（回归 28）。"""
        from web.admin.shared._snapshots import _top_songs_from_play_history

        cover_id = await ImageCache.save(
            "1001",
            "netease",
            "https://example.test/cover.jpg",
            {"fileKey": "k1", "url": "https://example.test/k1.png", "width": 200, "height": 200},
        )
        song_a = {"name": "夜曲", "artists": "周杰伦", "album": "十一月的萧邦"}
        song_b = {"name": "晴天", "artists": "周杰伦", "album": "叶惠美"}
        await SongCache.record_play("1001", "netease", song_a, cover_id, "ch-1", "u-1")
        await SongCache.record_play("1002", "netease", song_b, None, "ch-1", "u-1")
        await SongCache.record_play("1001", "netease", song_a, cover_id, "ch-1", "u-2")

        recent_before = await SongCache.get_recent_songs(10)
        self.assertEqual([item["song_id"] for item in recent_before], ["1001", "1002"])
        top_before, top_total_before = await _top_songs_from_play_history(page=1, page_size=10)
        self.assertEqual(top_total_before, 2)
        self.assertEqual(top_before[0]["song_id"], "1001")
        self.assertEqual(top_before[0]["play_count"], 2)

        deleted = await SongCache.clear_play_history()
        self.assertEqual(deleted, 3)

        top_after, top_total_after = await _top_songs_from_play_history(page=1, page_size=10)
        self.assertEqual(top_total_after, 0)
        self.assertEqual(top_after, [])
        self.assertEqual(await SongCache.get_top_songs(10), [])
        self.assertEqual(await SongCache.get_recent_songs(10), [])

        # 歌曲缓存、图片缓存与累计统计不受清空历史影响
        self.assertIsNotNone(await ImageCache.get_by_source("1001", "netease"))
        self.assertEqual((await Statistics.get_summary())["total_plays"], 3)
        async with (
            db_connection() as conn,
            conn.execute("SELECT COUNT(1) AS c FROM song_cache") as cursor,
        ):
            row = await cursor.fetchone()
        assert row is not None
        self.assertEqual(row["c"], 2)

        # 重播其中一首后，排行榜和最近播放都只出现这一首
        await SongCache.record_play("1002", "netease", song_b, None, "ch-1", "u-3")
        recent_replay = await SongCache.get_recent_songs(10)
        top_replay, top_total_replay = await _top_songs_from_play_history(page=1, page_size=10)
        self.assertEqual([item["song_id"] for item in recent_replay], ["1002"])
        self.assertEqual(top_total_replay, 1)
        self.assertEqual([item["song_id"] for item in top_replay], ["1002"])
        self.assertEqual(top_replay[0]["play_count"], 1)


class PlaybackRecordingRegressionTest(AsyncDatabaseTestCase):
    """验证音频真正开始播放后才记账、归属原点歌人、防重复与防过期会话记账（回归 27）。"""

    def _build_handler(self):
        import asyncio

        from music.handler import MusicHandler
        from music.playback_engine import PlaybackEngine
        from storage.memory_fallback import _InMemoryRedis
        from storage.music_queue import QueueManager

        mem = _InMemoryRedis()
        queue = QueueManager("area-1")
        queue.client = mock.AsyncMock(return_value=mem)  # type: ignore[method-assign]

        handler = MusicHandler.__new__(MusicHandler)
        handler._playback_lock = asyncio.Lock()
        handler._voice_lock = asyncio.Lock()
        handler._voice_channel_area = "area-1"
        handler._voice_channel_id = "vc-1"
        handler._voice_enter_time = 0.0
        handler._playback_generation = 1
        handler._play_start_time = 0.0
        handler._play_duration = 180.0
        handler._stream_tasks = set()
        handler._queue_cache = {"area-1": queue}
        handler._state_listeners = []
        handler._cover_prefetch = {}
        handler._supervisor = None
        handler._mark_web_active_area = mock.AsyncMock()
        handler._get_web_link = mock.AsyncMock(return_value="")
        handler._release_web_link_if_needed = mock.AsyncMock()
        handler.sender = mock.Mock(send_message=mock.AsyncMock(), playing_state=None)
        handler.netease = mock.Mock(get_song_url=mock.AsyncMock(return_value=""))
        handler.platforms = mock.Mock(get=mock.Mock(return_value=handler.netease))
        voice = mock.Mock(
            available=True,
            is_playing=False,
            service=mock.Mock(stop=mock.AsyncMock()),
            set_playing=mock.Mock(),
            preload_audio=mock.Mock(),
            play_audio=mock.AsyncMock(return_value={"ok": True}),
        )
        handler.voice = voice
        handler.playback = PlaybackEngine(handler)
        self.addCleanup(handler.playback.close_sync_hook)
        return handler, queue, voice

    async def _counts(self) -> tuple[list[dict], dict[str, int], int]:
        async with db_connection() as conn:
            async with conn.execute("SELECT song_cache_id, user_id, channel_id FROM play_history ORDER BY id") as c:
                history = [dict(r) for r in await c.fetchall()]
            async with conn.execute("SELECT song_id, play_count, image_cache_id FROM song_cache") as c:
                songs = {r["song_id"]: int(r["play_count"]) for r in await c.fetchall()}
        summary = await Statistics.get_summary()
        return history, songs, int(summary["total_plays"])

    async def test_failed_stream_and_failed_refetch_do_not_record_play(self) -> None:
        import asyncio

        handler, queue, voice = self._build_handler()
        voice.play_audio = mock.AsyncMock(side_effect=RuntimeError("stream fail"))
        handler.netease.get_song_url = mock.AsyncMock(return_value="https://example.test/fresh.mp3")

        song = {
            "song_id": "s-fail",
            "platform": "netease",
            "name": "失败之歌",
            "artists": "歌手",
            "url": "https://example.test/old.mp3",
            "channel": "ch-1",
            "area": "area-1",
            "user": "user-A",
        }
        session = handler._advance_playback_generation_locked()
        await handler.playback.set_current_song(song, "area-1", queue)
        handler.playback.start_stream_task(song, session)
        await asyncio.gather(*list(handler._stream_tasks))

        await handler.playback.attach_cover_cache_metadata(song, image_cache_id=42)
        self.assertFalse(handler.playback._pending_cover_meta)
        history, songs, total_plays = await self._counts()
        self.assertEqual(history, [])
        self.assertEqual(songs, {})
        self.assertEqual(total_plays, 0)


if __name__ == "__main__":
    unittest.main()
