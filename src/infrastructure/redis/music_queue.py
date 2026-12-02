from __future__ import annotations

import json
import random
import uuid
from typing import cast

from infrastructure.config.logger import get_logger
from infrastructure.redis import client as redis_client_store
from infrastructure.redis.keys import (
    CURRENT as KEY_CURRENT,
)
from infrastructure.redis.keys import (
    DEFAULT_CHANNEL as KEY_DEFAULT_CHANNEL,
)
from infrastructure.redis.keys import (
    PLAY_MODE as KEY_PLAY_MODE,
)
from infrastructure.redis.keys import (
    PLAY_STATE as KEY_PLAY_STATE,
)
from infrastructure.redis.keys import (
    QUEUE as KEY_QUEUE,
)
from infrastructure.redis.keys import (
    area_key as _area_key,
)
from infrastructure.redis.memory_fallback import _InMemoryRedis
from infrastructure.redis.protocol import (
    RedisDataStore,
    RedisScriptExecutor,
    redis_int,
    redis_json_object,
    redis_optional_text,
)

logger = get_logger("QueueManager")

_QUEUE_PREFIX, _, _QUEUE_SUFFIX = KEY_QUEUE.partition(":")
_AREA_QUEUE_PATTERN = (
    f"{_QUEUE_PREFIX}:*:{_QUEUE_SUFFIX}" if _QUEUE_SUFFIX else f"{_QUEUE_PREFIX}:*"
)


def _area_from_queue_key(key: str) -> str | None:
    prefix = f"{_QUEUE_PREFIX}:"
    suffix = f":{_QUEUE_SUFFIX}" if _QUEUE_SUFFIX else ""
    if not key.startswith(prefix) or (suffix and not key.endswith(suffix)):
        return None
    end = len(key) - len(suffix) if suffix else len(key)
    area = key[len(prefix) : end].strip()
    if not area:
        return None
    try:
        return area if _area_key(KEY_QUEUE, area) == key else None
    except ValueError:
        return None


async def _merge_single_queue_key(
    fallback: _InMemoryRedis,
    target: RedisDataStore,
    key: str,
    cleared: bool,
    items: list[object],
) -> bool:
    if not cleared and not items:
        return False
    if cleared:
        await target.delete(key)
    if items:
        await target.rpush(key, *items)
    await fallback.consume_list_changes({key: (cleared, items)})
    return True


async def merge_fallback_queue_for_area(
    fallback: _InMemoryRedis,
    target: RedisDataStore,
    area: str,
) -> bool:
    key = _area_key(KEY_QUEUE, area)
    changes = await fallback.export_list_changes(key)
    entry = changes.get(key)
    if entry is None:
        return False
    cleared, items = entry
    merged = await _merge_single_queue_key(fallback, target, key, cleared, items)
    if merged:
        logger.info(
            "已将域 %s 的离线队列合并到 Redis (cleared=%s, items=%d)",
            area,
            cleared,
            len(items),
        )
    return merged


async def merge_fallback_queues(
    fallback: _InMemoryRedis,
    target: RedisDataStore,
) -> int:
    changes = await fallback.export_list_changes(_AREA_QUEUE_PATTERN)
    if not changes:
        return 0
    merged_areas = 0
    for key, (cleared, items) in changes.items():
        area = _area_from_queue_key(key)
        if area is None:
            continue
        if await _merge_single_queue_key(fallback, target, key, cleared, items):
            merged_areas += 1
            logger.info(
                "已将域 %s 的离线队列合并到 Redis (cleared=%s, items=%d)",
                area,
                cleared,
                len(items),
            )
    return merged_areas

_QUEUE_REMOVE_AT_LUA = """
local key = KEYS[1]
local idx = tonumber(ARGV[1])
local marker = ARGV[2]
if idx < 0 or idx >= redis.call('llen', key) then
    return -1
end
redis.call('lset', key, idx, marker)
redis.call('lrem', key, 1, marker)
return 0
"""

