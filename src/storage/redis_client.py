from __future__ import annotations

import asyncio
import contextlib
import inspect
import time
import weakref
from collections.abc import Awaitable, Callable
from typing import Any, cast

import redis.asyncio as aioredis

from core.logger import get_logger
from core.settings import REDIS_CONFIG
from storage.memory_fallback import _InMemoryRedis
from storage.redis_keys import PLAY_MODE, VOLUME, area_key
from storage.redis_protocol import RedisDataStore

logger = get_logger("RedisClient")

_redis_client: RedisDataStore | None = None
_redis_database: tuple | None = None
_redis_condition = asyncio.Condition()
_redis_condition_loop: asyncio.AbstractEventLoop | None = None
# 处于内存降级状态时，每隔该秒数尝试重连一次真实 Redis。
_REDIS_RETRY_INTERVAL = 30.0
# 等待某一次恢复探测的最长时间，避免底层驱动不遵守 socket 超时导致永久卡死。
_REDIS_PROBE_WAIT_TIMEOUT = 10.0
_last_redis_retry = 0.0
_redis_generation = 0
_redis_probe_in_flight = False
_redis_probe_token: object | None = None
_redis_probe_client: RedisDataStore | None = None
_state_sync_hooks: list[tuple[object, Callable[[RedisDataStore, bool], Awaitable[None]] | weakref.WeakMethod[Any]]] = []


def register_state_sync_hook(
    hook: Callable[[RedisDataStore, bool], Awaitable[None]],
) -> Callable[[], None]:
    """注册 Redis 降级/恢复切换客户端时的状态同步回调，返回注销函数。"""
    token = object()
    stored: Any = weakref.WeakMethod(hook) if inspect.ismethod(hook) else hook
    _state_sync_hooks.append((token, stored))

    def unregister() -> None:
        _state_sync_hooks[:] = [entry for entry in _state_sync_hooks if entry[0] is not token]

    return unregister


async def _run_state_sync_hooks(target: RedisDataStore, *, is_recovery: bool) -> None:
    alive: list[tuple[object, Any]] = []
    callbacks: list[Callable[[RedisDataStore, bool], Awaitable[None]]] = []
    for token, stored in list(_state_sync_hooks):
        if isinstance(stored, weakref.WeakMethod):
            fn = stored()
            if fn is None:
                continue
            alive.append((token, stored))
            callbacks.append(fn)
        else:
            alive.append((token, stored))
            callbacks.append(stored)
    _state_sync_hooks[:] = alive
    for callback in callbacks:
        await callback(target, is_recovery)


async def _try_connect_redis() -> RedisDataStore | None:
    """尝试建立真实 Redis 连接，失败返回 None。"""
    client = None
    try:
        options = dict(REDIS_CONFIG)
        if options.get("socket_connect_timeout") is None:
            options["socket_connect_timeout"] = 3.0
        if options.get("socket_timeout") is None:
            options["socket_timeout"] = 5.0
        options.setdefault("health_check_interval", 30)
        client = aioredis.Redis(**options)
        store = cast(RedisDataStore, client)
        await store.ping()
        return store
    except Exception as e:
        logger.debug("Redis 连接尝试失败: %s", e)
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                logger.debug("关闭失败的 Redis 探测连接失败", exc_info=True)
        return None


def is_degraded(client: object | None = None) -> bool:
    """当前（或指定客户端）是否处于内存降级状态。"""
    target = _redis_client if client is None else client
    return isinstance(target, _InMemoryRedis)


async def _close_retired_redis_client(
    client: RedisDataStore,
    *,
    retirement_generation: int,
) -> None:
    """在身份与 generation 复核后关闭已退役的真实 Redis 客户端。"""
    _cond = _condition()
    async with _cond:
        if (
            _redis_generation < retirement_generation
            or _redis_client is client
            or _redis_probe_client is client
        ):
            return
    try:
        closer = getattr(client, "aclose", None) or getattr(client, "close", None)
        if callable(closer):
            result = closer()
            if inspect.isawaitable(result):
                await result
    except Exception:
        logger.debug("关闭已退役 Redis 客户端失败", exc_info=True)


def _condition() -> asyncio.Condition:
    """返回绑定到当前事件循环的状态机条件变量。"""
    global _redis_condition, _redis_condition_loop
    loop = asyncio.get_running_loop()
    if _redis_condition_loop is not loop:
        _redis_condition = asyncio.Condition()
        _redis_condition_loop = loop
    return _redis_condition


