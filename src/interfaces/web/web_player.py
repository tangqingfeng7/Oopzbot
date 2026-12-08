from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import posixpath
import secrets
import time
from typing import Any, cast

import uvicorn
from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

import interfaces.web.web_player_config as cfg
from application.services.playback import (
    PlaybackAreaResolver,
    PlaybackAreaUnavailable,
)
from infrastructure.config.constants import compact_json
from infrastructure.config.logger import get_logger
from infrastructure.config.paths import WEB_ASSETS_DIR as _WEB_ASSETS_DIR
from infrastructure.music.netease import NeteaseCloud
from infrastructure.redis.client import is_degraded
from infrastructure.redis.keys import (
    CURRENT as KEY_CURRENT,
)
from infrastructure.redis.keys import (
    PLAY_MODE as KEY_PLAY_MODE,
)
from infrastructure.redis.keys import (
    PLAY_STATE as KEY_PLAY_STATE,
)
from infrastructure.redis.keys import (
    QUEUE as KEY_QUEUE,
)
from infrastructure.redis.keys import (
    VOLUME as KEY_VOLUME,
)
from infrastructure.redis.keys import WEB_TOKEN_COOKIE
from infrastructure.redis.keys import (
    area_key as _area_key,
)
from infrastructure.redis.music_queue import ensure_queue_item_ids, queue_item_token
from infrastructure.redis.protocol import (
    RedisDataStore,
    redis_json_object,
    redis_optional_text,
)
from interfaces.web.admin import create_admin_router
from interfaces.web.runtime import (
    WebRuntimeDep,
    WebRuntimeState,
    bind_request_runtime,
    default_runtime,
    is_admin_authorized,
)
from interfaces.web.web_link_token import get_active_area, get_token, set_token, touch_access
from interfaces.web.web_rate_limit import client_ip, limiter_for
from interfaces.web.web_request_context import cookie_secure_for

logger = get_logger("WebPlayer")

_ADMIN_ASSETS_DIR = os.path.join(_WEB_ASSETS_DIR, "admin")
_PLAYER_ASSETS_DIR = os.path.join(_WEB_ASSETS_DIR, "player")

# 可选播放模式取值（与 infrastructure/music/handler.py 中的 PLAY_MODE_* 保持一致）。
PLAY_MODE_LIST = "list"
PLAY_MODE_SINGLE = "single"
PLAY_MODE_SHUFFLE = "shuffle"
PLAY_MODE_STOP = "stop"
_VALID_PLAY_MODES = {
    PLAY_MODE_LIST,
    PLAY_MODE_SINGLE,
    PLAY_MODE_SHUFFLE,
    PLAY_MODE_STOP,
}

_SSE_KEEPALIVE_SECONDS = 15.0
_SSE_TOKEN_RECHECK_SECONDS = 30.0
_SSE_EXTERNAL_SYNC_SECONDS = 5.0


def _normalize_volume(value: object, fallback: int | None = None) -> int:
    if fallback is None:
        fallback = cfg.default_music_volume()
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="ignore")
    try:
        volume = int(cast(Any, value))
    except (TypeError, ValueError):
        volume = fallback
    return max(0, min(100, volume))


def _finite_float(value: object, fallback: float = 0.0) -> float:
    """解析来自 JSON/Redis 的有限数字。"""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return fallback
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return fallback
    return parsed if math.isfinite(parsed) else fallback


def _safe_compare_digest(left: str, right: str) -> bool:
    """统一按 UTF-8 编码比较摘要，避免非 ASCII 字符串触发 TypeError。"""
    return secrets.compare_digest(
        str(left or "").encode("utf-8"),
        str(right or "").encode("utf-8"),
    )


def _normalize_asgi_path(path: str) -> str:
    """规范化 ASGI 路径中的重复斜杠与 ./.. 段，避免隐藏路径规则被绕过。"""
    raw = path or ""
    if not raw.startswith("/"):
        return raw
    normalized = posixpath.normpath(raw)
    if raw.endswith("/") and not normalized.endswith("/"):
        normalized += "/"
    return normalized


def _area_resolver(active_area: str) -> PlaybackAreaResolver:
    return PlaybackAreaResolver(active_area_reader=lambda: active_area)


async def _resolve_area(
    redis_client: RedisDataStore,
    area: str = "",
    *,
    required: bool = True,
) -> str:
    """解析公共播放器 area；绝不回退到全局播放键。"""
    active_area = await get_active_area(redis_client=redis_client)
    resolution = _area_resolver(active_area).public(area)
    return resolution.require().value if required else resolution.value


def _area_unavailable_response() -> JSONResponse:
    return JSONResponse(
        {
            "ok": False,
            "code": PlaybackAreaUnavailable.code,
            "error": PlaybackAreaUnavailable.message,
        },
        status_code=409,
    )


def _filter_songs_by_keyword(songs: list, keyword: str) -> list:
    if not keyword or not keyword.strip():
        return songs
    k = keyword.strip().lower()
    out: list = []
    for s in songs:
        name = (s.get("name") or "").lower()
        artists = (s.get("artists") or "").lower()
        album = (s.get("album") or "").lower()
        if k in name or k in artists or k in album:
            out.append(s)
    return out


