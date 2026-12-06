from __future__ import annotations

import hashlib
import json
import random
import uuid
from typing import Literal, cast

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


# 每个域把版本、位置和长度与队列一起写入。重连时以 Redis 上的版本为准。
_MERGE_QUEUE_LUA = """
local queue, receipt = KEYS[1], KEYS[2]
local batch, revision, clear_version = ARGV[1], ARGV[2], ARGV[3]
local last = redis.call('HMGET', receipt, 'batch', 'revision', 'clear', 'start', 'count')
if last[1] == batch and last[2] == revision then return 0 end
local start = redis.call('LLEN', queue)
local tail = {}
if clear_version ~= '0' and (last[1] ~= batch or last[3] ~= clear_version) then
    redis.call('DEL', queue)
    start = 0
elseif last[1] == batch then
    start = math.min(start, tonumber(last[4]))
    tail = redis.call('LRANGE', queue, start + tonumber(last[5]), -1)
    if start == 0 then
        redis.call('DEL', queue)
    else
        redis.call('LTRIM', queue, 0, start - 1)
    end
end
for i = 4, #ARGV do redis.call('RPUSH', queue, ARGV[i]) end
for _, item in ipairs(tail) do redis.call('RPUSH', queue, item) end
redis.call('HSET', receipt, 'batch', batch, 'revision', revision, 'clear', clear_version,
           'start', start, 'count', #ARGV - 3)
return 1
"""


async def merge_fallback_queue_for_area(
    fallback: _InMemoryRedis,
    target: RedisDataStore,
    area: str,
) -> bool:
    return bool(await merge_fallback_queues(fallback, target, pattern=_area_key(KEY_QUEUE, area)))


async def merge_fallback_queues(
    fallback: _InMemoryRedis,
    target: RedisDataStore,
    *,
    pattern: str = _AREA_QUEUE_PATTERN,
) -> int:
    merged_areas: set[str] = set()
    async with fallback.recovery_lock:
        include_previous = True
        while True:
            changes = await fallback.export_list_changes(pattern, include_previous=include_previous)
            include_previous = False
            if not changes:
                break
            for key, snapshot in changes.items():
                area = _area_from_queue_key(key)
                if area is None:
                    continue
                result = await cast(RedisScriptExecutor, target).eval(
                    _MERGE_QUEUE_LUA, 2, key, f"{key}:recovery",
                    fallback.recovery_id, snapshot.revision, snapshot.clear_version, *snapshot.items,
                )
                if redis_int(result, field="队列合并结果"):
                    merged_areas.add(area)
                    logger.info("已将域 %s 的离线队列合并到 Redis (%d 首)", area, len(snapshot.items))
    return len(merged_areas)

_QUEUE_REMOVE_AT_LUA = """
local key = KEYS[1]
local idx = tonumber(ARGV[1])
local marker = ARGV[2]
local expected_hash = ARGV[3] or ''
local len = redis.call('llen', key)
if idx < 0 or idx >= len then
    return -1
end
if expected_hash ~= '' then
    local item = redis.call('lindex', key, idx)
    if not item or redis.sha1hex(item) ~= expected_hash then
        return -2
    end
    if not string.find(item, '"queue_item_id"', 1, true) then
        return -3
    end
end
redis.call('lset', key, idx, marker)
redis.call('lrem', key, 1, marker)
return 0
"""

_QUEUE_MOVE_TO_FRONT_LUA = """
local key = KEYS[1]
local idx = tonumber(ARGV[1])
local marker = ARGV[2]
local expected_hash = ARGV[3] or ''
local len = redis.call('llen', key)
if idx < 0 or idx >= len then
    return -1
end
local item = redis.call('lindex', key, idx)
if expected_hash ~= '' then
    if not item or redis.sha1hex(item) ~= expected_hash then
        return -2
    end
    if not string.find(item, '"queue_item_id"', 1, true) then
        return -3
    end
end
redis.call('lset', key, idx, marker)
redis.call('lrem', key, 1, marker)
redis.call('lpush', key, item)
return 0
"""

