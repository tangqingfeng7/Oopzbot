import asyncio
import json
import mimetypes
import os

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from domain.plugins.base import normalize_plugin_name
from infrastructure.config.constants import BOT_VERSION, PLUGIN_UI_API_VERSION
from infrastructure.config.paths import PROJECT_ROOT
from infrastructure.runtime.plugin_runtime.loader import (
    DEFAULT_PLUGIN_CONFIG_DIR,
    get_plugin_config_schema,
    plugin_config_path,
)
from infrastructure.runtime.plugin_runtime.market import resolve_plugin_admin_ui_file
from interfaces.web.admin.shared import _get_plugin_runtime, read_json_body
from interfaces.web.runtime import current_runtime

router = APIRouter()

_UI_MEDIA_TYPES: dict[str, str] = {
    ".mjs": "text/javascript; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
}


def _get_plugin_host():
    return current_runtime().plugin_host


def _descriptor_to_dict(d) -> dict:
    return {
        "name": d.name,
        "description": d.description,
        "version": d.version,
        "author": d.author,
        "builtin": d.builtin,
        "mention_prefixes": list(d.mention_prefixes),
        "slash_commands": list(d.slash_commands),
        "is_public_command": d.is_public_command,
    }


def _validate_plugin_name(name: str) -> str | JSONResponse:
    normalized = normalize_plugin_name(name)
    if not normalized:
        return JSONResponse(
            {"ok": False, "error": "插件名不合法，仅支持字母/数字/下划线"},
            status_code=400,
        )
    return normalized


# ---------------------------------------------------------------------------
# 插件管理 API（静态路径需排在 {name} 参数路由之前）
# ---------------------------------------------------------------------------


@router.get("/admin/api/plugins")
async def admin_plugins_list():
    runtime = _get_plugin_runtime()
    if not runtime:
        return JSONResponse({"ok": False, "error": "插件运行时未初始化"}, status_code=503)

    loaded = [_descriptor_to_dict(d) for d in runtime.list_descriptors()]
    loaded_by_name = {d["name"]: d for d in loaded}
    desired = runtime.desired_plugin_names()
    desired_set = set(desired)

    discovered = await asyncio.to_thread(runtime.discover)
    available = [n for n in discovered if n not in loaded_by_name]

    market = getattr(runtime, "market", None)
    installed_map = await asyncio.to_thread(market.list_installed) if market is not None else {}
    installed_list: list[dict] = []
    for name in discovered:
        disk_info = installed_map.get(name, {})
        loaded_info = loaded_by_name.get(name)
        installed_list.append(
            {
                "name": name,
                "origin": disk_info.get("origin", "local"),
                "version": (
                    (loaded_info.get("version") if loaded_info else "")
                    or disk_info.get("version")
                    or ""
                ),
                "description": (
                    (loaded_info.get("description") if loaded_info else "")
                    or disk_info.get("description")
                    or ""
                ),
                "author": (
                    (loaded_info.get("author") if loaded_info else "")
                    or disk_info.get("author")
                    or ""
                ),
                "source_id": disk_info.get("source_id", ""),
                "installed_at": disk_info.get("installed_at", ""),
                "updated_at": disk_info.get("updated_at", ""),
                "loaded": loaded_info is not None,
                "desired": name in desired_set,
                "builtin": bool(loaded_info.get("builtin")) if loaded_info else False,
                "mention_prefixes": loaded_info.get("mention_prefixes", []) if loaded_info else [],
                "slash_commands": loaded_info.get("slash_commands", []) if loaded_info else [],
                "compatible": disk_info.get("compatible", True),
                "compatibility_error": disk_info.get("compatibility_error", ""),
                "missing_dependencies": disk_info.get("missing_dependencies", []),
                "has_admin_ui": bool(disk_info.get("has_admin_ui", False)),
            }
        )

    return JSONResponse(
        {
            "ok": True,
            "loaded": loaded,
            "plugins": loaded,
            "available": available,
            "installed": installed_list,
            "loaded_count": len(loaded),
            "available_count": len(available),
            "installed_count": len(installed_list),
            "enabled_plugins": [item["name"] for item in loaded],
            "desired_plugins": desired,
            "plugins_dir": getattr(runtime, "plugins_dir", ""),
            "bot_version": BOT_VERSION,
            "ui_api_version": PLUGIN_UI_API_VERSION,
        }
    )


