from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import math
import random
import time
from collections.abc import Mapping

from infrastructure.redis.protocol import RedisPipeline


class _InMemoryRedis:

    def __init__(self) -> None:
        self._kv: dict[str, object] = {}
        self._lists: dict[str, list[object]] = {}
        self._expires_at: dict[str, float] = {}
        # 记录离线期间显式删除过的键（即使当时本地内存里原本为空），供恢复时同步清空远端。
        self._deleted_keys: set[str] = set()
        self._condition = asyncio.Condition()

    async def ping(self) -> bool:
        return True

    def _get_list(self, key: str) -> list[object]:
        return self._lists.setdefault(key, [])

    def _is_expired(self, key: str) -> bool:
        expires_at = self._expires_at.get(key)
        if expires_at is None:
            return False
        if time.time() < expires_at:
            return False
        self._kv.pop(key, None)
        self._lists.pop(key, None)
        self._expires_at.pop(key, None)
        return True

    # 列表操作
    async def rpush(self, key: str, *values: object) -> int:
        async with self._condition:
            items = self._get_list(key)
            items.extend(values)
            self._condition.notify_all()
            return len(items)

    async def lpush(self, key: str, *values: object) -> int:
        async with self._condition:
            items = self._get_list(key)
            for value in values:
                items.insert(0, value)
            self._condition.notify_all()
            return len(items)

    async def lrange(self, key: str, start: int, end: int) -> list[object]:
        async with self._condition:
            lst = self._lists.get(key, [])
            if end == -1:
                end = len(lst) - 1
            return list(lst[start : end + 1]) if lst else []

    async def llen(self, key: str) -> int:
        async with self._condition:
            return len(self._lists.get(key, []))

    async def lpop(self, key: str) -> object | None:
        async with self._condition:
            lst = self._lists.get(key, [])
            if not lst:
                return None
            return lst.pop(0)

    async def lindex(self, key: str, index: int) -> object | None:
        async with self._condition:
            lst = self._lists.get(key, [])
            try:
                return lst[index]
            except IndexError:
                return None

    async def lset(self, key: str, index: int, value: object) -> None:
        async with self._condition:
            lst = self._get_list(key)
            if index < 0 or index >= len(lst):
                raise IndexError("list index out of range")
            lst[index] = value

    async def lrem(self, key: str, count: int, value: object) -> int:
        async with self._condition:
            lst = self._lists.get(key, [])
            if not lst:
                return 0
            removed = 0
            if count > 0:
                new = []
                for item in lst:
                    if removed < count and item == value:
                        removed += 1
                        continue
                    new.append(item)
                self._lists[key] = new
            elif count < 0:
                new = []
                for item in reversed(lst):
                    if removed < -count and item == value:
                        removed += 1
                        continue
                    new.append(item)
                self._lists[key] = list(reversed(new))
            else:
                new = [item for item in lst if item != value]
                removed = len(lst) - len(new)
                self._lists[key] = new
            return removed

    async def queue_remove_at(self, key: str, index: int) -> bool:
        """在一个临界区内删除指定位置，语义与 Redis Lua 后端一致。"""
        async with self._condition:
            items = self._lists.get(key, [])
            if index < 0 or index >= len(items):
                return False
            items.pop(index)
            return True

    async def queue_move_to_front(self, key: str, index: int) -> bool:
        """在一个临界区内把指定元素移到队首。"""
        async with self._condition:
            items = self._lists.get(key, [])
            if index < 0 or index >= len(items):
                return False
            item = items.pop(index)
            items.insert(0, item)
            self._condition.notify_all()
            return True

    async def queue_pop_random(self, key: str) -> object | None:
        """在一个临界区内随机弹出一个列表元素。"""
        async with self._condition:
            items = self._lists.get(key, [])
            if not items:
                return None
            return items.pop(random.randrange(len(items)))

    async def set_max_float(self, key: str, value: float) -> float:
        """原子保存有限正浮点数的最大值，并返回最终值。"""
        if not isinstance(value, (int, float)) or not (0 < float(value) < float("inf")):
            raise ValueError("value must be a finite positive number")
        candidate = float(value)
        async with self._condition:
            if self._is_expired(key):
                current = 0.0
            else:
                try:
                    current = float(str(self._kv.get(key, 0.0)))
                except (TypeError, ValueError):
                    current = 0.0
                if not math.isfinite(current) or current <= 0:
                    current = 0.0
            final = max(current, candidate)
            self._kv[key] = str(final)
            self._expires_at.pop(key, None)
            return final

    # 字符串 / 通用键
    async def set(
        self,
        key: str,
        value: object,
        ex: int | None = None,
        px: int | None = None,
        **kwargs: object,
    ) -> None:
        async with self._condition:
            self._kv[key] = value
            if px is not None:
                self._expires_at[key] = time.time() + (float(px) / 1000.0)
            elif ex is not None:
                self._expires_at[key] = time.time() + float(ex)
            else:
                self._expires_at.pop(key, None)

    async def get(self, key: str) -> object | None:
        async with self._condition:
            if self._is_expired(key):
                return None
            return self._kv.get(key)

    async def delete(self, *keys: str) -> int:
        """删除若干键，返回实际删掉的个数（与 redis-py 一致）。"""
        removed = 0
        async with self._condition:
            for key in keys:
                existed = key in self._kv or key in self._lists
                self._kv.pop(key, None)
                self._lists.pop(key, None)
                self._expires_at.pop(key, None)
                self._deleted_keys.add(key)
                if existed:
                    removed += 1
        return removed

    async def export_list_changes(
        self, pattern: str = "*"
    ) -> dict[str, tuple[bool, list[object]]]:
        async with self._condition:
            keys = set(self._lists) | self._deleted_keys
            changes: dict[str, tuple[bool, list[object]]] = {}
            for key in sorted(keys):
                if not fnmatch.fnmatchcase(key, pattern):
                    continue
                cleared = key in self._deleted_keys
                items = list(self._lists.get(key, ()))
                if cleared or items:
                    changes[key] = (cleared, items)
            return changes

    async def consume_list_changes(
        self, merged: Mapping[str, tuple[bool, list[object]]]
    ) -> None:
        async with self._condition:
            for key, (cleared, items) in merged.items():
                if cleared:
                    self._deleted_keys.discard(key)
                if items:
                    lst = self._lists.get(key)
                    if lst:
                        count = len(items)
                        if lst[:count] == items:
                            del lst[:count]
                        else:
                            for item in items:
                                with contextlib.suppress(ValueError):
                                    lst.remove(item)
                        if not lst:
                            self._lists.pop(key, None)

    async def keys(self, pattern: str = "*") -> list[str]:
        async with self._condition:
            names = set(self._kv) | set(self._lists)
        return [k for k in names if fnmatch.fnmatchcase(k, pattern)]

    async def scan(
        self,
        cursor: int = 0,
        match: str | None = None,
        count: int | None = None,
    ) -> tuple[int, list[str]]:
        """单趟返回全部匹配键，游标恒为 0（表示已遍历完）。"""
        return 0, await self.keys(match or "*")

    def pipeline(self, transaction: bool = False) -> RedisPipeline:
        """返回顺序执行的管道。"""
        return _InMemoryPipeline(self)

    async def blpop(self, key: str, timeout: int = 0) -> tuple[object, object] | None:
        """阻塞弹出：使用 Condition 等待，避免 CPU 空转。"""
        deadline = time.monotonic() + max(timeout, 0)
        async with self._condition:
            while True:
                lst = self._lists.get(key, [])
                if lst:
                    return key, lst.pop(0)
                if timeout <= 0:
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(self._condition.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    return None


class _InMemoryPipeline:
    """把调用攒起来，execute() 时按顺序在底层 _InMemoryRedis 上重放。"""

    def __init__(self, client: _InMemoryRedis):
        self._client = client
        self._queued: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def _record(self, name: str, *args: object, **kwargs: object) -> _InMemoryPipeline:
        self._queued.append((name, args, kwargs))
        return self

    def get(self, key: str) -> _InMemoryPipeline:
        return self._record("get", key)

    def set(self, key: str, value: object, **kwargs: object) -> _InMemoryPipeline:
        return self._record("set", key, value, **kwargs)

    def rpush(self, key: str, *values: object) -> _InMemoryPipeline:
        return self._record("rpush", key, *values)

    def llen(self, key: str) -> _InMemoryPipeline:
        return self._record("llen", key)

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def _record(*args, **kwargs):
            return self._record(name, *args, **kwargs)

        return _record

    async def execute(self) -> list[object]:
        queued, self._queued = self._queued, []
        return [
            await getattr(self._client, name)(*args, **kwargs)
            for name, args, kwargs in queued
        ]

    def reset(self) -> None:
        self._queued = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.reset()
        return False


__all__ = ["_InMemoryPipeline", "_InMemoryRedis"]
