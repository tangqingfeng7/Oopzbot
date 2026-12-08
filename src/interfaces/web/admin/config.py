import asyncio
import inspect
from functools import partial
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from application.services.area_join_notifier import clear_area_channel_cache
from infrastructure.config.area_config import get_area_registry
from infrastructure.http.proxy import ProxySettings, resolve_proxy_settings_with_env
from infrastructure.oopz.playing_state import PlayingStateManager, game_icon_presets_payload
from interfaces.web.admin.shared import (
    _BILIBILI_QR_GENERATE_PATH,
    _BILIBILI_QR_POLL_PATH,
    HttpClientError,
    _bilibili_account_status,
    _bilibili_api_get,
    _bilibili_cookie_from_poll,
    _bilibili_login_message,
    _bilibili_qr_code,
    _bilibili_response_data,
    _cookie_debug_summary,
    _cookie_from_response,
    _debug_profile_text,
    _get_sender,
    _make_qr_data_uri,
    _mask_debug_token,
    _music_area_context,
    _netease_account_status,
    _netease_api_get,
    _netease_login_message,
    _netease_qr_code,
    _netease_response_data,
    _netease_timestamp_params,
    _normalize_netease_base_url,
    _oopz_login_lock,
    _refresh_oopz_runtime,
    _set_liked_ids_cache,
    cfg,
    logger,
    read_json_body,
)
from interfaces.web.runtime import WebRuntimeDep
from interfaces.web.web_request_context import cookie_secure_for

router = APIRouter()


def _playing_state_manager() -> PlayingStateManager:
    return getattr(_get_sender(), "playing_state", None) or PlayingStateManager(None)


def _sync_sdk_announcement_style() -> None:
    bot_config = getattr(getattr(_get_sender(), "bot", None), "config", None)
    if bot_config is not None and hasattr(bot_config, "use_announcement_style"):
        bot_config.use_announcement_style = bool(cfg.OOPZ_CONFIG.get("use_announcement_style", False))


def _playing_state_snapshot(manager: PlayingStateManager) -> dict[str, Any]:
    return {**manager.snapshot(), "game_icons": game_icon_presets_payload()}


def _web_listen_status(runtime: Any) -> dict[str, Any]:
    getter = getattr(runtime, "web_listen_status", None)
    if callable(getter):
        raw = getter()
        if isinstance(raw, dict):
            return raw
    return cfg.web_listen_status()


_MISSING = object()


def _proxy_label(settings: ProxySettings) -> str:
    if settings.mode == "direct":
        return "直连"
    if settings.mode == "system":
        return "系统代理"
    if settings.host and settings.port:
        host = f"[{settings.host}]" if ":" in settings.host else settings.host
        return f"{settings.scheme}://{host}:{settings.port}"
    return settings.server or "手动代理"


def _oopz_proxy_status() -> dict[str, Any]:
    """比较当前 SDK 会话生效的代理与配置中的代理，有差异时标记重启生效。"""
    sender = _get_sender()
    active_raw = getattr(sender, "_proxy_value", _MISSING) if sender is not None else _MISSING
    if active_raw is _MISSING or not isinstance(active_raw, (str, bool, type(None))):
        return {"restart_required": False}
    saved_raw = cfg.OOPZ_CONFIG.get("proxy", "")
    try:
        active = resolve_proxy_settings_with_env(active_raw)
        saved = resolve_proxy_settings_with_env(saved_raw)
    except Exception:
        return {"restart_required": False}
    mismatch = (active.mode, active.server) != (saved.mode, saved.server)
    return {
        "restart_required": mismatch,
        "active_label": _proxy_label(active),
        "saved_label": _proxy_label(saved),
    }


def _collect_restart_status(runtime: Any) -> tuple[dict[str, Any], dict[str, Any], bool, list[str]]:
    web_listen = _web_listen_status(runtime)
    oopz_proxy = _oopz_proxy_status()
    fields = list(web_listen.get("restart_fields") or [])
    if oopz_proxy.get("restart_required") and "oopz.proxy" not in fields:
        fields.append("oopz.proxy")
    required = bool(web_listen.get("restart_required")) or bool(oopz_proxy.get("restart_required"))
    return web_listen, oopz_proxy, required, fields


