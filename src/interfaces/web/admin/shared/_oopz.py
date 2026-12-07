from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from oopz_sdk.auth import OopzLoginCredentials

import interfaces.web.web_player_config as cfg
from infrastructure.config.logger import get_logger
from infrastructure.oopz.credentials import credentials_payload

from ._runtime import _get_sender

logger = get_logger("WebPlayerAdmin")

_oopz_login_lock = asyncio.Lock()
_OOPZ_RUNTIME_FIELDS = ("app_version", "device_id", "person_uid", "jwt_token", "credential_phone")


def _oopz_runtime_updates(
    credentials: OopzLoginCredentials | dict[str, Any],
    *,
    login_phone: str = "",
) -> dict[str, Any]:
    """提取可直接同步到 OOPZ_CONFIG 的非敏感字段名集合。"""
    payload = credentials_payload(credentials)
    normalized_phone = str(login_phone or payload.get("credential_phone") or "").strip()
    if normalized_phone:
        payload["credential_phone"] = normalized_phone
    return {
        key: payload.get(key)
        for key in _OOPZ_RUNTIME_FIELDS
        if payload.get(key)
    }


def _apply_oopz_config_updates(
    credentials: OopzLoginCredentials | dict[str, Any],
    *,
    login_phone: str = "",
) -> bool:
    updates = _oopz_runtime_updates(credentials, login_phone=login_phone)
    if not updates:
        return False
    try:
        import infrastructure.config.settings as runtime_config

        runtime_config.OOPZ_CONFIG.update(updates)
        cfg.OOPZ_CONFIG.update(updates)
        return True
    except Exception:
        logger.debug("同步 OOPZ_CONFIG 到运行时失败", exc_info=True)
        return False


def _invalidate_area_caches_on_account_switch() -> None:
    try:
        from interfaces.web.admin.members._members import _area_meta_cache, _areas_cache

        _areas_cache.invalidate()
        _area_meta_cache.invalidate()
    except Exception:
        logger.debug("换号后清理域缓存失败", exc_info=True)


async def _refresh_oopz_runtime(
    credentials: OopzLoginCredentials,
    *,
    persist: Callable[[OopzLoginCredentials], Awaitable[list[str]]] | None = None,
    login_account: tuple[str, str] | None = None,
) -> tuple[dict[str, bool], list[str]]:
    """新 SDK 会话就绪后再保存凭据并刷新内存配置。"""
    gateway = _get_sender()
    login_phone = str(login_account[0] or "").strip() if login_account is not None else ""
    if gateway is None:
        saved = await persist(credentials) if persist is not None else []
        config_updated = _apply_oopz_config_updates(credentials, login_phone=login_phone)
        return {"config": config_updated, "sdk_session": False}, list(saved)
    rebuild = getattr(gateway, "rebuild_credentials", None)
    if rebuild is None:
        raise RuntimeError("当前发送端未绑定会话，无法热更新凭据")
    old_uid = str(getattr(getattr(getattr(gateway, "bot", None), "config", None), "person_uid", "") or "").strip()
    rebuild_kwargs: dict[str, Any] = {}
    if persist is not None:
        rebuild_kwargs["persist"] = persist
    if login_account is not None:
        rebuild_kwargs["login_account"] = login_account
    saved = await rebuild(credentials, **rebuild_kwargs) or []
    config_updated = _apply_oopz_config_updates(credentials, login_phone=login_phone)
    new_uid = str(
        credentials_payload(credentials).get("person_uid")
        or getattr(getattr(getattr(gateway, "bot", None), "config", None), "person_uid", "")
        or ""
    ).strip()
    if new_uid and new_uid != old_uid:
        _invalidate_area_caches_on_account_switch()

    try:
        from infrastructure.oopz.name_resolver import NameResolver

        resolver = NameResolver()
        bind_gateway = getattr(resolver, "bind_gateway", None)
        if bind_gateway is not None:
            result = bind_gateway(gateway)
            if asyncio.iscoroutine(result):
                await result
    except Exception:
        logger.debug("凭据更新后重新绑定名称解析器失败", exc_info=True)

    return {"config": config_updated, "sdk_session": True}, list(saved)


__all__ = [
    "_OOPZ_RUNTIME_FIELDS",
    "_apply_oopz_config_updates",
    "_oopz_login_lock",
    "_oopz_runtime_updates",
    "_refresh_oopz_runtime",
]