async def _build_status_payload(
    r: RedisDataStore,
    area: str,
) -> tuple[dict[str, Any], tuple[Any, ...]]:
    """读取播放状态快照并返回 ``(响应 dict, 稳定变更签名)``。"""
    current_key = _area_key(KEY_CURRENT, area)
    ps_key = _area_key(KEY_PLAY_STATE, area)

    pipe = r.pipeline(transaction=False)
    pipe.get(current_key)
    pipe.get(ps_key)
    pipe.get(KEY_VOLUME)
    pipe.get(_area_key(KEY_PLAY_MODE, area))
    current_raw, play_state_raw, vol_raw, mode_raw = await pipe.execute()
    volume = _normalize_volume(vol_raw)
    mode_value = redis_optional_text(mode_raw, field="播放模式")
    mode = mode_value if mode_value in _VALID_PLAY_MODES else PLAY_MODE_LIST

    if not current_raw:
        payload: dict[str, Any] = {"playing": False, "volume": volume, "mode": mode}
        return payload, (False, volume, mode)

    current = redis_json_object(current_raw, field="当前播放歌曲")
    progress = 0.0

    duration_ms = current.get("duration_ms")
    if isinstance(duration_ms, (int, float)) and duration_ms > 0:
        duration = float(duration_ms) / 1000.0
    else:
        raw_dur = current.get("duration", 0)
        duration = _finite_float(raw_dur) / 1000.0

    paused = False
    loading = False
    start = 0.0
    pause_elapsed = 0.0
    if play_state_raw:
        ps = redis_json_object(play_state_raw, field="播放状态")
        start = _finite_float(ps.get("start_time"))
        dur = _finite_float(ps.get("duration"))
        paused = bool(ps.get("paused"))
        loading = bool(ps.get("loading"))
        pause_elapsed = _finite_float(ps.get("pause_elapsed"))
        if dur:
            duration = dur
        if loading:
            progress = 0.0
        elif paused:
            progress = pause_elapsed
        elif start and duration:
            progress = time.time() - start

    song_id = current.get("song_id") or current.get("id")
    platform = current.get("platform") or "netease"
    dur_text = current.get("durationText", "")
    if not dur_text:
        raw_dur = current.get("duration", "")
        if isinstance(raw_dur, str) and ":" in raw_dur:
            dur_text = raw_dur

    payload = {
        "playing": True,
        "paused": paused,
        "loading": loading,
        "id": song_id,
        "platform": platform,
        "name": current.get("name", ""),
        "artists": current.get("artists", ""),
        "album": current.get("album", ""),
        "cover": current.get("cover", ""),
        "duration": duration,
        "durationText": dur_text,
        "progress": round(progress, 2),
        "volume": volume,
        "mode": mode,
        "server_time": round(time.time(), 3),
    }
    signature = (
        True,
        paused,
        loading,
        str(song_id or ""),
        str(platform),
        str(current.get("play_uuid") or ""),
        str(current.get("name") or ""),
        round(start, 3),
        round(pause_elapsed, 3),
        round(duration, 3),
        volume,
        mode,
    )
    return payload, signature


async def _build_queue_payload(r: RedisDataStore, area: str) -> list[dict[str, Any]]:
    queue_key = _area_key(KEY_QUEUE, area)
    items = await ensure_queue_item_ids(r, queue_key)
    queue: list[dict[str, Any]] = []
    for item in items:
        song = redis_json_object(item, field="队列歌曲")
        dur_text = song.get("durationText", "")
        if not dur_text:
            raw_dur = song.get("duration", "")
            if isinstance(raw_dur, str) and ":" in raw_dur:
                dur_text = raw_dur
        queue.append({
            "id": song.get("song_id") or song.get("id"),
            "platform": song.get("platform") or "netease",
            "name": song.get("name", ""),
            "artists": song.get("artists", ""),
            "cover": song.get("cover", ""),
            "durationText": dur_text,
            "item_token": queue_item_token(item),
        })
    return queue


# ---------------------------------------------------------------------------
# 播放器页面 HTML 缓存
# ---------------------------------------------------------------------------

_PLAYER_HTML_CACHE: tuple[float, str] | None = None


def _player_bundle_version() -> str:
    js_path = os.path.join(_PLAYER_ASSETS_DIR, "bundle", "player-app.js")
    try:
        return str(int(os.path.getmtime(js_path)))
    except OSError:
        return "1"


def _player_html() -> str:
    global _PLAYER_HTML_CACHE
    html_path = os.path.join(_WEB_ASSETS_DIR, "player.html")
    mtime = os.path.getmtime(html_path)
    if _PLAYER_HTML_CACHE is None or _PLAYER_HTML_CACHE[0] != mtime:
        with open(html_path, encoding="utf-8") as f:
            _PLAYER_HTML_CACHE = (mtime, f.read())
    return _PLAYER_HTML_CACHE[1].replace("__PLAYER_ASSET_VERSION__", _player_bundle_version())