def _restart_hint_for(web_listen: dict[str, Any], oopz_proxy: dict[str, Any] | None = None) -> str:
    hints: list[str] = []
    if web_listen.get("restart_required"):
        hints.append(
            f"监听配置已保存为 {web_listen.get('saved_host')}:{web_listen.get('saved_port')}，"
            f"当前进程仍在 {web_listen.get('active_host')}:{web_listen.get('active_port')} 监听，重启后生效"
        )
    if oopz_proxy and oopz_proxy.get("restart_required"):
        hints.append(
            f"OOPZ 代理已保存为 {oopz_proxy.get('saved_label')}，"
            f"当前会话仍使用 {oopz_proxy.get('active_label')}，重启后生效"
        )
    return "；".join(hints)


def _migrate_admin_session_cookie(
    request: Request,
    response: JSONResponse,
    previous_admin_path: str,
) -> None:
    new_admin_path = cfg.admin_path()
    if new_admin_path == previous_admin_path:
        return
    current_token = request.cookies.get(cfg.admin_cookie_name(), "")
    if current_token:
        ttl = cfg.admin_session_ttl_seconds()
        response.set_cookie(
            key=cfg.admin_cookie_name(),
            value=current_token,
            path=new_admin_path,
            httponly=True,
            samesite="lax",
            secure=cookie_secure_for(
                request,
                cfg.admin_cookie_secure(),
                cfg.trusted_proxy_cidrs(),
            ),
            max_age=ttl if ttl > 0 else None,
        )
    response.delete_cookie(cfg.admin_cookie_name(), path=previous_admin_path)


async def _sync_runtime_after_config_change(
    changed_groups: set[str],
    runtime: WebRuntimeDep,
    *,
    applied: dict[str, dict[str, Any]] | None = None,
    updates: dict[str, Any] | None = None,
    errors: list[str] | None = None,
    full_reload: bool = False,
) -> dict[str, Any]:
    """统一执行配置保存或文件重载后的运行时同步。"""
    music_runtime: dict[str, Any] = {}
    if "redis" in changed_groups:
        await runtime.reset_redis(force=True)
    if full_reload or "netease" in changed_groups:
        _set_liked_ids_cache([])

    if full_reload:
        try:
            music_runtime = await runtime.refresh_music_platforms()
        except Exception as exc:
            logger.debug("重置配置后刷新音乐平台失败: %s", exc)
            music_runtime = {"available": False, "error": str(exc)}
    else:
        changed_music = {"netease", "qq_music", "bilibili_music"} & changed_groups
        if changed_music:
            try:
                music_runtime = await runtime.refresh_music_platforms(changed_music)
            except Exception as exc:
                logger.exception("刷新音乐平台运行时失败")
                if errors is not None:
                    errors.append(f"音乐平台刷新失败: {exc}")

    should_apply_volume = (
        ("music" in changed_groups)
        if full_reload
        else (
            applied is not None
            and "music" in applied
            and "default_volume" in applied["music"]
        )
    )
    if should_apply_volume:
        try:
            volume = cfg.default_music_volume()
            r = await runtime.get_redis()
            await runtime.execute_control_action(
                action="volume",
                body={"value": volume},
                redis_client=r,
                area="",
            )
        except Exception as e:
            logger.debug("Apply default music volume failed: %s", e)

    if full_reload or "oopz" in changed_groups:
        if not full_reload:
            get_area_registry().sync_global_defaults()
        clear_area_channel_cache()

    cfg.refresh_runtime_dependents(changed_groups)

    if (full_reload or "auto_recall" in changed_groups) and not cfg.AUTO_RECALL_CONFIG.get("enabled", False):
        sender = _get_sender()
        scheduler = getattr(sender, "_auto_recall_scheduler", None) if sender is not None else None
        canceller = getattr(scheduler, "cancel_all", None)
        if callable(canceller):
            try:
                res = canceller()
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.debug("取消待执行自动撤回任务失败: %s", exc)

    if full_reload or (
        applied is not None
        and "oopz" in applied
        and "use_announcement_style" in applied["oopz"]
    ):
        _sync_sdk_announcement_style()

    area_join_runtime: dict[str, Any] | None = None
    if full_reload or "area_join_notify" in changed_groups:
        reconciler = getattr(runtime, "reconcile_area_join_notifier", None)
        if callable(reconciler):
            try:
                raw_reconcile = reconciler()
                if inspect.isawaitable(raw_reconcile):
                    raw_reconcile = await raw_reconcile
                if isinstance(raw_reconcile, dict):
                    area_join_runtime = raw_reconcile
            except Exception as exc:
                logger.exception("刷新域成员通知服务失败")
                if errors is not None:
                    errors.append(f"域成员通知刷新失败: {exc}")
                area_join_runtime = {"available": True, "running": False, "error": str(exc)}

    manager = _playing_state_manager()
    synced = True
    if "playing_state" in changed_groups:
        synced = await manager.apply_config(force=True)
    elif full_reload or (
        updates is not None and "playing_state" in updates and not errors and manager.snapshot()["pending"]
    ):
        synced = await manager.sync()

    playing_state = _playing_state_snapshot(manager)
    sync_warning = "" if synced else playing_state["sync_summary"]
    web_listen, oopz_proxy, restart_required, restart_fields = _collect_restart_status(runtime)
    return {
        "music_platforms": music_runtime,
        "playing_state": playing_state,
        "sync_warning": sync_warning,
        "web_listen": web_listen,
        "oopz_proxy": oopz_proxy,
        "area_join_notify": area_join_runtime,
        "restart_required": restart_required,
        "restart_fields": restart_fields,
    }


