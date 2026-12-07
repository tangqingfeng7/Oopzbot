from __future__ import annotations

import asyncio
import signal
from typing import Any

from application.lifecycle import (
    AppContext,
    AppContextBuilder,
    BackgroundServiceRunner,
    NeteaseApiRuntime,
    ShutdownCoordinator,
    StartupResourceBuilder,
    TaskSupervisor,
)
from infrastructure.config.logger import setup_logger

logger = setup_logger("Main")


class BotApplication:
    """在一个 asyncio 事件循环内组装、运行并关闭 Bot。"""

    def __init__(self) -> None:
        self._netease_runtime = NeteaseApiRuntime()
        self._background_services = BackgroundServiceRunner()
        self._context_builder = AppContextBuilder()
        self._shutdown = ShutdownCoordinator()
        self._startup_resources = StartupResourceBuilder()
        self._supervisor = TaskSupervisor()
        self._context: AppContext | None = None
        self._stop_event = asyncio.Event()
        self._shutdown_in_progress = False
        self._stop_signal: signal.Signals | None = None

    @staticmethod
    def _warn_if_no_admins() -> None:
        from infrastructure.config.settings import ADMIN_UIDS

        if ADMIN_UIDS:
            return
        logger.warning("=" * 50)
        logger.warning("未配置 ADMIN_UIDS，所有管理命令对任何人都不可用。")
        logger.warning("在频道里发送 /setup 可查看你的 UID 与配置步骤。")
        logger.warning("=" * 50)

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()

        def request_stop(sig: signal.Signals) -> None:
            if self._stop_signal is None:
                self._stop_signal = sig
            self._stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, request_stop, sig)
            except (NotImplementedError, RuntimeError):
                signal.signal(
                    sig,
                    lambda _signum, _frame, value=sig: loop.call_soon_threadsafe(
                        request_stop,
                        value,
                    ),
                )

    async def _await_startup_step(
        self,
        coro: Any,
        stop_waiter: asyncio.Task[bool],
        *,
        name: str,
    ) -> tuple[bool, Any]:
        """执行启动步骤并监听停止事件；收到停止信号时立即取消该步骤。"""
        if self._stop_event.is_set():
            coro.close()
            return False, None
        step_task = asyncio.create_task(coro, name=name)
        done, _pending = await asyncio.wait(
            {step_task, stop_waiter},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if step_task in done:
            return True, await step_task
        step_task.cancel()
        await asyncio.gather(step_task, return_exceptions=True)
        return False, None

    async def run(self) -> None:
        logger.info("=" * 50)
        logger.info("Oopz Bot 正在启动...")
        logger.info("=" * 50)
        self._warn_if_no_admins()
        self._install_signal_handlers()

        failure_waiter: asyncio.Task | None = None
        stop_waiter: asyncio.Task[bool] | None = None
        try:
            stop_waiter = asyncio.create_task(
                self._stop_event.wait(),
                name="application-stop-waiter",
            )
            ok, _ = await self._await_startup_step(
                self._startup_resources.build(),
                stop_waiter,
                name="startup-resources",
            )
            if not ok:
                return
            ok, _ = await self._await_startup_step(
                self._netease_runtime.start(),
                stop_waiter,
                name="startup-netease",
            )
            if not ok:
                return
            ok, context = await self._await_startup_step(
                self._context_builder.build(self._supervisor),
                stop_waiter,
                name="startup-context",
            )
            if not ok or context is None:
                return
            self._context = context
            ok, _ = await self._await_startup_step(
                self._background_services.start(context),
                stop_waiter,
                name="startup-background",
            )
            if not ok or self._stop_event.is_set():
                return

            failure_waiter = asyncio.create_task(
                self._supervisor.wait_failure(),
                name="application-failure-waiter",
            )
            done, _pending = await asyncio.wait(
                {failure_waiter, stop_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if failure_waiter in done:
                raise await failure_waiter
        finally:
            for waiter in (failure_waiter, stop_waiter):
                if waiter is not None and not waiter.done():
                    waiter.cancel()
            await asyncio.gather(
                *(waiter for waiter in (failure_waiter, stop_waiter) if waiter is not None),
                return_exceptions=True,
            )
            await self.stop()

        logger.info("Oopz Bot 已停止。")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._shutdown_in_progress:
            return
        self._shutdown_in_progress = True
        if self._stop_signal is not None:
            logger.info("收到 %s，正在停止...", self._stop_signal.name)
        await self._shutdown.stop(
            self._context,
            self._netease_runtime,
            self._background_services,
            self._supervisor,
        )