# ---------------------------------------------------------------------------
# 播放器路由工厂
# ---------------------------------------------------------------------------


def create_player_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/status")
    async def api_status(
        runtime: WebRuntimeDep,
        area: str = Query("", description="域 ID，用于多域隔离"),
    ):
        try:
            r = await runtime.get_redis()
            resolved_area = await _resolve_area(r, area)
            payload, _ = await _build_status_payload(r, resolved_area)
            return JSONResponse(payload)
        except PlaybackAreaUnavailable:
            return _area_unavailable_response()
        except Exception as e:
            logger.error(f"/api/status 异常: {e}")
            return JSONResponse({"playing": False, "error": str(e)}, status_code=503)

    @router.get("/api/queue")
    async def api_queue(
        runtime: WebRuntimeDep,
        area: str = Query("", description="域 ID，用于多域隔离"),
    ):
        try:
            r = await runtime.get_redis()
            resolved_area = await _resolve_area(r, area)
            queue = await _build_queue_payload(r, resolved_area)
            return JSONResponse({"queue": queue})
        except PlaybackAreaUnavailable:
            return _area_unavailable_response()
        except Exception as e:
            logger.error(f"/api/queue 异常: {e}")
            return JSONResponse({"queue": [], "error": str(e)}, status_code=503)

    @router.get("/api/stream")
    async def api_stream(
        request: Request,
        runtime: WebRuntimeDep,
        area: str = Query("", description="域 ID，用于多域隔离"),
    ):
        """SSE 实时推送播放状态与队列，替代客户端高频轮询。"""
        try:
            r = await runtime.get_redis()
            resolved_area = await _resolve_area(r, area)
        except PlaybackAreaUnavailable:
            return _area_unavailable_response()
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        client_token = request.cookies.get(WEB_TOKEN_COOKIE, "")

        async def _load_snapshot(target_area: str) -> tuple[tuple[Any, str], str, bool]:
            redis_conn = await runtime.get_redis()
            status_payload, status_sig = await _build_status_payload(
                redis_conn,
                target_area,
            )
            queue_payload = await _build_queue_payload(redis_conn, target_area)
            has_unidentified_items = any(not item.get("item_token") for item in queue_payload)
            queue_sig = compact_json(queue_payload)
            body = compact_json({
                "status": status_payload,
                "queue": queue_payload,
            })
            return (status_sig, queue_sig), body, has_unidentified_items

        async def _event_stream():
            last_signature: tuple[Any, str] | None = None
            last_push_at = time.monotonic()
            last_token_check_at = last_push_at
            token_check_failures = 0
            needs_refresh = True
            with runtime.subscribe_playback(resolved_area) as changed:
                while not runtime.closing:
                    if await request.is_disconnected():
                        break
                    now = time.monotonic()
                    if now - last_token_check_at >= _SSE_TOKEN_RECHECK_SECONDS:
                        last_token_check_at = now
                        try:
                            redis_conn = await runtime.get_redis()
                            active = await get_token(redis_client=redis_conn)
                            if not active or not _safe_compare_digest(client_token, active):
                                yield "event: unauthorized\ndata: {}\n\n"
                                break
                            token_check_failures = 0
                            await touch_access(redis_client=redis_conn)
                        except Exception:
                            token_check_failures += 1
                            logger.debug("/api/stream 校验令牌失败", exc_info=True)
                            if token_check_failures >= 2:
                                yield "event: unauthorized\ndata: {}\n\n"
                                break

                    if needs_refresh:
                        changed.clear()
                        try:
                            max_age = (
                                _SSE_EXTERNAL_SYNC_SECONDS
                                if runtime.music is None
                                else None
                            )
                            snapshot = await runtime.get_playback_snapshot(
                                resolved_area,
                                _load_snapshot,
                                max_age=max_age,
                            )
                            needs_refresh = snapshot.needs_retry
                            if snapshot.signature != last_signature:
                                yield f"event: state\ndata: {snapshot.body}\n\n"
                                last_signature = snapshot.signature
                                last_push_at = now
                            elif now - last_push_at >= _SSE_KEEPALIVE_SECONDS:
                                yield ": keepalive\n\n"
                                last_push_at = now
                        except Exception as exc:
                            # 保留 needs_refresh=True，下个等待周期自动重试快照读取。
                            logger.debug("/api/stream 推送快照异常: %s", exc)
                            if now - last_push_at >= _SSE_KEEPALIVE_SECONDS:
                                yield ": keepalive\n\n"
                                last_push_at = now
                    elif now - last_push_at >= _SSE_KEEPALIVE_SECONDS:
                        yield ": keepalive\n\n"
                        last_push_at = now

                    if runtime.closing:
                        break

                    # 保活心跳与队列重读彻底分开：进程内 Bot 模式空闲时只发保活不重读 Redis。
                    elapsed_push = time.monotonic() - last_push_at
                    elapsed_token = time.monotonic() - last_token_check_at
                    wait_timeout = min(
                        max(0.05, _SSE_KEEPALIVE_SECONDS - elapsed_push),
                        max(0.05, _SSE_TOKEN_RECHECK_SECONDS - elapsed_token),
                    )
                    if runtime.music is None:
                        wait_timeout = min(wait_timeout, _SSE_EXTERNAL_SYNC_SECONDS)

                    try:
                        await asyncio.wait_for(changed.wait(), timeout=wait_timeout)
                        woken_by_event = True
                    except asyncio.TimeoutError:
                        woken_by_event = False

                    needs_refresh = needs_refresh or woken_by_event or (runtime.music is None)

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.get("/api/lyric")
    async def api_lyric(
        runtime: WebRuntimeDep,
        id: str = Query(...),
        platform: str = Query("netease"),
    ):
        try:
            cache_key = f"lyric:{platform}:{id}"
            cached = runtime.get_cached_lyric(cache_key)
            if cached is not None:
                return JSONResponse({"id": id, **cached})

            if platform == "netease":
                try:
                    song_id = int(id)
                except ValueError as exc:
                    raise ValueError("网易云歌曲 ID 必须是整数") from exc
                nc = runtime.get_netease()
                try:
                    lyric, tlyric = await nc.get_lyrics(song_id, raise_on_error=True)
                except TypeError:
                    lyric, tlyric = await nc.get_lyrics(song_id)
            else:
                p = runtime.resolve_platform(platform)
                lyric = await p.get_lyric(id)
                tlyric = None

            result = {"lyric": lyric, "tlyric": tlyric}
            runtime.set_cached_lyric(cache_key, result)
            return JSONResponse({"id": id, **result})
        except Exception as e:
            logger.error(f"/api/lyric 异常: {e}")
            return JSONResponse({"id": id, "lyric": None, "tlyric": None, "error": str(e)})

    @router.get("/api/debug")
    async def api_debug(
        runtime: WebRuntimeDep,
        area: str = Query("", description="域 ID"),
    ):
        """调试端点：显示 Redis 中的原始数据。"""
        try:
            r = await runtime.get_redis()
            await r.ping()
            degraded = is_degraded(r)
            resolved_area = await _resolve_area(r, area)
            current_key = _area_key(KEY_CURRENT, resolved_area)
            queue_key = _area_key(KEY_QUEUE, resolved_area)
            ps_key = _area_key(KEY_PLAY_STATE, resolved_area)
            current, play_state, queue_len = await asyncio.gather(
                r.get(current_key), r.get(ps_key), r.llen(queue_key)
            )
            current_payload = redis_json_object(current, field="当前播放歌曲") if current else None
            if isinstance(current_payload, dict):
                current_payload = {
                    k: v
                    for k, v in current_payload.items()
                    if k not in {"url", "user", "attachments", "channel"}
                }
            return JSONResponse({
                "redis": "degraded_memory" if degraded else "connected",
                "backend": "memory" if degraded else "redis",
                "degraded": degraded,
                "area": resolved_area or "(default)",
                current_key: current_payload,
                ps_key: redis_json_object(play_state, field="播放状态") if play_state else None,
                "queue_length": queue_len,
            })
        except PlaybackAreaUnavailable:
            return _area_unavailable_response()
        except Exception:
            logger.debug("/api/debug 查询失败", exc_info=True)
            return JSONResponse({"redis": "error"})

    @router.get("/api/liked")
    async def api_liked(
        runtime: WebRuntimeDep,
        page: int = Query(1, ge=1),
        limit: int = Query(30, ge=1, le=50),
        keyword: str | None = Query(None, max_length=200),
    ):
        """获取喜欢的音乐列表（与 Bot 共享同一套喜欢歌单缓存）。"""
        try:
            nc = runtime.get_netease()
            liked_ids = runtime.get_liked_ids_cache()
            if not liked_ids:
                uid = await nc.get_user_id()
                if not uid:
                    return JSONResponse({"songs": [], "error": "无法获取网易云账号"})
                liked_ids = await nc.get_liked_ids(uid)
                runtime.set_liked_ids_cache(liked_ids)
            if not liked_ids:
                return JSONResponse({"songs": [], "total": 0, "page": 1, "pages": 0})

            async def _fetch_details_batch(batch_ids: list) -> list:
                try:
                    return await nc.get_song_details_batch(batch_ids, raise_on_error=True)
                except TypeError:
                    return await nc.get_song_details_batch(batch_ids)

            if keyword and keyword.strip():
                ids_key = tuple(liked_ids)
                cached_key, cached_songs = runtime.get_liked_details_cache()
                if cached_key != ids_key:
                    all_songs: list = []
                    for i in range(0, len(ids_key), 50):
                        all_songs.extend(await _fetch_details_batch(list(ids_key[i : i + 50])))
                    runtime.set_liked_details_cache(ids_key, all_songs)
                    cached_songs = all_songs
                filtered = _filter_songs_by_keyword(cached_songs, keyword)
                total = len(filtered)
                pages = (total + limit - 1) // limit if total else 1
                page = min(page, max(1, pages))
                start = (page - 1) * limit
                page_songs = filtered[start : start + limit]
                return JSONResponse({"songs": page_songs, "total": total, "page": page, "pages": pages})

            total = len(liked_ids)
            pages = (total + limit - 1) // limit
            page = min(page, pages)
            start = (page - 1) * limit
            page_ids = liked_ids[start : start + limit]
            details = await _fetch_details_batch(page_ids)
            return JSONResponse({"songs": details, "total": total, "page": page, "pages": pages})
        except Exception as e:
            logger.error(f"/api/liked 异常: {e}")
            return JSONResponse({"songs": [], "error": str(e)})

    @router.post("/api/liked/refresh")
    def api_liked_refresh(runtime: WebRuntimeDep):
        """刷新 Bot 与 Web 共享的喜欢列表缓存。"""
        runtime.clear_liked_cache()
        return JSONResponse({"ok": True})

    @router.get("/api/search")
    async def api_search(
        runtime: WebRuntimeDep,
        keyword: str = Query(..., min_length=1, max_length=200),
        limit: int = Query(10, ge=1, le=30),
        platform: str = Query("netease"),
    ):
        """搜索歌曲，返回列表。platform 可选 netease / qq / bilibili。"""
        try:
            p = runtime.resolve_platform(platform)
            if isinstance(p, NeteaseCloud):
                results = await p.search_many(keyword, limit=limit, raise_on_error=True)
            else:
                results = await p.search_many(keyword, limit=limit)
            return JSONResponse({"results": results, "platform": platform})
        except Exception as e:
            logger.error(f"/api/search 异常: {e}")
            return JSONResponse({"results": [], "error": str(e)}, status_code=503)

    @router.post("/api/add")
    async def api_add(
        request: Request,
        runtime: WebRuntimeDep,
        area: str = Query("", description="域 ID"),
    ):
        """通过歌曲 ID 添加到播放队列。"""
        try:
            body = await request.json()
            resolved_area = await _resolve_area(await runtime.get_redis(), area)
            return JSONResponse(await runtime.add_song_to_queue(body=body, area=resolved_area))
        except PlaybackAreaUnavailable:
            return _area_unavailable_response()
        except Exception as e:
            logger.error(f"/api/add 异常: {e}")
            return JSONResponse({"ok": False, "error": str(e)})

    @router.post("/api/control")
    async def api_control(
        request: Request,
        runtime: WebRuntimeDep,
        area: str = Query("", description="域 ID"),
    ):
        """Web 端控制接口：next / clear / stop / pause / resume / seek / volume / mode。"""
        try:
            body = await request.json()
            action = body.get("action", "")
            r = await runtime.get_redis()
            resolved_area = "" if action == "volume" else await _resolve_area(r, area)
            result = await runtime.execute_control_action(
                action=action,
                body=body,
                redis_client=r,
                area=resolved_area,
            )
            return JSONResponse(result)
        except PlaybackAreaUnavailable:
            return _area_unavailable_response()
        except Exception as e:
            logger.error(f"/api/control 异常: {e}")
            return JSONResponse({"ok": False, "error": str(e)})

    @router.post("/api/queue/action")
    async def api_queue_action(
        request: Request,
        runtime: WebRuntimeDep,
        area: str = Query("", description="域 ID"),
    ):
        """队列项操作：top(置顶) / remove(删除)。"""
        try:
            body = await request.json()
            action = body.get("action", "")
            index = body.get("index", -1)
            r = await runtime.get_redis()
            resolved_area = await _resolve_area(r, area)
            return JSONResponse(
                await runtime.execute_queue_action(
                    action=action,
                    index=index,
                    redis_client=r,
                    area=resolved_area,
                    expected_token=str(body.get("item_token") or "").strip(),
                )
            )
        except PlaybackAreaUnavailable:
            return _area_unavailable_response()
        except Exception as e:
            logger.error(f"/api/queue/action 异常: {e}")
            return JSONResponse({"ok": False, "error": str(e)})

    @router.get("/health")
    async def health_check(
        request: Request,
        runtime: WebRuntimeDep,
    ):
        """系统健康检查：公开接口仅返回 status，详细诊断仅对已登录管理员返回。"""
        checks: dict[str, dict] = {}
        overall = True

        # Redis
        try:
            r = await runtime.get_redis()
            await r.ping()
            checks["redis"] = {"status": "degraded_memory" if is_degraded(r) else "ok"}
        except Exception as e:
            checks["redis"] = {"status": "degraded", "detail": str(e)}
            overall = False

        # 数据库
        try:
            from infrastructure.storage.database import db_connection

            async with db_connection() as conn:
                await conn.execute("SELECT 1")
            checks["database"] = {"status": "ok"}
        except Exception as e:
            checks["database"] = {"status": "error", "detail": str(e)}
            overall = False

        # 网易云 API
        try:
            nc = runtime.get_netease()
            uid = await nc.get_user_id()
            checks["netease_api"] = {"status": "ok" if uid else "degraded", "logged_in": bool(uid)}
        except Exception as e:
            checks["netease_api"] = {"status": "error", "detail": str(e)}
            overall = False

        # 播放队列状态
        try:
            r = await runtime.get_redis()
            area = await _resolve_area(r, required=False)
            if area:
                queue_len = int(await r.llen(_area_key(KEY_QUEUE, area)) or 0)
                current = await r.get(_area_key(KEY_CURRENT, area))
                checks["music"] = {
                    "status": "ok",
                    "area": area,
                    "queue_length": queue_len,
                    "now_playing": bool(current),
                }
            else:
                checks["music"] = {
                    "status": "unavailable",
                    "code": "playback_area_unavailable",
                    "queue_length": 0,
                    "now_playing": False,
                }
        except Exception as e:
            checks["music"] = {"status": "error", "detail": str(e)}

        uptime_seconds = int(time.time() - runtime.started_at)
        hours, remainder = divmod(uptime_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)

        status_code = 200 if overall else 503
        status = "healthy" if overall else "degraded"

        if not await is_admin_authorized(request, runtime):
            return JSONResponse({"status": status}, status_code=status_code)

        return JSONResponse(
            {
                "status": status,
                "uptime": f"{hours}h {minutes}m {seconds}s",
                "uptime_seconds": uptime_seconds,
                "checks": checks,
            },
            status_code=status_code,
        )

    @router.get("/", response_class=HTMLResponse)
    def index():
        return HTMLResponse("请使用 Bot 发送的网页播放器链接访问。", status_code=403)

    @router.get("/w/{token}", response_class=HTMLResponse)
    async def index_with_token(
        token: str,
        request: Request,
        runtime: WebRuntimeDep,
    ):
        r = await runtime.get_redis()
        active = await get_token(redis_client=r)
        if not active or not _safe_compare_digest(token, active):
            return HTMLResponse(
                "播放器链接无效或已失效，请重新让 Bot 发送最新链接。",
                status_code=403,
            )
        await set_token(token, redis_client=r, ttl_seconds=cfg.token_ttl_seconds())
        area = (request.query_params.get("area") or "").strip()
        if not area:
            area = await _resolve_area(r, "", required=False)
        area_json = (
            json.dumps(area)
            .replace("&", "\\u0026")
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
        )
        html = _player_html().replace(
            "</head>",
            f"<script>window.__OOPZ_AREA__={area_json};</script></head>",
            1,
        )
        resp = HTMLResponse(html)
        resp.set_cookie(
            key=WEB_TOKEN_COOKIE,
            value=token,
            httponly=True,
            samesite="lax",
            secure=cookie_secure_for(
                request,
                cfg.cookie_secure(),
                cfg.trusted_proxy_cidrs(),
            ),
            max_age=cfg.cookie_max_age_seconds(),
        )
        return resp

    return router