_QUEUE_ENSURE_IDS_LUA = """
local key = KEYS[1]
local prefix = ARGV[1]
local items = redis.call('lrange', key, 0, -1)
for i, raw in ipairs(items) do
    if not string.find(raw, '"queue_item_id"', 1, true) then
        local ok, obj = pcall(cjson.decode, raw)
        if ok and type(obj) == 'table' and (obj['queue_item_id'] == nil or obj['queue_item_id'] == '') then
            obj['queue_item_id'] = prefix .. '-' .. tostring(i)
            local updated = cjson.encode(obj)
            redis.call('lset', key, i - 1, updated)
            items[i] = updated
        end
    end
end
return items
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


QueueMutationStatus = Literal["ok", "invalid_index", "mismatch", "ambiguous"]


def _raw_has_queue_item_id(raw: object) -> bool:
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        if '"queue_item_id"' not in text:
            return False
        parsed = json.loads(text)
        return isinstance(parsed, dict) and bool(str(parsed.get("queue_item_id") or "").strip())
    except Exception:
        return False


async def ensure_queue_item_ids(redis_client: object, key: str) -> list[object]:
    """读取队列列表，若存在升级前缺少独立 queue_item_id 的旧条目则原子补齐。"""
    items = list(await cast(RedisDataStore, redis_client).lrange(key, 0, -1))
    if not items or all(_raw_has_queue_item_id(item) for item in items):
        return items
    if isinstance(redis_client, _InMemoryRedis):
        return await redis_client.queue_ensure_item_ids(key)
    eval_fn = getattr(redis_client, "eval", None)
    if callable(eval_fn):
        try:
            updated = await cast(RedisScriptExecutor, redis_client).eval(
                _QUEUE_ENSURE_IDS_LUA,
                1,
                key,
                uuid.uuid4().hex,
            )
            if isinstance(updated, list):
                return updated
        except Exception as exc:
            logger.debug("原子补齐旧队列条目 ID 失败，继续按原列表返回: %s", exc)
    return items


def queue_item_fingerprint(raw: object) -> str:
    """计算队列原始条目的 SHA1 指纹，与 Redis Lua ``redis.sha1hex`` 保持一致。"""
    if isinstance(raw, bytes):
        data = raw
    elif isinstance(raw, str):
        data = raw.encode("utf-8")
    else:
        data = str(raw).encode("utf-8")
    return hashlib.sha1(data).hexdigest()


def queue_item_token(raw: object) -> str:
    """仅对包含独立 queue_item_id 的条目发放可操作 token，缺 ID 的旧条目返回空串。"""
    if not _raw_has_queue_item_id(raw):
        return ""
    return queue_item_fingerprint(raw)


def _unique_queue_marker() -> str:
    """生成无法与正常 JSON 队列项混淆的临时标记。"""
    return f"__oopz_queue_marker__:{uuid.uuid4().hex}"


def _decode_queue_mutation_code(code: int) -> QueueMutationStatus:
    if code == 0:
        return "ok"
    if code == -2:
        return "mismatch"
    if code == -3:
        return "ambiguous"
    return "invalid_index"


async def atomic_queue_remove_at_checked(
    redis_client: object,
    key: str,
    index: int,
    *,
    expected_fingerprint: str = "",
) -> QueueMutationStatus:
    """通过已知后端契约原子校验并删除列表位置。"""
    expected = str(expected_fingerprint or "").strip()
    if isinstance(redis_client, _InMemoryRedis):
        return await redis_client.queue_remove_at_checked(
            key, index, expected_fingerprint=expected
        )
    args: list[object] = [int(index), _unique_queue_marker()]
    if expected:
        args.append(expected)
    result = await cast(RedisScriptExecutor, redis_client).eval(
        _QUEUE_REMOVE_AT_LUA,
        1,
        key,
        *args,
    )
    return _decode_queue_mutation_code(redis_int(result, field="队列删除脚本返回值"))


async def atomic_queue_move_to_front_checked(
    redis_client: object,
    key: str,
    index: int,
    *,
    expected_fingerprint: str = "",
) -> QueueMutationStatus:
    """通过已知后端契约原子校验并将指定元素移至队首。"""
    expected = str(expected_fingerprint or "").strip()
    if isinstance(redis_client, _InMemoryRedis):
        return await redis_client.queue_move_to_front_checked(
            key, index, expected_fingerprint=expected
        )
    args: list[object] = [int(index), _unique_queue_marker()]
    if expected:
        args.append(expected)
    result = await cast(RedisScriptExecutor, redis_client).eval(
        _QUEUE_MOVE_TO_FRONT_LUA,
        1,
        key,
        *args,
    )
    return _decode_queue_mutation_code(redis_int(result, field="队列置顶脚本返回值"))


async def atomic_queue_remove_at(
    redis_client: object,
    key: str,
    index: int,
    *,
    expected_fingerprint: str = "",
) -> bool:
    """通过已知后端契约原子删除列表位置。"""
    return (
        await atomic_queue_remove_at_checked(
            redis_client,
            key,
            index,
            expected_fingerprint=expected_fingerprint,
        )
        == "ok"
    )


async def atomic_queue_move_to_front(
    redis_client: object,
    key: str,
    index: int,
    *,
    expected_fingerprint: str = "",
) -> bool:
    return (
        await atomic_queue_move_to_front_checked(
            redis_client,
            key,
            index,
            expected_fingerprint=expected_fingerprint,
        )
        == "ok"
    )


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
        self._area = normalized_area

    @property
    def area(self) -> str:
        return self._area

    async def client(self) -> RedisDataStore:
        return await redis_client_store.get_redis_client()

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
        """添加歌曲到队列尾部，为每次入队分配独立 queue_item_id，返回队列位置（0-based）。"""
        r = await self.client()
        key = self._qkey()
        entry = dict(song_data)
        entry["queue_item_id"] = uuid.uuid4().hex
        song_data["queue_item_id"] = entry["queue_item_id"]
        length = redis_int(
            await r.rpush(key, json.dumps(entry, ensure_ascii=False)),
            field="队列 RPUSH 返回值",
        )
        pos = length - 1
        logger.info("添加到队列: %s (位置 %d)", entry.get("name"), pos)
        return pos

    async def requeue_front(self, song_data: dict) -> int:
        """将已出队但未能起播的歌曲放回队列头部，返回新的队列长度。"""
        r = await self.client()
        key = self._qkey()
        entry = dict(song_data)
        entry.pop("play_uuid", None)
        if not entry.get("queue_item_id"):
            entry["queue_item_id"] = uuid.uuid4().hex
        return redis_int(
            await r.lpush(key, json.dumps(entry, ensure_ascii=False)),
            field="队列 LPUSH 返回值",
        )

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
        data = await atomic_queue_pop_random(await self.client(), self._qkey())
        if data is None:
            return None
        song = redis_json_object(data, field="随机队列歌曲")
        logger.info("队列随机弹出: %s", song.get("name"))
        return song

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
    "QueueMutationStatus",
    "atomic_queue_move_to_front",
    "atomic_queue_move_to_front_checked",
    "atomic_queue_pop_random",
    "atomic_queue_remove_at",
    "atomic_queue_remove_at_checked",
    "ensure_queue_item_ids",
    "merge_fallback_queue_for_area",
    "merge_fallback_queues",
    "queue_item_fingerprint",
    "queue_item_token",
]