@router.get("/admin/api/config")
async def admin_get_config(runtime: WebRuntimeDep):
    web_listen, oopz_proxy, restart_required, restart_fields = _collect_restart_status(runtime)
    return JSONResponse({
        "ok": True,
        "config": cfg.config_snapshot(),
        "schema": cfg.config_field_schema(),
        "env_locked": cfg.env_locked_fields(),
        "restart_required": restart_required,
        "restart_fields": restart_fields,
        "runtime": {
            "music_area": await _music_area_context(),
            "playing_state": _playing_state_snapshot(_playing_state_manager()),
            "web_listen": web_listen,
            "oopz_proxy": oopz_proxy,
        },
        "config_source": cfg.CONFIG_SOURCE_NAME,
    })


@router.post("/admin/api/config")
async def admin_update_config(
    request: Request,
    runtime: WebRuntimeDep,
):
    body = await read_json_body(request)
    updates = body.get("updates") or {}
    if not isinstance(updates, dict):
        return JSONResponse({"ok": False, "error": "updates 必须是对象"}, status_code=400)
    persist = bool(body.get("persist", True))
    previous_admin_path = cfg.admin_path()
    applied, errors, persist_payload = await asyncio.to_thread(cfg.apply_config_updates, updates, persist=persist)
    persisted = persist and bool(persist_payload)

    synced = await _sync_runtime_after_config_change(
        set(applied),
        runtime,
        applied=applied,
        updates=updates,
        errors=errors,
        full_reload=False,
    )
    music_runtime = synced["music_platforms"]
    playing_state = synced["playing_state"]
    sync_warning = synced["sync_warning"]
    web_listen = synced["web_listen"]
    oopz_proxy = synced["oopz_proxy"]
    restart_hint = _restart_hint_for(web_listen, oopz_proxy)

    if errors and not applied and not persisted:
        message = "配置更新失败"
    elif persisted:
        message = f"配置已保存到 {cfg.CONFIG_SOURCE_NAME}"
    elif persist:
        message = f"配置已与 {cfg.CONFIG_SOURCE_NAME} 同步"
    else:
        message = "配置已应用到当前进程"
    suffixes = [part for part in (sync_warning, restart_hint) if part]
    full_message = "。".join([message, *suffixes]) if suffixes else message

    runtime_payload: dict[str, Any] = {
        "music_area": await _music_area_context(),
        "music_platforms": music_runtime,
        "playing_state": playing_state,
        "web_listen": web_listen,
        "oopz_proxy": oopz_proxy,
    }
    if synced["area_join_notify"] is not None:
        runtime_payload["area_join_notify"] = synced["area_join_notify"]

    if "web_player" in applied and "admin_password" in applied["web_player"]:
        from interfaces.web.admin.shared._session import _revoke_other_admin_sessions

        current_token = request.cookies.get(cfg.admin_cookie_name(), "")
        await _revoke_other_admin_sessions(keep_token=current_token)

    response = JSONResponse({
        "ok": len(errors) == 0,
        "applied": applied,
        "errors": errors,
        "persisted": persisted,
        "config_source": cfg.CONFIG_SOURCE_NAME,
        "env_locked": cfg.env_locked_fields(),
        "message": full_message,
        "sync_warning": sync_warning,
        "restart_required": synced["restart_required"],
        "restart_fields": synced["restart_fields"],
        "config": cfg.config_snapshot(),
        "schema": cfg.config_field_schema(),
        "runtime": runtime_payload,
    })
    _migrate_admin_session_cookie(request, response, previous_admin_path)
    return response


