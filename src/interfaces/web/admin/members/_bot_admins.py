import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from infrastructure.config.area_config import get_area_registry
from infrastructure.config.file_store import config_file_write_lock
from infrastructure.config.settings import ADMIN_UIDS
from interfaces.web.admin.shared import (
    cfg,
    get_resolver,
    logger,
    read_json_body,
)

router = APIRouter()


@router.get("/admin/api/bot-admins")
def admin_bot_admins_list():
    """返回当前 Bot 管理员 UID 列表。"""
    resolver = get_resolver()
    items = []
    for uid in ADMIN_UIDS:
        items.append({"uid": uid, "name": resolver.user(uid) or uid[:12]})
    return JSONResponse({"ok": True, "admins": items, "uids": list(ADMIN_UIDS)})


def _add_admin_uid_locked(uid: str) -> bool:
    with config_file_write_lock():
        if uid in ADMIN_UIDS:
            return False
        ADMIN_UIDS.append(uid)
        try:
            _persist_admin_uids(ADMIN_UIDS)
        except Exception:
            if uid in ADMIN_UIDS:
                ADMIN_UIDS.remove(uid)
            raise
        get_area_registry().sync_global_defaults()
        return True


def _remove_admin_uid_locked(uid: str) -> bool:
    with config_file_write_lock():
        if uid not in ADMIN_UIDS:
            return False
        ADMIN_UIDS.remove(uid)
        try:
            _persist_admin_uids(ADMIN_UIDS)
        except Exception:
            if uid not in ADMIN_UIDS:
                ADMIN_UIDS.append(uid)
            raise
        get_area_registry().sync_global_defaults()
        return True


@router.post("/admin/api/bot-admins")
async def admin_bot_admins_add(request: Request):
    """将指定 UID 添加为 Bot 管理员。"""
    body = await read_json_body(request)
    uid = str(body.get("uid", "")).strip()
    if not uid:
        return JSONResponse({"ok": False, "error": "uid 不能为空"}, status_code=400)
    try:
        added = await asyncio.to_thread(_add_admin_uid_locked, uid)
    except Exception as exc:
        logger.exception("保存 Bot 管理员列表失败")
        return JSONResponse({"ok": False, "error": f"保存 {cfg.CONFIG_SOURCE_NAME} 失败: {exc}"}, status_code=500)
    if not added:
        return JSONResponse({"ok": True, "message": "该用户已是管理员"})
    resolver = get_resolver()
    name = resolver.user(uid) or uid[:12]
    logger.info("Bot 管理员已添加: %s (%s)", name, uid[:12])
    return JSONResponse({"ok": True, "message": f"已将 {name} 设为管理员，并写入 {cfg.CONFIG_SOURCE_NAME}"})


@router.delete("/admin/api/bot-admins/{uid}")
def admin_bot_admins_remove(uid: str):
    """移除指定 UID 的 Bot 管理员权限。"""
    uid = uid.strip()
    try:
        removed = _remove_admin_uid_locked(uid)
    except Exception as exc:
        logger.exception("保存 Bot 管理员列表失败")
        return JSONResponse({"ok": False, "error": f"保存 {cfg.CONFIG_SOURCE_NAME} 失败: {exc}"}, status_code=500)
    if not removed:
        return JSONResponse({"ok": False, "error": "该用户不是管理员"}, status_code=404)
    resolver = get_resolver()
    name = resolver.user(uid) or uid[:12]
    logger.info("Bot 管理员已移除: %s (%s)", name, uid[:12])
    return JSONResponse({"ok": True, "message": f"已移除 {name} 的管理员权限，并写入 {cfg.CONFIG_SOURCE_NAME}"})


def _persist_admin_uids(uids: list) -> None:
    cfg.persist_admin_uids(list(uids))
