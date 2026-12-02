"""跨平台登录相关的通用工具：Cookie 整理、敏感信息遮罩与调试摘要。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from typing import Any

from infrastructure.config.logger import get_logger

logger = get_logger("WebPlayerAdmin")


@dataclass(frozen=True, slots=True)
class _HttpResponseSnapshot:
    """脱离 aiohttp ClientSession 生命周期后的轻量响应快照（仅保留 Cookie/头）。"""

    cookies: tuple[tuple[str, str], ...] = ()
    headers: Mapping[str, str] = field(default_factory=dict)
    set_cookie_headers: tuple[str, ...] = ()

    @classmethod
    def from_aiohttp(cls, response: Any) -> _HttpResponseSnapshot:
        cookies: list[tuple[str, str]] = []
        raw_cookies = getattr(response, "cookies", None)
        if raw_cookies:
            for name, morsel in raw_cookies.items():
                value = getattr(morsel, "value", morsel)
                if name and value:
                    cookies.append((str(name), str(value)))
        raw_headers = getattr(response, "headers", None)
        set_cookies: tuple[str, ...] = ()
        if raw_headers is not None and hasattr(raw_headers, "getall"):
            set_cookies = tuple(str(v) for v in raw_headers.getall("Set-Cookie", []) if v)
        elif raw_headers is not None:
            single = raw_headers.get("set-cookie", "") or raw_headers.get("Set-Cookie", "")
            if single:
                set_cookies = (str(single),)
        headers: dict[str, str] = {"set-cookie": ", ".join(set_cookies)} if set_cookies else {}
        return cls(
            cookies=tuple(cookies),
            headers=headers,
            set_cookie_headers=set_cookies,
        )

# Set-Cookie 属性段关键字（小写）：提取 name=value 时需要丢弃这些非 Cookie 字段。
_COOKIE_ATTR_NAMES = {
    "expires",
    "max-age",
    "domain",
    "path",
    "secure",
    "httponly",
    "samesite",
    "comment",
    "version",
    "priority",
    "partitioned",
}


def _cookie_pairs_from_header(header: str, allowed_names: tuple[str, ...] = ()) -> str:
    """从原始 Set-Cookie 头提取 name=value 对，丢弃 Expires/Max-Age/Path 等属性段。

    兼容多 Cookie 折叠（逗号分隔）与 Expires 日期自带逗号的情况：按 ``;`` 和 ``,`` 拆分后，
    只保留形如 name=value 且 name 不是属性关键字的片段；传入 allowed_names 时仅保留白名单内的 Cookie。
    """
    allowed = set(allowed_names)
    pairs: list[str] = []
    for segment in re.split(r"[;,]", header or ""):
        segment = segment.strip()
        if "=" not in segment:
            continue
        name, _, value = segment.partition("=")
        name = name.strip()
        value = value.strip()
        if not name or not value:
            continue
        if allowed:
            if name not in allowed:
                continue
        elif name.lower() in _COOKIE_ATTR_NAMES:
            continue
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def _cookie_pairs_from_response(response, allowed_names: tuple[str, ...] = ()) -> str:
    """从响应 Cookie 集合或 Set-Cookie 头中整理出可配置的 Cookie 字符串。"""
    allowed = set(allowed_names)
    pairs: list[str] = []
    jar = getattr(response, "cookies", None)
    if jar:
        try:
            if isinstance(jar, Mapping):
                for name, raw_val in jar.items():
                    value = str(getattr(raw_val, "value", raw_val) or "")
                    if name and value and (not allowed or name in allowed):
                        pairs.append(f"{name}={value}")
            else:
                for item in jar:
                    if isinstance(item, tuple) and len(item) == 2:
                        name, value = str(item[0] or ""), str(item[1] or "")
                    else:
                        name = str(getattr(item, "name", "") or "")
                        value = str(getattr(item, "value", "") or "")
                    if name and value and (not allowed or name in allowed):
                        pairs.append(f"{name}={value}")
        except Exception:
            logger.debug("解析登录响应 Cookie 集合失败", exc_info=True)
    if pairs:
        return "; ".join(pairs)

    raw_set_cookies = tuple(getattr(response, "set_cookie_headers", ()) or ())
    if not raw_set_cookies and hasattr(response, "headers"):
        header = response.headers.get("set-cookie", "")
        if header:
            raw_set_cookies = (header,)
    for raw_header in raw_set_cookies:
        try:
            cookie = SimpleCookie()
            cookie.load(raw_header)
            for name, morsel in cookie.items():
                if morsel.value and (not allowed or name in allowed):
                    pairs.append(f"{name}={morsel.value}")
        except Exception:
            logger.debug("解析 Set-Cookie 头失败", exc_info=True)
    return "; ".join(pairs)


def _mask_debug_token(value: str, prefix: int = 6, suffix: int = 4) -> str:
    """日志中遮罩 token/key，避免泄露可复用凭据。"""
    text = str(value or "")
    if not text:
        return "-"
    if len(text) <= prefix + suffix:
        return "*" * len(text)
    return f"{text[:prefix]}...{text[-suffix:]}"


def _cookie_debug_summary(cookie: str) -> str:
    """生成不含 Cookie 值的调试摘要。"""
    text = (cookie or "").strip()
    names: list[str] = []
    if text:
        try:
            parsed = SimpleCookie()
            parsed.load(text)
            names = [name for name, morsel in parsed.items() if morsel.value]
        except Exception:
            names = []
        if not names:
            for item in text.split(";"):
                name = item.split("=", 1)[0].strip()
                if name:
                    names.append(name)
    names_text = ",".join(names) if names else "-"
    return f"len={len(text)} names={names_text}"


def _debug_profile_text(profile: dict | None) -> str:
    """生成账号资料调试文本。"""
    if not profile:
        return "profile=-"
    return "nickname={} uid={}".format(
        profile.get("nickname") or "",
        profile.get("user_id") or "",
    )


__all__ = [
    "_HttpResponseSnapshot",
    "_cookie_debug_summary",
    "_cookie_pairs_from_header",
    "_cookie_pairs_from_response",
    "_debug_profile_text",
    "_mask_debug_token",
]