@router.get("/admin/api/plugins/market")
async def admin_plugin_market_catalog(
    refresh: bool = Query(False),
    source: str = Query(""),
    q: str = Query(""),
):
    runtime = _get_plugin_runtime()
    if not runtime:
        return JSONResponse({"ok": False, "error": "插件运行时未初始化"}, status_code=503)
    try:
        catalog = await runtime.market.fetch_catalog(
            force_refresh=refresh,
            source_id=source or None,
            keyword=q,
            runtime=runtime,
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"拉取插件市场目录失败: {exc}"}, status_code=502)
    return JSONResponse({"ok": True, **catalog})


@router.get("/admin/api/plugins/market/settings")
def admin_plugin_market_settings_get():
    runtime = _get_plugin_runtime()
    if not runtime:
        return JSONResponse({"ok": False, "error": "插件运行时未初始化"}, status_code=503)
    return JSONResponse({"ok": True, "settings": runtime.market.get_settings()})


@router.post("/admin/api/plugins/market/settings")
async def admin_plugin_market_settings_save(request: Request):
    runtime = _get_plugin_runtime()
    if not runtime:
        return JSONResponse({"ok": False, "error": "插件运行时未初始化"}, status_code=503)
    body = await read_json_body(request)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "请求体必须是 JSON 对象"}, status_code=400)
    payload = body.get("settings", body)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "settings 必须是 JSON 对象"}, status_code=400)
    try:
        updated = await asyncio.to_thread(runtime.market.update_settings, payload)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"保存插件市场配置失败: {exc}"}, status_code=500)
    restart_required = bool(updated.get("plugins_dir_restart_required"))
    message = (
        "插件市场配置已保存（插件存放目录变更将在重启后生效）"
        if restart_required
        else "插件市场配置已保存"
    )
    return JSONResponse(
        {
            "ok": True,
            "message": message,
            "restart_required": restart_required,
            "settings": updated,
        }
    )


@router.post("/admin/api/plugins/market/install")
async def admin_plugin_market_install(request: Request):
    runtime = _get_plugin_runtime()
    host = _get_plugin_host()
    if not runtime:
        return JSONResponse({"ok": False, "error": "插件运行时未初始化"}, status_code=503)
    body = await read_json_body(request)
    plugin_id = str(body.get("plugin_id") or body.get("name") or "").strip()
    source_id = str(body.get("source_id") or "").strip() or None
    validated = _validate_plugin_name(plugin_id)
    if isinstance(validated, JSONResponse):
        return validated
    result = await runtime.market.install(
        validated,
        source_id=source_id,
        runtime=runtime,
        handler=host,
    )
    status_code = 200 if result.ok else 400
    return JSONResponse(result.to_dict(), status_code=status_code)


@router.post("/admin/api/plugins/market/update")
async def admin_plugin_market_update(request: Request):
    runtime = _get_plugin_runtime()
    host = _get_plugin_host()
    if not runtime:
        return JSONResponse({"ok": False, "error": "插件运行时未初始化"}, status_code=503)
    body = await read_json_body(request)
    if body.get("all"):
        summary = await runtime.market.update_all(runtime=runtime, handler=host)
        return JSONResponse(summary)
    plugin_id = str(body.get("plugin_id") or body.get("name") or "").strip()
    source_id = str(body.get("source_id") or "").strip() or None
    validated = _validate_plugin_name(plugin_id)
    if isinstance(validated, JSONResponse):
        return validated
    result = await runtime.market.update(
        validated,
        source_id=source_id,
        runtime=runtime,
        handler=host,
    )
    status_code = 200 if result.ok else 400
    return JSONResponse(result.to_dict(), status_code=status_code)


@router.post("/admin/api/plugins/{name}/load")
async def admin_plugin_load(name: str):
    plugin_name = _validate_plugin_name(name)
    if isinstance(plugin_name, JSONResponse):
        return plugin_name
    runtime = _get_plugin_runtime()
    host = _get_plugin_host()
    if not runtime:
        return JSONResponse({"ok": False, "error": "插件运行时未初始化"}, status_code=503)
    result = await runtime.load(plugin_name, handler=host)
    if not result.ok:
        return JSONResponse({"ok": False, "error": result.message, "code": result.code.value})
    return JSONResponse({"ok": True, "message": result.message})