# ---------------------------------------------------------------------------
# 路径前缀重写中间件
# ---------------------------------------------------------------------------


class _AdminPathRewriteMiddleware:
    """支持通过 WEB_PLAYER_CONFIG['admin_path'] 自定义管理后台路径前缀。

    当 admin_path 不是默认的 /admin 时：
    - 外部访问 /admin、/admin/*、/admin-assets/bundle/* 与模板文件一律返回 404；
    - 外部访问 <admin_path>、<admin_path>/* 重写为 /admin* 交给既有路由与插件；
    - 外部访问 <admin_path>/_assets/* 重写为 /admin-assets/* 供后台前端加载静态产物。
    """

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path") or ""
        normalized_path = _normalize_asgi_path(path)
        if normalized_path == "/admin-assets/admin-shell-template.html":
            response = JSONResponse({"detail": "Not Found"}, status_code=404)
            await response(scope, receive, send)
            return

        base = cfg.admin_path()
        if base == "/admin":
            await self.app(scope, receive, send)
            return

        if (
            normalized_path == "/admin"
            or normalized_path.startswith("/admin/")
            or normalized_path.startswith("/admin-assets/bundle/")
        ):
            response = JSONResponse({"detail": "Not Found"}, status_code=404)
            await response(scope, receive, send)
            return

        assets_prefix = f"{base}/_assets/"
        rewritten_path: str | None = None
        new_raw_path: bytes | None = None
        raw_path = scope.get("raw_path")

        if path.startswith(assets_prefix):
            rewritten_path = "/admin-assets/" + path[len(assets_prefix) :]
            if isinstance(raw_path, bytes):
                ap_bytes = assets_prefix.encode("ascii")
                if raw_path.startswith(ap_bytes):
                    new_raw_path = b"/admin-assets/" + raw_path[len(ap_bytes) :]
        elif path == base or path == f"{base}/":
            rewritten_path = "/admin"
            new_raw_path = b"/admin"
        elif path.startswith(f"{base}/"):
            suffix = path[len(base) :]
            if len(suffix) > 1 and suffix.endswith("/"):
                suffix = suffix.rstrip("/")
            rewritten_path = "/admin" + suffix
            if isinstance(raw_path, bytes):
                base_bytes = base.encode("ascii")
                if raw_path.startswith(base_bytes + b"/"):
                    raw_suffix = raw_path[len(base_bytes) :]
                    if len(raw_suffix) > 1 and raw_suffix.endswith(b"/"):
                        raw_suffix = raw_suffix.rstrip(b"/")
                    new_raw_path = b"/admin" + raw_suffix

        if rewritten_path is not None:
            new_scope = dict(scope)
            new_scope["path"] = rewritten_path
            if "raw_path" in new_scope:
                new_scope["raw_path"] = (
                    new_raw_path
                    if new_raw_path is not None
                    else rewritten_path.encode("utf-8")
                )
            await self.app(new_scope, receive, send)
            return

        await self.app(scope, receive, send)


