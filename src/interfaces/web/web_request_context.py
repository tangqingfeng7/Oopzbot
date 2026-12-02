from __future__ import annotations

from typing import Protocol

from interfaces.web.web_rate_limit import ClientAddressRequest, ClientAddressResolver


class RequestUrl(Protocol):
    @property
    def scheme(self) -> str: ...


class RequestContext(ClientAddressRequest, Protocol):
    """协议判定所需的最小请求接口。"""

    @property
    def url(self) -> RequestUrl: ...


def request_is_https(request: RequestContext, trusted_proxy_cidrs=()) -> bool:
    """仅在 TCP 对端可信时接受 ``X-Forwarded-Proto``。"""
    proto = request.headers.get("x-forwarded-proto", "")
    client = request.client
    peer = client.host if client else ""
    resolver = ClientAddressResolver(tuple(trusted_proxy_cidrs or ()))
    if proto and resolver.is_trusted(peer):
        normalized = proto.strip().lower()
        if normalized in {"http", "https"}:
            return normalized == "https"
    return request.url.scheme == "https"


def cookie_secure_for(
    request: RequestContext,
    configured: bool,
    trusted_proxy_cidrs=(),
) -> bool:
    """仅当配置要求 Secure 且当前请求确为 HTTPS 时才返回 True。

    ``configured`` 由调用点现取（如 ``cfg.admin_cookie_secure()``），
    本模块不缓存任何配置值。
    """
    return bool(configured) and request_is_https(request, trusted_proxy_cidrs)


__all__ = [
    "RequestContext",
    "RequestUrl",
    "cookie_secure_for",
    "request_is_https",
]