@router.post("/admin/api/plugins/{name}/unload")
async def admin_plugin_unload(name: str):
    plugin_name = _validate_plugin_name(name)
    if isinstance(plugin_name, JSONResponse):
        return plugin_name
    runtime = _get_plugin_runtime()
    host = _get_plugin_host()
    if not runtime:
        return JSONResponse({"ok": False, "error": "插件运行时未初始化"}, status_code=503)
    result = await runtime.unload(plugin_name, handler=host)
    if not result.ok:
        return JSONResponse({"ok": False, "error": result.message, "code": result.code.value})
    return JSONResponse({"ok": True, "message": result.message})


@router.post("/admin/api/plugins/{name}/update")
async def admin_plugin_update_one(name: str, request: Request):
    plugin_name = _validate_plugin_name(name)
    if isinstance(plugin_name, JSONResponse):
        return plugin_name
    runtime = _get_plugin_runtime()
    host = _get_plugin_host()
    if not runtime:
        return JSONResponse({"ok": False, "error": "插件运行时未初始化"}, status_code=503)
    body = await read_json_body(request)
    source_id = str(body.get("source_id") or "").strip() or None if isinstance(body, dict) else None
    result = await runtime.market.update(
        plugin_name,
        source_id=source_id,
        runtime=runtime,
        handler=host,
    )
    status_code = 200 if result.ok else 400
    return JSONResponse(result.to_dict(), status_code=status_code)


@router.post("/admin/api/plugins/{name}/remove")
async def admin_plugin_remove(name: str, request: Request):
    plugin_name = _validate_plugin_name(name)
    if isinstance(plugin_name, JSONResponse):
        return plugin_name
    runtime = _get_plugin_runtime()
    host = _get_plugin_host()
    if not runtime:
        return JSONResponse({"ok": False, "error": "插件运行时未初始化"}, status_code=503)
    body = await read_json_body(request)
    purge_config = bool(body.get("purge_config", False)) if isinstance(body, dict) else False
    result = await runtime.market.remove(
        plugin_name,
        runtime=runtime,
        handler=host,
        purge_config=purge_config,
    )
    status_code = 200 if result.ok else 400
    return JSONResponse(result.to_dict(), status_code=status_code)


@router.post("/admin/api/plugins/{name}/reload-config")
async def admin_plugin_reload_config(name: str):
    plugin_name = _validate_plugin_name(name)
    if isinstance(plugin_name, JSONResponse):
        return plugin_name
    runtime = _get_plugin_runtime()
    host = _get_plugin_host()
    if not runtime:
        return JSONResponse({"ok": False, "error": "插件运行时未初始化"}, status_code=503)
    result = await runtime.reload_config(plugin_name, handler=host)
    if not result.ok:
        return JSONResponse({"ok": False, "error": result.message, "code": result.code.value})
    return JSONResponse({"ok": True, "message": result.message})


@router.get("/admin/api/plugins/{name}/ui/{file_path:path}")
def admin_plugin_ui_asset(name: str, file_path: str):
    """安全托管插件自带的动态后台前端模块（受后台鉴权与 admin_path 重写保护）。"""
    plugin_name = _validate_plugin_name(name)
    if isinstance(plugin_name, JSONResponse):
        return plugin_name
    runtime = _get_plugin_runtime()
    plugins_dir = getattr(runtime, "plugins_dir", None) if runtime else None
    resolved = resolve_plugin_admin_ui_file(plugin_name, file_path, plugins_dir=plugins_dir)
    if resolved is None:
        return JSONResponse({"ok": False, "error": "插件前端资源不存在"}, status_code=404)
    suffix = resolved.suffix.lower()
    media_type = _UI_MEDIA_TYPES.get(suffix) or mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
    return FileResponse(
        path=str(resolved),
        media_type=media_type,
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/admin/api/plugins/{name}/config")
def admin_plugin_config_get(name: str):
    plugin_name = _validate_plugin_name(name)
    if isinstance(plugin_name, JSONResponse):
        return plugin_name
    config_dir = os.path.join(PROJECT_ROOT, DEFAULT_PLUGIN_CONFIG_DIR)
    config_path = plugin_config_path(plugin_name, DEFAULT_PLUGIN_CONFIG_DIR)
    config_data = {}
    if os.path.isfile(config_path):
        try:
            with open(config_path, encoding="utf-8") as f:
                config_data = json.load(f)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"读取配置失败: {exc}"})

    runtime = _get_plugin_runtime()
    schema_data = get_plugin_config_schema(
        plugin_name,
        registry=runtime.registry if runtime else None,
        plugins_dir=getattr(runtime, "plugins_dir", None) if runtime else None,
        config_dir=DEFAULT_PLUGIN_CONFIG_DIR,
    )

    return JSONResponse(
        {
            "ok": True,
            "name": plugin_name,
            "config": config_data,
            "config_exists": os.path.isfile(config_path),
            "config_path": os.path.relpath(config_path, config_dir),
            "schema": schema_data,
        }
    )