async def _wait_for_probe(timeout: float) -> None:
    """持有 ``_redis_condition`` 时限时等待探测结果。"""
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(_condition().wait(), timeout=timeout)


async def _reconcile_fallback_before_switch(
    fallback: _InMemoryRedis,
    target: RedisDataStore,
) -> None:
    from storage.music_queue import merge_fallback_queues
    from web.link_token import sync_fallback_web_state

    await merge_fallback_queues(fallback, target)
    # 内存中只有用户实际设置过的模式和音量，未改动的域沿用 Redis 原值。
    mode_keys = await fallback.keys(area_key(PLAY_MODE, "*"))
    for key in [VOLUME, *mode_keys]:
        value = await fallback.get(key)
        if value is not None:
            await target.set(key, value)
    await sync_fallback_web_state(fallback, target)
    await _run_state_sync_hooks(target, is_recovery=True)


async def close_redis_client() -> None:
    """关停时主动释放当前全局真实 Redis 客户端连接。"""
    global _redis_client, _redis_generation, _redis_probe_token, _redis_probe_client
    global _redis_probe_in_flight
    retired: RedisDataStore | None = None
    retirement_generation = 0
    _cond = _condition()
    async with _cond:
        current = _redis_client
        _redis_generation += 1
        retirement_generation = _redis_generation
        _redis_client = None
        _redis_probe_token = None
        _redis_probe_client = None
        _redis_probe_in_flight = False
        _cond.notify_all()
        if current is not None and not isinstance(current, _InMemoryRedis):
            retired = current
    if retired is not None:
        await _close_retired_redis_client(
            retired,
            retirement_generation=retirement_generation,
        )


