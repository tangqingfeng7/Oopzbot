from __future__ import annotations

import asyncio

from application.lifecycle.background_services import BackgroundServiceRunner
from application.lifecycle.context_builder import AppContext
from application.lifecycle.netease_api_runtime import NeteaseApiRuntime
from application.lifecycle.task_supervisor import TaskSupervisor
from infrastructure.config.logger import setup_logger

logger = setup_logger("ShutdownCoordinator")


class ShutdownCoordinator:
    TOTAL_BUDGET_SECONDS = 20.0
    DISPATCHER_DRAIN_SECONDS = 8.0

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._stopped = False

    async def stop(
        self,
        context: AppContext | None,
        netease_runtime: NeteaseApiRuntime,
        background_services: BackgroundServiceRunner | None = None,
        supervisor: TaskSupervisor | None = None,
    ) -> None:
        async with self._lock:
            if self._stopped:
                return
            self._stopped = True

        try:
            await asyncio.wait_for(
                self._stop_in_order(
                    context,
                    netease_runtime,
                    background_services,
                    supervisor,
                ),
                timeout=self.TOTAL_BUDGET_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning("应用关停已用尽 %.0f 秒总预算", self.TOTAL_BUDGET_SECONDS)

    async def _stop_in_order(
        self,
        context: AppContext | None,
        netease_runtime: NeteaseApiRuntime,
        background_services: BackgroundServiceRunner | None,
        supervisor: TaskSupervisor | None,
    ) -> None:
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        deadline = started_at + self.TOTAL_BUDGET_SECONDS

        def remaining(cap: float | None = None) -> float:
            value = max(0.0, deadline - loop.time())
            return min(value, cap) if cap is not None else value

        async def attempt(name: str, awaitable) -> None:
            try:
                await awaitable
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("停止 %s 时出现异常: %s", name, exc)

        # 1. 先停掉所有外部入口，不再接收新请求和平台消息（此时保留 REST、语音与音乐服务）
        if background_services is not None:
            await attempt(
                "外部入口",
                background_services.stop_ingress(timeout=remaining(5.0)),
            )

        if context is not None:
            stop_ingress = getattr(context.client, "stop_ingress", None)
            if callable(stop_ingress):
                await attempt("Oopz 消息入口", stop_ingress())

        # 2. 排空已经进入分发器的命令：在途点歌/回复仍可正常调用语音、音乐和 SDK
        dispatcher_stopped = True
        if context is not None and context.dispatcher is not None:
            try:
                dispatcher_stopped = await context.dispatcher.stop(
                    timeout=remaining(self.DISPATCHER_DRAIN_SECONDS)
                )
            except Exception as exc:
                dispatcher_stopped = False
                logger.warning("停止消息分发器时出现异常: %s", exc)

        # 3. 排空后再关闭音乐/语音、撤回、通知等后台服务和插件
        if background_services is not None:
            await attempt(
                "后台生产者",
                background_services.stop_producers(timeout=remaining(5.0)),
            )

        if not dispatcher_stopped:
            logger.warning("消息分发器未完全停止，跳过插件卸载以避免并发清空注册表")
        elif background_services is not None:
            await attempt(
                "插件",
                background_services.stop_plugins(timeout=remaining(5.0)),
            )

        # 4. 最后关闭 SDK 底层连接、缓存、数据库和托管任务
        if context is not None:
            await attempt("Oopz-SDK", context.client.stop())

        if context is not None:
            from infrastructure.oopz.name_resolver import get_resolver

            await attempt("名称缓存", get_resolver().close())

        from infrastructure.storage.database import close_database

        await attempt("数据库", close_database())
        await attempt("网易云 API", netease_runtime.stop(timeout=remaining(5.0)))

        effective_supervisor = supervisor or (context.supervisor if context else None)
        if effective_supervisor is not None:
            await attempt(
                "后台任务",
                effective_supervisor.close(timeout=remaining()),
            )

        logger.info("应用运行时已按顺序停止（%.2fs）", loop.time() - started_at)