class _AuthAndRuntimeMiddleware:
    """纯 ASGI 鉴权、限流与运行时绑定中间件（不包裹 StreamingResponse，保证 SSE 零缓冲）。"""

    def __init__(self, asgi_app, *, runtime: WebRuntimeState):
        self.app = asgi_app
        self.runtime = runtime

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        with bind_request_runtime(self.runtime):
            request = Request(scope, receive=receive)
            path = request.url.path or ""

            if path.startswith(("/api/", "/admin/api/")):
                ip = client_ip(request, cfg.trusted_proxy_cidrs())
                if not limiter_for(path).is_allowed(ip):
                    response = JSONResponse(
                        {"ok": False, "error": "请求过于频繁，请稍后再试"},
                        status_code=429,
                        headers={"Retry-After": "60"},
                    )
                    await response(scope, receive, send)
                    return

            if path.startswith("/api/"):
                redis_conn = await self.runtime.get_redis()
                active = await get_token(redis_client=redis_conn)
                client_token = request.cookies.get(WEB_TOKEN_COOKIE, "")
                if not active or not _safe_compare_digest(client_token, active):
                    response = JSONResponse(
                        {"ok": False, "error": "未授权或链接已失效"},
                        status_code=403,
                    )
                    await response(scope, receive, send)
                    return
                # 记一次使用，供空闲释放判定 —— 否则用户开着页面搜歌但队列恰好为空时会被误踢
                await touch_access(redis_client=redis_conn)

            if path.startswith("/admin/api/") and path not in {"/admin/api/login"}:
                if not cfg.admin_enabled():
                    response = JSONResponse({"ok": False, "error": "管理后台未启用"}, status_code=404)
                    await response(scope, receive, send)
                    return
                if not await is_admin_authorized(request, self.runtime):
                    response = JSONResponse({"ok": False, "error": "后台未登录或会话失效"}, status_code=401)
                    await response(scope, receive, send)
                    return

            await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# FastAPI 应用工厂