@router.post("/admin/api/netease/login/qr")
async def admin_netease_login_qr(request: Request):
    """创建网易云扫码登录二维码。"""
    body = await read_json_body(request)

    try:
        base_url = _normalize_netease_base_url(body.get("base_url"))
        logger.debug("网易云扫码登录二维码刷新请求开始: base_url=%s", base_url)
        key_payload, _ = await _netease_api_get(
            base_url,
            "/login/qr/key",
            params=_netease_timestamp_params(),
        )
        key_data = _netease_response_data(key_payload)
        unikey = str(key_data.get("unikey") or key_payload.get("unikey") or "").strip()
        if not unikey:
            message = _netease_login_message(key_payload, "二维码 key 获取失败")
            logger.debug(
                "网易云扫码登录二维码 key 获取失败: code=%s message=%s",
                key_payload.get("code"),
                message,
            )
            return JSONResponse({"ok": False, "error": message}, status_code=502)

        qr_payload, _ = await _netease_api_get(
            base_url,
            "/login/qr/create",
            params=_netease_timestamp_params({
                "key": unikey,
                "qrimg": "true",
            }),
        )
        qr_data = _netease_response_data(qr_payload)
        qrimg = str(qr_data.get("qrimg") or qr_payload.get("qrimg") or "").strip()
        qrurl = str(qr_data.get("qrurl") or qr_payload.get("qrurl") or "").strip()
        if qrimg and not qrimg.startswith("data:"):
            qrimg = f"data:image/png;base64,{qrimg}"
        if not qrimg and not qrurl:
            message = _netease_login_message(qr_payload, "二维码生成失败")
            logger.debug(
                "网易云扫码登录二维码响应缺少字段: key=%s qrimg_present=%s qrurl_present=%s message=%s",
                _mask_debug_token(unikey),
                bool(qrimg),
                bool(qrurl),
                message,
            )
            return JSONResponse({"ok": False, "error": message}, status_code=502)

        logger.debug(
            "网易云扫码登录二维码刷新成功: key=%s qrimg_len=%s qrurl_len=%s",
            _mask_debug_token(unikey),
            len(qrimg),
            len(qrurl),
        )
        return JSONResponse({
            "ok": True,
            "base_url": base_url,
            "key": unikey,
            "qrimg": qrimg,
            "qrurl": qrurl,
            "message": "二维码已刷新",
        })
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except (HttpClientError, TimeoutError) as exc:
        logger.warning("网易云扫码登录二维码请求失败: %s", exc)
        return JSONResponse({"ok": False, "error": f"网易云 API 请求失败: {exc}"}, status_code=502)
    except Exception as exc:
        logger.exception("创建网易云扫码登录二维码失败")
        return JSONResponse({"ok": False, "error": f"创建二维码失败: {exc}"}, status_code=500)


