"""管理后台路由模块。"""

from fastapi import APIRouter

from . import (
    area_configs,
    area_invites,
    area_membership,
    articles,
    auth,
    bot_admins,
    channels,
    config,
    members,
    messaging,
    music,
    pages,
    plugins,
)


def create_admin_router() -> APIRouter:
    router = APIRouter()
    for module in (
        pages,
        auth,
        config,
        music,
        members,
        bot_admins,
        channels,
        articles,
        messaging,
        area_configs,
        area_invites,
        area_membership,
        plugins,
    ):
        router.include_router(module.router)
    return router


__all__ = ["create_admin_router"]
