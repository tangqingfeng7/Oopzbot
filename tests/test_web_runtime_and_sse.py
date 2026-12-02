"""阶段 ④ 验收测试：FastAPI App 工厂、WebRuntimeState 依赖注入、共享平台与缓存、进程内控制直调、/api/stream SSE 与 /admin/api/nav。"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    import httpx2 as httpx
except ImportError:
    import httpx  # type: ignore[import-not-found,no-redef]

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from domain.playback import AreaId, AreaWebCommand, GlobalWebCommand  # noqa: E402
from infrastructure.music.platform import PlatformRegistry  # noqa: E402
from infrastructure.redis.keys import (  # noqa: E402
    CURRENT as KEY_CURRENT,
)
from infrastructure.redis.keys import (  # noqa: E402
    QUEUE as KEY_QUEUE,
)
from infrastructure.redis.keys import (  # noqa: E402
    WEB_TOKEN_COOKIE,
    area_key,
)
from infrastructure.redis.memory_fallback import _InMemoryRedis  # noqa: E402
from interfaces.web import web_player, web_rate_limit  # noqa: E402
from interfaces.web.plugin_routes import AdminNavItem, register_web  # noqa: E402
from interfaces.web.runtime import WebRuntimeState  # noqa: E402


class _FakeMusicStub:
    """模拟 Bot 持有的共享 MusicHandler：单一 PlatformRegistry + 共享喜欢缓存 + 进程内命令直调。"""

    def __init__(self, *, bilibili_enabled: bool = True) -> None:
        self.netease = SimpleNamespace(
            name="netease",
            display_name="网易云",
            search_many=AsyncMock(return_value=[{"id": 101, "name": "共享网易云歌"}]),
            get_song_url=AsyncMock(return_value="https://example.test/101.mp3"),
            get_user_id=AsyncMock(return_value="uid-1"),
            get_liked_ids=AsyncMock(return_value=[11, 22]),
            get_song_details_batch=AsyncMock(
                return_value=[
                    {"id": 11, "name": "喜欢一", "artists": "歌手A", "album": "专辑A"},
                    {"id": 22, "name": "喜欢二", "artists": "歌手B", "album": "专辑B"},
                ]
            ),
            close=AsyncMock(),
        )
        self.bilibili = SimpleNamespace(
            name="bilibili",
            display_name="B站",
            search_many=AsyncMock(return_value=[{"id": "BV1test", "name": "共享B站视频"}]),
            get_song_url=AsyncMock(return_value="https://example.test/bv.m4s"),
            close=AsyncMock(),
        )
        self.platforms = PlatformRegistry()
        self.platforms.register(self.netease)  # type: ignore[arg-type]
        if bilibili_enabled:
            self.platforms.register(self.bilibili)  # type: ignore[arg-type]

        self._liked_ids_cache: list = []
        self._state_listeners: list = []
        self.dispatched_commands: list = []
        self.dispatch_result = True

    def add_state_listener(self, cb) -> None:
        if cb not in self._state_listeners:
            self._state_listeners.append(cb)

    def remove_state_listener(self, cb) -> None:
        if cb in self._state_listeners:
            self._state_listeners.remove(cb)

    def emit_change(self, area: str = "") -> None:
        for cb in tuple(self._state_listeners):
            cb(area)

    def get_liked_ids_cache(self) -> list:
        return self._liked_ids_cache

    def set_liked_ids_cache(self, ids: list) -> None:
        self._liked_ids_cache = list(ids)

    def clear_liked_cache(self) -> None:
        self._liked_ids_cache = []

    async def dispatch_web_command(self, command) -> bool:
        self.dispatched_commands.append(command)
        return self.dispatch_result


class WebAppFactoryAndRuntimeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        web_rate_limit.reset_all()

    async def _seed_player_redis(self, token: str = "tok-1", area: str = "area-1") -> _InMemoryRedis:
        redis = _InMemoryRedis()
        await redis.set("music:web_access_token", token)
        await redis.set("music:web_active_area", area)
        return redis

    async def test_two_app_instances_have_isolated_runtime_state(self) -> None:
        redis_a = await self._seed_player_redis("tok-a", "area-A")
        redis_b = await self._seed_player_redis("tok-b", "area-B")
        await redis_a.set(
            area_key(KEY_CURRENT, "area-A"),
            json.dumps({"song_id": "1", "name": "Song A", "platform": "netease"}),
        )
        await redis_b.set(
            area_key(KEY_CURRENT, "area-B"),
            json.dumps({"song_id": "2", "name": "Song B", "platform": "netease"}),
        )

        rt_a = WebRuntimeState(redis_override=redis_a)
        rt_b = WebRuntimeState(redis_override=redis_b)
        self.addAsyncCleanup(rt_a.close)
        self.addAsyncCleanup(rt_b.close)
        app_a = web_player.create_web_app(rt_a)
        app_b = web_player.create_web_app(rt_b)

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_a),
                base_url="http://test",
                cookies={WEB_TOKEN_COOKIE: "tok-a"},
            ) as ca,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_b),
                base_url="http://test",
                cookies={WEB_TOKEN_COOKIE: "tok-b"},
            ) as cb,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_a),
                base_url="http://test",
                cookies={WEB_TOKEN_COOKIE: "tok-b"},
            ) as ca_wrong,
        ):
            res_a = await ca.get("/api/status")
            res_b = await cb.get("/api/status")
            wrong = await ca_wrong.get("/api/status")

        self.assertEqual(res_a.status_code, 200)
        self.assertEqual(res_a.json()["name"], "Song A")
        self.assertEqual(res_b.status_code, 200)
        self.assertEqual(res_b.json()["name"], "Song B")
        self.assertEqual(wrong.status_code, 403)

    async def test_bot_and_web_share_single_platform_registry_and_liked_cache(self) -> None:
        redis = await self._seed_player_redis()
        music = _FakeMusicStub(bilibili_enabled=True)
        runtime = WebRuntimeState(redis_override=redis)
        runtime.bind(music=music)
        self.addAsyncCleanup(runtime.close)
        app = web_player.create_web_app(runtime)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={WEB_TOKEN_COOKIE: "tok-1"},
        ) as client:
            r_ne = await client.get("/api/search?keyword=test&platform=netease")
            r_bi = await client.get("/api/search?keyword=test&platform=bilibili")
            r_qq = await client.get("/api/search?keyword=test&platform=qq")

            self.assertEqual(r_ne.json()["results"][0]["name"], "共享网易云歌")
            self.assertEqual(r_bi.json()["results"][0]["name"], "共享B站视频")
            self.assertIn("未启用", r_qq.json()["error"])
            music.netease.search_many.assert_awaited_once()
            music.bilibili.search_many.assert_awaited_once()

            # /api/liked 填充后直接落在 Bot 的共享 _liked_ids_cache
            liked_resp = await client.get("/api/liked?page=1&limit=10")
            self.assertEqual(liked_resp.status_code, 200)
            self.assertEqual(music._liked_ids_cache, [11, 22])

            # Web 刷新喜欢缓存后，Bot 侧的缓存也立即同步清空
            refresh_resp = await client.post("/api/liked/refresh")
            self.assertEqual(refresh_resp.status_code, 200)
            self.assertEqual(music._liked_ids_cache, [])

    async def test_web_controls_and_add_song_dispatch_directly_in_process(self) -> None:
        redis = await self._seed_player_redis()
        music = _FakeMusicStub()
        runtime = WebRuntimeState(redis_override=redis)
        runtime.bind(music=music)
        self.addAsyncCleanup(runtime.close)
        app = web_player.create_web_app(runtime)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={WEB_TOKEN_COOKIE: "tok-1"},
        ) as client:
            res_next = await client.post("/api/control", json={"action": "next"})
            res_vol = await client.post("/api/control", json={"action": "volume", "value": 66})
            res_add = await client.post(
                "/api/add",
                json={"id": 101, "platform": "netease", "name": "共享网易云歌", "artists": "测试歌手"},
            )

        self.assertEqual(res_next.json(), {"ok": True})
        self.assertEqual(res_vol.json(), {"ok": True, "volume": 66})
        self.assertEqual(res_add.json(), {"ok": True, "position": 1, "name": "共享网易云歌"})
        self.assertEqual(
            music.dispatched_commands,
            [
                AreaWebCommand(AreaId("area-1"), "next", {}),
                GlobalWebCommand("volume", {"value": 66}),
                AreaWebCommand(
                    AreaId("area-1"),
                    "notify",
                    {"name": "共享网易云歌", "artists": "测试歌手", "position": 1},
                ),
            ],
        )
        self.assertEqual(await redis.llen(area_key(KEY_QUEUE, "area-1")), 1)

    async def test_player_sse_stream_pushes_initial_state_and_live_updates(self) -> None:
        redis = await self._seed_player_redis()
        music = _FakeMusicStub()
        runtime = WebRuntimeState(redis_override=redis)
        runtime.bind(music=music)
        self.addAsyncCleanup(runtime.close)
        app = web_player.create_web_app(runtime)

        # 未带令牌拒绝
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as anon:
            unauth = await anon.get("/api/stream")
            self.assertEqual(unauth.status_code, 403)

        # 无活跃域返回 409
        redis_no_area = _InMemoryRedis()
        await redis_no_area.set("music:web_access_token", "tok-no-area")
        rt_no_area = WebRuntimeState(redis_override=redis_no_area)
        self.addAsyncCleanup(rt_no_area.close)
        app_no_area = web_player.create_web_app(rt_no_area)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_no_area),
            base_url="http://test",
            cookies={WEB_TOKEN_COOKIE: "tok-no-area"},
        ) as client_no_area:
            res_409 = await client_no_area.get("/api/stream")
            self.assertEqual(res_409.status_code, 409)
            self.assertEqual(res_409.json()["code"], "playback_area_unavailable")

        # 正常 SSE 流：直接驱动 ASGI 接口验证实时逐帧推送（无中间缓冲）
        sent_headers: dict[str, str] = {}
        status_code: int | None = None
        events_queue: asyncio.Queue[dict] = asyncio.Queue()
        disconnected = asyncio.Event()

        async def asgi_receive() -> dict:
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def asgi_send(message: dict) -> None:
            nonlocal status_code
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                status_code = int(message["status"])
                for raw_k, raw_v in message.get("headers", ()):
                    sent_headers[raw_k.decode("latin1").lower()] = raw_v.decode("latin1")
            elif msg_type == "http.response.body":
                body = message.get("body", b"").decode("utf-8", errors="replace")
                for line in body.splitlines():
                    if line.startswith("data: "):
                        await events_queue.put(json.loads(line[len("data: ") :]))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/stream",
            "raw_path": b"/api/stream",
            "query_string": b"",
            "headers": [(b"cookie", f"{WEB_TOKEN_COOKIE}=tok-1".encode("ascii"))],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }
        stream_task = asyncio.create_task(app(scope, asgi_receive, asgi_send))
        try:
            first = await asyncio.wait_for(events_queue.get(), timeout=3.0)
            self.assertEqual(status_code, 200)
            self.assertIn("text/event-stream", sent_headers.get("content-type", ""))
            self.assertEqual(sent_headers.get("x-accel-buffering"), "no")
            self.assertFalse(first["status"]["playing"])

            # 模拟 Bot 切歌并通过状态监听器广播，流应立即推送第二帧
            await redis.set(
                area_key(KEY_CURRENT, "area-1"),
                json.dumps(
                    {"song_id": "202", "name": "实时推送新歌", "platform": "netease"},
                    ensure_ascii=False,
                ),
            )
            music.emit_change("area-1")
            second = await asyncio.wait_for(events_queue.get(), timeout=3.0)
            self.assertTrue(second["status"]["playing"])
            self.assertEqual(second["status"]["name"], "实时推送新歌")
        finally:
            disconnected.set()
            await runtime.close()
            await asyncio.wait_for(stream_task, timeout=3.0)

    async def test_admin_nav_json_api_replaces_html_parsing_and_respects_admin_path(self) -> None:
        from fastapi import APIRouter

        runtime = WebRuntimeState(redis_override=_InMemoryRedis())
        self.addAsyncCleanup(runtime.close)
        app = web_player.create_web_app(runtime)
        unregister = register_web(
            app,
            APIRouter(),
            admin_nav=AdminNavItem(key="demo-plugin", href="/admin/demo", label="示例插件"),
        )
        self.addCleanup(unregister)

        with (
            patch.object(web_player.cfg, "admin_enabled", return_value=True),
            patch.object(web_player.cfg, "admin_path", return_value="/ops-secret"),
            patch.object(web_player, "is_admin_authorized", AsyncMock(return_value=True)),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                nav_resp = await client.get("/ops-secret/api/nav")
                me_resp = await client.get("/ops-secret/api/me")

        self.assertEqual(nav_resp.status_code, 200)
        nav_data = nav_resp.json()
        self.assertTrue(nav_data["ok"])
        self.assertEqual(nav_data["admin_base"], "/ops-secret")
        self.assertIn(
            {"key": "demo-plugin", "href": "/ops-secret/demo", "label": "示例插件"},
            nav_data["plugin_nav"],
        )
        self.assertEqual(me_resp.json()["plugin_nav"], nav_data["plugin_nav"])

    def test_nginx_configs_disable_buffering_for_player_sse_stream(self) -> None:
        for rel in ("nginx/nginx.conf", "nginx/nginx.docker.conf"):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            with self.subTest(file=rel):
                self.assertIn("location = /api/stream", text)
                idx = text.index("location = /api/stream")
                block = text[idx : text.index("}", idx) + 1]
                self.assertIn("proxy_buffering off;", block)
                self.assertIn("proxy_cache off;", block)
                self.assertIn("proxy_read_timeout", block)


if __name__ == "__main__":
    unittest.main()