@router.post("/admin/api/netease/login/qr/check")
async def admin_netease_login_qr_check(request: Request):
    """检查网易云扫码登录状态，成功时返回 Cookie。"""
    body = await read_json_body(request)

    key = str(body.get("key") or "").strip()
    if not key:
        return JSONResponse({"ok": False, "error": "二维码 key 不能为空"}, status_code=400)

    try:
        base_url = _normalize_netease_base_url(body.get("base_url"))
        logger.debug("网易云扫码登录轮询开始: key=%s base_url=%s", _mask_debug_token(key), base_url)
        payload, response = await _netease_api_get(
            base_url,
            "/login/qr/check",
            params=_netease_timestamp_params({"key": key}),
        )
        code = _netease_qr_code(payload)
        message = _netease_login_message(payload)
        status_map = {
            800: "expired",
            801: "waiting",
            802: "scanned",
            803: "success",
        }
        status = status_map.get(code, "unknown")
        logger.debug(
            "网易云扫码登录轮询结果: key=%s code=%s status=%s message=%s",
            _mask_debug_token(key),
            code,
            status,
            message,
        )
        result = {
            "ok": True,
            "base_url": base_url,
            "code": code,
            "status": status,
            "message": message,
        }
        if code == 803:
            cookie = _cookie_from_response(payload, response)
            if not cookie:
                return JSONResponse(
                    {"ok": False, "error": "扫码成功但网易云 API 未返回 Cookie"},
                    status_code=502,
                )
            result["cookie"] = cookie
            try:
                account_status = await _netease_account_status(base_url, cookie)
                if account_status.get("logged_in"):
                    result["profile"] = account_status.get("profile")
                    logger.debug(
                        "网易云扫码登录成功并识别账号: key=%s %s",
                        _mask_debug_token(key),
                        _debug_profile_text(account_status.get("profile")),
                    )
                else:
                    result["profile_message"] = account_status.get("message", "")
                    logger.debug(
                        "网易云扫码登录成功但账号未识别: key=%s message=%s",
                        _mask_debug_token(key),
                        result["profile_message"],
                    )
            except Exception as exc:
                logger.debug("网易云扫码成功后查询账号信息失败: %s", exc)
                result["profile_message"] = f"账号信息查询失败: {exc}"
            result["message"] = message or "登录成功"
        return JSONResponse(result)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except (HttpClientError, TimeoutError) as exc:
        logger.warning("网易云扫码登录状态检查失败: %s", exc)
        return JSONResponse({"ok": False, "error": f"网易云 API 请求失败: {exc}"}, status_code=502)
    except Exception as exc:
        logger.exception("检查网易云扫码登录状态失败")
        return JSONResponse({"ok": False, "error": f"检查登录状态失败: {exc}"}, status_code=500)


@router.get("/admin/api/netease/account")
async def admin_netease_account():
    """返回当前配置 Cookie 对应的网易云账号信息。"""
    try:
        base_url = _normalize_netease_base_url(cfg.NETEASE_CLOUD.get("base_url"))
        cookie = str(cfg.NETEASE_CLOUD.get("cookie") or "")
        logger.debug("网易云账号状态接口请求: base_url=%s %s", base_url, _cookie_debug_summary(cookie))
        status = await _netease_account_status(base_url, cookie)
        if status.get("logged_in"):
            logger.debug("网易云账号状态接口响应: logged_in=True %s", _debug_profile_text(status.get("profile")))
        else:
            logger.debug("网易云账号状态接口响应: logged_in=False message=%s", status.get("message", ""))
        return JSONResponse(status)
    except ValueError as exc:
        return JSONResponse({"ok": True, "logged_in": False, "message": str(exc)})
    except (HttpClientError, TimeoutError) as exc:
        logger.warning("网易云账号状态查询失败: %s", exc)
        return JSONResponse({"ok": True, "logged_in": False, "message": f"网易云 API 请求失败: {exc}"})
    except Exception as exc:
        logger.warning("网易云账号状态查询异常: %s", exc, exc_info=True)
        return JSONResponse({"ok": True, "logged_in": False, "message": f"账号状态查询失败: {exc}"})


