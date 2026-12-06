"""管理后台运行时访问器：从当前请求绑定的 ``WebRuntimeState`` 读取依赖。"""

from __future__ import annotations

import functools
import inspect
from typing import TYPE_CHECKING, Any

from fastapi.responses import JSONResponse

import interfaces.web.web_player_config as cfg
from infrastructure.redis.protocol import PlaybackCommandStore, RedisDataStore
from interfaces.web.runtime import current_runtime

if TYPE_CHECKING:
    from infrastructure.oopz.sender_gateway import SenderGateway


def require_sender(func):
    """端点守卫装饰器：sender 未就绪时统一返回 503。

    收口各成员/频道/消息端点中重复的「sender 未初始化」检查；装饰后端点体内的
    ``_get_sender()`` 必为非空。须置于 ``@router.*`` 之下（让路由注册到本包装器），
    用 ``functools.wraps`` 保留原签名以便 FastAPI 正确解析路径/查询参数。
    """
    unavailable = {"ok": False, "error": "sender 未初始化"}

    if inspect.iscoroutinefunction(func):
        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            if not _get_sender():
                return JSONResponse(unavailable, status_code=503)
            return await func(*args, **kwargs)

        return async_wrapper

    @functools.wraps(func)
    def sync_wrapper(*args, **kwargs):
        if not _get_sender():
            return JSONResponse(unavailable, status_code=503)
        return func(*args, **kwargs)

    return sync_wrapper


async def _get_redis() -> RedisDataStore:
    return await current_runtime().get_redis()


def _get_sender() -> SenderGateway | None:
    return current_runtime().sender


def _require_sender() -> SenderGateway:
    """返回已初始化的 sender。"""
    sender = _get_sender()
    if sender is None:
        raise RuntimeError("sender 未初始化；该端点必须由 require_sender 守卫")
    return sender


def _get_oopz_client():
    return current_runtime().oopz_client


def _get_netease():
    return current_runtime().get_netease()


def _get_started_at() -> float:
    return current_runtime().started_at


def _admin_enabled() -> bool:
    return cfg.admin_enabled()


def _get_liked_ids_cache() -> list[Any]:
    return current_runtime().get_liked_ids_cache()


def _get_plugin_runtime():
    return current_runtime().plugins


def _set_liked_ids_cache(value: list[Any]) -> None:
    if not value:
        current_runtime().clear_liked_cache()
    else:
        current_runtime().set_liked_ids_cache(value)


async def _execute_control_action(
    action: str,
    body: dict[str, Any],
    redis_client: PlaybackCommandStore,
    area: str = "",
) -> dict[str, Any]:
    return await current_runtime().execute_control_action(
        action,
        body,
        redis_client,
        area=area,
    )


async def _execute_queue_action(
    action: str,
    index: object,
    redis_client: PlaybackCommandStore,
    area: str,
    expected_token: str = "",
) -> dict[str, Any]:
    return await current_runtime().execute_queue_action(
        action,
        index,
        redis_client,
        area=area,
        expected_token=expected_token,
    )


async def _add_song_to_queue(body: dict[str, Any], area: str = "") -> dict[str, Any]:
    return await current_runtime().add_song_to_queue(body, area=area)


__all__ = [
    "_add_song_to_queue",
    "_admin_enabled",
    "_execute_control_action",
    "_execute_queue_action",
    "_get_liked_ids_cache",
    "_get_netease",
    "_get_oopz_client",
    "_get_plugin_runtime",
    "_get_redis",
    "_get_sender",
    "_get_started_at",
    "_require_sender",
    "_set_liked_ids_cache",
    "require_sender",
]
