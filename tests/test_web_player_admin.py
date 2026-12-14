import base64
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from fastapi.testclient import TestClient
    _TESTCLIENT_ERROR = None
except Exception as exc:  # pragma: no cover - 依赖缺失时跳过
    TestClient = None
    _TESTCLIENT_ERROR = exc


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"

if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


from plugin_host.base import (  # noqa: E402
    PluginCommandCapabilities,
    PluginDescriptor,
    PluginMetadata,
)
from plugin_host.plugin_operation import PluginOperationResult  # noqa: E402


class _FakePlugins:
    def __init__(self):
        self._descriptors = [
            PluginDescriptor(
                metadata=PluginMetadata(name="alpha", description="alpha desc", version="1.0.0"),
                capabilities=PluginCommandCapabilities(
                    mention_prefixes=("alpha",),
                    slash_commands=("alpha",),
                    is_public_command=True,
                ),
                builtin=False,
            )
        ]

    def discover(self):
        return ["alpha"]

    def list_descriptors(self):
        return list(self._descriptors)

    def desired_plugin_names(self):
        return ["alpha", "beta"]

    def enabled_plugin_names(self):
        return ["alpha"]

    def get_last_results(self):
        return {}

    @property
    def state_path(self):
        return "data/plugin_runtime_state.json"


class _FakeNeteaseResponse:
    def __init__(self, payload, headers=None, cookies=None):
        self._payload = payload
        self.headers = headers or {}
        self.cookies = cookies or []
        self.set_cookie_headers: tuple[str, ...] = ()

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeRedisPipeline:
    """按 RedisPipeline 协议：入队是同步的，只有 execute 异步。"""

    def __init__(self, redis):
        self.redis = redis
        self.keys = []

    def get(self, key):
        self.keys.append(key)
        return self

    async def execute(self):
        return [await self.redis.get(key) for key in self.keys]


class _FakeRedis:
    """按 RedisDataStore 协议：读写异步，pipeline() 本身同步。"""

    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, *args, **kwargs):
        self.store[key] = value
        return True

    def seed(self, key, value):
        """同步播种，供用例准备初始状态用。"""
        self.store[key] = value
        return self

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            if self.store.pop(key, None) is not None:
                removed += 1
        return removed

    async def lrange(self, key, start, end):
        values = list(self.store.get(key, []))
        if end == -1:
            return values[start:]
        return values[start:end + 1]

    def pipeline(self, transaction=False):
        return _FakeRedisPipeline(self)


class WebPlayerAdminTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        if TestClient is None:
            self.skipTest(f"缺少 TestClient 依赖: {_TESTCLIENT_ERROR}")
        import web.player as web_player
        from web.runtime import WebRuntimeState

        self.module = web_player
        self.runtime = WebRuntimeState()
        self.runtime.bind(
            music=SimpleNamespace(),
            plugins=_FakePlugins(),
            plugin_host=SimpleNamespace(),
        )
        self.addAsyncCleanup(self.runtime.close)
        # 限流器与登录锁定是模块级单例，TestClient 的所有请求又共用 "testclient"
        # 这一个桶；不重置会让用例按执行顺序随机拿 429。
        import web.rate_limit as web_rate_limit

        web_rate_limit.reset_all()
        self.app = self.module.create_web_app(self.runtime)
        self.client = TestClient(self.app, client=("127.0.0.1", 50000))

    def test_plugins_api_requires_login(self) -> None:
        with patch.object(self.module.cfg, "admin_enabled", return_value=True):
            response = self.client.get("/admin/api/plugins")

        self.assertEqual(response.status_code, 401)

    def test_plugins_api_returns_inventory_when_logged_in(self) -> None:
        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
        ):
            response = self.client.get("/admin/api/plugins")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["enabled_plugins"], ["alpha"])
        self.assertEqual(data["desired_plugins"], ["alpha", "beta"])
        self.assertEqual(data["plugins"][0]["name"], "alpha")

    def test_plugin_load_rejects_invalid_name(self) -> None:
        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
        ):
            response = self.client.post("/admin/api/plugins/bad-name/load")

        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data["ok"])
        self.assertIn("插件名不合法", data["error"])

    def test_plugin_runtime_operations_are_awaited(self) -> None:
        import web.admin.plugins as plugin_routes

        host = SimpleNamespace()
        operations = (
            ("load", "/admin/api/plugins/alpha/load", "已加载 alpha"),
            ("unload", "/admin/api/plugins/alpha/unload", "已卸载 alpha"),
            ("reload_config", "/admin/api/plugins/alpha/reload-config", "配置已重载 alpha"),
        )

        for method_name, path, message in operations:
            with self.subTest(path=path):
                operation = AsyncMock(
                    return_value=PluginOperationResult.success(
                        message,
                        plugin_name="alpha",
                    )
                )
                runtime = SimpleNamespace(**{method_name: operation})
                with (
                    patch.object(self.module.cfg, "admin_enabled", return_value=True),
                    patch.object(self.module, "is_admin_authorized", return_value=True),
                    patch.object(plugin_routes, "_get_plugin_runtime", return_value=runtime),
                    patch.object(plugin_routes, "_get_plugin_host", return_value=host),
                ):
                    response = self.client.post(path)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"ok": True, "message": message})
                operation.assert_awaited_once_with("alpha", handler=host)

    def test_member_endpoint_returns_503_when_sender_missing(self) -> None:
        import web.admin.shared._runtime as runtime

        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch.object(runtime, "_get_sender", return_value=None),
        ):
            response = self.client.get("/admin/api/members/blocks")

        self.assertEqual(response.status_code, 503)
        data = response.json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "sender 未初始化")

    def test_legacy_player_page_pins_current_active_area_once(self) -> None:
        r = _FakeRedis()
        r.seed("music:web_access_token", "token-1")
        r.seed("music:web_active_area", "active-area")

        with patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)):
            response = self.client.get("/w/token-1")

        self.assertEqual(response.status_code, 200)
        # 不带 area 的旧链接在打开页面时解析并锁定当前活动域，避免 SSE 与控制请求错域
        self.assertIn('window.__OOPZ_AREA__="active-area"', response.text)

    def test_player_page_can_pin_area_when_query_says_so(self) -> None:
        r = _FakeRedis()
        r.seed("music:web_access_token", "token-1")
        r.seed("music:web_active_area", "old-area")

        with patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)):
            response = self.client.get("/w/token-1?area=area-2")

        self.assertEqual(response.status_code, 200)
        self.assertIn('window.__OOPZ_AREA__="area-2"', response.text)

    def test_player_cookie_is_not_secure_on_plain_http(self) -> None:
        r = _FakeRedis()
        r.seed("music:web_access_token", "token-1")

        with (
            patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)),
            patch.object(self.module.cfg, "cookie_secure", return_value=True),
        ):
            response = self.client.get("/w/token-1")

        self.assertEqual(response.status_code, 200)
        self.assertIn("web_token=token-1", response.headers["set-cookie"])
        self.assertNotIn("Secure", response.headers["set-cookie"])

    def test_player_cookie_stays_secure_behind_https_proxy(self) -> None:
        r = _FakeRedis()
        r.seed("music:web_access_token", "token-1")

        with (
            patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)),
            patch.object(self.module.cfg, "cookie_secure", return_value=True),
        ):
            response = self.client.get("/w/token-1", headers={"x-forwarded-proto": "https"})

        self.assertEqual(response.status_code, 200)
        self.assertIn("web_token=token-1", response.headers["set-cookie"])
        self.assertIn("Secure", response.headers["set-cookie"])

    def _admin_login(self, headers=None):
        """走真实的 /admin/api/login，用于断言后台 Cookie 的 Secure 属性。"""
        r = _FakeRedis()
        with (
            patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)),
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module.cfg, "admin_password", return_value="pw"),
            patch.object(self.module.cfg, "admin_cookie_secure", return_value=True),
        ):
            return self.client.post(
                "/admin/api/login",
                json={"password": "pw"},
                headers=headers or {},
            )

    def test_admin_cookie_is_not_secure_on_plain_http(self) -> None:
        # 回归：HTTP 部署下若照配置打 Secure，浏览器不回传 Cookie，
        # 表现为登录接口返回 200 但下一个请求就 401（登录后被踢回登录页的死循环）
        response = self._admin_login()

        self.assertEqual(response.status_code, 200)
        self.assertIn(f"{self.module.cfg.admin_cookie_name()}=", response.headers["set-cookie"])
        self.assertNotIn("Secure", response.headers["set-cookie"])

    def test_admin_cookie_stays_secure_behind_https_proxy(self) -> None:
        response = self._admin_login(headers={"x-forwarded-proto": "https"})

        self.assertEqual(response.status_code, 200)
        self.assertIn("Secure", response.headers["set-cookie"])

    def _health(self, *, as_admin: bool):
        r = _FakeRedis()
        with (
            patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)),
            patch.object(self.module, "is_admin_authorized", return_value=as_admin),
        ):
            return self.client.get("/health")

    def test_health_is_redacted_for_anonymous_callers(self) -> None:
        body = self._health(as_admin=False).json()

        # 明细里含 Redis/DB/网易云登录态与原始异常文本，不能对匿名调用者暴露
        self.assertEqual(set(body), {"status"})
        self.assertIn(body["status"], {"healthy", "degraded"})

    def test_health_returns_detail_for_logged_in_admin(self) -> None:
        body = self._health(as_admin=True).json()

        self.assertIn("checks", body)
        self.assertIn("uptime_seconds", body)

    def test_health_status_code_is_unaffected_by_redaction(self) -> None:
        # Docker healthcheck 用 urlopen 只看状态码，脱敏不能改变它
        self.assertEqual(
            self._health(as_admin=False).status_code,
            self._health(as_admin=True).status_code,
        )

    def _admin_login_with_password(self, password: str):
        r = _FakeRedis()
        with (
            patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)),
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module.cfg, "admin_password", return_value="pw"),
            patch.object(self.module.cfg, "admin_login_max_failures", return_value=3),
            patch.object(self.module.cfg, "admin_login_lock_seconds", return_value=300),
        ):
            return self.client.post("/admin/api/login", json={"password": password})

    def test_repeated_login_failures_lock_the_source_out(self) -> None:
        for _ in range(3):
            self.assertEqual(self._admin_login_with_password("wrong").status_code, 401)

        # 锁定后即使密码正确也不放行
        locked = self._admin_login_with_password("pw")
        self.assertEqual(locked.status_code, 429)
        self.assertIn("Retry-After", locked.headers)

    def test_successful_login_clears_failure_counter(self) -> None:
        self.assertEqual(self._admin_login_with_password("wrong").status_code, 401)
        self.assertEqual(self._admin_login_with_password("pw").status_code, 200)

        # 计数已清零，再错两次不应触发锁定（阈值为 3）
        for _ in range(2):
            self.assertEqual(self._admin_login_with_password("wrong").status_code, 401)
        self.assertEqual(self._admin_login_with_password("pw").status_code, 200)

    def test_non_ascii_password_does_not_crash(self) -> None:
        # secrets.compare_digest 对含非 ASCII 的 str 会抛 TypeError（500）
        r = _FakeRedis()
        with (
            patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)),
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module.cfg, "admin_password", return_value="密码123"),
        ):
            wrong = self.client.post("/admin/api/login", json={"password": "别的"})
            right = self.client.post("/admin/api/login", json={"password": "密码123"})

        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(right.status_code, 200)

    def test_status_without_area_follows_active_area(self) -> None:
        r = _FakeRedis()
        r.seed("music:web_access_token", "token-1")
        r.seed("music:web_active_area", "area-2")
        r.seed(
            self.module._area_key(self.module.KEY_CURRENT, "area-2"),
            json.dumps({"name": "稻香", "duration_ms": 222000}, ensure_ascii=False),
        )

        self.client.cookies.set("web_token", "token-1")
        with patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)):
            response = self.client.get("/api/status")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["playing"])
        self.assertEqual(data["name"], "稻香")

    def test_status_and_queue_keep_song_platform(self) -> None:
        r = _FakeRedis()
        r.seed("music:web_access_token", "token-1")
        r.seed("music:web_active_area", "area-2")
        r.seed(
            self.module._area_key(self.module.KEY_CURRENT, "area-2"),
            json.dumps(
                {"song_id": "BV1test", "name": "晴天", "platform": "bilibili"},
                ensure_ascii=False,
            ),
        )
        r.seed(
            self.module._area_key(self.module.KEY_QUEUE, "area-2"),
            [
                json.dumps(
                    {"song_id": "2", "name": "稻香", "platform": "qq"},
                    ensure_ascii=False,
                )
            ],
        )

        self.client.cookies.set("web_token", "token-1")
        with patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)):
            status = self.client.get("/api/status")
            queue = self.client.get("/api/queue")

        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["platform"], "bilibili")
        self.assertEqual(queue.status_code, 200)
        self.assertEqual(queue.json()["queue"][0]["platform"], "qq")

    def test_status_and_queue_return_503_when_redis_read_fails(self) -> None:
        r = _FakeRedis().seed("music:web_access_token", "token-1").seed("music:web_active_area", "AREA1")
        self.client.cookies.set("web_token", "token-1")

        with (
            patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)),
            patch("web.player._build_status_payload", AsyncMock(side_effect=TimeoutError("redis timeout"))),
            patch("web.player._build_queue_payload", AsyncMock(side_effect=TimeoutError("redis timeout"))),
        ):
            status = self.client.get("/api/status")
            queue = self.client.get("/api/queue")

        self.assertEqual(status.status_code, 503)
        self.assertIn("redis timeout", status.json()["error"])
        self.assertEqual(queue.status_code, 503)
        self.assertIn("redis timeout", queue.json()["error"])

    def test_search_returns_503_on_netease_timeout_and_200_on_empty_results(self) -> None:
        from music.netease import NeteaseCloud

        r = _FakeRedis().seed("music:web_access_token", "token-1")
        self.client.cookies.set("web_token", "token-1")
        nc = NeteaseCloud()
        nc.base_url = "http://127.0.0.1:3000"

        with (
            patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)),
            patch.object(self.runtime, "resolve_platform", return_value=nc),
            patch.object(nc._http, "request_json", AsyncMock(side_effect=TimeoutError("cloudsearch timeout"))),
        ):
            failed = self.client.get("/api/search?keyword=test")
        self.assertEqual(failed.status_code, 503)
        self.assertIn("cloudsearch timeout", failed.json()["error"])

        with (
            patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)),
            patch.object(self.runtime, "resolve_platform", return_value=nc),
            patch.object(nc._http, "request_json", AsyncMock(return_value={"code": 200, "result": {"songs": []}})),
        ):
            empty = self.client.get("/api/search?keyword=nothing")
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json()["results"], [])

    def test_admin_netease_search_keeps_total_and_page_offset(self) -> None:
        from music.netease import NeteaseCloud

        client = NeteaseCloud(base_url="http://127.0.0.1:3000", cookie="")
        page = {
            "code": 200,
            "result": {"songCount": 11, "songs": [{"id": 42, "name": "歌名", "ar": [{"name": "歌手"}]}]},
        }
        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch.object(self.runtime, "get_netease", return_value=client),
            patch.object(client._http, "request_json", return_value=page) as request,
        ):
            response = self.client.get("/admin/api/search", params={"keyword": "歌名", "page": 2, "page_size": 10})
        data = response.json()
        self.assertTrue(data["ok"], data)
        self.assertEqual((data["total"], data["pages"], data["page"]), (11, 2, 2))
        self.assertEqual(data["results"][0]["artists"], "歌手")
        request.assert_awaited_once()
        call = request.await_args
        assert call is not None
        self.assertEqual(call.args, ("GET", client.base_url + "/cloudsearch"))
        self.assertEqual(call.kwargs["params"], {"keywords": "歌名", "limit": 10, "offset": 10, "type": 1})

    def test_admin_statistics_keeps_global_leader_plays_on_second_page(self) -> None:
        from web.admin import music as admin_music_mod

        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch.object(
                admin_music_mod,
                "_top_songs_from_play_history",
                AsyncMock(return_value=([{"song_name": "第13名", "play_count": 1}], 13)),
            ),
            patch.object(admin_music_mod, "_top_song_leader_plays", AsyncMock(return_value=42)),
            patch.object(admin_music_mod.Statistics, "get_today", AsyncMock(return_value={})),
            patch.object(admin_music_mod.Statistics, "get_summary", AsyncMock(return_value={})),
            patch.object(admin_music_mod.Statistics, "get_recent", AsyncMock(return_value=[])),
            patch.object(admin_music_mod.SongCache, "get_recent_songs", AsyncMock(return_value=[])),
        ):
            resp = self.client.get("/admin/api/statistics?days=7&top_page=2&top_page_size=12")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["top_page"], 2)
        self.assertEqual(body["top_songs"][0]["play_count"], 1)
        self.assertEqual(body["top_leader_plays"], 42)

    def test_player_page_protects_cover_requests_and_uses_song_platform(self) -> None:
        r = _FakeRedis().seed("music:web_access_token", "token-1")

        with patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)):
            response = self.client.get("/w/token-1")

        self.assertEqual(response.status_code, 200)
        self.assertIn('<meta name="referrer" content="no-referrer">', response.text)
        self.assertIn('id="player-root"', response.text)
        self.assertIn("/player-assets/bundle/player-app.css", response.text)
        self.assertIn("/player-assets/bundle/player-app.js", response.text)
        self.assertNotIn("__PLAYER_ASSET_VERSION__", response.text)

        js_resp = self.client.get("/player-assets/bundle/player-app.js")
        css_resp = self.client.get("/player-assets/bundle/player-app.css")
        self.assertEqual(js_resp.status_code, 200)
        self.assertEqual(css_resp.status_code, 200)

        api_src = (REPO_ROOT / "ui" / "src" / "player" / "lib" / "playerApi.ts").read_text(encoding="utf-8")
        app_src = (REPO_ROOT / "ui" / "src" / "player" / "PlayerApp.tsx").read_text(encoding="utf-8")
        self.assertIn('id: "stop"', api_src)
        self.assertIn('label: "停止播放"', api_src)
        self.assertIn("platform: normalizePlatform(platform)", api_src)
        self.assertIn('sendControl({ action: "mode", value: next.id })', app_src)
        self.assertIn("fetchPlayerLyric(d.id", app_src)

    async def test_public_playback_endpoints_return_exact_409_without_area(self) -> None:
        from storage.memory_fallback import _InMemoryRedis

        r = _InMemoryRedis()
        await r.set("music:web_access_token", "token-1")
        self.client.cookies.set("web_token", "token-1")
        requests = (
            ("get", "/api/status", None),
            ("get", "/api/queue", None),
            ("get", "/api/debug", None),
            ("post", "/api/add", {"id": "1"}),
            ("post", "/api/control", {"action": "next"}),
            ("post", "/api/queue/action", {"action": "remove", "index": 0}),
        )

        with patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)):
            for method, url, body in requests:
                with self.subTest(url=url):
                    call = getattr(self.client, method)
                    response = call(url, json=body) if body is not None else call(url)
                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(
                        response.json(),
                        {
                            "ok": False,
                            "code": "playback_area_unavailable",
                            "error": "当前没有可用的播放域",
                        },
                    )

        for global_key in (
            self.module.KEY_QUEUE,
            self.module.KEY_CURRENT,
            self.module.KEY_PLAY_STATE,
            self.module.KEY_PLAY_MODE,
        ):
            self.assertNotIn(global_key, await r.keys())

    def test_admin_playback_endpoints_return_exact_409_without_area(self) -> None:
        import web.admin.shared._area as area_module
        from storage.memory_fallback import _InMemoryRedis

        r = _InMemoryRedis()
        requests = (
            ("post", "/admin/api/control", {"action": "next"}),
            ("post", "/admin/api/queue/clear", None),
            ("get", "/admin/api/queue", None),
            ("post", "/admin/api/queue/action", {"action": "remove", "index": 0}),
            ("post", "/admin/api/add", {"id": "1"}),
        )
        with (
            patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)),
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch.object(area_module.cfg, "OOPZ_CONFIG", {"default_area": ""}),
            patch.object(area_module, "get_active_area", return_value=""),
            patch.object(area_module, "_resolve_area", return_value=""),
        ):
            for method, url, body in requests:
                with self.subTest(url=url):
                    call = getattr(self.client, method)
                    response = call(url, json=body) if body is not None else call(url)
                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(
                        response.json(),
                        {
                            "ok": False,
                            "code": "playback_area_unavailable",
                            "error": "当前没有可用的播放域",
                        },
                    )

    def test_global_volume_does_not_bind_to_active_area(self) -> None:
        r = _FakeRedis()
        r.seed("music:web_access_token", "token-1")
        r.seed("music:web_active_area", "area-2")

        async def fake_control(action, body, redis_client, area=""):
            return {"ok": True, "area": area, "action": action}

        with (
            patch.object(self.runtime, "get_redis", AsyncMock(return_value=r)),
            patch.object(self.runtime, "execute_control_action", side_effect=fake_control),
        ):
            self.client.cookies.set("web_token", "token-1")
            response = self.client.post("/api/control", json={"action": "volume", "volume": 50})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["area"], "")

    def test_config_update_writes_settings_json(self) -> None:
        import yaml

        import web.config as cfg

        baseline = copy.deepcopy(cfg.WEB_PLAYER_CONFIG)
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "settings.yaml"
            config_path.write_text(
                yaml.safe_dump({"web_player": {"url": "", "host": "0.0.0.0"}}, allow_unicode=True),
                encoding="utf-8",
            )
            try:
                with (
                    patch.object(self.module.cfg, "admin_enabled", return_value=True),
                    patch.object(self.module, "is_admin_authorized", return_value=True),
                    patch.object(cfg, "CONFIG_FILE_PATH", str(config_path)),
                ):
                    response = self.client.post(
                        "/admin/api/config",
                        json={
                            "updates": {"web_player": {"url": "https://example.test"}},
                            "persist": True,
                        },
                    )

                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertTrue(data["ok"])
                self.assertTrue(data["persisted"])
                self.assertEqual(data["config_source"], "config/settings.yaml")
                saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["web_player"]["url"], "https://example.test")
            finally:
                cfg.WEB_PLAYER_CONFIG.clear()
                cfg.WEB_PLAYER_CONFIG.update(copy.deepcopy(baseline))

    def test_failed_area_config_save_and_delete_leave_registry_and_file_intact(self) -> None:
        from core.area_config import AreaConfigRegistry
        from web.admin import area_configs as routes

        registry = AreaConfigRegistry()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(routes.cfg.settings_store.AREA_CONFIGS),
            patch.object(routes, "get_area_registry", return_value=registry),
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
        ):
            path = Path(directory) / "settings.yaml"
            url = "/admin/api/area-configs/test-A"
            with patch.object(routes.cfg, "CONFIG_FILE_PATH", str(path)):
                self.assertTrue(self.client.post(url, json={"name": "原域"}).json()["ok"])
                original = path.read_bytes()
                with patch.object(routes.cfg, "write_area_overrides", side_effect=OSError("只读")):
                    self.assertEqual(self.client.post(url, json={"name": "修改"}).status_code, 500)
                    self.assertEqual(self.client.delete(url).status_code, 500)
                self.assertEqual(self.client.get(url).json()["config"]["name"], "原域")
                self.assertEqual(path.read_bytes(), original)
                self.assertTrue(self.client.delete(url).json()["removed"])
                self.assertFalse(registry.is_configured("test-A"))

    def test_config_update_syncs_announcement_style_to_runtime_and_sdk(self) -> None:
        import yaml

        import web.config as cfg
        from oopz.sender_gateway import SenderGateway

        baseline = copy.deepcopy(cfg.OOPZ_CONFIG)
        fake_bot_config = SimpleNamespace(use_announcement_style=True)
        fake_sender = SimpleNamespace(bot=SimpleNamespace(config=fake_bot_config))
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "settings.yaml"
            config_path.write_text(
                yaml.safe_dump({"oopz": {"use_announcement_style": True}}, allow_unicode=True),
                encoding="utf-8",
            )
            try:
                cfg.OOPZ_CONFIG["use_announcement_style"] = True
                with (
                    patch.object(self.module.cfg, "admin_enabled", return_value=True),
                    patch.object(self.module, "is_admin_authorized", return_value=True),
                    patch.object(cfg, "CONFIG_FILE_PATH", str(config_path)),
                    patch("web.admin.config._get_sender", return_value=fake_sender),
                ):
                    response = self.client.post(
                        "/admin/api/config",
                        json={
                            "updates": {"oopz": {"use_announcement_style": False}},
                            "persist": True,
                        },
                    )

                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertTrue(data["ok"])
                self.assertFalse(cfg.OOPZ_CONFIG["use_announcement_style"])
                self.assertFalse(fake_bot_config.use_announcement_style)
                saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
                self.assertIs(saved["oopz"]["use_announcement_style"], False)
                self.assertEqual(SenderGateway._style_tags("area-unconfigured", None), [])
            finally:
                cfg.OOPZ_CONFIG.clear()
                cfg.OOPZ_CONFIG.update(copy.deepcopy(baseline))

    def test_oopz_login_payload_falls_back_to_config_account(self) -> None:
        import web.config as cfg
        from web.admin.config import _parse_oopz_login_payload

        with patch.object(
            cfg,
            "OOPZ_CONFIG",
            {"login_phone": "13800138000", "login_password": "plain-password"},
        ):
            phone, password, timeout = _parse_oopz_login_payload({})

        self.assertEqual(phone, "13800138000")
        self.assertEqual(password, "plain-password")
        self.assertEqual(timeout, 90.0)

    def test_netease_qr_login_renders_image_from_ncm_server_url(self) -> None:
        calls = []

        async def fake_get(base_url, path, params=None, **_kwargs):
            calls.append((base_url, path, params or {}))
            if path == "/login/qr/key":
                payload = {"code": 200, "unikey": "qr-key"}
                return payload, _FakeNeteaseResponse(payload)
            if path == "/login/qr/create":
                self.assertEqual((params or {}).get("key"), "qr-key")
                payload = {
                    "code": 200,
                    "data": {
                        "qrimg": "",
                        "qrurl": "orpheus://qr",
                    },
                }
                return payload, _FakeNeteaseResponse(payload)
            raise AssertionError(f"unexpected path: {path}")

        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch("web.admin.config._netease_api_get", side_effect=fake_get),
        ):
            response = self.client.post(
                "/admin/api/netease/login/qr",
                json={"base_url": "http://localhost:3000/"},
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["key"], "qr-key")
        self.assertEqual(data["qrurl"], "orpheus://qr")
        content_type, encoded = data["qrimg"].split(",", 1)
        self.assertEqual(content_type, "data:image/png;base64")
        self.assertTrue(base64.b64decode(encoded).startswith(b"\x89PNG"))
        self.assertEqual(calls[0][:2], ("http://localhost:3000", "/login/qr/key"))
        self.assertEqual(calls[1][:2], ("http://localhost:3000", "/login/qr/create"))

    def test_netease_qr_check_returns_cookie_and_profile_on_success(self) -> None:
        async def fake_get(base_url, path, params=None, **_kwargs):
            self.assertEqual(base_url, "http://localhost:3000")
            self.assertEqual(path, "/login/qr/check")
            self.assertEqual((params or {}).get("key"), "qr-key")
            payload = {"code": 803, "message": "授权登录成功"}
            response = _FakeNeteaseResponse(payload)
            response.set_cookie_headers = ("MUSIC_U=abc; Path=/; HttpOnly", "__csrf=def; Path=/")
            return payload, response

        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch("web.admin.config._netease_api_get", side_effect=fake_get),
            patch("web.admin.config._netease_account_status", return_value={
                "ok": True,
                "logged_in": True,
                "profile": {"user_id": "12345", "nickname": "测试账号"},
            }),
        ):
            response = self.client.post(
                "/admin/api/netease/login/qr/check",
                json={"base_url": "http://localhost:3000", "key": "qr-key"},
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["cookie"], "MUSIC_U=abc; __csrf=def")
        self.assertEqual(data["profile"]["user_id"], "12345")
        self.assertEqual(data["profile"]["nickname"], "测试账号")

    def test_netease_account_endpoint_returns_current_profile(self) -> None:
        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch("web.admin.config.cfg.NETEASE_CLOUD", {"base_url": "http://localhost:3000", "cookie": "MUSIC_U=abc"}),
            patch("music.netease.NeteaseCloud._request", return_value={
                "code": 200,
                "profile": {"userId": 67890, "nickname": "已保存账号"},
            }),
        ):
            response = self.client.get("/admin/api/netease/account")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["logged_in"])
        self.assertEqual(data["profile"]["user_id"], "67890")
        self.assertEqual(data["profile"]["nickname"], "已保存账号")

    def test_bilibili_qr_login_returns_qr_image_when_logged_in(self) -> None:
        async def fake_get(path, params=None):
            self.assertEqual(path, "/x/passport-login/web/qrcode/generate")
            payload = {
                "code": 0,
                "data": {
                    "qrcode_key": "bili-key",
                    "url": "https://passport.bilibili.com/h5-app/passport/login/scan?qrcode_key=bili-key",
                },
            }
            return payload, _FakeNeteaseResponse(payload)

        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch("web.admin.config._bilibili_api_get", side_effect=fake_get),
            patch("web.admin.config._make_qr_data_uri", return_value="data:image/png;base64,bili"),
        ):
            response = self.client.post("/admin/api/bilibili/login/qr", json={})

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["key"], "bili-key")
        self.assertEqual(data["qrimg"], "data:image/png;base64,bili")

    def test_bilibili_qr_check_returns_cookie_and_profile_on_success(self) -> None:
        async def fake_get(path, params=None):
            self.assertEqual(path, "/x/passport-login/web/qrcode/poll")
            self.assertEqual((params or {}).get("qrcode_key"), "bili-key")
            payload = {
                "code": 0,
                "data": {
                    "code": 0,
                    "message": "扫描登录成功",
                    "url": (
                        "https://passport.bilibili.com/crossDomain?"
                        "DedeUserID=100&DedeUserID__ckMd5=md5&SESSDATA=sess&"
                        "bili_jct=csrf&sid=abc"
                    ),
                },
            }
            return payload, _FakeNeteaseResponse(payload)

        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch("web.admin.config._bilibili_api_get", side_effect=fake_get),
            patch("web.admin.config._bilibili_account_status", return_value={
                "ok": True,
                "logged_in": True,
                "profile": {"user_id": "100", "nickname": "B站测试账号"},
            }),
        ):
            response = self.client.post(
                "/admin/api/bilibili/login/qr/check",
                json={"key": "bili-key"},
            )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "success")
        self.assertEqual(
            data["cookie"],
            "SESSDATA=sess; bili_jct=csrf; DedeUserID=100; DedeUserID__ckMd5=md5; sid=abc",
        )
        self.assertEqual(data["profile"]["user_id"], "100")
        self.assertEqual(data["profile"]["nickname"], "B站测试账号")

    def test_bilibili_account_endpoint_returns_current_profile(self) -> None:
        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch("web.admin.config.cfg.BILIBILI_MUSIC_CONFIG", {"enabled": True, "cookie": "SESSDATA=sess"}),
            patch("web.admin.config._bilibili_account_status", return_value={
                "ok": True,
                "logged_in": True,
                "profile": {"user_id": "24680", "nickname": "已保存B站账号"},
            }),
        ):
            response = self.client.get("/admin/api/bilibili/account")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["logged_in"])
        self.assertEqual(data["profile"]["user_id"], "24680")
        self.assertEqual(data["profile"]["nickname"], "已保存B站账号")

    def test_admin_html_pages_reference_shared_shell_assets(self) -> None:
        paths = [
            "/admin",
            "/admin/music",
            "/admin/config",
            "/admin/areas",
            "/admin/articles",
            "/admin/plugins",
            "/admin/stats",
            "/admin/system",
        ]

        with patch.object(self.module.cfg, "admin_enabled", return_value=True):
            for path in paths:
                with self.subTest(path=path):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn('/admin-assets/bundle/admin-app.css', response.text)
                    self.assertIn('/admin-assets/bundle/admin-app.js', response.text)
                    self.assertIn('id="admin-root"', response.text)
                    self.assertIn('id="pluginNavigation"', response.text)

    def test_setup_page_and_diagnostics_api_are_removed(self) -> None:
        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
        ):
            for path in ("/admin/setup", "/admin/api/setup/diagnostics"):
                with self.subTest(path=path):
                    self.assertEqual(self.client.get(path).status_code, 404)

    def test_admin_logs_filters_noise_by_default(self) -> None:
        from web.admin.shared._snapshots import _tail_file

        sample = "\n".join([
            "2026-11-24 05:18:59 [aiosqlite] DEBUG: executing functools.partial(...)",
            "2026-11-24 05:18:59 [urllib3.connectionpool] DEBUG: Starting new HTTP connection",
            "2026-11-24 05:18:59 [httpx] INFO: HTTP Request: GET http://testserver/admin",
            "2026-11-24 05:19:00 [Music] INFO: 开始播放 晴天",
            "2026-11-24 05:19:01 [WebPlayerAdmin] WARNING: 后台登录密码错误",
            "2026-11-24 05:19:02 [Bot] ERROR: 推送失败",
            "Traceback (most recent call last):",
            "  RuntimeError: boom",
        ])
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "oopz_bot.log"
            log_path.write_text(sample, encoding="utf-8")

            important = _tail_file(str(log_path), lines=50, level="important")
            self.assertEqual(
                important,
                [
                    "2026-11-24 05:19:00 [Music] INFO: 开始播放 晴天",
                    "2026-11-24 05:19:01 [WebPlayerAdmin] WARNING: 后台登录密码错误",
                    "2026-11-24 05:19:02 [Bot] ERROR: 推送失败",
                    "Traceback (most recent call last):",
                    "  RuntimeError: boom",
                ],
            )

            warn_only = _tail_file(str(log_path), lines=50, level="warn")
            self.assertEqual(len(warn_only), 4)
            self.assertTrue(warn_only[0].startswith("2026-11-24 05:19:01 [WebPlayerAdmin] WARNING:"))

            raw_all = _tail_file(str(log_path), lines=50, level="all")
            self.assertEqual(len(raw_all), 8)

    def test_members_endpoint_caches_area_meta_and_local_keyword_search(self) -> None:
        from web.admin import members as members_mod

        members = [
            SimpleNamespace(uid="u1", online=1, role=10, role_sort=1, playing_state="", display_type=0),
            SimpleNamespace(uid="u2", online=0, role=10, role_sort=1, playing_state="", display_type=0),
        ]
        fake_area_info = SimpleNamespace(
            home_page_channel_id="ch-1",
            role_list=[SimpleNamespace(role_id=10, name="域主", sort=100, type=1)],
        )
        fake_persons = [
            SimpleNamespace(uid="u1", name="Nami", avatar="", pid="1001"),
            SimpleNamespace(uid="u2", name="Bot", avatar="", pid="1002"),
        ]
        get_all_members = AsyncMock(return_value=members)
        get_area_info = AsyncMock(return_value=fake_area_info)
        get_person_infos_batch = AsyncMock(return_value=fake_persons)
        fake_sender = SimpleNamespace(
            bot=SimpleNamespace(
                areas=SimpleNamespace(get_all_area_members=get_all_members, get_area_info=get_area_info),
                person=SimpleNamespace(get_person_infos_batch=get_person_infos_batch),
            ),
        )

        members_mod._area_meta_cache.invalidate()
        members_mod._members_resp_cache.invalidate()
        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch.object(members_mod, "_get_sender", return_value=fake_sender),
            patch.object(members_mod, "get_resolver", return_value=SimpleNamespace(user_cached=lambda *_a, **_kw: "")),
        ):
            r1 = self.client.get("/admin/api/members?area=area-fast&offset=0&limit=20")
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.json()["members"][0]["roleName"], "域主")
            self.assertEqual(get_all_members.await_count, 1)
            self.assertEqual(get_area_info.await_count, 1)

            # 关键词搜索直接命中完整单域缓存，不再回源
            r2 = self.client.get("/admin/api/members?area=area-fast&offset=0&limit=20&keyword=nami")
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(len(r2.json()["members"]), 1)
            self.assertEqual(r2.json()["members"][0]["uid"], "u1")
            self.assertEqual(get_all_members.await_count, 1)
            self.assertEqual(get_person_infos_batch.await_count, 1)
            self.assertEqual(get_area_info.await_count, 1)

            # 强制刷新时角色元数据仍命中 _area_meta_cache，无需重复拉 /area/v3/info
            r3 = self.client.get("/admin/api/members?area=area-fast&offset=0&limit=20&refresh=1")
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(get_all_members.await_count, 2)
            self.assertEqual(get_area_info.await_count, 1)

    def test_members_list_sorts_online_first_across_all_and_single_area(self) -> None:
        from unittest.mock import AsyncMock

        from web.admin import members as members_mod

        area_a_page = SimpleNamespace(
            members=[
                SimpleNamespace(uid="u_off_hi", online=0, role=1, role_sort=10, playing_state="", display_type=""),
                SimpleNamespace(uid="u_on_a", online=1, role=0, role_sort=0, playing_state="", display_type=""),
            ],
            total_count=2,
            role_count=[],
        )
        area_b_page = SimpleNamespace(
            members=[
                SimpleNamespace(uid="u_on_b_play", online=1, role=0, role_sort=0, playing_state="绝区零", display_type="GAME"),
                SimpleNamespace(uid="u_off_lo", online=0, role=0, role_sort=0, playing_state="", display_type=""),
            ],
            total_count=2,
            role_count=[],
        )

        async def _fake_get_all_members(area: str, **_kwargs):
            return area_a_page.members if area == "a1" else area_b_page.members

        fake_persons = [
            SimpleNamespace(uid="u_off_hi", name="OfflineHigh", avatar="", pid="1"),
            SimpleNamespace(uid="u_on_a", name="OnlineA", avatar="", pid="2"),
            SimpleNamespace(uid="u_on_b_play", name="OnlineBPlay", avatar="", pid="3"),
            SimpleNamespace(uid="u_off_lo", name="OfflineLow", avatar="", pid="4"),
        ]
        fake_sender = SimpleNamespace(
            bot=SimpleNamespace(
                areas=SimpleNamespace(
                    get_joined_areas=AsyncMock(return_value=[
                        SimpleNamespace(area_id="a1", name="域A", code="", avatar=""),
                        SimpleNamespace(area_id="a2", name="域B", code="", avatar=""),
                    ]),
                    get_all_area_members=AsyncMock(side_effect=_fake_get_all_members),
                    get_area_info=AsyncMock(return_value=SimpleNamespace(home_page_channel_id="", role_list=[])),
                ),
                person=SimpleNamespace(get_person_infos_batch=AsyncMock(return_value=fake_persons)),
            ),
        )

        members_mod._areas_cache.invalidate()
        members_mod._area_meta_cache.invalidate()
        members_mod._members_resp_cache.invalidate()
        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch.object(members_mod, "_get_sender", return_value=fake_sender),
            patch.object(members_mod, "get_resolver", return_value=SimpleNamespace(user_cached=lambda *_a, **_kw: "")),
        ):
            r_all = self.client.get("/admin/api/members?area=__all__&offset=0&limit=50&refresh=1")
            self.assertEqual(r_all.status_code, 200)
            uids_all = [m["uid"] for m in r_all.json()["members"]]
            self.assertEqual(uids_all, ["u_on_b_play", "u_on_a", "u_off_hi", "u_off_lo"])

            r_single = self.client.get("/admin/api/members?area=a1&offset=0&limit=20&refresh=1")
            self.assertEqual(r_single.status_code, 200)
            uids_single = [m["uid"] for m in r_single.json()["members"]]
            self.assertEqual(uids_single, ["u_on_a", "u_off_hi"])

    def test_single_area_sorts_before_pagination_and_reuses_roster(self) -> None:
        from web.admin import members as members_mod

        members = [
            SimpleNamespace(uid=f"user{i}", online=int(i == 20), role=0, role_sort=0, playing_state="", display_type="")
            for i in range(21)
        ]
        roster = AsyncMock(return_value=members)
        profiles = AsyncMock(return_value=[])
        sender = SimpleNamespace(bot=SimpleNamespace(
            areas=SimpleNamespace(get_all_area_members=roster),
            person=SimpleNamespace(get_person_infos_batch=profiles),
        ))
        members_mod._members_resp_cache.invalidate()
        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch.object(members_mod, "_get_sender", return_value=sender),
            patch.object(members_mod, "_area_role_names", new_callable=AsyncMock, return_value={}),
            patch.object(members_mod, "get_resolver", return_value=SimpleNamespace(user_cached=lambda *_a, **_kw: "")),
        ):
            url = "/admin/api/members?area=paged-area&limit=20"
            first = self.client.get(url).json()
            self.assertEqual(first["total"], 21)
            self.assertEqual(first["online"], 1)
            self.assertEqual(first["members"][0]["uid"], "user20")
            self.assertEqual(len(profiles.await_args_list[0].args[0]), 20)
            second = self.client.get(url + "&offset=20").json()
            self.assertEqual(len(second["members"]), 1)
            profiles.assert_awaited_with(["user19"])
            self.assertEqual({m["uid"] for m in first["members"] + second["members"]}, {m.uid for m in members})
            found = self.client.get(url + "&keyword=user19").json()
            self.assertEqual([m["uid"] for m in found["members"]], ["user19"])
            roster.assert_awaited_once()
            self.assertEqual(profiles.await_count, 2)

    def test_custom_admin_path_hides_default_admin_and_serves_custom_prefix(self) -> None:
        cfg_mod = self.module.cfg
        old_path = cfg_mod.WEB_PLAYER_CONFIG.get("admin_path", "/admin")
        old_enabled = cfg_mod.WEB_PLAYER_CONFIG.get("admin_enabled", False)
        old_pwd = cfg_mod.WEB_PLAYER_CONFIG.get("admin_password", "")
        try:
            cfg_mod.WEB_PLAYER_CONFIG["admin_enabled"] = True
            cfg_mod.WEB_PLAYER_CONFIG["admin_password"] = "secret-pass"
            cfg_mod.WEB_PLAYER_CONFIG["admin_path"] = "/ops-9f3k"

            # 默认 /admin 与后台 bundle 全部返回 404
            for blocked in (
                "/admin",
                "/admin/",
                "/admin/config",
                "/admin/api/me",
                "/admin-assets/bundle/admin-app.js",
                "/admin-assets/admin-shell-template.html",
            ):
                resp = self.client.get(blocked, follow_redirects=False)
                self.assertEqual(resp.status_code, 404, blocked)

            resp_login_blocked = self.client.post(
                "/admin/api/login",
                json={"password": "secret-pass"},
            )
            self.assertEqual(resp_login_blocked.status_code, 404)

            # 屏幕共享页面依赖的 admin-shell.css 保持可访问
            shell_css = self.client.get("/admin-assets/admin-shell.css")
            self.assertEqual(shell_css.status_code, 200)

            # 自定义路径页面与静态资源可正常访问，且尾斜杠不泄露 307 -> /admin
            page = self.client.get("/ops-9f3k", follow_redirects=False)
            self.assertEqual(page.status_code, 200)
            self.assertIn('data-admin-base="/ops-9f3k"', page.text)
            self.assertIn('/ops-9f3k/_assets/bundle/admin-app.js', page.text)

            page_slash = self.client.get("/ops-9f3k/", follow_redirects=False)
            self.assertEqual(page_slash.status_code, 200)

            sub_slash = self.client.get("/ops-9f3k/config/", follow_redirects=False)
            self.assertEqual(sub_slash.status_code, 200)

            bundle = self.client.get("/ops-9f3k/_assets/bundle/admin-app.js")
            self.assertEqual(bundle.status_code, 200)

            # 登录 Cookie 作用域绑定到自定义前缀并可访问 API
            login = self.client.post("/ops-9f3k/api/login", json={"password": "secret-pass"})
            self.assertEqual(login.status_code, 200)
            set_cookie = login.headers.get("set-cookie", "")
            self.assertIn("Path=/ops-9f3k", set_cookie)

            me = self.client.get("/ops-9f3k/api/me")
            self.assertEqual(me.status_code, 200)
            self.assertTrue(me.json()["ok"])

            # 在后台保存新 admin_path 时立即迁移 Cookie 并生效
            update = self.client.post(
                "/ops-9f3k/api/config",
                json={"updates": {"web_player": {"admin_path": "/ops-next"}}, "persist": False},
            )
            self.assertEqual(update.status_code, 200)
            self.assertTrue(update.json()["ok"])
            self.assertEqual(update.json()["config"]["web_player"]["admin_path"], "/ops-next")
            self.assertIn("Path=/ops-next", update.headers.get("set-cookie", ""))
            self.assertEqual(self.client.get("/ops-9f3k").status_code, 404)
            self.assertEqual(self.client.get("/ops-next/api/me").status_code, 200)
        finally:
            cfg_mod.WEB_PLAYER_CONFIG["admin_path"] = old_path
            cfg_mod.WEB_PLAYER_CONFIG["admin_enabled"] = old_enabled
            cfg_mod.WEB_PLAYER_CONFIG["admin_password"] = old_pwd

    def test_normalize_admin_path_rejects_invalid_and_reserved_paths(self) -> None:
        normalize = self.module.cfg.normalize_admin_path
        self.assertEqual(normalize(""), "/admin")
        self.assertEqual(normalize("ops-abc/"), "/ops-abc")
        self.assertEqual(normalize("/team/ops_1"), "/team/ops_1")
        for invalid in ("/", "//ops", "/ops/../x", "/api", "/api/v1", "/w/abc", "/health", "/screen-share", "/bad space"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize(invalid)

    def test_admin_article_channel_create_and_settings_mapping(self) -> None:
        from web.admin import channels as channels_mod

        create_channel = AsyncMock(return_value=SimpleNamespace(channel_id="ch-art", name="讨论区"))
        update_channel = AsyncMock(return_value=SimpleNamespace(ok=True, message=""))
        fake_sender = SimpleNamespace(
            bot=SimpleNamespace(
                channels=SimpleNamespace(
                    create_channel=create_channel,
                    update_channel=update_channel,
                )
            )
        )
        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch.object(channels_mod, "_require_sender", return_value=fake_sender),
            patch("web.admin.shared._runtime._get_sender", return_value=fake_sender),
        ):
            resp_create = self.client.post(
                "/admin/api/channels/create",
                json={"area": "area-1", "name": "讨论区", "type": "article", "secret": True},
            )
            self.assertEqual(resp_create.status_code, 200)
            self.assertTrue(resp_create.json()["ok"])
            create_channel.assert_awaited_once_with(
                area="area-1", name="讨论区", channel_type="article", group_id="", secret=True,
            )

            resp_edit = self.client.post(
                "/admin/api/channels/ch-art/settings",
                json={
                    "area": "area-1",
                    "name": "新讨论区",
                    "articleGapSecond": 60,
                    "commentGapSecond": 15,
                    "articleControlEnabled": True,
                    "articleRoles": [1, 2],
                },
            )
            self.assertEqual(resp_edit.status_code, 200)
            self.assertTrue(resp_edit.json()["ok"])
            update_channel.assert_awaited_once_with(
                area="area-1",
                channel_id="ch-art",
                name="新讨论区",
                article_gap_second=60,
                comment_gap_second=15,
                article_control_enabled=True,
                article_roles=[1, 2],
            )

    def test_admin_channel_accessible_members_falls_back_when_person_batch_fails(self) -> None:
        from web.admin import channels as channels_mod

        fake_sender = SimpleNamespace(
            bot=SimpleNamespace(
                channels=SimpleNamespace(
                    get_channel_setting_info=AsyncMock(
                        return_value=SimpleNamespace(accessible_members=["u-11111111", "u-22222222"])
                    ),
                ),
                person=SimpleNamespace(
                    get_person_infos_batch=AsyncMock(side_effect=RuntimeError("503")),
                ),
            )
        )
        resolver_stub = SimpleNamespace(
            user_cached=lambda uid, fallback=True: "Alice" if uid == "u-11111111" else ""
        )
        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch.object(channels_mod, "_require_sender", return_value=fake_sender),
            patch.object(channels_mod, "get_resolver", return_value=resolver_stub),
            patch("web.admin.shared._runtime._get_sender", return_value=fake_sender),
        ):
            resp = self.client.get("/admin/api/channels/ch-secret/accessible-members")

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(
            [m["uid"] for m in body["members"]],
            ["u-11111111", "u-22222222"],
        )
        self.assertEqual(body["members"][0]["name"], "Alice")
        self.assertEqual(body["members"][1]["name"], "u-222222")

    def test_admin_articles_sections_crud_and_browse_manage_flow(self) -> None:
        from oopz_sdk.models import (
            ArticleAttachment,
            ArticleComment,
            ArticleCommentCreateResult,
            ArticleCommentListPage,
            ArticleInfo,
            ArticleListPage,
            ArticlePublishResult,
            ArticleSection,
            OperationResult,
        )

        from web.admin import articles as articles_mod

        section = ArticleSection.from_api({"id": 101, "name": "攻略", "sort": 1})
        article = ArticleInfo.from_api({
            "articleId": "art-1",
            "areaId": "area-1",
            "channelId": "ch-art",
            "sectionId": 101,
            "title": "新手指南",
            "summary": "摘要",
            "content": "完整正文内容",
            "authorUid": "u-author",
            "likeCount": 3,
            "liked": False,
            "commentCount": 1,
            "watchCount": 20,
            "isTop": True,
            "state": "PUBLISHED",
            "publishTime": 1764000000,
        })
        own_article = ArticleInfo.from_api({
            "articleId": "art-own",
            "areaId": "area-1",
            "channelId": "ch-art",
            "sectionId": 101,
            "title": "Bot 自发公告",
            "summary": "摘要",
            "content": "公告内容",
            "authorUid": "u-bot",
            "state": "PUBLISHED",
        })
        comment = ArticleComment.from_api({
            "commentId": "cmt-1",
            "articleId": "art-1",
            "uid": "u-author",
            "content": "沙发",
            "likeCount": 2,
            "liked": False,
            "isArticleAuthor": True,
            "createdAt": 1764000100,
        })

        async def fake_request_data(method: str, path: str, *, params=None, body=None):
            if path == "/uni/area/article/comment/v1/list":
                return {
                    "commentCount": 2,
                    "pageSize": 30,
                    "nextCursor": 999999,
                    "list": [
                        {
                            "commentId": "cmt-1",
                            "articleId": "art-1",
                            "uid": "u-author",
                            "content": "沙发",
                            "imageList": None,
                            "likeCount": 2,
                            "childCount": 1,
                            "liked": False,
                            "isArticleAuthor": True,
                            "createdAt": 1764000100,
                            "subComments": [
                                {
                                    "commentId": "cmt-sub-1",
                                    "articleId": "art-1",
                                    "uid": "u-bot",
                                    "content": "Bot 回复",
                                    "imageList": None,
                                    "parentId": "cmt-1",
                                    "replyId": "cmt-1",
                                    "replyToUid": "u-author",
                                    "likeCount": 0,
                                    "childCount": 0,
                                    "liked": False,
                                    "createdAt": 1764000200,
                                }
                            ],
                        }
                    ],
                }
            if path == "/uni/area/article/comment/v1/subList":
                return {
                    "articleId": "art-1",
                    "parentId": "cmt-1",
                    "childCount": 1,
                    "pageSize": 30,
                    "nextCursor": 0,
                    "list": [
                        {
                            "commentId": "cmt-sub-1",
                            "articleId": "art-1",
                            "uid": "u-bot",
                            "content": "Bot 回复",
                            "parentId": "cmt-1",
                            "replyId": "cmt-1",
                            "replyToUid": "u-author",
                            "createdAt": 1764000200,
                        }
                    ],
                }
            raise AssertionError(f"unexpected request_data: {method} {path}")

        articles_svc = SimpleNamespace(
            transport=SimpleNamespace(request_data=AsyncMock(side_effect=fake_request_data)),
            get_sections=AsyncMock(return_value=[section]),
            create_section=AsyncMock(return_value=ArticleSection.from_api({"id": 102, "name": "讨论", "sort": 2})),
            edit_section=AsyncMock(return_value=ArticleSection.from_api({"id": 102, "name": "精选讨论", "sort": 2})),
            delete_section=AsyncMock(return_value=OperationResult(ok=True)),
            get_articles=AsyncMock(return_value=ArticleListPage(
                list=[article, own_article], nextCursor=42, nextCursorState="next-state", pageSize=20,
            )),
            get_article_detail=AsyncMock(return_value=article),
            create_article=AsyncMock(return_value=ArticlePublishResult(articleId="art-2", state="PUBLISHED")),
            edit_article=AsyncMock(return_value=ArticlePublishResult(articleId="art-1", state="PUBLISHED")),
            delete_article=AsyncMock(return_value=OperationResult(ok=True)),
            like_article=AsyncMock(return_value=OperationResult(ok=True)),
            upload_image=AsyncMock(return_value=ArticleAttachment(
                attachmentType="IMAGE", resource="/community/area_article/test.png", width=100, height=80, size=12,
            )),
            get_comments=AsyncMock(return_value=ArticleCommentListPage(
                commentCount=1, pageSize=30, list=[comment], nextCursor=0,
            )),
            create_comment=AsyncMock(return_value=ArticleCommentCreateResult(commentId="cmt-2")),
            reply_comment=AsyncMock(return_value=ArticleCommentCreateResult(commentId="cmt-3")),
            delete_comment=AsyncMock(return_value=OperationResult(ok=True)),
            like_comment=AsyncMock(return_value=OperationResult(ok=True)),
        )
        person_svc = SimpleNamespace(
            get_person_infos_batch=AsyncMock(return_value=[
                SimpleNamespace(uid="u-author", name="发帖作者", avatar="https://example.com/a.png"),
                SimpleNamespace(uid="u-bot", name="机器人", avatar="https://example.com/b.png"),
            ])
        )
        fake_sender = SimpleNamespace(
            bot=SimpleNamespace(
                config=SimpleNamespace(person_uid="u-bot"),
                articles=articles_svc,
                person=person_svc,
            )
        )

        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch.object(articles_mod, "_require_sender", return_value=fake_sender),
            patch("web.admin.shared._runtime._get_sender", return_value=fake_sender),
            patch.object(articles_mod, "get_resolver", return_value=SimpleNamespace(user_cached=lambda *_a, **_kw: "")),
        ):
            r_sec = self.client.get("/admin/api/articles/sections?area=area-1&channel=ch-art")
            self.assertEqual(r_sec.status_code, 200)
            self.assertEqual(r_sec.json()["sections"][0]["name"], "攻略")

            r_sec_add = self.client.post("/admin/api/articles/sections", json={"area": "area-1", "channel": "ch-art", "name": "讨论"})
            self.assertEqual(r_sec_add.status_code, 200)
            self.assertEqual(r_sec_add.json()["section"]["id"], 102)

            r_sec_edit = self.client.put("/admin/api/articles/sections/102", json={"area": "area-1", "channel": "ch-art", "name": "精选讨论"})
            self.assertEqual(r_sec_edit.status_code, 200)
            self.assertEqual(r_sec_edit.json()["section"]["name"], "精选讨论")

            r_sec_del = self.client.request("DELETE", "/admin/api/articles/sections/102", json={"area": "area-1", "channel": "ch-art"})
            self.assertEqual(r_sec_del.status_code, 200)

            r_list = self.client.get("/admin/api/articles?area=area-1&channel=ch-art&section_id=101")
            self.assertEqual(r_list.status_code, 200)
            data_list = r_list.json()
            self.assertTrue(data_list["hasMore"])
            self.assertEqual(data_list["selfUid"], "u-bot")
            self.assertEqual(data_list["items"][0]["authorName"], "发帖作者")
            self.assertFalse(data_list["items"][0]["canEdit"])
            self.assertFalse(data_list["items"][0]["isOwn"])
            self.assertTrue(data_list["items"][1]["canEdit"])
            self.assertTrue(data_list["items"][1]["isOwn"])
            self.assertEqual(data_list["items"][0]["title"], "新手指南")

            r_detail = self.client.get("/admin/api/articles/art-1?area=area-1&channel=ch-art")
            self.assertEqual(r_detail.status_code, 200)
            self.assertEqual(r_detail.json()["article"]["content"], "完整正文内容")
            self.assertFalse(r_detail.json()["article"]["canEdit"])

            r_upload = self.client.post(
                "/admin/api/articles/upload-image",
                data={"area": "area-1", "channel": "ch-art"},
                files={"file": ("demo.png", b"png-bytes", "image/png")},
            )
            self.assertEqual(r_upload.status_code, 200)
            self.assertEqual(r_upload.json()["attachment"]["resource"], "/community/area_article/test.png")
            articles_svc.upload_image.assert_awaited_once_with("area-1", "ch-art", b"png-bytes")

            r_create = self.client.post(
                "/admin/api/articles",
                json={"area": "area-1", "channel": "ch-art", "title": "新帖", "content": "正文", "sectionId": 101},
            )
            self.assertEqual(r_create.status_code, 200)
            self.assertEqual(r_create.json()["articleId"], "art-2")

            r_edit = self.client.put(
                "/admin/api/articles/art-1",
                json={"area": "area-1", "channel": "ch-art", "title": "修改标题", "showCover": False},
            )
            self.assertEqual(r_edit.status_code, 200)
            articles_svc.edit_article.assert_awaited_once_with(
                "area-1", "ch-art", "art-1", title="修改标题", show_cover=False,
            )

            r_like = self.client.post("/admin/api/articles/art-1/like", json={"area": "area-1", "channel": "ch-art", "liked": True})
            self.assertEqual(r_like.status_code, 200)
            self.assertTrue(r_like.json()["liked"])

            r_cmts = self.client.get("/admin/api/articles/art-1/comments?area=area-1&channel=ch-art")
            self.assertEqual(r_cmts.status_code, 200)
            cmts_data = r_cmts.json()
            self.assertFalse(cmts_data["hasMore"])
            self.assertEqual(cmts_data["items"][0]["authorName"], "发帖作者")
            self.assertFalse(cmts_data["items"][0]["canDelete"])
            self.assertEqual(len(cmts_data["items"][0]["subComments"]), 1)
            sub_cmt = cmts_data["items"][0]["subComments"][0]
            self.assertEqual(sub_cmt["authorName"], "机器人")
            self.assertEqual(sub_cmt["replyToName"], "发帖作者")
            self.assertTrue(sub_cmt["canDelete"])
            self.assertTrue(sub_cmt["isOwn"])

            r_replies = self.client.get("/admin/api/articles/art-1/comments/cmt-1/replies?area=area-1&channel=ch-art")
            self.assertEqual(r_replies.status_code, 200)
            self.assertEqual(r_replies.json()["items"][0]["commentId"], "cmt-sub-1")
            self.assertTrue(r_replies.json()["items"][0]["canDelete"])

            r_cmt_add = self.client.post(
                "/admin/api/articles/art-1/comments",
                json={"area": "area-1", "channel": "ch-art", "content": "顶一下"},
            )
            self.assertEqual(r_cmt_add.status_code, 200)
            self.assertEqual(r_cmt_add.json()["commentId"], "cmt-2")

            r_cmt_reply = self.client.post(
                "/admin/api/articles/art-1/comments",
                json={"area": "area-1", "channel": "ch-art", "content": "回复你", "parentId": "cmt-1", "replyId": "cmt-1"},
            )
            self.assertEqual(r_cmt_reply.status_code, 200)
            self.assertEqual(r_cmt_reply.json()["commentId"], "cmt-3")

            r_cmt_like = self.client.post(
                "/admin/api/articles/art-1/comments/cmt-1/like",
                json={"area": "area-1", "channel": "ch-art", "liked": True},
            )
            self.assertEqual(r_cmt_like.status_code, 200)

            r_cmt_del = self.client.request(
                "DELETE",
                "/admin/api/articles/art-1/comments/cmt-1",
                json={"area": "area-1", "channel": "ch-art"},
            )
            self.assertEqual(r_cmt_del.status_code, 200)

            r_del = self.client.request("DELETE", "/admin/api/articles/art-1", json={"area": "area-1", "channel": "ch-art"})
            self.assertEqual(r_del.status_code, 200)

    def test_config_save_and_reload_refresh_area_registry_preserving_overrides(self) -> None:
        """普通保存与文件重载均刷新默认域缓存，并保留已有域独立配置优先级（回归 23）。"""
        import yaml

        import web.config as cfg
        from core.area_config import AreaConfigRegistry

        baseline_oopz = copy.deepcopy(cfg.OOPZ_CONFIG)
        registry = AreaConfigRegistry()
        registry.update_config("custom-area", {"default_channel": "custom-ch", "name": "专属域"})

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "settings.yaml"
            config_path.write_text(
                yaml.safe_dump(
                    {
                        "oopz": {"default_area": "area-old", "default_channel": "ch-old"},
                        "area_configs": {
                            "custom-area": {"default_channel": "custom-ch", "name": "专属域"},
                        },
                    },
                    allow_unicode=True,
                ),
                encoding="utf-8",
            )
            try:
                cfg.OOPZ_CONFIG["default_area"] = "area-old"
                cfg.OOPZ_CONFIG["default_channel"] = "ch-old"
                registry.sync_global_defaults()
                with (
                    patch.object(self.module.cfg, "admin_enabled", return_value=True),
                    patch.object(self.module, "is_admin_authorized", return_value=True),
                    patch.object(cfg, "CONFIG_FILE_PATH", str(config_path)),
                    patch("core.area_config.get_area_registry", return_value=registry),
                    patch("web.admin.config.get_area_registry", return_value=registry),
                ):
                    save_res = self.client.post(
                        "/admin/api/config",
                        json={
                            "updates": {"oopz": {"default_area": "area-new", "default_channel": "ch-new"}},
                            "persist": True,
                        },
                    )
                    self.assertEqual(save_res.status_code, 200)
                    self.assertTrue(save_res.json()["ok"])
                    self.assertEqual(registry.global_default_area, "area-new")
                    self.assertEqual(registry.global_default_channel, "ch-new")
                    self.assertEqual(registry.get("area-new").default_channel, "ch-new")
                    self.assertEqual(registry.get("custom-area").default_channel, "custom-ch")

                    # 改写磁盘文件后重载，同样立即生效且保留域专属配置优先级
                    config_path.write_text(
                        yaml.safe_dump(
                            {
                                "oopz": {"default_area": "area-disk", "default_channel": "ch-disk"},
                                "area_configs": {
                                    "custom-area": {"default_channel": "custom-ch", "name": "专属域"},
                                },
                            },
                            allow_unicode=True,
                        ),
                        encoding="utf-8",
                    )
                    reset_res = self.client.post("/admin/api/config/reset", json={})
                    self.assertEqual(reset_res.status_code, 200)
                    self.assertTrue(reset_res.json()["ok"])
                    self.assertEqual(registry.global_default_area, "area-disk")
                    self.assertEqual(registry.global_default_channel, "ch-disk")
                    self.assertEqual(registry.get("area-disk").default_channel, "ch-disk")
                    self.assertEqual(registry.get("custom-area").default_channel, "custom-ch")
            finally:
                cfg.OOPZ_CONFIG.clear()
                cfg.OOPZ_CONFIG.update(copy.deepcopy(baseline_oopz))

    def test_oopz_proxy_change_marks_restart_required(self) -> None:
        from web import config as cfg
        from web.admin import config as admin_cfg_mod

        baseline_oopz = copy.deepcopy(cfg.OOPZ_CONFIG)
        fake_sender = SimpleNamespace(_proxy_value="http://127.0.0.1:7890", playing_state=None)
        try:
            cfg.OOPZ_CONFIG["proxy"] = "http://127.0.0.1:7890"
            with (
                patch.object(self.module.cfg, "admin_enabled", return_value=True),
                patch.object(self.module, "is_admin_authorized", return_value=True),
                patch.object(admin_cfg_mod, "_get_sender", return_value=fake_sender),
                patch.object(
                    self.module.cfg,
                    "apply_config_updates",
                    side_effect=lambda updates, persist=True: (
                        cfg.OOPZ_CONFIG.update(updates.get("oopz", {})) or {"oopz": updates.get("oopz", {})},
                        [],
                        {"oopz": updates.get("oopz", {})},
                    ),
                ),
            ):
                # 一致时不需要重启
                get_same = self.client.get("/admin/api/config")
                self.assertEqual(get_same.status_code, 200)
                self.assertFalse(get_same.json()["restart_required"])
                self.assertNotIn("oopz.proxy", get_same.json()["restart_fields"])

                # 改为直连后应明确提示重启生效
                save_res = self.client.post(
                    "/admin/api/config",
                    json={"updates": {"oopz": {"proxy": "direct"}}, "persist": True},
                )
                self.assertEqual(save_res.status_code, 200)
                body = save_res.json()
                self.assertTrue(body["ok"])
                self.assertTrue(body["restart_required"])
                self.assertIn("oopz.proxy", body["restart_fields"])
                self.assertIn("重启后生效", body["message"])
                self.assertTrue(body["runtime"]["oopz_proxy"]["restart_required"])
                self.assertEqual(body["runtime"]["oopz_proxy"]["saved_label"], "直连")
                self.assertEqual(body["runtime"]["oopz_proxy"]["active_label"], "http://127.0.0.1:7890")
        finally:
            cfg.OOPZ_CONFIG.clear()
            cfg.OOPZ_CONFIG.update(copy.deepcopy(baseline_oopz))

    def test_config_reset_migrates_admin_cookie_and_preserves_manual_playing_state(self) -> None:
        from web import config as cfg
        from web.admin import config as admin_cfg_mod

        fake_manager = SimpleNamespace(
            apply_config=AsyncMock(return_value=True),
            sync=AsyncMock(return_value=True),
            snapshot=lambda: {"pending": False, "sync_summary": ""},
        )
        paths = ["/old-admin", "/new-admin"]

        def _fake_reload():
            paths.pop(0)
            return {"web_player"}

        with (
            patch.object(self.module.cfg, "admin_enabled", return_value=True),
            patch.object(self.module, "is_admin_authorized", return_value=True),
            patch.object(cfg, "admin_path", side_effect=lambda: paths[0]),
            patch.object(cfg, "reload_config_from_file", side_effect=_fake_reload),
            patch.object(admin_cfg_mod, "_playing_state_manager", return_value=fake_manager),
        ):
            self.client.cookies.set(cfg.admin_cookie_name(), "tok-keep")
            res = self.client.post("/old-admin/api/config/reset", json={})

        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["ok"])
        # 1) admin_path 变化时应把会话 Cookie 迁到新路径
        set_cookies = res.headers.get_list("set-cookie")
        self.assertTrue(any("tok-keep" in h and "Path=/new-admin" in h for h in set_cookies), set_cookies)
        self.assertTrue(any("Path=/old-admin" in h and "Max-Age=0" in h for h in set_cookies), set_cookies)
        # 2) playing_state 未变化时走普通 sync，不调 apply_config 清除本首歌手动动态
        fake_manager.apply_config.assert_not_awaited()
        fake_manager.sync.assert_awaited_once()

    def test_invalid_oopz_proxy_port_is_rejected_without_overwriting_config(self) -> None:
        from web import config as cfg

        baseline_oopz = copy.deepcopy(cfg.OOPZ_CONFIG)
        try:
            cfg.OOPZ_CONFIG["proxy"] = "http://127.0.0.1:7890"
            with (
                patch.object(self.module.cfg, "admin_enabled", return_value=True),
                patch.object(self.module, "is_admin_authorized", return_value=True),
                patch.object(cfg, "persist_config_updates") as save_mock,
            ):
                res = self.client.post(
                    "/admin/api/config",
                    json={"updates": {"oopz": {"proxy": "http://127.0.0.1:78900"}}, "persist": True},
                )
            self.assertEqual(res.status_code, 200)
            body = res.json()
            self.assertFalse(body["ok"])
            self.assertTrue(any("oopz.proxy" in err for err in body["errors"]), body["errors"])
            self.assertEqual(cfg.OOPZ_CONFIG["proxy"], "http://127.0.0.1:7890")
            save_mock.assert_not_called()
        finally:
            cfg.OOPZ_CONFIG.clear()
            cfg.OOPZ_CONFIG.update(copy.deepcopy(baseline_oopz))


if __name__ == "__main__":
    unittest.main()