_QUEUE_MOVE_TO_FRONT_LUA = """
local key = KEYS[1]
local idx = tonumber(ARGV[1])
local marker = ARGV[2]
local len = redis.call('llen', key)
if idx < 0 or idx >= len then
    return -1
end
local item = redis.call('lindex', key, idx)
redis.call('lset', key, idx, marker)
redis.call('lrem', key, 1, marker)
redis.call('lpush', key, item)
return 0
"""

_QUEUE_POP_RANDOM_LUA = """
local key = KEYS[1]
local selector = tonumber(ARGV[1])
local marker = ARGV[2]
local len = redis.call('llen', key)
if len <= 0 or not selector or selector < 0 or selector >= 1 then
    return false
end
local idx = math.floor(selector * len)
local item = redis.call('lindex', key, idx)
redis.call('lset', key, idx, marker)
redis.call('lrem', key, 1, marker)
return item
"""


def _unique_queue_marker() -> str:
    """生成无法与正常 JSON 队列项混淆的临时标记。"""
    return f"__oopz_queue_marker__:{uuid.uuid4().hex}"


async def atomic_queue_remove_at(redis_client: object, key: str, index: int) -> bool:
    """通过已知后端契约原子删除列表位置。"""
    if isinstance(redis_client, _InMemoryRedis):
        return await redis_client.queue_remove_at(key, index)
    result = await cast(RedisScriptExecutor, redis_client).eval(
        _QUEUE_REMOVE_AT_LUA,
        1,
        key,
        int(index),
        _unique_queue_marker(),
    )
    return redis_int(result, field="队列删除脚本返回值") == 0


async def atomic_queue_move_to_front(redis_client: object, key: str, index: int) -> bool:
    if isinstance(redis_client, _InMemoryRedis):
        return await redis_client.queue_move_to_front(key, index)
    result = await cast(RedisScriptExecutor, redis_client).eval(
        _QUEUE_MOVE_TO_FRONT_LUA,
        1,
        key,
        int(index),
        _unique_queue_marker(),
    )
    return redis_int(result, field="队列置顶脚本返回值") == 0


async def atomic_queue_pop_random(redis_client: object, key: str) -> object | None:
    if isinstance(redis_client, _InMemoryRedis):
        return await redis_client.queue_pop_random(key)
    return await cast(RedisScriptExecutor, redis_client).eval(
        _QUEUE_POP_RANDOM_LUA,
        1,
        key,
        random.random(),
        _unique_queue_marker(),
    )


