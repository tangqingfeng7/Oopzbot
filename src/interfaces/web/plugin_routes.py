from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass

from fastapi import APIRouter, FastAPI


@dataclass(frozen=True)
class AdminNavItem:
    key: str
    href: str
    label: str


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


def admin_navigation(app: FastAPI | None = None) -> list[dict[str, str]]:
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
) -> list[dict[str, str]]:
    return [
        {**item, "href": rewrite_admin_href(str(item.get("href", "")), admin_base)}
        for item in admin_navigation(app)
    ]


def register_web(
    app: FastAPI,
    router: APIRouter,
    *,
    admin_nav: AdminNavItem | None = None,
) -> Callable[[], None]:
    routes = tuple(router.routes)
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
