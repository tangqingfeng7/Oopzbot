from collections.abc import Callable

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, JSONResponse

from interfaces.web.admin.shared._pages import render_admin_page

_PAGE = {
    "page_title": "关键词回复 · Oopz",
    "page_id": "keyword-reply",
}


def build_router(current_replies: Callable[[], dict[str, str]]) -> APIRouter:
    """保存走通用插件配置接口，这里只提供页面和当前生效的关键词。"""
    router = APIRouter()

    @router.get("/admin/keyword-reply", response_class=HTMLResponse)
    def admin_keyword_reply_page():
        return render_admin_page(_PAGE)

    @router.get("/admin/api/keyword-replies")
    def admin_keyword_replies():
        return JSONResponse({"ok": True, "keyword_replies": current_replies()})

    return router
