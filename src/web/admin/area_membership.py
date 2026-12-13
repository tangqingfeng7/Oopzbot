"""Bot 域成员关系管理端点。"""

from __future__ import annotations

import re

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from bot.area_invite_inbox import extract_area_invite_codes
from web.admin.shared import (
    _invalidate_members_cache,
    _require_sender,
    read_json_body,
    require_sender,
)
from web.admin.shared._area import _forget_area

router = APIRouter()

_AREA_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
_ACTIVE_INVITE_STATUS = "INVITE_NORMAL"


def _invalidate_area_caches(area: str) -> None:
    from web.admin.channels import _channels_cache
    from web.admin.members import _area_meta_cache, _areas_cache

    _areas_cache.invalidate("all")
    _area_meta_cache.invalidate(area)
    _channels_cache.invalidate(area)
    _invalidate_members_cache()


async def _resolve_join_target(sender, raw: str) -> tuple[str, str, int, str]:
    """解析用户输入的域 ID、数字域号或邀请链接，返回 ``(area_id, area_name, err_status, err_msg)``。"""
    codes = extract_area_invite_codes(raw)
    if codes:
        try:
            detail = await sender.get_area_invite_detail(codes[0])
        except Exception as exc:
            return "", "", 502, f"识别邀请链接失败: {exc}"
        if not isinstance(detail, dict) or detail.get("error"):
            err = detail.get("error") if isinstance(detail, dict) else "邀请信息返回格式异常"
            return "", "", 502, f"识别邀请链接失败: {err}"
        area_id = str(detail.get("area") or "").strip()
        status = str(detail.get("status") or "").strip()
        if not bool(detail.get("isAreaInvite")) or not area_id:
            return "", "", 400, "该链接不是有效的 Oopz 域邀请"
        if status != _ACTIVE_INVITE_STATUS:
            return "", "", 409, f"该域邀请当前不可用（{status or '未知状态'}）"
        return area_id, str(detail.get("areaName") or "").strip(), 0, ""

    if raw.isdigit():
        if len(raw) < 4 or len(raw) > 20:
            return "", "", 400, "请输入有效的数字域号或域 ID"
        try:
            found = await sender.bot.rest.transport.request_data(
                "GET",
                "/client/v1/area/v1/find",
                params={"code": raw},
            )
        except Exception as exc:
            return "", "", 502, f"按域号查询失败: {exc}"
        if isinstance(found, dict) and str(found.get("id") or "").strip():
            return str(found["id"]).strip(), str(found.get("name") or "").strip(), 0, ""
        return "", "", 404, f"未找到域号为 {raw} 的域"

    if _AREA_ID_RE.fullmatch(raw):
        return raw, "", 0, ""

    return "", "", 400, "请输入有效的域 ID、数字域号或 Oopz 邀请链接"


@router.post("/admin/api/areas/join")
@require_sender
async def admin_join_area(request: Request):
    sender = _require_sender()
    body = await read_json_body(request)
    raw = str(body.get("area") or "").strip()
    if not raw:
        return JSONResponse({"ok": False, "error": "请输入域 ID、数字域号或邀请链接"}, status_code=400)

    area_id, area_name, err_status, err_msg = await _resolve_join_target(sender, raw)
    if err_status:
        return JSONResponse({"ok": False, "error": err_msg}, status_code=err_status)

    try:
        joined_areas = await sender.bot.areas.get_joined_areas()
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    existing = next((item for item in joined_areas if item.area_id.strip() == area_id), None)
    if existing is not None:
        return JSONResponse(
            {"ok": False, "error": f"Bot 已经加入「{existing.name or area_name or area_id}」", "area": area_id},
            status_code=409,
        )

    try:
        result = await sender.bot.areas.enter_area(area=area_id, recover=False)
        if not result.ok:
            raise RuntimeError(result.message or "Oopz 拒绝了请求")
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"加入域失败: {exc}"}, status_code=502)

    _invalidate_area_caches(area_id)

    if not area_name:
        try:
            refreshed = await sender.bot.areas.get_joined_areas()
            matched = next((item for item in refreshed if item.area_id.strip() == area_id), None)
            if matched is not None and matched.name:
                area_name = matched.name
        except Exception:
            pass

    display_name = area_name or area_id
    return {
        "ok": True,
        "area": area_id,
        "name": display_name,
        "message": result.message or f"Bot 已加入「{display_name}」",
    }


@router.post("/admin/api/areas/leave")
@require_sender
async def admin_leave_area(request: Request):
    sender = _require_sender()
    body = await read_json_body(request)
    area = str(body.get("area") or "").strip()
    if not area:
        return JSONResponse({"ok": False, "error": "缺少域 ID"}, status_code=400)

    try:
        joined_areas = await sender.bot.areas.get_joined_areas()
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    joined = next(
        (item for item in joined_areas if item.area_id.strip() == area),
        None,
    )
    if joined is None:
        return JSONResponse(
            {"ok": False, "error": "Bot 当前未加入该域"},
            status_code=404,
        )

    try:
        result = await sender.bot.areas.leave_area(area)
        if not result.ok:
            raise RuntimeError(result.message or "Oopz 拒绝了请求")
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"退出域失败: {exc}"}, status_code=502)

    area_name = joined.name or area
    _invalidate_area_caches(area)
    await _forget_area(area)
    return {
        "ok": True,
        "area": area,
        "message": result.message or f"Bot 已退出「{area_name}」",
    }


__all__ = ["router"]
