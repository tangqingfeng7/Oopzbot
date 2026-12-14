from __future__ import annotations

import asyncio
import inspect
from collections import deque
from collections.abc import Callable
from typing import Any

from core.logger import get_logger

logger = get_logger("MessageDispatcher")


class MessageDispatcher:
    """空闲 worker 按就绪顺序领取频道，同一频道的消息依次执行。"""

    def __init__(self, workers: int = 4, maxsize: int = 512, name: str = "MsgWorker"):
        self._worker_count = max(1, int(workers))
        self._maxsize = max(1, int(maxsize))
        self._pending = 0
        self._queues: dict[str, deque[tuple[Callable[..., Any], tuple[Any, ...]]]] = {}
        self._ready: asyncio.Queue[str] = asyncio.Queue()
        self._workers: list[asyncio.Task[None]] = []
        self._name = name
        self._started = False
        self._stopping = False
        self._dropped = 0

    @property
    def dropped_count(self) -> int:
        return self._dropped

    @property
    def pending_count(self) -> int:
        return self._pending

    def start(self) -> None:
        """在当前事件循环创建固定数量的 worker task。"""
        if self._started or self._stopping:
            return
        loop = asyncio.get_running_loop()
        self._started = True
        self._workers = [
            loop.create_task(self._worker_loop(), name=f"{self._name}-{index}")
            for index in range(self._worker_count)
        ]

    def submit(self, key: str, fn: Callable[..., Any], *args: Any) -> bool:
        """非阻塞入队；满载或关停时返回 False。"""
        if self._stopping:
            return False
        self.start()
        queue = self._queues.get(key)
        if self._pending >= self._maxsize * self._worker_count or (
            queue is not None and len(queue) >= self._maxsize
        ):
            self._dropped += 1
            logger.warning(
                "消息处理队列已满，丢弃一条消息 (key=%s, 累计丢弃 %d)",
                key,
                self._dropped,
            )
            return False
        if queue is None:
            queue = self._queues[key] = deque()
            self._ready.put_nowait(key)
        queue.append((fn, args))
        self._pending += 1
        return True

    async def stop(self, timeout: float = 5.0) -> bool:
        """在总预算内排空队列并停止 worker；停过的实例不可重启。"""
        self._stopping = True
        if not self._workers:
            self._started = False
            return True

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        drained = True
        try:
            await asyncio.wait_for(self._ready.join(), timeout=max(0.0, timeout))
        except asyncio.TimeoutError:
            drained = False
            logger.warning("关停超时，取消 %d 条尚未开始的消息", self._pending)
            while not self._ready.empty():
                del self._queues[self._ready.get_nowait()]
                self._ready.task_done()
            for queue in self._queues.values():
                queue.clear()
            self._pending = 0

        for task in self._workers:
            task.cancel()
        done, pending = await asyncio.wait(
            self._workers,
            timeout=max(0.0, deadline - loop.time()),
        )
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                logger.error("消息 worker 异常退出", exc_info=task.exception())
        self._workers = list(pending)
        self._started = False
        return drained and not pending

    async def _worker_loop(self) -> None:
        while True:
            key = await self._ready.get()
            queue = self._queues[key]
            fn, args = queue.popleft()
            self._pending -= 1
            try:
                result = fn(*args)
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("消息处理任务异常")
            finally:
                # 执行期间同频道的新消息只入队，结束后才允许下一个 worker 领取。
                if queue:
                    self._ready.put_nowait(key)
                else:
                    del self._queues[key]
                self._ready.task_done()