async def get_redis_client(force_reset: bool = False, *, preserve_same_database: bool = False) -> RedisDataStore:
    """返回全局共享 Redis 客户端；连接失败时统一回退到内存实现。"""
    global _redis_client, _redis_database, _last_redis_retry, _redis_generation
    global _redis_probe_in_flight, _redis_probe_token, _redis_probe_client
    probe_kind = ""
    probe_generation = 0
    probe_client: RedisDataStore | None = None
    probe_token: object | None = None
    prev_last_retry = 0.0
    reset_pending = force_reset
    waiting_token: object | None = None
    wait_deadline = 0.0
    retired_clients: list[tuple[RedisDataStore, int]] = []
    degraded_sync_client: _InMemoryRedis | None = None

    while True:
        immediate_client: RedisDataStore | None = None
        _cond = _condition()
        async with _cond:
            client_replaced = False
            if reset_pending or _redis_client is None:
                database = (REDIS_CONFIG["host"], REDIS_CONFIG["port"], REDIS_CONFIG["db"])
                keep_fallback = preserve_same_database and database == _redis_database
                _redis_database = database
                previous_client = _redis_client
                previous_is_probed = (
                    _redis_probe_token is not None
                    and _redis_probe_client is previous_client
                )
                _redis_generation += 1
                if not (keep_fallback and isinstance(previous_client, _InMemoryRedis)):
                    _redis_client = _InMemoryRedis()
                _last_redis_retry = 0.0
                reset_pending = False
                client_replaced = True
                if (
                    previous_client is not None
                    and not isinstance(previous_client, _InMemoryRedis)
                    and not previous_is_probed
                ):
                    retired_clients.append((previous_client, _redis_generation))

            if _redis_client is None:
                raise RuntimeError("Redis 客户端状态异常")
            active_probe_token = _redis_probe_token
            if active_probe_token is not None:
                if isinstance(_redis_client, _InMemoryRedis) and not client_replaced:
                    now = time.monotonic()
                    if waiting_token is not active_probe_token:
                        waiting_token = active_probe_token
                        wait_deadline = now + _REDIS_PROBE_WAIT_TIMEOUT
                    remaining = wait_deadline - now
                    if remaining > 0:
                        await _wait_for_probe(remaining)
                        continue

                    if _redis_probe_token is active_probe_token:
                        _redis_generation += 1
                        _redis_probe_token = None
                        _redis_probe_client = None
                        _redis_probe_in_flight = False
                        _last_redis_retry = now
                        _cond.notify_all()
                    immediate_client = _redis_client
                if immediate_client is None:
                    immediate_client = _redis_client
            else:
                now = time.monotonic()
                if isinstance(_redis_client, _InMemoryRedis):
                    if now - _last_redis_retry < _REDIS_RETRY_INTERVAL:
                        immediate_client = _redis_client
                    else:
                        prev_last_retry = _last_redis_retry
                        _last_redis_retry = now
                        probe_kind = "recovery"
                else:
                    probe_kind = "health"

                if immediate_client is None:
                    probe_token = object()
                    _redis_probe_token = probe_token
                    _redis_probe_in_flight = True
                    probe_generation = _redis_generation
                    probe_client = _redis_client
                    _redis_probe_client = probe_client

        for retired_client, retirement_generation in retired_clients:
            await _close_retired_redis_client(
                retired_client,
                retirement_generation=retirement_generation,
            )
        retired_clients.clear()
        if immediate_client is not None:
            return immediate_client
        if probe_token is not None:
            break

    candidate: RedisDataStore | None = None
    discarded_client: RedisDataStore | None = None
    healthy = False
    fatal_probe_error: BaseException | None = None
    if probe_kind == "recovery":
        try:
            candidate = await _try_connect_redis()
        except Exception:
            logger.exception("Redis 恢复探测异常")
        except BaseException as exc:
            fatal_probe_error = exc
        if (
            candidate is not None
            and isinstance(probe_client, _InMemoryRedis)
            and fatal_probe_error is None
        ):
            _cond = _condition()
            async with _cond:
                still_current = (
                    probe_token is not None
                    and _redis_probe_token is probe_token
                    and _redis_generation == probe_generation
                    and _redis_client is probe_client
                )
            if still_current:
                try:
                    await _reconcile_fallback_before_switch(probe_client, candidate)
                except Exception as exc:
                    logger.warning(
                        "Redis 恢复前合并离线队列失败，继续保留内存队列等待下次重试: %s",
                        exc,
                    )
                    discarded_client = candidate
                    candidate = None
                except BaseException as exc:
                    discarded_client = candidate
                    candidate = None
                    fatal_probe_error = exc
    elif probe_client is not None:
        try:
            healthy = bool(await probe_client.ping())
        except Exception as e:
            logger.warning("Redis 运行时连接已中断，切换到内存队列: %s", e)
        except BaseException as exc:
            fatal_probe_error = exc
        if fatal_probe_error is None and not healthy:
            from web.link_token import get_active_area, set_active_area

            degraded_sync_client = _InMemoryRedis()
            # 断线时沿用已知活跃域，离线退域也能清掉这条记录。
            active_area = await get_active_area()
            if active_area:
                await set_active_area(active_area, degraded_sync_client)
            try:
                await _run_state_sync_hooks(degraded_sync_client, is_recovery=False)
            except Exception:
                logger.debug("降级到内存队列前同步活动播放状态失败", exc_info=True)

    _cond = _condition()
    async with _cond:
        probe_owns_state = probe_token is not None and _redis_probe_token is probe_token
        current_generation = _redis_generation
        probe_is_current = (
            probe_owns_state
            and current_generation == probe_generation
            and _redis_client is probe_client
        )
        if probe_kind == "recovery" and probe_is_current:
            if fatal_probe_error is not None:
                _last_redis_retry = prev_last_retry
                if candidate is not None and candidate is not _redis_client:
                    discarded_client = candidate
            elif candidate is not None:
                logger.info("Redis 连接成功，从内存队列切回 Redis")
                _redis_client = candidate
                _redis_generation += 1
            else:
                logger.error(
                    "Redis 连接失败，将使用内存队列（每 %.0fs 自动重试）",
                    _REDIS_RETRY_INTERVAL,
                )
        elif (
            probe_kind == "recovery"
            and candidate is not None
            and candidate is not _redis_client
        ):
            discarded_client = candidate
        elif (
            probe_kind == "health"
            and probe_is_current
            and fatal_probe_error is None
            and not healthy
        ):
            discarded_client = probe_client
            _redis_client = degraded_sync_client if degraded_sync_client is not None else _InMemoryRedis()
            _redis_generation += 1
            _last_redis_retry = time.monotonic()
        elif (
            probe_kind == "health"
            and probe_client is not None
            and probe_client is not _redis_client
        ):
            discarded_client = probe_client
        if probe_owns_state:
            _redis_probe_token = None
            _redis_probe_client = None
            _redis_probe_in_flight = False
            _cond.notify_all()
        selected_client = _redis_client

    if discarded_client is not None:
        await _close_retired_redis_client(
            discarded_client,
            retirement_generation=current_generation,
        )
    if selected_client is None:
        raise RuntimeError("Redis 客户端状态异常")
    if fatal_probe_error is not None:
        raise fatal_probe_error
    if not probe_owns_state:
        return await get_redis_client()
    return selected_client


__all__ = [
    "close_redis_client",
    "get_redis_client",
    "is_degraded",
    "register_state_sync_hook",
]
