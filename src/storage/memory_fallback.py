from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import math
import random
import time
import uuid
from dataclasses import dataclass
from typing import Literal

from storage.redis_protocol import RedisPipeline


@dataclass
class _QueueSnapshot:
    revision: int
    clear_version: int
    items: list[object]


class _InMemoryRedis:

    def __init__(self) -> None:
        self._kv: dict[str, object] = {}
        self._lists: dict[str, list[object]] = {}
        self._expires_at: dict[str, float] = {}
        self._condition = asyncio.Condition()
        # 同一段离线期间的重试共享进度；队列本身始终供本地读写。
        self.recovery_id = uuid.uuid4().hex
        self.recovery_lock = asyncio.Lock()
        self._queue_snapshots: dict[str, _QueueSnapshot] = {}
        self._clear_versions: dict[str, int] = {}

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
            return lst[start : end + 1]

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

    @staticmethod
    def _fingerprint(item: object) -> str:
        if isinstance(item, bytes):
            data = item
        elif isinstance(item, str):
            data = item.encode("utf-8")
        else:
            data = str(item).encode("utf-8")
        return hashlib.sha1(data).hexdigest()

    @staticmethod
    def _has_queue_item_id(item: object) -> bool:
        try:
            text = item.decode("utf-8") if isinstance(item, bytes) else str(item)
            if '"queue_item_id"' not in text:
                return False
            parsed = json.loads(text)
            return isinstance(parsed, dict) and bool(str(parsed.get("queue_item_id") or "").strip())
        except Exception:
            return False

    async def queue_ensure_item_ids(self, key: str, start: int = 0, end: int = -1) -> list[object]:
        """在一个临界区内为缺少独立 queue_item_id 的旧队列条目补齐唯一 ID。"""
        async with self._condition:
            items = self._lists.get(key)
            if not items:
                return []
            stop = len(items) if end == -1 else min(end + 1, len(items))
            for idx in range(start, stop):
                raw = items[idx]
                try:
                    is_bytes = isinstance(raw, bytes)
                    text = raw.decode("utf-8") if is_bytes else str(raw)
                    parsed = json.loads(text)
                except Exception:
                    continue
                if not isinstance(parsed, dict) or str(parsed.get("queue_item_id") or "").strip():
                    continue
                parsed["queue_item_id"] = uuid.uuid4().hex
                encoded = json.dumps(parsed, ensure_ascii=False)
                items[idx] = encoded.encode("utf-8") if is_bytes else encoded
            return items[start:stop]

    async def queue_remove_at_checked(
        self,
        key: str,
        index: int,
        *,
        expected_fingerprint: str = "",
    ) -> Literal["ok", "invalid_index", "mismatch", "ambiguous"]:
        """在一个临界区内校验并删除指定位置，语义与 Redis Lua 后端一致。"""
        async with self._condition:
            items = self._lists.get(key, [])
            if index < 0 or index >= len(items):
                return "invalid_index"
            if expected_fingerprint:
                target_item = items[index]
                if self._fingerprint(target_item) != expected_fingerprint:
                    return "mismatch"
                if not self._has_queue_item_id(target_item):
                    return "ambiguous"
            items.pop(index)
            return "ok"

    async def queue_move_to_front_checked(
        self,
        key: str,
        index: int,
        *,
        expected_fingerprint: str = "",
    ) -> Literal["ok", "invalid_index", "mismatch", "ambiguous"]:
        """在一个临界区内校验并把指定元素移到队首。"""
        async with self._condition:
            items = self._lists.get(key, [])
            if index < 0 or index >= len(items):
                return "invalid_index"
            if expected_fingerprint:
                target_item = items[index]
                if self._fingerprint(target_item) != expected_fingerprint:
                    return "mismatch"
                if not self._has_queue_item_id(target_item):
                    return "ambiguous"
            item = items.pop(index)
            items.insert(0, item)
            self._condition.notify_all()
            return "ok"

    async def queue_remove_at(self, key: str, index: int) -> bool:
        """在一个临界区内删除指定位置，语义与 Redis Lua 后端一致。"""
        return await self.queue_remove_at_checked(key, index) == "ok"

    async def queue_move_to_front(self, key: str, index: int) -> bool:
        """在一个临界区内把指定元素移到队首。"""
        return await self.queue_move_to_front_checked(key, index) == "ok"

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
                self._clear_versions[key] = self._clear_versions.get(key, 0) + 1
                if existed:
                    removed += 1
        return removed

    async def export_list_changes(
        self, pattern: str, *, include_previous: bool
    ) -> dict[str, _QueueSnapshot]:
        async with self._condition:
            keys = self._lists.keys() | self._clear_versions.keys() | self._queue_snapshots.keys()
            changes = {}
            for key in sorted(keys):
                if not fnmatch.fnmatchcase(key, pattern):
                    continue
                previous = self._queue_snapshots.get(key)
                clear_version = self._clear_versions.get(key, 0)
                items = self._lists.get(key, [])
                if previous and previous.clear_version == clear_version and previous.items == items:
                    if include_previous:
                        changes[key] = previous
                    continue
                if previous is None and not clear_version and not items:
                    continue
                revision = previous.revision + 1 if previous else 1
                snapshot = _QueueSnapshot(revision, clear_version, items.copy())
                self._queue_snapshots[key] = changes[key] = snapshot
            return changes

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