# ---------------------------------------------------------------------------


def create_web_app(runtime: WebRuntimeState | None = None) -> FastAPI:
    """构建完整装配好的 Web 播放器 + 管理后台 FastAPI 应用实例。"""
    app_runtime = runtime if runtime is not None else WebRuntimeState()
    application = FastAPI(title="Oopz Music Player", docs_url=None, redoc_url=None)
    application.state.runtime = app_runtime
    app_runtime.bind_app(application)

    os.makedirs(os.path.join(_PLAYER_ASSETS_DIR, "bundle"), exist_ok=True)
    if os.path.isdir(_ADMIN_ASSETS_DIR):
        application.mount(
            "/admin-assets",
            StaticFiles(directory=_ADMIN_ASSETS_DIR),
            name="admin-assets",
        )
    else:
        logger.warning("Static assets directory missing, skip mount: %s", _ADMIN_ASSETS_DIR)
    if os.path.isdir(_PLAYER_ASSETS_DIR):
        application.mount(
            "/player-assets",
            StaticFiles(directory=_PLAYER_ASSETS_DIR),
            name="player-assets",
        )

    application.add_middleware(_AuthAndRuntimeMiddleware, runtime=app_runtime)
    # 注册在 _AuthAndRuntimeMiddleware 之后，使其位于 Starlette 中间件栈最外层（最先执行）。
    application.add_middleware(_AdminPathRewriteMiddleware)

    application.include_router(create_player_router())
    application.include_router(create_admin_router())
    return application


