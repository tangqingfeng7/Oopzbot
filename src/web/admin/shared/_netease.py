from __future__ import annotations

from urllib.parse import urlparse

import aiohttp

import web.config as cfg
from core.constants import HTTP_TIMEOUT_DEFAULT
from music.netease import NeteaseCloud, NeteaseRequestError

from ._debug import _HttpResponseSnapshot


def _normalize_netease_base_url(raw: object = "") -> str:
    """校验并规范化后台传入的网易云 API 地址。"""
    value = str(raw or cfg.NETEASE_CLOUD.get("base_url") or "").strip().rstrip("/")
    if not value:
        raise ValueError("网易云 API 地址为空")
    if len(value) > 300:
        raise ValueError("网易云 API 地址过长")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("网易云 API 地址必须是 http/https URL")
    return value


async def _netease_api_get(
    base_url: str, path: str, params: dict | None = None,
) -> tuple[dict, _HttpResponseSnapshot]:
    """读取扫码结果，保留登录成功时的 Set-Cookie。"""
    timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_DEFAULT)
    async with aiohttp.ClientSession(timeout=timeout) as session, session.get(
        f"{base_url}{path}", params=params, headers={"Cache-Control": "no-cache"},
    ) as response:
        response.raise_for_status()
        data = await response.json(content_type=None)
        snapshot = _HttpResponseSnapshot.from_aiohttp(response)
    if not isinstance(data, dict):
        raise ValueError("网易云 API 返回格式异常")
    return data, snapshot


async def _netease_account_status(base_url: str, cookie: str) -> dict:
    """管理后台与播放器共用账号查询和资料解析。"""
    if not cookie.strip():
        return {"ok": True, "logged_in": False, "message": "未配置网易云 Cookie"}
    client = NeteaseCloud(base_url=base_url, cookie=cookie.strip())
    try:
        profile = await client.get_account_profile(raise_on_error=True)
    except NeteaseRequestError as exc:
        return {"ok": False, "logged_in": False, "message": str(exc)}
    finally:
        await client.close()
    if not profile:
        return {"ok": True, "logged_in": False, "message": "Cookie 未登录或已过期"}
    return {"ok": True, "logged_in": True, "profile": profile, "message": "网易云账号已登录"}
