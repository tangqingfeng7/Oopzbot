"""阶段 ④ 验收测试：FastAPI App 工厂、WebRuntimeState 依赖注入、共享平台与缓存、进程内控制直调、/api/stream SSE 与 /admin/api/nav。"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from collections.abc import MutableMapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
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

    def _make_runtime(self, redis: _InMemoryRedis) -> WebRuntimeState:
        runtime = WebRuntimeState()
        runtime.redis_override = redis
        self.addAsyncCleanup(runtime.close)
        return runtime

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

        rt_a = self._make_runtime(redis_a)
        rt_b = self._make_runtime(redis_b)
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
        runtime = self._make_runtime(redis)
        runtime.bind(music=music)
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
        runtime = self._make_runtime(redis)
        runtime.bind(music=music)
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

        self.assertTrue(res_next.json()["ok"])
        self.assertTrue(res_next.json()["empty"])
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
        runtime = self._make_runtime(redis)
        runtime.bind(music=music)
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
        rt_no_area = self._make_runtime(redis_no_area)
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

        async def asgi_receive() -> MutableMapping[str, Any]:
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def asgi_send(message: MutableMapping[str, Any]) -> None:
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

        runtime = self._make_runtime(_InMemoryRedis())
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
            {
                "key": "demo-plugin",
                "href": "/ops-secret/demo",
                "label": "示例插件",
                "ui_module": "",
                "ui_api_version": 1,
                "plugin_name": "",
                "plugin_version": "",
            },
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

    async def test_plugin_routes_and_navigation_are_isolated_per_app_instance(self) -> None:
        from fastapi import APIRouter
        from fastapi.responses import PlainTextResponse

        from infrastructure.runtime.bot_runtime import PluginHost

        rt_a = self._make_runtime(_InMemoryRedis())
        rt_b = self._make_runtime(_InMemoryRedis())
        app_a = web_player.create_web_app(rt_a)
        app_b = web_player.create_web_app(rt_b)

        host_a = PluginHost(SimpleNamespace(sender=None, music=None, plugins=None), lambda: None)  # type: ignore[arg-type]
        rt_a.bind(plugin_host=host_a)

        ext_router = APIRouter()

        @ext_router.get("/admin/custom-ext")
        def custom_ext_page():
            return PlainTextResponse("custom-ext-ok")

        unregister = host_a.register_web(
            ext_router,
            admin_nav=AdminNavItem(key="custom-ext", href="/admin/custom-ext", label="自定义扩展"),
        )
        self.addCleanup(unregister)

        with (
            patch.object(web_player.cfg, "admin_enabled", return_value=True),
            patch.object(web_player.cfg, "admin_path", return_value="/admin"),
            patch.object(web_player, "is_admin_authorized", AsyncMock(return_value=True)),
        ):
            async with (
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app_a), base_url="http://test") as ca,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app_b), base_url="http://test") as cb,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=web_player.app), base_url="http://test") as c_default,
            ):
                self.assertEqual((await ca.get("/admin/custom-ext")).status_code, 200)
                self.assertEqual((await ca.get("/admin/custom-ext")).text, "custom-ext-ok")
                nav_a = (await ca.get("/admin/api/nav")).json()["plugin_nav"]
                self.assertTrue(any(item["key"] == "custom-ext" for item in nav_a))
                self.assertIn("/admin/custom-ext", (await ca.get("/admin")).text)

                # 其他工厂实例与默认实例既看不到菜单，访问页面也返回 404
                self.assertEqual((await cb.get("/admin/custom-ext")).status_code, 404)
                nav_b = (await cb.get("/admin/api/nav")).json()["plugin_nav"]
                self.assertFalse(any(item["key"] == "custom-ext" for item in nav_b))
                self.assertNotIn("/admin/custom-ext", (await cb.get("/admin")).text)

                self.assertEqual((await c_default.get("/admin/custom-ext")).status_code, 404)
                nav_default = (await c_default.get("/admin/api/nav")).json()["plugin_nav"]
                self.assertFalse(any(item["key"] == "custom-ext" for item in nav_default))

        # 主前端对未内置组件的插件导航直接跳转其注册 href，而不是退回总览
        app_tsx = (REPO_ROOT / "ui" / "src" / "admin" / "App.tsx").read_text(encoding="utf-8")
        self.assertIn("BUILTIN_PAGE_KEYS", app_tsx)
        self.assertIn("window.location.assign(target.href)", app_tsx)

    async def test_sse_notifies_per_area_reuses_snapshot_and_separates_keepalive_from_redis(self) -> None:
        redis = await self._seed_player_redis("tok-multi", "area-A")
        lrange_calls: dict[str, int] = {}
        orig_lrange = redis.lrange

        async def counted_lrange(key: str, start: int, end: int):
            lrange_calls[key] = lrange_calls.get(key, 0) + 1
            return await orig_lrange(key, start, end)

        redis.lrange = counted_lrange  # type: ignore[method-assign]

        music = _FakeMusicStub()
        runtime = self._make_runtime(redis)
        runtime.bind(music=music)
        app = web_player.create_web_app(runtime)

        # 验证订阅按域隔离：通知 area-B 不会唤醒 area-A，全局通知才全唤醒
        with runtime.subscribe_playback("area-A") as ev_a, runtime.subscribe_playback("area-B") as ev_b:
            runtime.notify_playback_changed("area-B")
            self.assertFalse(ev_a.is_set())
            self.assertTrue(ev_b.is_set())
            ev_b.clear()
            runtime.notify_playback_changed("")
            self.assertTrue(ev_a.is_set())
            self.assertTrue(ev_b.is_set())

        def _open_stream(area: str):
            events: asyncio.Queue[dict] = asyncio.Queue()
            keepalives = asyncio.Event()
            disconnected = asyncio.Event()

            async def asgi_receive() -> MutableMapping[str, Any]:
                await disconnected.wait()
                return {"type": "http.disconnect"}

            async def asgi_send(message: MutableMapping[str, Any]) -> None:
                if message.get("type") == "http.response.body":
                    body = message.get("body", b"").decode("utf-8", errors="replace")
                    if ": keepalive" in body:
                        keepalives.set()
                    for line in body.splitlines():
                        if line.startswith("data: "):
                            await events.put(json.loads(line[len("data: ") :]))

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/api/stream",
                "raw_path": b"/api/stream",
                "query_string": f"area={area}".encode("ascii"),
                "headers": [(b"cookie", f"{WEB_TOKEN_COOKIE}=tok-multi".encode("ascii"))],
                "client": ("127.0.0.1", 50000),
                "server": ("test", 80),
            }
            task = asyncio.create_task(app(scope, asgi_receive, asgi_send))
            return task, events, keepalives, disconnected

        key_a = area_key(KEY_QUEUE, "area-A")
        key_b = area_key(KEY_QUEUE, "area-B")

        with patch.object(web_player, "_SSE_KEEPALIVE_SECONDS", 0.08):
            t_a1, q_a1, ka_a1, disc_a1 = _open_stream("area-A")
            t_a2, q_a2, ka_a2, disc_a2 = _open_stream("area-A")
            t_b1, q_b1, _ka_b1, disc_b1 = _open_stream("area-B")
            try:
                await asyncio.wait_for(q_a1.get(), timeout=3.0)
                await asyncio.wait_for(q_a2.get(), timeout=3.0)
                await asyncio.wait_for(q_b1.get(), timeout=3.0)
                # area-A 两个并发连接共享首帧快照，只读一次队列
                self.assertEqual(lrange_calls.get(key_a, 0), 1)
                self.assertEqual(lrange_calls.get(key_b, 0), 1)

                # 空闲状态下等待多次保活心跳，不能再重读 Redis 队列
                await asyncio.wait_for(ka_a1.wait(), timeout=2.0)
                await asyncio.wait_for(ka_a2.wait(), timeout=2.0)
                await asyncio.sleep(0.12)
                self.assertEqual(lrange_calls.get(key_a, 0), 1)
                self.assertEqual(lrange_calls.get(key_b, 0), 1)

                # area-B 变化只唤醒 area-B，不触发 area-A 重读
                await redis.set(
                    area_key(KEY_CURRENT, "area-B"),
                    json.dumps({"song_id": "b1", "name": "B域歌曲", "platform": "netease"}, ensure_ascii=False),
                )
                music.emit_change("area-B")
                b_next = await asyncio.wait_for(q_b1.get(), timeout=3.0)
                self.assertEqual(b_next["status"]["name"], "B域歌曲")
                await asyncio.sleep(0.05)
                self.assertEqual(lrange_calls.get(key_a, 0), 1)
                self.assertEqual(lrange_calls.get(key_b, 0), 2)

                # area-A 变化同时推送给两个订阅者，但共享一份快照只增加 1 次 Redis 队列读取
                await redis.set(
                    area_key(KEY_CURRENT, "area-A"),
                    json.dumps({"song_id": "a1", "name": "A域新歌", "platform": "netease"}, ensure_ascii=False),
                )
                music.emit_change("area-A")
                a1_next = await asyncio.wait_for(q_a1.get(), timeout=3.0)
                a2_next = await asyncio.wait_for(q_a2.get(), timeout=3.0)
                self.assertEqual(a1_next["status"]["name"], "A域新歌")
                self.assertEqual(a2_next["status"]["name"], "A域新歌")
                self.assertEqual(lrange_calls.get(key_a, 0), 2)
            finally:
                disc_a1.set()
                disc_a2.set()
                disc_b1.set()
                await runtime.close()
                await asyncio.wait_for(asyncio.gather(t_a1, t_a2, t_b1), timeout=3.0)

    async def test_player_link_and_legacy_entry_pin_area_against_active_area_switch(self) -> None:
        import re

        from infrastructure.music import audio_playback

        redis = await self._seed_player_redis("tok-pin", "area-A")
        await redis.rpush(
            area_key(KEY_QUEUE, "area-A"),
            json.dumps({"song_id": "a1", "name": "A域歌曲", "platform": "netease"}, ensure_ascii=False),
        )
        await redis.rpush(
            area_key(KEY_QUEUE, "area-B"),
            json.dumps({"song_id": "b1", "name": "B域歌曲", "platform": "netease"}, ensure_ascii=False),
        )

        # 1. 新生成的播放器链接必须带上 area 参数
        with patch.object(
            audio_playback,
            "_get_web_player_url",
            AsyncMock(return_value="https://player.example"),
        ):
            md_link = await audio_playback._web_player_link(redis_client=redis, area="area-A")
        self.assertIn("https://player.example/w/tok-pin?area=area-A", md_link)

        runtime = self._make_runtime(redis)
        app = web_player.create_web_app(runtime)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # 2. 旧链接（无 ?area=）在打开页面时应解析并锁定当时的活动域 area-A
            legacy_page = await client.get("/w/tok-pin")
            self.assertEqual(legacy_page.status_code, 200)
            match = re.search(r'window\.__OOPZ_AREA__=("[^"]*")', legacy_page.text)
            self.assertIsNotNone(match)
            assert match is not None
            pinned_from_legacy = json.loads(match.group(1))
            self.assertEqual(pinned_from_legacy, "area-A")

            # 3. 随后 Bot 切到 B 域；带 ?area=area-A 的新链接依然锁在 A 域
            await redis.set("music:web_active_area", "area-B")
            pinned_page = await client.get("/w/tok-pin?area=area-A")
            self.assertEqual(pinned_page.status_code, 200)
            self.assertIn('window.__OOPZ_AREA__="area-A"', pinned_page.text)

            # 4. 页面按锁定域发清空请求，只能清空 A 域，绝不能误清 B 域
            clear_resp = await client.post(
                f"/api/control?area={pinned_from_legacy}",
                json={"action": "clear"},
                cookies={WEB_TOKEN_COOKIE: "tok-pin"},
            )
            self.assertEqual(clear_resp.status_code, 200)
            self.assertTrue(clear_resp.json()["ok"])

        self.assertEqual(await redis.llen(area_key(KEY_QUEUE, "area-A")), 0)
        self.assertEqual(await redis.llen(area_key(KEY_QUEUE, "area-B")), 1)

    async def test_natural_end_notifies_sse_even_if_reading_queue_length_times_out(self) -> None:
        await self._assert_end_notification(queue_timeout=True)

    async def _assert_end_notification(self, *, queue_timeout: bool) -> None:
        import time
        from unittest.mock import Mock

        from infrastructure.music.handler import PLAY_MODE_LIST, MusicHandler
        from infrastructure.music.playback_engine import PlaybackEngine
        from infrastructure.redis.music_queue import QueueManager

        redis = await self._seed_player_redis("tok-end", "area-A")
        qa = QueueManager("area-A")
        qa.client = AsyncMock(return_value=redis)  # type: ignore[method-assign]

        music = MusicHandler.__new__(MusicHandler)
        music._playback_lock = asyncio.Lock()
        music._voice_lock = asyncio.Lock()
        music._playback_generation = 1
        music._stream_tasks = set()
        music._queue_cache = {"area-A": qa}
        music._active_area_cache = "area-A"
        music._background_area_cache = ("", 0.0)
        music._voice_channel_id = "vc-A"
        music._voice_channel_area = "area-A"
        music._voice_enter_time = time.time()
        music._play_start_time = time.time() - 5.0
        music._play_duration = 180.0
        music._state_listeners = []
        music._service_stop_event = asyncio.Event()
        music.voice = Mock(available=True, is_playing=True, playback_ended=asyncio.Event())
        music.voice.set_playing = Mock(side_effect=lambda v: setattr(music.voice, "is_playing", v))
        music.sender = Mock(playing_state=Mock(on_song_stopped=AsyncMock()), send_message=AsyncMock())
        music._leave_current_voice_channel = AsyncMock()
        music._release_web_link_if_needed = AsyncMock()
        music._create_task = lambda awaitable, *, name: asyncio.create_task(awaitable, name=name)
        music.playback = PlaybackEngine(music)
        self.addCleanup(music.playback.close_sync_hook)

        await qa.set_play_mode(PLAY_MODE_LIST)
        await music.playback.set_current_song(
            {"song_id": "10", "name": "末曲", "artists": "A", "duration_ms": 180000, "url": "https://a/10.mp3"},
            "area-A",
            qa,
        )
        # 模拟已开始播放完加载阶段
        assert music.playback._active_state is not None
        music.playback._active_state.loading = False

        runtime = self._make_runtime(redis)
        runtime.bind(music=music)
        app = web_player.create_web_app(runtime)

        events: asyncio.Queue[dict] = asyncio.Queue()
        disconnected = asyncio.Event()

        async def asgi_receive() -> MutableMapping[str, Any]:
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def asgi_send(message: MutableMapping[str, Any]) -> None:
            if message.get("type") == "http.response.body":
                body = message.get("body", b"").decode("utf-8", errors="replace")
                for line in body.splitlines():
                    if line.startswith("data: "):
                        await events.put(json.loads(line[len("data: ") :]))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/stream",
            "raw_path": b"/api/stream",
            "query_string": b"area=area-A",
            "headers": [(b"cookie", f"{WEB_TOKEN_COOKIE}=tok-end".encode("ascii"))],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
        }

        with (
            patch("infrastructure.music.handler._music_auto_play_enabled", return_value=False),
            runtime.subscribe_playback("area-B") as other_area_event,
        ):
            stream_task = asyncio.create_task(app(scope, asgi_receive, asgi_send))
            try:
                first_frame = await asyncio.wait_for(events.get(), timeout=3.0)
                self.assertTrue(first_frame["status"]["playing"])

                # 末曲自然结束：推流标志置假，跑一轮自动播放监控
                music.voice.set_playing(False)
                other_area_event.clear()
                if queue_timeout:
                    qa.get_queue_length = AsyncMock(side_effect=TimeoutError("LLEN timeout"))

                async def _one_tick(_ev, _timeout):
                    return True

                with patch.object(music.playback, "wait_next_check", side_effect=_one_tick):
                    await music.playback.auto_play_monitor(stop_event=asyncio.Event())

                stopped_frame = await asyncio.wait_for(events.get(), timeout=3.0)
                self.assertFalse(stopped_frame["status"]["playing"])
                self.assertFalse(other_area_event.is_set())
                music.sender.playing_state.on_song_stopped.assert_awaited()
            finally:
                disconnected.set()
                await asyncio.wait_for(stream_task, timeout=3.0)

    async def test_rotated_link_idle_release_and_zero_ttl_clearing(self) -> None:
        import time
        from typing import cast

        from infrastructure.music.handler import MusicHandler
        from infrastructure.redis.memory_fallback import _InMemoryRedis
        from infrastructure.redis.music_queue import QueueManager
        from interfaces.web import web_link_token

        redis = _InMemoryRedis()
        q = QueueManager("area-1")
        q.client = AsyncMock(return_value=redis)  # type: ignore[method-assign]
        handler = MusicHandler.__new__(MusicHandler)
        handler._playlist_idle_since = time.time() - 3600
        handler._web_link_released_due_to_idle = False
        handler._released_web_token = ""
        handler.playback = cast(Any, SimpleNamespace(is_playing=AsyncMock(return_value=False)))

        # 1) token_ttl_seconds 改为 0 后复用令牌，必须清除 Redis 中的旧 TTL
        await web_link_token.clear_token(redis_client=redis)
        tok1 = await web_link_token.ensure_token(redis_client=redis, ttl_seconds=60)
        self.assertIn(web_link_token.KEY_WEB_ACCESS_TOKEN, redis._expires_at)
        tok1_reused = await web_link_token.ensure_token(redis_client=redis, ttl_seconds=0)
        self.assertEqual(tok1_reused, tok1)
        self.assertNotIn(web_link_token.KEY_WEB_ACCESS_TOKEN, redis._expires_at)

        # 2) 队列已空闲超时，后台重置令牌后应以新令牌签发时间为起点，不立即回收
        with patch("infrastructure.music.handler.WEB_PLAYER_CONFIG", {"link_idle_release_seconds": 300}):
            await web_link_token.clear_token(redis_client=redis)
            tok2 = await web_link_token.ensure_token(redis_client=redis, ttl_seconds=0)
            await handler._release_web_link_if_needed(queue=q)
            self.assertEqual(await web_link_token.get_token(redis_client=redis), tok2)

            # 超过空闲阈值后应回收 tok2
            stale_ts = time.time() - 400
            await redis.set(web_link_token.KEY_WEB_LAST_ACCESS, str(stale_ts))
            web_link_token._memory_last_access = stale_ts
            await handler._release_web_link_if_needed(queue=q)
            self.assertEqual(await web_link_token.get_token(redis_client=redis), "")
            self.assertTrue(handler._web_link_released_due_to_idle)

            # 3) 已回收后再次后台重置签发 tok3：刚签发时保留，超时后照常回收（不因旧标记永久跳过）
            await web_link_token.clear_token(redis_client=redis)
            tok3 = await web_link_token.ensure_token(redis_client=redis, ttl_seconds=0)
            await handler._release_web_link_if_needed(queue=q)
            self.assertEqual(await web_link_token.get_token(redis_client=redis), tok3)

            await redis.set(web_link_token.KEY_WEB_LAST_ACCESS, str(stale_ts))
            web_link_token._memory_last_access = stale_ts
            await handler._release_web_link_if_needed(queue=q)
            self.assertEqual(await web_link_token.get_token(redis_client=redis), "")

    async def test_admin_player_link_includes_resolved_area_or_returns_warning(self) -> None:
        from infrastructure.redis.memory_fallback import _InMemoryRedis
        from interfaces.web import web_link_token, web_player
        from interfaces.web.admin import music as admin_music

        redis = _InMemoryRedis()
        await web_link_token.clear_token(redis_client=redis)
        runtime = self._make_runtime(redis)
        app = web_player.create_web_app(runtime)
        transport = httpx.ASGITransport(app=app)

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with (
                patch.object(web_player.cfg, "admin_enabled", return_value=True),
                patch.object(web_player, "is_admin_authorized", return_value=True),
                patch.object(admin_music, "_get_redis", AsyncMock(return_value=redis)),
                patch.object(
                    admin_music,
                    "_music_area_context",
                    AsyncMock(return_value={"area": "area-default", "source": "default_area"}),
                ),
            ):
                rot = await client.post("/admin/api/player/link/rotate", json={})
                self.assertEqual(rot.status_code, 200)
                rot_body = rot.json()
                self.assertEqual(rot_body["area"], "area-default")
                self.assertEqual(rot_body["warning"], "")
                self.assertIn("?area=area-default", rot_body["url"])

                # 用返回的相对路径打开播放器页面，状态接口应直接返回 200 而非 409
                page = await client.get(rot_body["path"])
                self.assertEqual(page.status_code, 200)
                self.assertIn('"area-default"', page.text)
                status = await client.get("/api/status?area=area-default")
                self.assertEqual(status.status_code, 200)

            # 无法解析域时应给出明确提示
            with (
                patch.object(web_player.cfg, "admin_enabled", return_value=True),
                patch.object(web_player, "is_admin_authorized", return_value=True),
                patch.object(admin_music, "_get_redis", AsyncMock(return_value=redis)),
                patch.object(
                    admin_music,
                    "_music_area_context",
                    AsyncMock(return_value={"area": "", "source": "none"}),
                ),
            ):
                link_res = await client.get("/admin/api/player/link")
                self.assertEqual(link_res.status_code, 200)
                link_body = link_res.json()
                self.assertEqual(link_body["area"], "")
                self.assertTrue(link_body["warning"])


if __name__ == "__main__":
    unittest.main()
