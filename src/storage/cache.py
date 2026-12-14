from __future__ import annotations

import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from oopz_sdk import OopzBot


class TtlCache:
    """最多保存 ``maxsize`` 个键的 TTL 缓存，超出时淘汰最久未使用的。"""

    def __init__(self, ttl: float, maxsize: int = 32) -> None:
        self._ttl = max(0.0, float(ttl))
        self._maxsize = max(1, int(maxsize))
        self._entries: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Any | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        stored_at, value = entry
        if time.time() - stored_at >= self._ttl:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return value

    def set(self, key: str, value: Any) -> None:
        self._entries[key] = (time.time(), value)
        self._entries.move_to_end(key)
        while len(self._entries) > self._maxsize:
            self._entries.popitem(last=False)

    def invalidate(self, key: str | None = None) -> None:
        """清除指定键；不传键则清空整个缓存。"""
        if key is None:
            self._entries.clear()
        else:
            self._entries.pop(key, None)

    def __len__(self) -> int:
        return len(self._entries)


MEMBERS_RESP_TTL = 30.0
members_response_cache = TtlCache(MEMBERS_RESP_TTL)
blocks_response_cache = TtlCache(MEMBERS_RESP_TTL)


def invalidate_members_cache(bot: OopzBot, area: str | None = None) -> None:
    bot.areas.cache.invalidate_area_members_pages(area)
    members_response_cache.invalidate()
    blocks_response_cache.invalidate()


__all__ = [
    "MEMBERS_RESP_TTL",
    "TtlCache",
    "blocks_response_cache",
    "invalidate_members_cache",
    "members_response_cache",
]
