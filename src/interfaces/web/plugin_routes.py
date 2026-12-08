from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass

from fastapi import APIRouter, FastAPI

from infrastructure.config.constants import PLUGIN_UI_API_VERSION


@dataclass(frozen=True)
class AdminNavItem:
    key: str
    href: str
    label: str
    ui_module: str = ""
    ui_api_version: int = PLUGIN_UI_API_VERSION
    plugin_name: str = ""
    plugin_version: str = ""


def _nav_store(app: FastAPI) -> dict[object, AdminNavItem]:
    """每个 FastAPI 应用实例持有独立的插件导航表，不跨实例共享。"""
    store = getattr(app.state, "plugin_admin_nav", None)
    if not isinstance(store, dict):
        store = {}
        app.state.plugin_admin_nav = store
    return store


def _resolve_target_app(app: FastAPI | None = None) -> FastAPI | None:
    if app is not None:
        return app
    from interfaces.web.runtime import current_runtime

    runtime_app = current_runtime().app
    if isinstance(runtime_app, FastAPI):
        return runtime_app
    return None


def admin_navigation(app: FastAPI | None = None) -> list[dict[str, object]]:
    target = _resolve_target_app(app)
    if target is None:
        return []
    return [asdict(item) for item in tuple(_nav_store(target).values())]


def rewrite_admin_href(href: str, admin_base: str) -> str:
    if admin_base == "/admin":
        return href
    if href == "/admin":
        return admin_base
    if href.startswith("/admin/"):
        return admin_base + href[len("/admin") :]
    return href


def admin_navigation_for_base(
    admin_base: str,
    *,
    app: FastAPI | None = None,
) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for item in admin_navigation(app):
        entry = dict(item)
        entry["href"] = rewrite_admin_href(str(entry.get("href", "")), admin_base)
        ui_module = str(entry.get("ui_module") or "")
        if ui_module:
            rewritten = rewrite_admin_href(ui_module, admin_base)
            plugin_version = str(entry.get("plugin_version") or "").strip()
            if plugin_version and "v=" not in rewritten:
                sep = "&" if "?" in rewritten else "?"
                rewritten = f"{rewritten}{sep}v={plugin_version}"
            entry["ui_module"] = rewritten
        items.append(entry)
    return items


_RESERVED_CORE_EXACT_PATHS = frozenset({"/", "/health", "/admin", "/admin/api/login"})


def _validate_plugin_routes(routes: tuple) -> None:
    """防止插件路由无意覆盖核心页面或核心 API 前缀。"""
    for route in routes:
        path = str(getattr(route, "path", "") or "")
        if not path:
            continue
        if path in _RESERVED_CORE_EXACT_PATHS or path.startswith("/w/"):
            raise ValueError(f"插件路由不得占用核心保留路径: {path}")
        if path.startswith("/admin/api/") and not path.startswith("/admin/api/plugins/"):
            raise ValueError(f"插件管理 API 必须挂载在 /admin/api/plugins/ 下: {path}")


def register_web(
    app: FastAPI,
    router: APIRouter,
    *,
    admin_nav: AdminNavItem | None = None,
) -> Callable[[], None]:
    routes = tuple(router.routes)
    _validate_plugin_routes(routes)
    app.router.routes.extend(routes)
    app.openapi_schema = None
    registration = object()
    nav_store = _nav_store(app)
    if admin_nav is not None:
        nav_store[registration] = admin_nav

    def unregister() -> None:
        registered = {id(route) for route in routes}
        app.router.routes[:] = [route for route in app.router.routes if id(route) not in registered]
        app.openapi_schema = None
        nav_store.pop(registration, None)

    return unregister