@router.post("/admin/api/plugins/{name}/config")
async def admin_plugin_config_save(name: str, request: Request):
    plugin_name = _validate_plugin_name(name)
    if isinstance(plugin_name, JSONResponse):
        return plugin_name

    from domain.plugins import PluginConfig, PluginConfigValidationError
    from infrastructure.config.file_store import replace_text_files_atomically

    config_path = plugin_config_path(plugin_name, DEFAULT_PLUGIN_CONFIG_DIR)

    try:
        body = await request.json()
        config_data = body.get("config", body) if isinstance(body, dict) else body
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"解析请求体失败: {exc}"}, status_code=400)

    if not isinstance(config_data, dict):
        return JSONResponse({"ok": False, "error": "配置内容必须是 JSON 对象"}, status_code=400)

    runtime = _get_plugin_runtime()
    host = _get_plugin_host()

    async def _save_and_reload() -> JSONResponse:
        loaded_module = runtime.registry.get(plugin_name) if runtime else None
        if loaded_module is not None:
            candidate = PluginConfig.from_mapping(
                plugin_name,
                config_data,
                config_path,
                exists=True,
            )
            try:
                validate_update = getattr(loaded_module, "validate_config_update", None)
                if callable(validate_update):
                    validate_update(candidate)
                else:
                    loaded_module.config_spec.apply(candidate)
            except PluginConfigValidationError as exc:
                return JSONResponse(
                    {"ok": False, "saved": False, "reloaded": False, "error": f"配置校验失败: {exc}"},
                    status_code=400,
                )

        previous_existed = os.path.isfile(config_path)
        previous_text: str | None = None
        if previous_existed:
            try:
                with open(config_path, encoding="utf-8") as old_file:
                    previous_text = old_file.read()
            except OSError:
                previous_text = None

        try:
            serialized = json.dumps(config_data, ensure_ascii=False, indent=2) + "\n"
            await asyncio.to_thread(os.makedirs, os.path.dirname(config_path), exist_ok=True)
            await asyncio.to_thread(replace_text_files_atomically, [(config_path, serialized)])
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "saved": False, "reloaded": False, "error": f"写入配置失败: {exc}"},
                status_code=500,
            )

        reload_msg = ""
        reloaded = False
        if runtime and loaded_module is not None:
            result = await runtime.reload_config(plugin_name, handler=host)
            reload_msg = result.message
            reloaded = bool(result.ok)
            if not result.ok:
                rolled_back = False
                try:
                    if previous_existed and previous_text is not None:
                        await asyncio.to_thread(
                            replace_text_files_atomically, [(config_path, previous_text)]
                        )
                        rolled_back = True
                    elif not previous_existed and os.path.exists(config_path):
                        await asyncio.to_thread(os.remove, config_path)
                        rolled_back = True
                except OSError:
                    rolled_back = False
                return JSONResponse(
                    {
                        "ok": False,
                        "saved": not rolled_back,
                        "reloaded": False,
                        "rolled_back": rolled_back,
                        "reload": reload_msg,
                        "error": reload_msg or "配置热重载失败，已回滚原配置",
                    },
                    status_code=400,
                )

        return JSONResponse(
            {
                "ok": True,
                "saved": True,
                "reloaded": reloaded,
                "message": "配置已保存",
                "reload": reload_msg,
            }
        )

    if runtime is not None:
        async with runtime.plugin_lock(plugin_name):
            return await _save_and_reload()
    return await _save_and_reload()


__all__ = ["router"]
