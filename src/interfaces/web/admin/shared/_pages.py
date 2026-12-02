"""后台 Shell 模板渲染：页面标题、路径前缀与插件导航注入。"""

from __future__ import annotations

import json
import os
import string
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastapi.responses import HTMLResponse

import interfaces.web.web_player_config as cfg
from infrastructure.config.paths import WEB_ASSETS_DIR
from interfaces.web.plugin_routes import admin_navigation_for_base

from ._runtime import _admin_enabled

_ADMIN_SHELL_TEMPLATE: string.Template | None = None
_ADMIN_SHELL_TEMPLATE_MTIME: float | None = None


def _load_admin_template() -> string.Template:
    global _ADMIN_SHELL_TEMPLATE, _ADMIN_SHELL_TEMPLATE_MTIME
    tpl_path = os.path.join(WEB_ASSETS_DIR, "admin", "admin-shell-template.html")
    mtime = os.path.getmtime(tpl_path)
    if _ADMIN_SHELL_TEMPLATE is None or mtime != _ADMIN_SHELL_TEMPLATE_MTIME:
        with open(tpl_path, encoding="utf-8") as f:
            _ADMIN_SHELL_TEMPLATE = string.Template(f.read())
        _ADMIN_SHELL_TEMPLATE_MTIME = mtime
    return _ADMIN_SHELL_TEMPLATE


_ADMIN_PAGES: dict[str, dict[str, str]] = {
    "dashboard": {"page_title": "总览 · Oopz", "page_id": "dashboard"},
    "music": {"page_title": "音乐 · Oopz", "page_id": "music"},
    "config": {"page_title": "配置 · Oopz", "page_id": "config"},
    "stats": {"page_title": "统计 · Oopz", "page_id": "stats"},
    "system": {"page_title": "系统 · Oopz", "page_id": "system"},
    "members": {"page_title": "成员 · Oopz", "page_id": "members"},
    "areas": {"page_title": "域管理 · Oopz", "page_id": "areas"},
    "articles": {"page_title": "帖子 · Oopz", "page_id": "articles"},
    "plugins": {"page_title": "插件 · Oopz", "page_id": "plugins"},
}


def _render_admin_page(page_key: str) -> HTMLResponse:
    return render_admin_page(_ADMIN_PAGES[page_key])


def _bundle_version() -> str:
    bundle_js = Path(WEB_ASSETS_DIR) / "admin" / "bundle" / "admin-app.js"
    try:
        return str(int(bundle_js.stat().st_mtime))
    except OSError:
        return "1"


def render_admin_page(meta: Mapping[str, Any]) -> HTMLResponse:
    if not _admin_enabled():
        return HTMLResponse("管理后台未启用，请在 WEB_PLAYER_CONFIG 中开启。", status_code=404)
    admin_base = cfg.admin_path()
    assets_base = "/admin-assets" if admin_base == "/admin" else f"{admin_base}/_assets"
    nav_items = admin_navigation_for_base(admin_base)
    tpl = _load_admin_template()
    html = tpl.safe_substitute(
        page_title=meta["page_title"],
        page_id=meta["page_id"],
        admin_base=admin_base,
        assets_base=assets_base,
        asset_version=_bundle_version(),
        plugin_navigation=json.dumps(nav_items, ensure_ascii=False).replace("<", "\\u003c"),
    )
    return HTMLResponse(html)


__all__ = [
    "_ADMIN_PAGES",
    "_ADMIN_SHELL_TEMPLATE",
    "_load_admin_template",
    "_render_admin_page",
    "render_admin_page",
]
