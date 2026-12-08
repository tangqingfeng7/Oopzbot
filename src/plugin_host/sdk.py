from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any, Protocol, cast

import aiohttp

from core.constants import USER_AGENT, Msg
from core.logger import get_logger
from core.paths import PROJECT_ROOT, PROJECT_ROOT_PATH
from plugin_host.base import (
    BotModule,
    PluginCommandCapabilities,
    PluginConfig,
    PluginConfigField,
    PluginConfigSpec,
    PluginConfigValidationError,
    PluginHelpTopic,
    PluginMetadata,
)
from storage.http_client import ManagedHttpClient


class _CommandCapabilitiesProvider(Protocol):
    @property
    def command_capabilities(self) -> PluginCommandCapabilities: ...


class PluginCommandMixin:
    """为插件提供统一的 mention/slash 命令入口。"""

    command_error_prefix: str = "命令出错"
    command_log_name: str = "Plugin"

    @property
    def command_capabilities(self) -> PluginCommandCapabilities:
        """委托给 MRO 中的插件基类，声明 mixin 所需的宿主能力。"""
        parent = cast(_CommandCapabilitiesProvider, super())
        return parent.command_capabilities

    async def handle_mention(self, text: str, channel: str, area: str, user: str, handler: Any) -> bool:
        for prefix in sorted(self.command_capabilities.mention_prefixes, key=len, reverse=True):
            if text.startswith(prefix):
                await self._run_plugin_command(text[len(prefix) :].strip(), channel, area, user, handler)
                return True
        return False

    async def handle_slash(
        self,
        command: str,
        subcommand: str | None,
        arg: str | None,
        channel: str,
        area: str,
        user: str,
        handler: Any,
    ) -> bool:
        aliases = {str(c).strip().lower() for c in self.command_capabilities.slash_commands}
        if (command or "").strip().lower() not in aliases:
            return False
        parts = []
        if subcommand:
            parts.append(str(subcommand))
        if arg:
            parts.append(str(arg))
        await self._run_plugin_command(" ".join(parts).strip(), channel, area, user, handler)
        return True

    async def _run_plugin_command(
        self, command_text: str, channel: str, area: str, user: str, handler: Any
    ) -> None:
        try:
            await self.dispatch_command(command_text, channel, area, user, handler)
        except Exception as exc:
            get_logger(self.command_log_name).exception(
                "%s: command failed: %s", self.command_log_name, command_text
            )
            await self._send(handler, f"{self.command_error_prefix}: {exc}", channel, area)

    @staticmethod
    async def _send(handler: Any, text: str, channel: str, area: str) -> None:
        await handler.sender.send_message(text, channel=channel, area=area)

    async def dispatch_command(
        self, command_text: str, channel: str, area: str, user: str, handler: Any
    ) -> None:
        """子类实现：解析并执行具体命令。"""
        raise NotImplementedError


class IntervalWorker:
    """按固定间隔运行 ``_tick`` 的可取消异步任务基类。"""

    _NAME = "IntervalWorker"

    def __init__(self, interval: int) -> None:
        self._interval = max(1, int(interval))
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._logger = get_logger(self._NAME)

    @property
    def stopping(self) -> bool:
        """供 ``_tick`` 在长循环中检查是否应提前退出。"""
        return self._stop_event.is_set()

    def _start_task(self) -> bool:
        """启动后台任务；若已在运行返回 False（幂等）。"""
        if self._task is not None and not self._task.done():
            return False
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run(), name=self._NAME)
        return True

    async def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
            await asyncio.wait_for(task, timeout=max(0.0, timeout))

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
                return
            except asyncio.TimeoutError:
                pass
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._logger.exception("%s: tick failed", self._NAME)

    async def _tick(self) -> None:
        raise NotImplementedError


class JsonHttpClient:
    """带重试与 JSON 解析的异步 HTTP 客户端基类。"""

    _LOG_NAME = "PluginHttp"

    def __init__(
        self,
        *,
        session=None,
        timeout: int = 15,
        retries: int = 2,
        proxies: dict | None = None,
        proxy_value: object = None,
    ) -> None:
        self._http = session or ManagedHttpClient(proxy_value=proxy_value)
        self._timeout = max(1, int(timeout))
        self._retries = max(1, int(retries))
        self._proxies = proxies
        self._logger = get_logger(self._LOG_NAME)

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        json: Any = None,
        headers: dict | None = None,
        on_status: Callable[[int], Any] | None = None,
    ) -> Any:
        """发起带重试的 JSON 请求。"""
        merged_headers = {"User-Agent": USER_AGENT}
        if headers:
            merged_headers.update(headers)
        last_error = ""
        for attempt in range(1, self._retries + 1):
            try:
                status, payload = await self._http.request_payload(
                    method,
                    url,
                    params=params or {},
                    json_body=json,
                    headers=merged_headers,
                    timeout=self._timeout,
                    raise_for_status=False,
                )
                if on_status is not None:
                    intercepted = on_status(status)
                    if intercepted is not None:
                        return intercepted
                if status >= 400:
                    raise RuntimeError(f"HTTP {status}")
                return payload
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError, RuntimeError) as exc:
                last_error = str(exc)
                self._logger.warning("%s %s attempt %d: %s", method, url, attempt, exc)
            except ValueError as exc:
                return {"_error": f"JSON 解析失败: {exc}"}
            if attempt < self._retries:
                await asyncio.sleep(min(attempt, 3))
        return {"_error": last_error}

    async def close(self) -> None:
        closer = getattr(self._http, "close", None)
        if closer is not None:
            await closer()


_BROWSER_LAUNCH_ARGS = ["--no-sandbox", "--disable-dev-shm-usage"]


class HeadlessBrowser:
    """共享的无头 Chromium 浏览器包装，供需要截图渲染的插件复用。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._playwright: Any = None
        self._browser: Any = None

    async def _ensure_browser(self) -> Any:
        async with self._lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            from playwright.async_api import async_playwright

            if self._playwright is None:
                self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(
                headless=True,
                channel="chromium",
                args=_BROWSER_LAUNCH_ARGS,
            )
            return self._browser

    @contextlib.asynccontextmanager
    async def page(self, **context_options: Any) -> AsyncIterator[Any]:
        browser = await self._ensure_browser()
        context = await browser.new_context(**context_options)
        try:
            yield await context.new_page()
        finally:
            with contextlib.suppress(Exception):
                await context.close()

    async def close(self) -> None:
        async with self._lock:
            browser, playwright = self._browser, self._playwright
            self._browser = self._playwright = None
        if browser is not None:
            with contextlib.suppress(Exception):
                await browser.close()
        if playwright is not None:
            with contextlib.suppress(Exception):
                await playwright.stop()


__all__ = [
    "PROJECT_ROOT",
    "PROJECT_ROOT_PATH",
    "USER_AGENT",
    "BotModule",
    "HeadlessBrowser",
    "IntervalWorker",
    "JsonHttpClient",
    "ManagedHttpClient",
    "Msg",
    "PluginCommandCapabilities",
    "PluginCommandMixin",
    "PluginConfig",
    "PluginConfigField",
    "PluginConfigSpec",
    "PluginConfigValidationError",
    "PluginHelpTopic",
    "PluginMetadata",
    "get_logger",
]