@router.post("/admin/api/bilibili/login/qr")
async def admin_bilibili_login_qr():
    """创建 B 站扫码登录二维码。"""
    try:
        logger.debug("B 站扫码登录二维码刷新请求开始")
        payload, _ = await _bilibili_api_get(_BILIBILI_QR_GENERATE_PATH)
        if int(payload.get("code", -1)) != 0:
            message = _bilibili_login_message(payload, "二维码生成失败")
            logger.debug("B 站扫码登录二维码刷新失败: code=%s message=%s", payload.get("code"), message)
            return JSONResponse({"ok": False, "error": message}, status_code=502)

        data = _bilibili_response_data(payload)
        key = str(data.get("qrcode_key") or "").strip()
        qrurl = str(data.get("url") or "").strip()
        if not key or not qrurl:
            message = _bilibili_login_message(payload, "二维码生成失败")
            logger.debug(
                "B 站扫码登录二维码响应缺少字段: key_present=%s qrurl_present=%s message=%s",
                bool(key),
                bool(qrurl),
                message,
            )
            return JSONResponse({"ok": False, "error": message}, status_code=502)

        logger.debug(
            "B 站扫码登录二维码刷新成功: key=%s qrurl_len=%s",
            _mask_debug_token(key),
            len(qrurl),
        )
        return JSONResponse({
            "ok": True,
            "key": key,
            "qrimg": await asyncio.to_thread(_make_qr_data_uri, qrurl),
            "qrurl": qrurl,
            "message": "二维码已刷新",
        })
    except (HttpClientError, TimeoutError) as exc:
        logger.warning("B 站扫码登录二维码请求失败: %s", exc)
        return JSONResponse({"ok": False, "error": f"B 站 API 请求失败: {exc}"}, status_code=502)
    except Exception as exc:
        logger.exception("创建 B 站扫码登录二维码失败")
        return JSONResponse({"ok": False, "error": f"创建二维码失败: {exc}"}, status_code=500)


@router.post("/admin/api/bilibili/login/qr/check")
async def admin_bilibili_login_qr_check(request: Request):
    """检查 B 站扫码登录状态，成功时返回 Cookie。"""
    body = await read_json_body(request)

    key = str(body.get("key") or "").strip()
    if not key:
        return JSONResponse({"ok": False, "error": "二维码 key 不能为空"}, status_code=400)

    try:
        logger.debug("B 站扫码登录轮询开始: key=%s", _mask_debug_token(key))
        payload, response = await _bilibili_api_get(
            _BILIBILI_QR_POLL_PATH,
            params={"qrcode_key": key},
        )
        if int(payload.get("code", -1)) != 0:
            message = _bilibili_login_message(payload, "登录状态检查失败")
            logger.debug(
                "B 站扫码登录轮询接口失败: key=%s code=%s message=%s",
                _mask_debug_token(key),
                payload.get("code"),
                message,
            )
            return JSONResponse({"ok": False, "error": message}, status_code=502)

        code = _bilibili_qr_code(payload)
        message = _bilibili_login_message(payload)
        status_map = {
            0: "success",
            86038: "expired",
            86090: "scanned",
            86101: "waiting",
        }
        status = status_map.get(code, "unknown")
        logger.debug(
            "B 站扫码登录轮询结果: key=%s code=%s status=%s message=%s",
            _mask_debug_token(key),
            code,
            status,
            message,
        )
        result = {
            "ok": True,
            "code": code,
            "status": status,
            "message": message,
        }
        if code == 0:
            cookie = _bilibili_cookie_from_poll(payload, response)
            if not cookie:
                return JSONResponse(
                    {"ok": False, "error": "扫码成功但 B 站未返回 Cookie"},
                    status_code=502,
                )
            result["cookie"] = cookie
            try:
                account_status = await _bilibili_account_status(cookie)
                if account_status.get("logged_in"):
                    result["profile"] = account_status.get("profile")
                    logger.debug(
                        "B 站扫码登录成功并识别账号: key=%s %s",
                        _mask_debug_token(key),
                        _debug_profile_text(account_status.get("profile")),
                    )
                else:
                    result["profile_message"] = account_status.get("message", "")
                    logger.debug(
                        "B 站扫码登录成功但账号未识别: key=%s message=%s",
                        _mask_debug_token(key),
                        result["profile_message"],
                    )
            except Exception as exc:
                logger.debug("B 站扫码成功后查询账号信息失败: %s", exc)
                result["profile_message"] = f"账号信息查询失败: {exc}"
            result["message"] = message or "登录成功"
        return JSONResponse(result)
    except (HttpClientError, TimeoutError) as exc:
        logger.warning("B 站扫码登录状态检查失败: %s", exc)
        return JSONResponse({"ok": False, "error": f"B 站 API 请求失败: {exc}"}, status_code=502)
    except Exception as exc:
        logger.exception("检查 B 站扫码登录状态失败")
        return JSONResponse({"ok": False, "error": f"检查登录状态失败: {exc}"}, status_code=500)


