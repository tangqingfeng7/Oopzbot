"""管理后台会话令牌的写入与清除。"""

from __future__ import annotations

from typing import Any

import interfaces.web.web_player_config as cfg
from infrastructure.config.logger import get_logger

from ._runtime import _get_redis

logger = get_logger("WebPlayerAdmin")


async def _set_admin_session_token(token: str) -> None:
    ttl = cfg.admin_session_ttl_seconds()
    r = await _get_redis()
    if ttl > 0:
        await r.set(cfg.admin_session_key(token), "1", ex=ttl)
    else:
        await r.set(cfg.admin_session_key(token), "1")


async def _clear_admin_session_token(token: str) -> None:
    if not token:
        return
    try:
        await (await _get_redis()).delete(cfg.admin_session_key(token))
    except Exception:
        logger.debug("清除管理后台会话令牌失败", exc_info=True)


async def _revoke_other_admin_sessions(keep_token: str = "") -> None:
    """修改后台密码后吊销除当前会话外的其他历史管理员会话。"""
    try:
        r: Any = await _get_redis()
        prefix = cfg.admin_session_key("")
        keep_key = cfg.admin_session_key(keep_token) if keep_token else ""
        keys: list[str] = []
        if hasattr(r, "scan_iter"):
            async for key in r.scan_iter(match=f"{prefix}*"):
                text = key.decode("utf-8", errors="ignore") if isinstance(key, bytes) else str(key)
                if text and text != keep_key:
                    keys.append(text)
        elif hasattr(r, "keys"):
            for key in await r.keys(f"{prefix}*"):
                text = key.decode("utf-8", errors="ignore") if isinstance(key, bytes) else str(key)
                if text and text != keep_key:
                    keys.append(text)
        if keys:
            await r.delete(*keys)
    except Exception:
        logger.debug("吊销历史管理后台会话失败", exc_info=True)


__all__ = [
    "_clear_admin_session_token",
    "_revoke_other_admin_sessions",
    "_set_admin_session_token",
]