# 启动时加载独立域配置并装配默认应用实例
cfg.bootstrap_area_overrides()
app = create_web_app(default_runtime)


# ---------------------------------------------------------------------------
# 启动入口与托管服务
# ---------------------------------------------------------------------------


def run_server(host: str | None = None, port: int | None = None) -> None:
    host = host or cfg.web_host()
    port = port or cfg.web_port()
    display = f"[{host}]" if ":" in host else host
    logger.info(f"Web 播放器启动: http://{display}:{port}")
    cfg.set_active_web_listen(host, port)
    default_runtime.set_active_web_listen(host, port)
    try:
        uvicorn.run(
            app,
            host=host,
            port=port,
            log_level="warning",
            proxy_headers=False,
        )
    finally:
        cfg.clear_active_web_listen()


_REAL_UVICORN_SERVER = uvicorn.Server


class _ManagedUvicornServer(uvicorn.Server):
    """由 BotApplication 统一接管信号，并在端口真正监听成功后发出就绪事件。"""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.started_event = asyncio.Event()

    @contextlib.contextmanager
    def capture_signals(self):
        yield

    def install_signal_handlers(self) -> None:
        return None

    async def startup(self, sockets=None) -> None:
        try:
            await super().startup(sockets=sockets)
        except SystemExit as exc:
            raise RuntimeError(
                f"Web 播放器启动失败，无法监听 {self.config.host}:{self.config.port} (exit={exc.code})"
            ) from exc
        if self.started:
            self.started_event.set()