@router.get("/admin/api/bilibili/account")
async def admin_bilibili_account():
    """返回当前配置 Cookie 对应的 B 站账号信息。"""
    try:
        cookie = str(cfg.BILIBILI_MUSIC_CONFIG.get("cookie") or "")
        logger.debug("B 站账号状态接口请求: %s", _cookie_debug_summary(cookie))
        result = await _bilibili_account_status(cookie)
        if result.get("logged_in"):
            logger.debug("B 站账号状态接口响应: logged_in=True %s", _debug_profile_text(result.get("profile")))
        else:
            logger.debug("B 站账号状态接口响应: logged_in=False message=%s", result.get("message", ""))
        return JSONResponse(result)
    except (HttpClientError, TimeoutError) as exc:
        logger.warning("B 站账号状态查询失败: %s", exc)
        return JSONResponse({"ok": True, "logged_in": False, "message": f"B 站 API 请求失败: {exc}"})
    except Exception as exc:
        logger.warning("B 站账号状态查询异常: %s", exc, exc_info=True)
        return JSONResponse({"ok": True, "logged_in": False, "message": f"账号状态查询失败: {exc}"})


@router.post("/admin/api/config/reset")
async def admin_reset_config_overrides(request: Request, runtime: WebRuntimeDep):
    previous_admin_path = cfg.admin_path()
    try:
        changed = await asyncio.to_thread(cfg.reload_config_from_file)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"重新加载 {cfg.CONFIG_SOURCE_NAME} 失败: {exc}"}, status_code=500)

    errors: list[str] = []
    synced = await _sync_runtime_after_config_change(
        set(changed),
        runtime,
        errors=errors,
        full_reload=True,
    )
    warning = synced["sync_warning"]
    web_listen = synced["web_listen"]
    oopz_proxy = synced["oopz_proxy"]
    restart_hint = _restart_hint_for(web_listen, oopz_proxy)
    base_message = f"已从 {cfg.CONFIG_SOURCE_NAME} 重新加载"
    suffixes = [part for part in (warning, restart_hint) if part]
    full_message = "。".join([base_message, *suffixes]) if suffixes else base_message

    runtime_payload: dict[str, Any] = {
        "music_area": await _music_area_context(),
        "music_platforms": synced["music_platforms"],
        "playing_state": synced["playing_state"],
        "web_listen": web_listen,
        "oopz_proxy": oopz_proxy,
    }
    if synced["area_join_notify"] is not None:
        runtime_payload["area_join_notify"] = synced["area_join_notify"]

    response = JSONResponse({
        "ok": len(errors) == 0,
        "errors": errors,
        "config_source": cfg.CONFIG_SOURCE_NAME,
        "env_locked": cfg.env_locked_fields(),
        "message": full_message,
        "sync_warning": warning,
        "restart_required": synced["restart_required"],
        "restart_fields": synced["restart_fields"],
        "music_platforms": synced["music_platforms"],
        "config": cfg.config_snapshot(),
        "schema": cfg.config_field_schema(),
        "runtime": runtime_payload,
    })
    _migrate_admin_session_cookie(request, response, previous_admin_path)
    return response