class QueueManager:

    def __init__(self, area: str):
        normalized_area = str(area or "").strip()
        if not normalized_area:
            raise ValueError("播放域不能为空")
        self._redis: RedisDataStore | None = None
        self._area = normalized_area

    @property
    def area(self) -> str:
        return self._area

    async def client(self) -> RedisDataStore:
        previous = self._redis
        client = await redis_client_store.get_redis_client()
        if (
            isinstance(previous, _InMemoryRedis)
            and not isinstance(client, _InMemoryRedis)
        ):
            await merge_fallback_queue_for_area(previous, client, self._area)
        if client is not self._redis:
            self._redis = client
        return client

    def _qkey(self) -> str:
        return _area_key(KEY_QUEUE, self._area)

    def _ckey(self) -> str:
        return _area_key(KEY_CURRENT, self._area)

    def _dkey(self) -> str:
        return _area_key(KEY_DEFAULT_CHANNEL, self._area)

    def _pskey(self) -> str:
        return _area_key(KEY_PLAY_STATE, self._area)

    def _pmkey(self) -> str:
        return _area_key(KEY_PLAY_MODE, self._area)

    # 队列操作
    async def add_to_queue(self, song_data: dict) -> int:
        """添加歌曲到队列尾部，返回队列中的位置（0-based）。"""
        r = await self.client()
        key = self._qkey()
        length = redis_int(
            await r.rpush(key, json.dumps(song_data, ensure_ascii=False)),
            field="队列 RPUSH 返回值",
        )
        pos = length - 1
        logger.info("添加到队列: %s (位置 %d)", song_data.get("name"), pos)
        return pos

    async def play_next(self) -> dict | None:
        """从队列头取出下一首。"""
        data = await (await self.client()).lpop(self._qkey())
        if data:
            song = redis_json_object(data, field="队首歌曲")
            logger.info("队列弹出: %s", song.get("name"))
            return song
        return None

    async def peek_next(self) -> dict | None:
        """查看队首下一首（不弹出），用于预加载。"""
        data = await (await self.client()).lindex(self._qkey(), 0)
        if data:
            return redis_json_object(data, field="队首歌曲")
        return None

    async def get_queue(self, start: int = 0, end: int = -1) -> list:
        """获取队列列表。"""
        items = await (await self.client()).lrange(self._qkey(), start, end)
        return [redis_json_object(item, field="队列歌曲") for item in items]

    async def get_queue_length(self) -> int:
        return await (await self.client()).llen(self._qkey())

    async def clear_queue(self) -> None:
        """清空队列。"""
        await (await self.client()).delete(self._qkey())
        logger.info("队列已清空")

    async def remove_from_queue(self, index: int) -> bool:
        """移除队列中指定位置的歌曲。"""
        try:
            removed = await atomic_queue_remove_at(
                await self.client(), self._qkey(), index
            )
            if not removed:
                return False
            logger.info("移除队列位置 %d", index)
            return True
        except Exception as e:
            logger.warning("移除队列位置 %d 失败: %s", index, e)
            return False

    async def pop_random(self) -> dict | None:
        """原子随机弹出队列中的一首（用于随机播放模式）。"""
        try:
            data = await atomic_queue_pop_random(await self.client(), self._qkey())
            if not data:
                return None
            song = redis_json_object(data, field="随机队列歌曲")
            logger.info("队列随机弹出: %s", song.get("name"))
            return song
        except Exception as e:
            logger.warning("随机弹出队列失败: %s", e)
            return None

    # 当前播放
    async def set_current(self, song_data: dict) -> None:
        """设置当前播放歌曲。"""
        await (await self.client()).set(
            self._ckey(), json.dumps(song_data, ensure_ascii=False)
        )

    async def get_current(self) -> dict | None:
        """获取当前播放歌曲。"""
        data = await (await self.client()).get(self._ckey())
        if data:
            return redis_json_object(data, field="当前播放歌曲")
        return None

    async def clear_current(self) -> None:
        """清除当前播放。"""
        await (await self.client()).delete(self._ckey())

    # 播放状态（域隔离）
    async def set_play_state(self, state: dict) -> None:
        await (await self.client()).set(self._pskey(), json.dumps(state))

    async def get_play_state(self) -> dict | None:
        raw = await (await self.client()).get(self._pskey())
        return redis_json_object(raw, field="播放状态") if raw else None

    async def clear_play_state(self) -> None:
        await (await self.client()).delete(self._pskey())

    # 播放模式（域隔离）
    async def get_play_mode(self) -> str | None:
        val = await (await self.client()).get(self._pmkey())
        return redis_optional_text(val, field="播放模式") or None

    async def set_play_mode(self, mode: str) -> None:
        await (await self.client()).set(self._pmkey(), mode)

    # 默认频道
    async def set_default_channel(self, channel: str) -> None:
        await (await self.client()).set(self._dkey(), channel)

    async def get_default_channel(self) -> str | None:
        val = await (await self.client()).get(self._dkey())
        return redis_optional_text(val, field="默认频道")


__all__ = [
    "QueueManager",
    "atomic_queue_move_to_front",
    "atomic_queue_pop_random",
    "atomic_queue_remove_at",
    "merge_fallback_queue_for_area",
    "merge_fallback_queues",
]