class WebPlayerService:
    """与 Bot 共用事件循环的可停止 Uvicorn 服务。"""

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        *,
        asgi_app: FastAPI | None = None,
    ) -> None:
        self.host = host or cfg.web_host()
        self.port = port or cfg.web_port()
        self._app = asgi_app or app
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None

    @property
    def bound_port(self) -> int | None:
        """返回实际监听端口（支持 port=0 动态分配场景）。"""
        server = self._server
        if server is None:
            return None
        servers = getattr(server, "servers", None)
        if not isinstance(servers, (list, tuple)):
            return None
        for srv in servers:
            sockets = getattr(srv, "sockets", None)
            if not isinstance(sockets, (list, tuple)):
                continue
            for sock in sockets:
                with contextlib.suppress(OSError, IndexError, TypeError, ValueError):
                    return int(sock.getsockname()[1])
        return None

    async def start(self, startup_timeout: float = 15.0) -> None:
        if self._task is not None and not self._task.done():
            return
        runtime = getattr(self._app.state, "runtime", None)
        if isinstance(runtime, WebRuntimeState):
            runtime.mark_open()
        config = uvicorn.Config(
            self._app,
            host=self.host,
            port=self.port,
            log_level="warning",
            proxy_headers=False,
        )
        server: Any = (
            _ManagedUvicornServer(config)
            if uvicorn.Server is _REAL_UVICORN_SERVER
            else uvicorn.Server(config)
        )
        self._server = server
        task = asyncio.create_task(
            server.serve(),
            name="web-player-uvicorn",
        )
        self._task = task
        started_event = getattr(server, "started_event", None)
        if not isinstance(started_event, asyncio.Event):
            await asyncio.sleep(0)
            if task.done():
                await task
            actual_port = self.bound_port or self.port
            cfg.set_active_web_listen(self.host, actual_port)
            if isinstance(runtime, WebRuntimeState):
                runtime.set_active_web_listen(self.host, actual_port)
            cfg.refresh_runtime_dependents({"web_player"})
            return

        started_waiter = asyncio.create_task(
            started_event.wait(),
            name="web-player-startup-waiter",
        )
        try:
            done, _pending = await asyncio.wait(
                {started_waiter, task},
                timeout=max(0.1, startup_timeout),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                raise TimeoutError(
                    f"Web 播放器在 {startup_timeout:.1f}s 内未完成监听 ({self.host}:{self.port})"
                )
            if task in done:
                try:
                    await task
                except SystemExit as exc:
                    raise RuntimeError(
                        f"Web 播放器启动失败，无法监听 {self.host}:{self.port} (exit={exc.code})"
                    ) from exc
                if not started_event.is_set():
                    raise RuntimeError(
                        f"Web 播放器启动提前退出，未能监听 {self.host}:{self.port}"
                    )
            actual_port = self.bound_port or self.port
            cfg.set_active_web_listen(self.host, actual_port)
            if isinstance(runtime, WebRuntimeState):
                runtime.set_active_web_listen(self.host, actual_port)
            cfg.refresh_runtime_dependents({"web_player"})
        except BaseException:
            if not started_waiter.done():
                started_waiter.cancel()
            with contextlib.suppress(BaseException):
                await started_waiter
            await self.stop(timeout=2.0)
            raise
        finally:
            if not started_waiter.done():
                started_waiter.cancel()
            with contextlib.suppress(BaseException):
                await started_waiter

    async def stop(self, timeout: float = 5.0) -> None:
        server = self._server
        task = self._task
        runtime = getattr(self._app.state, "runtime", None)
        cfg.clear_active_web_listen()
        if isinstance(runtime, WebRuntimeState):
            await runtime.close()
        if server is None and task is None:
            return
        if server is not None:
            server.should_exit = True
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=max(0.0, timeout))
            except asyncio.TimeoutError:
                logger.warning("服务停止超时: WebPlayerUvicorn，任务仍未退出")
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        elif task is not None:
            await asyncio.gather(task, return_exceptions=True)
        self._server = None
        self._task = None


__all__ = [
    "KEY_CURRENT",
    "KEY_PLAY_MODE",
    "KEY_PLAY_STATE",
    "KEY_QUEUE",
    "KEY_VOLUME",
    "PLAY_MODE_LIST",
    "PLAY_MODE_SHUFFLE",
    "PLAY_MODE_SINGLE",
    "PLAY_MODE_STOP",
    "WebPlayerService",
    "WebRuntimeState",
    "app",
    "create_player_router",
    "create_web_app",
    "default_runtime",
    "run_server",
]