def _parse_oopz_login_payload(body: dict[str, Any]) -> tuple[str, str, float]:
    if not isinstance(body, dict):
        body = {}
    phone = str(body.get("phone", "") or "").strip()
    password = str(body.get("password", "") or "")
    oopz_config = getattr(cfg, "OOPZ_CONFIG", {}) or {}
    if not phone:
        phone = str(oopz_config.get("login_phone") or "").strip()
    if not password:
        password = str(oopz_config.get("login_password") or "")
    try:
        timeout = float(body.get("timeout", 90) or 90)
    except (TypeError, ValueError):
        timeout = 90.0
    return phone, password, max(30.0, min(timeout, 180.0))


def _mask_oopz_credential(value: object, *, keep: int = 4) -> str:
    text = str(value or "")
    if len(text) <= keep * 2:
        return "*" * len(text)
    return f"{text[:keep]}***{text[-keep:]}"


@router.post("/admin/api/oopz/login")
async def admin_oopz_login(request: Request):
    if _oopz_login_lock.locked():
        return JSONResponse({"ok": False, "error": "OOPZ 登录任务正在执行"}, status_code=409)

    phone, password, timeout = _parse_oopz_login_payload(await read_json_body(request))

    from oopz_sdk.auth import login_with_password
    from oopz_sdk.exceptions import OopzPasswordLoginError

    from infrastructure.oopz.credentials import persist_credentials

    async with _oopz_login_lock:
        try:
            credentials = await login_with_password(phone, password, timeout=timeout)
            runtime, saved = await _refresh_oopz_runtime(
                credentials,
                persist=partial(persist_credentials, login_phone=phone),
                login_account=(phone, password),
            )
            return JSONResponse({
                "ok": True,
                "saved": saved,
                "credentials": {
                    "person_uid": _mask_oopz_credential(credentials.person_uid),
                    "device_id": _mask_oopz_credential(credentials.device_id),
                    "jwt_token": _mask_oopz_credential(credentials.jwt_token, keep=10),
                    "private_key": bool(credentials.private_key_pem),
                    "app_version": credentials.app_version,
                    "expires_at": credentials.expires_at,
                    "expires_in_seconds": credentials.expires_in_seconds,
                },
                "restart_required": False,
                "runtime": runtime,
                "message": "OOPZ 登录成功，已保存到: " + ("、".join(saved) if saved else "运行时"),
            })
        except OopzPasswordLoginError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            logger.exception("后台 OOPZ 账号密码登录失败")
            return JSONResponse({"ok": False, "error": f"OOPZ 登录失败: {exc}"}, status_code=500)


@router.get("/admin/api/playing-state")
async def admin_get_playing_state():
    return JSONResponse({"ok": True, **_playing_state_snapshot(_playing_state_manager())})


@router.get("/admin/api/playing-state/icon")
async def admin_probe_playing_state_icon(game_id: int = Query(..., ge=0, le=999999)):
    manager = _playing_state_manager()
    result = await manager.probe_game_icon(game_id)
    return JSONResponse({"ok": True, **result, "playing_state": _playing_state_snapshot(manager)})


@router.post("/admin/api/playing-state")
async def admin_update_playing_state(request: Request):
    body = await read_json_body(request)
    action = str(body.get("action") or "").strip().lower()
    persist = bool(body.get("persist", True))
    patch: dict[str, Any] = {}
    prefer_over_song = False
    if action == "clear":
        patch = {"default_display": "", "default_text": "", "default_game_id": 0}
        prefer_over_song = True
    else:
        for key in ("enabled", "sync_music", "default_display", "default_text", "default_game_id", "default_music_app"):
            if key in body:
                patch[key] = body[key]
        if any(k in patch for k in ("default_display", "default_text", "default_game_id", "default_music_app")):
            prefer_over_song = True

    manager = _playing_state_manager()
    applied, errors = await manager.update_and_persist(
        patch,
        persist=persist,
        prefer_over_song=prefer_over_song,
        force=True,
    )
    snapshot = _playing_state_snapshot(manager)
    saved = "动态配置已保存" if persist else "动态配置已应用到当前进程"
    return JSONResponse(
        {
            "ok": len(errors) == 0,
            "applied": applied,
            "errors": errors,
            "message": f"{saved}。{snapshot['sync_summary']}" if not errors else "；".join(errors),
            **snapshot,
        },
        status_code=200 if not errors else 400,
    )


__all__ = ["router"]
