import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"

if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


from oopz_sdk.models import ImageAttachment  # noqa: E402

import web.config as cfg  # noqa: E402
from music.handler import (  # noqa: E402
    PLAY_MODE_AUTOPLAY,
    PLAY_MODE_LIST,
    PLAY_MODE_SHUFFLE,
    PLAY_MODE_SINGLE,
    PLAY_MODE_STOP,
    MusicHandler,
)
from music.playback_engine import PlaybackEngine  # noqa: E402


class NeteaseSongUrlTest(unittest.IsolatedAsyncioTestCase):
    async def test_song_detail_retries_server_error_once(self) -> None:
        from aiohttp import ClientResponseError

        from music.netease import NeteaseCloud, NeteaseRequestError

        client = NeteaseCloud(base_url="http://127.0.0.1:3000", cookie="MUSIC_U=test")
        error = ClientResponseError(Mock(real_url=client.base_url), (), status=500)
        result = {"code": 200, "songs": [{"id": 42}, {"id": 43}]}
        with patch.object(client._http, "request_json", side_effect=[error, result, error, error]) as request:
            details = await client.get_song_details_batch([42, 43], raise_on_error=True)
            self.assertEqual([song["id"] for song in details], [42, 43])
            self.assertEqual(request.await_count, 2)
            first, second = request.await_args_list
            self.assertEqual(first, second)
            self.assertEqual(first.kwargs["params"], {"ids": "42,43"})
            self.assertEqual(first.kwargs["headers"]["Cookie"], "MUSIC_U=test")
            with self.assertRaises(NeteaseRequestError):
                await client.get_song_details_batch([44], raise_on_error=True)
            self.assertEqual(request.await_count, 4)

    async def test_rejected_level_falls_back_to_bitrate_without_repeating_v1(self) -> None:
        from aiohttp import ClientResponseError

        from music.netease import NeteaseCloud

        client = NeteaseCloud(base_url="http://127.0.0.1:3000", cookie="MUSIC_U=test")
        error = ClientResponseError(Mock(real_url=client.base_url), (), status=400)
        full = {"code": 200, "data": [{"id": 42, "url": "full"}]}
        with (
            patch("music.netease.NETEASE_CLOUD", {"audio_quality": "lossless"}),
            patch.object(client._http, "request_json", side_effect=[error, full]) as request,
        ):
            self.assertEqual(await client.get_song_url(42), "full")
            self.assertEqual([call.args for call in request.await_args_list], [
                ("POST", client.base_url + "/song/url/v1"),
                ("POST", client.base_url + "/song/url"),
            ])
            for call in request.await_args_list:
                self.assertIsNone(call.kwargs["params"])
                self.assertEqual(call.kwargs["data"]["cookie"], "MUSIC_U=test")

    async def test_common_quality_uses_one_bitrate_request_with_login(self) -> None:
        from music.netease import NeteaseCloud

        client = NeteaseCloud(cookie="test-cookie")
        client._request = AsyncMock(return_value={"code": 200, "data": [{"id": 42, "url": "full"}]})
        for quality, rate in (("standard", 128000), ("higher", 192000), ("exhigh", 320000)):
            with self.subTest(quality=quality), patch("music.netease.NETEASE_CLOUD", {"audio_quality": quality}):
                client._request.reset_mock()
                self.assertEqual(await client.get_song_url(42), "full")
                client._request.assert_awaited_once()
                call = client._request.await_args
                assert call is not None
                self.assertEqual(call.args, ("POST", "/song/url"))
                self.assertEqual(call.kwargs["params"]["br"], rate)

    async def test_lossless_prefers_level_and_standard_rejects_wrong_song_or_trial(self) -> None:
        from music.netease import NeteaseCloud

        client = NeteaseCloud(cookie="")
        full = {"code": 200, "data": [{"id": 42, "url": "full"}]}
        client._request = AsyncMock(return_value=full)
        with patch("music.netease.NETEASE_CLOUD", {"audio_quality": "lossless"}):
            self.assertEqual(await client.get_song_url(42), "full")
            call = client._request.await_args
            assert call is not None
            self.assertEqual(call.args, ("GET", "/song/url/v1"))
            self.assertEqual(call.kwargs["params"]["level"], "lossless")

        for bad in ({"id": 41, "url": "wrong"}, {"id": 42, "url": "trial", "freeTrialInfo": {"end": 30}}):
            client._request = AsyncMock(side_effect=[{"code": 200, "data": [bad]}, full])
            with patch("music.netease.NETEASE_CLOUD", {"audio_quality": "standard"}):
                self.assertEqual(await client.get_song_url(42), "full")
                self.assertEqual(
                    [call.args for call in client._request.await_args_list],
                    [("GET", "/song/url"), ("GET", "/song/url/v1")],
                )
                self.assertEqual(client.last_song_url_error, "")


