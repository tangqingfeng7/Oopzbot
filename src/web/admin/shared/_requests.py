from __future__ import annotations

from typing import Any

from fastapi import Request


async def read_json_body(request: Request) -> dict[str, Any]:
    """解析请求体为 dict；非 JSON 对象或畸形/空 body 时降级为空 dict。

    与既有路由保持一致：不在此处直接返回错误响应，而是把校验交给各处理器
    的字段检查（如 ``if not area``），从而产出带语义的 400 而非裸 500。
    """
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


__all__ = [
    "read_json_body",
]
