from collections.abc import Callable
from dataclasses import asdict, dataclass

from fastapi import APIRouter, FastAPI


@dataclass(frozen=True)
class AdminNavItem:
    key: str
    href: str
    label: str


_admin_nav: dict[object, AdminNavItem] = {}


def admin_navigation() -> list[dict[str, str]]:
    return [asdict(item) for item in tuple(_admin_nav.values())]


def rewrite_admin_href(href: str, admin_base: str) -> str:
    if admin_base == "/admin":
        return href
    if href == "/admin":
        return admin_base
    if href.startswith("/admin/"):
        return admin_base + href[len("/admin") :]
    return href


def admin_navigation_for_base(admin_base: str) -> list[dict[str, str]]:
    return [
        {**item, "href": rewrite_admin_href(str(item.get("href", "")), admin_base)}
        for item in admin_navigation()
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
    if admin_nav is not None:
        _admin_nav[registration] = admin_nav

    def unregister() -> None:
        registered = {id(route) for route in routes}
        app.router.routes[:] = [route for route in app.router.routes if id(route) not in registered]
        app.openapi_schema = None
        _admin_nav.pop(registration, None)

    return unregister