class NeteaseLyricTest(unittest.IsolatedAsyncioTestCase):
    async def test_prefetch_and_players_share_one_request_even_if_one_player_leaves(self) -> None:
        from music.netease import NeteaseCloud

        client = NeteaseCloud(cookie="")
        self.addAsyncCleanup(client.close)
        started, release = asyncio.Event(), asyncio.Event()

        async def fetch(*args, **kwargs):
            started.set()
            await release.wait()
            return {"code": 200, "lrc": {"lyric": "[00:01]Hello"}, "tlyric": {"lyric": "[00:01]你好"}}

        client._request = AsyncMock(side_effect=fetch)
        client.prefetch_lyrics(42)
        await asyncio.wait_for(started.wait(), 1)
        client.prefetch_lyrics(42)
        first = asyncio.create_task(client.get_lyrics(42))
        second = asyncio.create_task(client.get_lyrics(42))
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()
        expected = ("[00:01]Hello", "[00:01]你好")
        self.assertEqual(await second, expected)
        self.assertEqual(await client.get_lyrics(42), expected)
        client._request.assert_awaited_once_with("GET", "/lyric", params={"id": 42})

    async def test_cloud_track_uses_cloud_lyrics_first_and_falls_back_if_empty(self) -> None:
        from music.netease import NeteaseCloud

        client = NeteaseCloud(cookie="MUSIC_U=test")
        self.addAsyncCleanup(client.close)
        client._user_id = 12
        client._request = AsyncMock(side_effect=[
            {"code": 200, "songs": [{"id": i, "t": 1, "pc": {"privateCloud": True}} for i in (41, 42)]},
            {"code": 200, "lrc": "[00:01]云盘"},
            {"code": 200, "lrc": ""},
            {"code": 200, "lrc": {"lyric": "[00:01]普通"}},
        ])
        await client.get_song_details_batch([41, 42])
        self.assertEqual(await client.get_lyrics(41), ("[00:01]云盘", None))
        self.assertEqual(await client.get_lyrics(42), ("[00:01]普通", None))
        self.assertEqual([call.args[1] for call in client._request.await_args_list], [
            "/song/detail", "/cloud/lyric/get", "/cloud/lyric/get", "/lyric",
        ])

    async def test_failed_cloud_request_does_not_cache_placeholder(self) -> None:
        from music.netease import NeteaseCloud, NeteaseRequestError

        client = NeteaseCloud(cookie="MUSIC_U=test")
        self.addAsyncCleanup(client.close)
        client._user_id = 12
        client._request = AsyncMock(side_effect=[
            {"code": 200, "songs": [{"id": 41, "t": 1, "pc": {"privateCloud": True}}]},
            None, {"code": 200, "lrc": {"lyric": "[00:00]暂无歌词"}},
            {"code": 200, "lrc": "[00:01]已恢复"},
        ])
        await client.get_song_details_batch([41])
        with self.assertRaises(NeteaseRequestError):
            await client.get_lyrics(41, raise_on_error=True)
        self.assertEqual(await client.get_lyrics(41), ("[00:01]已恢复", None))

    async def test_close_cancels_pending_lyric_prefetch(self) -> None:
        from music.netease import NeteaseCloud

        client = NeteaseCloud(cookie="")
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def fetch(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        client._request = AsyncMock(side_effect=fetch)
        client.prefetch_lyrics(1)
        await asyncio.wait_for(started.wait(), 1)
        await client.close()
        self.assertTrue(cancelled.is_set())
        self.assertFalse(client._lyric_tasks)


def voice_members(channel: str, *users: str) -> SimpleNamespace:
    return SimpleNamespace(channel_members={channel: [SimpleNamespace(uid=uid) for uid in users]})


class MusicModeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._music_config = dict(cfg.MUSIC_CONFIG)
        self.handler = MusicHandler.__new__(MusicHandler)
        self.queue = AsyncMock()
        self.handler._queue_cache = {"area-1": self.queue}
        self.netease = AsyncMock()
        self.handler.netease = self.netease
        self.handler._liked_ids_cache = []
        self.handler._voice_channel_id = "voice-1"
        self.handler._voice_channel_area = "area-1"
        # __new__ 跳过了 __init__，补上生产路径依赖的异步锁与缓存
        self.handler._playback_lock = asyncio.Lock()
        self.handler._voice_lock = asyncio.Lock()
        self.handler._playback_generation = 0
        self.handler._stream_tasks = set()
        self.handler._active_area_cache = ""
        self.handler._background_area_cache = ("", 0.0)
        self.handler.playback = PlaybackEngine(self.handler)

    def tearDown(self) -> None:
        cfg.MUSIC_CONFIG.clear()
        cfg.MUSIC_CONFIG.update(self._music_config)

    async def test_song_notifications_keep_uploaded_image_markup_and_attachment(self) -> None:
        attachment = ImageAttachment.from_manually(
            file_key="/cover.png", url="https://example.test/cover.png",
            width=300, height=200, hash="image-hash",
        ).to_payload()
        song = {
            "platform": "netease", "name": "测试歌曲", "artists": "歌手",
            "album": "专辑", "duration": "03:00", "area": "area-1",
            "attachments": [attachment],
        }
        self.handler._get_web_link = AsyncMock(return_value="")
        requested = await self.handler._build_song_request_text(song, prefix="点播")
        playing = await self.handler.playback.build_now_playing_text("正在播放", song)
        for text in (requested, playing):
            self.assertTrue(text.startswith("![IMAGEw300h200](/cover.png)\n"))
            self.assertEqual(text.count("![IMAGEw"), 1)
            self.assertIn("歌曲: 测试歌曲", text)
        self.assertEqual(song["attachments"], [attachment])
        self.assertEqual(attachment["hash"], "image-hash")

    async def test_get_play_mode_defaults_to_list(self) -> None:
        self.queue.get_play_mode.return_value = None

        mode = await self.handler.get_play_mode()

        self.assertEqual(mode, PLAY_MODE_LIST)
        self.queue.set_play_mode.assert_not_awaited()

    async def test_set_play_mode_rejects_invalid_value(self) -> None:
        with self.assertRaises(ValueError):
            await self.handler.set_play_mode("bad-mode")

    async def test_single_mode_replays_current_song_on_natural_finish(self) -> None:
        self.queue.get_play_mode.return_value = PLAY_MODE_SINGLE
        current_song = {"name": "song", "nested": {"value": 1}}

        next_song, source = await self.handler._dequeue_next_song(
            natural_end=True,
            current_song=current_song,
        )

        self.assertEqual(source, PLAY_MODE_SINGLE)
        self.assertEqual(next_song, current_song)
        self.assertIsNot(next_song, current_song)

    async def test_shuffle_mode_uses_random_pop(self) -> None:
        self.queue.get_play_mode.return_value = PLAY_MODE_SHUFFLE
        self.queue.pop_random.return_value = {"name": "shuffle-song"}

        next_song, source = await self.handler._dequeue_next_song(
            natural_end=False,
            current_song={"name": "current"},
        )

        self.assertEqual(source, "queue")
        assert next_song is not None
        self.assertEqual(next_song["name"], "shuffle-song")
        self.queue.pop_random.assert_called_once_with()
        self.queue.play_next.assert_not_called()

    async def test_stop_mode_stops_after_current_song_finishes(self) -> None:
        self.queue.get_play_mode.return_value = PLAY_MODE_STOP

        next_song, source = await self.handler._dequeue_next_song(
            natural_end=True,
            current_song={"name": "current"},
        )

        self.assertIsNone(next_song)
        self.assertEqual(source, PLAY_MODE_STOP)
        self.queue.clear_queue.assert_awaited_once_with()
        self.queue.play_next.assert_not_called()
        self.netease.get_user_id.assert_not_called()

    async def test_stop_mode_still_allows_manual_next(self) -> None:
        self.queue.get_play_mode.return_value = PLAY_MODE_STOP
        self.queue.play_next.return_value = {"name": "next"}

        next_song, source = await self.handler._dequeue_next_song(
            natural_end=True,
            current_song=None,
        )

        self.assertEqual(next_song, {"name": "next"})
        self.assertEqual(source, "queue")
        self.queue.clear_queue.assert_not_called()
        self.queue.play_next.assert_awaited_once_with()

    async def test_autoplay_mode_falls_back_to_liked_song(self) -> None:
        self.queue.get_play_mode.return_value = PLAY_MODE_AUTOPLAY
        self.queue.play_next.return_value = None
        self.netease.get_user_id.return_value = 100
        self.netease.get_liked_ids.return_value = [1]
        self.netease.summarize_by_id.return_value = {
            "code": "success",
            "data": {
                "id": 1,
                "name": "喜欢歌曲",
                "artists": "测试歌手",
                "album": "测试专辑",
                "url": "https://example.com/song.mp3",
                "cover": "https://example.com/cover.jpg",
                "duration": 120000,
                "durationText": "2:00",
            },
        }

        next_song, source = await self.handler._dequeue_next_song(
            natural_end=True,
            current_song={"channel": "text-1", "area": "area-1", "user": "user-1"},
        )

        self.assertEqual(source, PLAY_MODE_AUTOPLAY)
        assert next_song is not None
        self.assertEqual(next_song["name"], "喜欢歌曲")
        self.assertEqual(next_song["channel"], "text-1")
        self.assertEqual(next_song["area"], "area-1")

    async def test_configured_auto_play_randomizes_after_queue_ends(self) -> None:
        cfg.MUSIC_CONFIG["auto_play_enabled"] = True
        self.queue.get_play_mode.return_value = PLAY_MODE_LIST
        self.queue.play_next.return_value = None
        self.netease.get_user_id.return_value = 100
        self.netease.get_liked_ids.return_value = [1]
        self.netease.summarize_by_id.return_value = {
            "code": "success",
            "data": {
                "id": 1,
                "name": "auto song",
                "artists": "artist",
                "album": "album",
                "url": "https://example.com/song.mp3",
                "cover": "",
                "duration": 120000,
                "durationText": "2:00",
            },
        }

        next_song, source = await self.handler._dequeue_next_song(
            natural_end=True,
            current_song={"channel": "text-1", "area": "area-1", "user": "user-1"},
        )

        self.assertEqual(source, PLAY_MODE_AUTOPLAY)
        assert next_song is not None
        self.assertEqual(next_song["name"], "auto song")
        self.assertEqual(next_song["channel"], "text-1")

    async def test_disabled_auto_play_stops_when_queue_is_empty(self) -> None:
        cfg.MUSIC_CONFIG["auto_play_enabled"] = False
        self.queue.get_play_mode.return_value = PLAY_MODE_LIST
        self.queue.play_next.return_value = None

        next_song, source = await self.handler._dequeue_next_song(
            natural_end=True,
            current_song={"channel": "text-1", "area": "area-1", "user": "user-1"},
        )

        self.assertIsNone(next_song)
        self.assertEqual(source, PLAY_MODE_LIST)
        self.netease.get_user_id.assert_not_called()

    async def test_mark_web_active_area_updates_without_generating_link(self) -> None:
        q = AsyncMock()
        q_client = object()
        q.client = AsyncMock(return_value=q_client)
        self.handler._web_link_released_due_to_idle = True

        with patch("music.handler.set_active_area", new=AsyncMock()) as set_active_area:
            await self.handler._mark_web_active_area("area-2", queue=q)

        set_active_area.assert_awaited_once_with("area-2", redis_client=q_client)
        self.assertFalse(self.handler._web_link_released_due_to_idle)

    async def test_get_web_link_marks_active_area_even_when_link_is_empty(self) -> None:
        q = AsyncMock()
        q_client = object()
        q.client = AsyncMock(return_value=q_client)
        self.handler._get_queue = Mock(return_value=q)
        self.handler._web_link_released_due_to_idle = True

        with (
            patch("music.handler._web_player_link", new=AsyncMock(return_value="")),
            patch("music.handler.set_active_area", new=AsyncMock()) as set_active_area,
        ):
            link = await self.handler._get_web_link(area="area-2")

        self.assertEqual(link, "")
        set_active_area.assert_awaited_once_with("area-2", redis_client=q_client)
        self.assertFalse(self.handler._web_link_released_due_to_idle)

    async def test_song_request_omits_web_link_when_sending_is_disabled(self) -> None:
        self.handler.names = Mock(ensure_users=AsyncMock(return_value={"user-1": "测试用户"}))
        self.handler._get_web_link = AsyncMock(return_value="[打开播放器](https://example.test/player)")
        song = {
            "platform": "netease",
            "name": "测试歌曲",
            "artists": "测试歌手",
            "album": "测试专辑",
            "duration": "3:00",
            "area": "area-1",
            "user": "user-1",
            "attachments": [],
        }

        with patch.dict("music.handler.WEB_PLAYER_CONFIG", {"send_link_enabled": False}):
            text = await self.handler._build_song_request_text(song)

        self.assertNotIn("打开播放器", text)
        self.handler._get_web_link.assert_not_called()

    async def test_song_request_includes_web_link_when_sending_is_enabled(self) -> None:
        self.handler.names = Mock(ensure_users=AsyncMock(return_value={"user-1": "测试用户"}))
        self.handler._get_web_link = AsyncMock(return_value="[打开播放器](https://example.test/player)")
        song = {
            "platform": "netease",
            "name": "测试歌曲",
            "artists": "测试歌手",
            "album": "测试专辑",
            "duration": "3:00",
            "area": "area-1",
            "user": "user-1",
            "attachments": [],
        }

        with patch.dict("music.handler.WEB_PLAYER_CONFIG", {"send_link_enabled": True}):
            text = await self.handler._build_song_request_text(song)

        self.assertTrue(text.startswith("测试用户 点播了"))
        self.assertIn("[打开播放器](https://example.test/player)", text)
        self.handler._get_web_link.assert_called_once_with(
            area="area-1",
            mark_active=False,
        )

    async def test_stale_song_request_link_cannot_restore_old_active_area(self) -> None:
        queue = AsyncMock()
        queue_client = object()
        queue.client = AsyncMock(return_value=queue_client)
        self.handler._get_queue = Mock(return_value=queue)
        self.handler._web_link_released_due_to_idle = False
        self.handler.names = Mock(ensure_users=AsyncMock(return_value={"user-A": "旧请求用户"}))
        old_request_ready = asyncio.Event()
        release_old_request = asyncio.Event()
        texts: list[str] = []
        song = {
            "platform": "netease",
            "name": "旧请求歌曲",
            "artists": "歌手",
            "album": "专辑",
            "duration": "3:00",
            "area": "area-A",
            "user": "user-A",
            "attachments": [],
        }

        async def finish_old_request() -> None:
            old_request_ready.set()
            await asyncio.wait_for(release_old_request.wait(), timeout=2)
            texts.append(await self.handler._build_song_request_text(song))

        with (
            patch("music.handler._web_player_link", new=AsyncMock(return_value="[player](https://example.test)")),
            patch("music.handler.set_active_area", new=AsyncMock()) as set_active_area,
            patch.dict("music.handler.WEB_PLAYER_CONFIG", {"send_link_enabled": True}),
        ):
            worker = asyncio.create_task(finish_old_request())
            await asyncio.wait_for(old_request_ready.wait(), timeout=1)
            # 域已切到 B，此时才让旧请求继续；它不能把活跃域改回 A
            await self.handler._mark_web_active_area("area-B", queue=queue)
            release_old_request.set()
            await asyncio.wait_for(worker, timeout=2)

        self.assertEqual(len(texts), 1)
        set_active_area.assert_awaited_once_with("area-B", redis_client=queue_client)

    async def test_stale_now_playing_link_cannot_restore_old_active_area(self) -> None:
        queue = AsyncMock()
        queue_client = object()
        queue.client = AsyncMock(return_value=queue_client)
        self.handler._get_queue = Mock(return_value=queue)
        self.handler._web_link_released_due_to_idle = False
        song = {
            "platform": "netease",
            "name": "旧播放歌曲",
            "artists": "歌手",
            "area": "area-A",
            "attachments": [],
        }

        with (
            patch("music.handler._web_player_link", new=AsyncMock(return_value="[player](https://example.test)")),
            patch("music.handler.set_active_area", new=AsyncMock()) as set_active_area,
        ):
            await self.handler._mark_web_active_area("area-B", queue=queue)
            text = await self.handler.playback.build_now_playing_text("正在播放", song)

        self.assertIn("[player](https://example.test)", text)
        set_active_area.assert_awaited_once_with("area-B", redis_client=queue_client)

    async def test_netease_cover_upload_uses_small_cdn_thumbnail(self) -> None:
        self.handler.sender = AsyncMock()
        image = ImageAttachment.from_manually(file_key="cover-key", url="https://example.test/cover", width=300, height=300)
        attachment = image.to_payload()
        self.handler.sender.upload_image_from_url.return_value = image
        song = {
            "platform": "netease",
            "song_id": "2053320168",
            "cover": "https://p3.music.126.net/cover.png?token=keep",
            "attachments": [],
        }

        with (
            patch("music.handler.ImageCache.get_by_source", new=AsyncMock(return_value=None)),
            patch("music.handler.ImageCache.save", new=AsyncMock(return_value=7)) as save,
        ):
            attachments, image_cache_id, cache_hit = await self.handler._resolve_song_attachments(song)

        upload_url = self.handler.sender.upload_image_from_url.await_args.args[0]
        self.assertIn("token=keep", upload_url)
        self.assertIn("param=300y300", upload_url)
        self.assertEqual(attachments, [attachment])
        self.assertEqual(image_cache_id, 7)
        self.assertFalse(cache_hit)
        save.assert_awaited_once_with(
            "2053320168",
            "netease",
            song["cover"],
            attachment,
        )

    async def test_failed_cover_upload_keeps_existing_attachments_without_caching(self) -> None:
        self.handler.sender = AsyncMock()
        self.handler.sender.upload_image_from_url.side_effect = RuntimeError("请求失败")
        song = {"platform": "netease", "song_id": "1", "cover": "https://example.test/cover", "attachments": [{"fileKey": "existing"}]}
        with (
            patch("music.handler.ImageCache.get_by_source", new=AsyncMock(return_value=None)),
            patch("music.handler.ImageCache.save", new=AsyncMock()) as save,
            self.assertLogs("Music", level="WARNING"),
        ):
            result = await self.handler._resolve_song_attachments(song)
        self.assertEqual(result, (song["attachments"], None, False))
        save.assert_not_awaited()

    async def test_cached_cover_avoids_upload(self) -> None:
        self.handler.sender = AsyncMock()
        song = {"platform": "netease", "song_id": "1", "cover": "https://example.test/cover"}
        cached = {"id": 7, "attachment_data": {"fileKey": "cached"}}
        with (
            patch("music.handler.ImageCache.get_by_source", new=AsyncMock(return_value=cached)),
            patch("music.handler.ImageCache.increment_use", new=AsyncMock()),
        ):
            result = await self.handler._resolve_song_attachments(song)
        self.assertEqual(result, ([cached["attachment_data"]], 7, True))
        self.handler.sender.upload_image_from_url.assert_not_awaited()

    async def test_cover_prefetch_timeout_cancels_without_sync_retry(self) -> None:
        song = {
            "platform": "netease",
            "song_id": "2053320168",
            "cover": "https://p3.music.126.net/cover.png",
        }
        self.handler._cover_prefetch = {}
        started = asyncio.Event()

        async def never_finishes() -> tuple[list, int | None, bool]:
            started.set()
            await asyncio.Event().wait()
            return ([], None, False)

        task = asyncio.create_task(never_finishes())
        key = self.handler._cover_prefetch_key(song)
        assert key is not None
        self.handler._cover_prefetch[key] = task
        await started.wait()

        with patch.object(MusicHandler, "_COVER_PREFETCH_TIMEOUT", 0.01):
            result = await self.handler._consume_cover_prefetch(song)

        self.assertEqual(result, ([], None, False))
        self.assertTrue(task.cancelled())
        self.assertNotIn(key, self.handler._cover_prefetch)

    async def test_start_playing_uses_explicit_area_queue(self) -> None:
        area_queue = AsyncMock()
        self.handler._get_queue = Mock(return_value=area_queue)

        await self.handler.playback.start_playing(120000, area="area-2")

        self.handler._get_queue.assert_called_once_with("area-2")
        area_queue.set_play_state.assert_called_once()
        self.queue.set_play_state.assert_not_called()

    async def test_play_song_choice_reuses_search_result_without_fetching_detail(self) -> None:
        platform = AsyncMock()
        platform.prefetch_lyrics = Mock()
        platform.get_song_url.return_value = "https://example.com/song.mp3"
        platform.summarize_by_id.return_value = {"code": "error", "message": "不应调用", "data": None}
        self.handler.platforms = Mock()
        self.handler.platforms.get.return_value = platform
        self.handler.sender = AsyncMock()
        self.handler.names = Mock(ensure_users=AsyncMock(return_value={"user-1": "Nami"}))
        self.handler.names.user.return_value = "user-1"
        self.handler._check_and_enter_voice_channel = AsyncMock(return_value="voice-1")
        self.handler._commit_song_request = AsyncMock(return_value={"message": "ok", "attachments": []})

        await self.handler.play_song_choice(
            {
                "id": 1,
                "name": "稻香",
                "artists": "周杰伦",
                "album": "魔杰座",
                "cover": "https://example.com/cover.jpg",
                "duration": 222000,
                "durationText": "3:42",
                "platform": "netease",
            },
            "channel-1",
            "area-1",
            "user-1",
        )

        platform.get_song_url.assert_called_once_with(
            1,
            expected_duration_ms=222000,
            song_name="稻香",
        )
        platform.summarize_by_id.assert_not_called()
        self.handler.names.ensure_users.assert_awaited_once_with(["user-1"])
        self.assertEqual(self.handler._commit_song_request.call_args.kwargs["prefix"], "Nami 从搜歌结果中选择了")
        committed_song = self.handler._commit_song_request.call_args.args[0]
        self.assertEqual(committed_song["url"], "https://example.com/song.mp3")
        self.assertEqual(committed_song["duration"], "3:42")
        self.assertEqual(committed_song["duration_ms"], 222000)

    async def test_first_choice_starts_voice_url_and_lyrics_together(self) -> None:
        h = self.handler
        h._voice_channel_id = h._voice_channel_area = None
        h.sender = AsyncMock()
        h.platforms = Mock()
        h.platforms.get.return_value = self.netease
        h._requester_name = AsyncMock(return_value="小明")
        h._commit_song_request = AsyncMock(return_value={"code": "success", "message": "ok"})
        self.netease.prefetch_lyrics = Mock()
        joining, fetching = asyncio.Event(), asyncio.Event()

        async def join(*args):
            joining.set()
            await asyncio.wait_for(fetching.wait(), 1)
            return "voice-1"

        async def get_url(*args, **kwargs):
            self.netease.prefetch_lyrics.assert_called_once_with(42)
            fetching.set()
            await asyncio.wait_for(joining.wait(), 1)
            return "https://example.com/song.mp3"

        h._check_and_enter_voice_channel = AsyncMock(side_effect=join)
        self.netease.get_song_url.side_effect = get_url
        ok = await h.play_song_choice({"id": 42, "name": "歌", "artists": "歌手"}, "text", "area", "user")
        self.assertTrue(ok)
        h._check_and_enter_voice_channel.assert_awaited_once()
        h._commit_song_request.assert_awaited_once()

    async def test_failed_voice_join_skips_commit_and_preserves_queue(self) -> None:
        h = self.handler
        h._voice_channel_id = h._voice_channel_area = None
        h.sender = AsyncMock()
        h.sender.bot.channels.get_voice_channel_members.return_value = voice_members("voice-1", "user")
        h._requester_name = AsyncMock(return_value="小明")
        h.voice = Mock(available=True)
        h.voice.service.join = AsyncMock(side_effect=RuntimeError("进房超时"))
        h._commit_song_request = AsyncMock()
        h.platforms = Mock()
        h.platforms.get.return_value = self.netease
        self.netease.prefetch_lyrics = Mock()
        self.netease.get_song_url.return_value = "https://example.com/song.mp3"

        ok = await h.play_song_choice({"id": 42, "name": "歌", "artists": "歌手"}, "text", "area-1", "user")
        self.assertFalse(ok)
        h.voice.service.join.assert_awaited_once()
        h.sender.bot.channels.get_voice_channel_for_user.assert_not_awaited()
        h._commit_song_request.assert_not_awaited()
        self.assertIsNone(h._voice_channel_id)
        h.sender.send_message.assert_awaited_once()
        self.assertIn("进房超时", h.sender.send_message.await_args.args[0])

    async def test_failed_choice_releases_only_its_own_new_idle_room(self) -> None:
        h = self.handler
        h.sender = AsyncMock()
        h.platforms = Mock()
        h.platforms.get.return_value = self.netease
        h._requester_name = AsyncMock(return_value="小明")
        h._commit_song_request = AsyncMock()
        h._leave_current_voice_channel = AsyncMock()
        self.netease.prefetch_lyrics = Mock()
        self.netease.get_song_url.return_value = None
        self.netease.last_song_url_error = "无播放权限"

        async def join(*args):
            h._voice_channel_id, h._voice_channel_area = "voice-1", "area-1"
            h._playback_generation += 1
            return "voice-1"

        async def join_then_play(*args):
            await join()
            h._playback_generation += 1
            return "voice-1"

        for enter, leaves in ((join, 1), (join_then_play, 0)):
            h._voice_channel_id = h._voice_channel_area = None
            h._check_and_enter_voice_channel = AsyncMock(side_effect=enter)
            h._leave_current_voice_channel.reset_mock()
            ok = await h.play_song_choice({"id": 42, "name": "歌", "artists": "歌手"}, "text", "area-1", "user")
            self.assertFalse(ok)
            self.assertEqual(h._leave_current_voice_channel.await_count, leaves)
        h._commit_song_request.assert_not_awaited()

    async def test_incremental_liked_search_discards_old_account_batches(self) -> None:
        self.handler._liked_search_index = []
        self.netease.get_liked_ids.return_value = list(range(1, 52))

        async def fetch_batch(ids):
            if ids[0] == 51:
                self.handler.netease = AsyncMock()
                return []
            return [{"id": i, "name": f"旧歌{i}"} for i in ids]

        self.netease.get_song_details_batch.side_effect = fetch_batch
        hit = await self.handler._lookup_in_new_liked("旧歌1", set())
        self.assertIsNone(hit)
        self.assertEqual(self.handler._liked_search_index, [])

    async def test_song_request_rejects_voice_switch_within_same_area(self) -> None:
        h = self.handler
        h.sender = AsyncMock()
        h.voice = Mock(available=True)
        h.sender.bot.channels.get_voice_channel_members.return_value = voice_members("voice-1", "user-1")
        h._mark_web_active_area = AsyncMock()
        joined = asyncio.Event()

        async def registered(*args, **kwargs):
            joined.set()
            return True

        async def prepare(*args, **kwargs):
            await asyncio.wait_for(joined.wait(), timeout=1)
            h._voice_channel_id = "voice-2"
            h._playback_generation += 1
            return {"code": "success", "song_data": {"name": "旧请求", "area": "area-1"}}

        h._still_registered_in_voice = AsyncMock(side_effect=registered)
        h._prepare_song_request = AsyncMock(side_effect=prepare)
        await h.play_song("旧请求", "netease", "text-1", "area-1", "user-1")
        h._mark_web_active_area.assert_not_awaited()
        self.queue.add_to_queue.assert_not_awaited()
        self.assertIn("语音频道已切换", h.sender.send_message.await_args.kwargs["text"])

    async def test_song_request_can_queue_after_track_change_in_same_channel(self) -> None:
        h = self.handler
        h.sender = AsyncMock()
        h._check_and_enter_voice_channel = AsyncMock(return_value="voice-1")
        h._mark_web_active_area = AsyncMock()
        h._consume_cover_prefetch = AsyncMock(return_value=([], None, False))
        h._build_song_request_text = AsyncMock(return_value="已点歌")
        h.playback.is_playing = AsyncMock(return_value=True)
        preload = AsyncMock()
        h.playback.preload_next_song_if_any = preload
        self.queue.add_to_queue.return_value = 0

        async def prepare(*args, **kwargs):
            h._advance_playback_generation_locked()
            return {"code": "success", "song_data": {"name": "新歌", "area": "area-1"}}

        h._prepare_song_request = AsyncMock(side_effect=prepare)
        await h.play_song("新歌", "netease", "text-1", "area-1", "user-1")
        self.queue.add_to_queue.assert_awaited_once()
        self.queue.get_current.assert_not_awaited()
        self.queue.get_queue_length.assert_not_awaited()
        self.assertIn("位置: 2", h.sender.send_message.await_args.kwargs["text"])

        self.queue.add_to_queue.return_value = 1
        await h.play_song("再点一首", "netease", "text-1", "area-1", "user-1")
        preload.assert_awaited_once()
        self.assertIn("位置: 3", h.sender.send_message.await_args.kwargs["text"])

    async def test_liked_batch_stops_when_voice_channel_changes(self) -> None:
        h = self.handler
        h.sender = AsyncMock()
        h._check_and_enter_voice_channel = AsyncMock(return_value="voice-1")
        h._requester_name = AsyncMock(return_value="小明")
        h._kickoff_cover_prefetch = Mock()
        self.netease.get_liked_ids.return_value = [1, 2, 3]
        h._fetch_netease_song_data = AsyncMock(return_value={"area": "area-1"})

        async def first_song(song, voice_channel, prefix):
            self.assertEqual(voice_channel, "voice-1")
            h._voice_channel_id = "voice-2"
            return {"code": "success", "message": "第一首"}

        h._commit_song_request = AsyncMock(side_effect=first_song)
        await h.play_liked("text-1", "area-1", "user-1", count=3)
        self.queue.add_to_queue.assert_not_awaited()
        self.assertIn("剩余歌曲已停止入队", h.sender.send_message.await_args.kwargs["text"])

    async def test_check_and_enter_skips_rejoin_when_already_in_same_channel(self) -> None:
        """已在同一语音频道时不能再调用 _do_enter_voice/agora 重连，否则会断流。"""
        self.handler.voice = Mock()
        self.handler.voice.available = True
        self.handler.voice.service.get_state = AsyncMock(return_value="playing")
        self.handler.sender = AsyncMock()
        self.handler.sender.bot.channels.get_voice_channel_members.return_value = voice_members(
            "voice-1", "user-1", "bot-uid",
        )
        self.handler._do_enter_voice = AsyncMock()
        self.handler.playback.is_playing = AsyncMock(return_value=True)
        self.handler.names = Mock()

        with patch.dict("music.handler.OOPZ_CONFIG", {"person_uid": "bot-uid"}):
            result = await self.handler._check_and_enter_voice_channel(
                user="user-1", channel="text-1", area="area-1",
            )

        self.assertEqual(result, "voice-1")
        self.handler.sender.bot.channels.get_voice_channel_members.assert_awaited_once_with("area-1")
        self.handler.sender.bot.channels.get_voice_channel_for_user.assert_not_awaited()
        self.handler._do_enter_voice.assert_not_called()
        self.handler.sender.send_message.assert_not_called()

    async def test_rejoins_when_native_voice_disconnected_but_membership_remains(self) -> None:
        self.handler.voice = Mock(available=True)
        self.handler.voice.service.get_state = AsyncMock(return_value="idle")
        self.handler.voice.service.leave = AsyncMock()
        self.handler.sender = AsyncMock()
        self.handler.sender.bot.channels.get_voice_channel_for_user.return_value = "voice-1"
        self.handler.names = Mock()
        self.handler._do_enter_voice = AsyncMock(return_value={"status": True})

        result = await self.handler.enter_voice_channel("voice-1", "area-1")

        self.assertTrue(result["status"])
        self.handler.voice.service.leave.assert_awaited_once()
        self.handler._do_enter_voice.assert_awaited_once_with("voice-1", "area-1")

    async def test_rejoins_when_server_dropped_the_membership(self) -> None:
        """服务端已不认 bot 是成员时必须重进，否则只有音频没有人。"""
        self.handler.voice = Mock()
        self.handler.voice.available = True
        self.handler.voice.service.get_state = AsyncMock(return_value="joined")
        self.handler.voice.service.leave = AsyncMock()
        self.handler.sender = AsyncMock()
        self.handler.sender.bot.channels.get_voice_channel_members.return_value = voice_members("voice-1", "user-1")
        self.handler._do_enter_voice = AsyncMock(return_value={"status": True})
        self.handler.playback.is_playing = AsyncMock(return_value=True)
        self.handler.names = Mock()
        self.handler.names.channel = Mock(return_value="语音频道")

        with patch.dict("music.handler.OOPZ_CONFIG", {"person_uid": "bot-uid"}):
            result = await self.handler._check_and_enter_voice_channel(
                user="user-1", channel="text-1", area="area-1",
            )

        self.assertTrue(result)
        self.handler._do_enter_voice.assert_awaited_once()

    async def test_same_channel_id_in_another_area_is_not_the_same_session(self) -> None:
        self.handler._playback_lock = asyncio.Lock()
        self.handler.voice = Mock()
        self.handler.voice.available = True
        self.handler.sender = AsyncMock()
        self.handler.sender.bot.channels.get_voice_channel_members.return_value = voice_members("voice-1", "user-1")
        self.handler._get_queue = Mock(return_value=self.queue)
        self.handler.playback.is_playing = AsyncMock(return_value=True)
        self.handler._do_enter_voice = AsyncMock()
        self.handler.names = Mock()
        self.handler.names.channel.return_value = "旧域语音频道"

        result = await self.handler._check_and_enter_voice_channel(
            user="user-1",
            channel="text-2",
            area="area-2",
        )

        self.assertFalse(result)
        self.handler._get_queue.assert_called_once_with("area-1")
        self.handler._do_enter_voice.assert_not_called()
        self.handler.sender.send_message.assert_called_once()

    async def test_loading_session_rejects_cross_area_switch(self) -> None:
        self.handler._playback_lock = asyncio.Lock()
        self.handler._play_start_time = time.time()
        self.handler._play_duration = 120
        self.handler.voice = Mock()
        self.handler.voice.available = True
        self.handler.voice.is_playing = False
        self.handler.sender = AsyncMock()
        self.handler.sender.bot.channels.get_voice_channel_members.return_value = voice_members("voice-2", "user-2")
        self.handler._get_queue = Mock(return_value=self.queue)
        self.queue.get_play_state.return_value = {
            "start_time": self.handler._play_start_time,
            "duration": self.handler._play_duration,
            "loading": True,
        }
        self.handler._do_enter_voice = AsyncMock(return_value={})
        self.handler.names = Mock()
        self.handler.names.channel.return_value = "旧域语音频道"

        result = await self.handler._check_and_enter_voice_channel(
            user="user-2",
            channel="text-2",
            area="area-2",
        )

        self.assertFalse(result)
        self.handler._do_enter_voice.assert_not_called()
        self.handler.sender.send_message.assert_called_once()

    async def test_short_track_remains_busy_until_loading_finishes_then_switch_clears_old_area(self):
        from storage.memory_fallback import _InMemoryRedis
        from storage.music_queue import QueueManager

        queue = QueueManager("area-1")
        queue.client = AsyncMock(return_value=_InMemoryRedis())
        h = self.handler
        h._queue_cache = {"area-1": queue}
        h._mark_web_active_area = AsyncMock()
        h._cleanup_stale_voice_membership = AsyncMock()
        h._restore_volume_from_redis = AsyncMock()
        h.voice = Mock(
            available=True, is_playing=False,
            service=Mock(join=AsyncMock(return_value="ok"), leave=AsyncMock()),
        )
        h.names = Mock(channel=Mock(return_value="A"))
        h.sender = Mock(playing_state=None)
        await h.playback.set_current_song({"name": "短曲", "duration_ms": 30000}, "area-1", queue)
        await queue.add_to_queue({"name": "待播"})
        with patch("music.playback_engine.time.time", return_value=time.time() + 31):
            self.assertTrue(await h.playback.is_playing(queue))
            self.assertTrue((await h.enter_voice_channel("vc-B", "area-2"))["busy"])
        h.voice.service.leave.assert_not_awaited()
        await h.playback.sync_position(queue, 0.0)
        changed: list[str] = []
        h.add_state_listener(changed.append)
        self.assertTrue((await h.enter_voice_channel("vc-B", "area-2"))["status"])
        self.assertIsNone(await queue.get_current())
        self.assertIsNone(await queue.get_play_state())
        self.assertEqual([s["name"] for s in await queue.get_queue()], ["待播"])
        self.assertEqual(changed, ["area-1"])

    async def test_enter_voice_is_serialized_by_voice_lock(self) -> None:
        """校验到状态提交之间不能让第二次进入插进来。

        序列化点已从 `_playback_lock` 挪到 `_do_enter_voice` 内部的 `_voice_lock`：
        「退旧频道 → 清残留 → join → 提交频道/域/代际」整段必须原子。
        """
        self.handler._voice_lock = asyncio.Lock()
        self.handler._playback_generation = 0
        self.handler._voice_channel_id = None
        self.handler._voice_channel_area = None
        self.handler.voice = AsyncMock()
        self.handler.voice.set_playing = Mock()
        self.handler.voice.cancel_preloads = Mock()
        self.handler.voice.available = True
        self.handler.names = Mock()
        self.handler._cleanup_stale_voice_membership = AsyncMock()
        self.handler._restore_volume_from_redis = AsyncMock()
        self.handler._mark_web_active_area = AsyncMock()

        joining = asyncio.Event()
        release_join = asyncio.Event()

        async def slow_join(**_kwargs):
            joining.set()
            await asyncio.wait_for(release_join.wait(), timeout=2)
            return "sign"

        self.handler.voice.service.join.side_effect = slow_join

        first = asyncio.create_task(self.handler._do_enter_voice("voice-1", "area-1"))
        await asyncio.wait_for(joining.wait(), timeout=1)

        second = asyncio.create_task(self.handler._do_enter_voice("voice-2", "area-2"))
        await asyncio.sleep(0.05)
        # 第一次尚未提交状态，第二次不得进入临界区
        self.assertEqual(self.handler.voice.service.join.await_count, 1)
        self.assertIsNone(self.handler._voice_channel_id)

        release_join.set()
        self.assertEqual(await asyncio.wait_for(first, 1), {"status": True, "sign": "sign"})
        self.assertEqual(await asyncio.wait_for(second, 1), {"status": True, "sign": "sign"})
        self.assertEqual(self.handler._voice_channel_id, "voice-2")
        # 首次进入 +1，第二次先退旧频道 +1 再进入 +1；退出也要推进代际，
        # 否则 leave 期间旧推流的回调还会把状态写回来
        self.assertEqual(self.handler._playback_generation, 3)

    async def test_enter_voice_leaves_when_only_area_changes(self) -> None:
        """同一个频道 ID 换了域也算换频道，必须先退再进，否则会留在旧域的房间里。"""
        self.handler._voice_lock = asyncio.Lock()
        self.handler._playback_generation = 1
        self.handler._voice_channel_id = "voice-1"
        self.handler._voice_channel_area = "area-1"
        self.handler.voice = AsyncMock()
        self.handler.voice.set_playing = Mock()
        self.handler.voice.available = True
        self.handler.voice.service.join.return_value = "sign-1"
        self.handler.names = Mock()
        self.handler._cleanup_stale_voice_membership = AsyncMock()
        self.handler._restore_volume_from_redis = AsyncMock()
        self.handler._mark_web_active_area = AsyncMock()

        async def leave_current() -> None:
            self.handler._voice_channel_id = None
            self.handler._voice_channel_area = None

        self.handler._leave_current_voice_channel_locked = AsyncMock(side_effect=leave_current)

        result = await self.handler._do_enter_voice("voice-1", "area-2")

        self.assertEqual(result, {"status": True, "sign": "sign-1"})
        self.handler._leave_current_voice_channel_locked.assert_awaited_once_with()
        self.handler.voice.service.join.assert_awaited_once_with(
            area="area-2",
            channel="voice-1",
            from_area="area-1",
            from_channel="voice-1",
        )
        self.assertEqual(self.handler._voice_channel_area, "area-2")
        # 换频道必须让播放代际前进，旧代的推流回调才会被判废
        self.assertEqual(self.handler._playback_generation, 2)

    async def test_enter_voice_does_not_commit_state_when_join_fails(self) -> None:
        """加入失败必须原样返回错误且不提交状态，否则后续会以为自己已在频道里。"""
        self.handler._voice_lock = asyncio.Lock()
        self.handler._playback_generation = 1
        self.handler._voice_channel_id = None
        self.handler._voice_channel_area = None
        self.handler.voice = AsyncMock()
        self.handler.voice.set_playing = Mock()
        self.handler.voice.available = True
        self.handler.voice.service.join.side_effect = RuntimeError("agora join failed")
        self.handler.names = Mock()
        self.handler._cleanup_stale_voice_membership = AsyncMock()
        self.handler._restore_volume_from_redis = AsyncMock()

        result = await self.handler._do_enter_voice("voice-2", "area-1")

        self.assertEqual(result, {"error": "agora join failed"})
        self.assertIsNone(self.handler._voice_channel_id)
        self.assertIsNone(self.handler._voice_channel_area)
        self.assertEqual(self.handler._playback_generation, 1)
        self.handler._restore_volume_from_redis.assert_not_awaited()

    async def test_enter_voice_cleans_stale_membership_before_first_join(self) -> None:
        """本地没有频道记录时，服务端可能还留着上次的成员身份，必须先清理。"""
        self.handler._voice_lock = asyncio.Lock()
        self.handler._playback_generation = 0
        self.handler._voice_channel_id = None
        self.handler._voice_channel_area = None
        self.handler.voice = AsyncMock()
        self.handler.voice.set_playing = Mock()
        self.handler.voice.available = True
        self.handler.voice.service.join.return_value = "sign-2"
        self.handler.names = Mock()
        self.handler._cleanup_stale_voice_membership = AsyncMock()
        self.handler._restore_volume_from_redis = AsyncMock()
        self.handler._mark_web_active_area = AsyncMock()
        self.handler._leave_current_voice_channel = AsyncMock()

        result = await self.handler._do_enter_voice("voice-3", "area-3")

        self.assertEqual(result, {"status": True, "sign": "sign-2"})
        self.handler._cleanup_stale_voice_membership.assert_awaited_once_with("area-3")
        # 本来就不在任何频道，不该触发退出
        self.handler._leave_current_voice_channel.assert_not_awaited()
        self.handler._restore_volume_from_redis.assert_awaited_once()

    async def test_enter_voice_refuses_when_voice_is_unavailable(self) -> None:
        self.handler._voice_lock = asyncio.Lock()
        self.handler.voice = AsyncMock()
        self.handler.voice.set_playing = Mock()
        self.handler.voice.available = False

        result = await self.handler._do_enter_voice("voice-2", "area-1")

        self.assertEqual(result, {"error": "voice_unavailable"})
        self.handler.voice.service.join.assert_not_awaited()

    async def test_chat_and_web_manual_next_share_shuffle_single_and_stop_mode_rules(self) -> None:
        from music.web_command import AreaId, AreaWebCommand
        from music.web_control import WebControlExecutor

        self.handler.voice = Mock(available=True, service=Mock(stop=AsyncMock()))
        self.handler.voice.set_playing = Mock()
        self.handler.sender = Mock(send_message=AsyncMock(), playing_state=None)
        self.handler._get_web_link = AsyncMock(return_value="")
        self.handler.playback.set_current_song = AsyncMock()
        self.handler.playback.record_play = AsyncMock()
        self.handler.playback.start_stream_task = Mock()
        self.handler.playback.preload_next_song_if_any = AsyncMock()
        self.handler.playback.ensure_notify_attachments = AsyncMock(return_value=[])
        web_ctrl = WebControlExecutor(self.handler)

        # 1. 随机模式下，聊天 /next 和网页 next 都必须调用 pop_random()
        self.queue.get_play_mode.return_value = PLAY_MODE_SHUFFLE
        self.queue.pop_random.return_value = {"name": "Rand1", "artists": "A", "url": "https://a/1.mp3"}
        await self.handler.play_next("text-1", "area-1", "u1")
        self.queue.pop_random.assert_awaited_once()
        self.queue.play_next.assert_not_awaited()

        self.queue.pop_random.reset_mock()
        self.queue.pop_random.return_value = {"name": "Rand2", "artists": "A", "url": "https://a/2.mp3"}
        ok = await web_ctrl.execute(AreaWebCommand(AreaId("area-1"), "next", {}), queue=self.queue)
        self.assertTrue(ok)
        self.queue.pop_random.assert_awaited_once()
        self.queue.play_next.assert_not_awaited()

        # 2. 单曲循环下手动切歌可以跳过当前歌进入下一首
        self.queue.play_next.reset_mock()
        self.queue.get_play_mode.return_value = PLAY_MODE_SINGLE
        self.queue.play_next.return_value = {"name": "NextAfterSingle", "artists": "A", "url": "https://a/3.mp3"}
        await self.handler.play_next("text-1", "area-1", "u1")
        self.queue.play_next.assert_awaited_once()

        # 3. 播完停止模式下手动切歌不会提前清空队列
        self.queue.clear_queue.reset_mock()
        self.queue.play_next.reset_mock()
        self.queue.get_play_mode.return_value = PLAY_MODE_STOP
        self.queue.play_next.return_value = {"name": "NextInStop", "artists": "A", "url": "https://a/4.mp3"}
        await self.handler.play_next("text-1", "area-1", "u1")
        self.queue.clear_queue.assert_not_awaited()
        self.queue.play_next.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
