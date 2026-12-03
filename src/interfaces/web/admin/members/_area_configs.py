"""域独立配置（area_configs）的增删查改与持久化。"""

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from infrastructure.config.area_config import AreaConfig, AreaConfigRegistry, get_area_registry
from infrastructure.config.file_store import config_file_write_lock
from interfaces.web.admin.shared import (
    cfg,
    read_json_body,
)

router = APIRouter()


@router.get("/admin/api/area-configs")
def admin_area_configs_list():
    """返回所有域的独立配置。"""
    reg = get_area_registry()
    configs = reg.export_all()
    return JSONResponse({"ok": True, "configs": configs})


@router.get("/admin/api/area-configs/{area_id}")
def admin_area_config_get(area_id: str):
    reg = get_area_registry()
    if not reg.is_configured(area_id):
        return JSONResponse({"ok": True, "configured": False, "config": {}})
    c = reg.get(area_id)
    return JSONResponse({"ok": True, "configured": True, "config": AreaConfigRegistry.config_to_dict(c)})


@router.post("/admin/api/area-configs/{area_id}")
async def admin_area_config_save(area_id: str, request: Request):
    """创建或更新域配置并持久化。"""
    body = await read_json_body(request)
    area_id = area_id.strip()
    if not area_id:
        return JSONResponse({"ok": False, "error": "area_id 不能为空"}, status_code=400)

    try:
        updated = AreaConfig.from_dict(area_id, body)
    except (TypeError, ValueError) as exc:
        return JSONResponse({"ok": False, "error": f"域配置无效: {exc}"}, status_code=400)
    return await asyncio.to_thread(_persist_area_config, area_id, updated)


def _persist_area_config(area_id: str, updated: AreaConfig | None) -> JSONResponse:
    with config_file_write_lock():
        reg = get_area_registry()
        try:
            saved = cfg.read_area_overrides()
            if updated is None:
                saved.pop(area_id, None)
            else:
                saved[area_id] = AreaConfigRegistry.config_to_dict(updated)
            cfg.write_area_overrides(saved)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"保存域配置失败: {exc}"}, status_code=500)
        if updated is None:
            return JSONResponse({"ok": True, "removed": reg.remove_config(area_id)})
        reg.set_config(updated)
        return JSONResponse({"ok": True, "config": saved[area_id]})


@router.delete("/admin/api/area-configs/{area_id}")
def admin_area_config_delete(area_id: str):
    """删除域的独立配置。"""
    return _persist_area_config(area_id.strip(), None)
