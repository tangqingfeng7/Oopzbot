from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from oopz_sdk.config import OopzConfig
from oopz_sdk.transport.voice_browser import _DEFAULT_BROWSER_ARGS, BrowserVoiceTransport

from infrastructure.config.logger import get_logger
from infrastructure.http.proxy import get_playwright_proxy, get_selenium_proxy_argument

logger = get_logger("VoiceBrowser")

_DEFAULT_MAX_RECOVERY_ATTEMPTS = 3
_DEFAULT_RECOVERY_BACKOFF_BASE = 1.0
_RECOVERY_SHUTDOWN_TIMEOUT = 5.0

_CRASH_EXCEPTION_NAMES = frozenset(
    {
        "TargetClosedError",
        "InvalidSessionIdException",
        "WebDriverException",
        "NoSuchWindowException",
    }
)
_CRASH_ERROR_MARKERS = (
    "target closed",
    "has been closed",
    "browser closed",
    "page crashed",
    "connection closed",
    "browser is not ready",
    "event loop is closed",
    "invalid session id",
    "chrome not reachable",
    "session deleted",
    "no such window",
    "browser disconnected",
)


def _is_crash_error(exc: BaseException) -> bool:
    """判断异常是否源于底层 Chromium/Playwright/Selenium 进程崩溃或会话断开。"""
    if type(exc).__name__ in _CRASH_EXCEPTION_NAMES:
        return True
    detail = str(exc).lower()
    return any(marker in detail for marker in _CRASH_ERROR_MARKERS)


class ProjectBrowserVoiceTransport(BrowserVoiceTransport):
    """给 SDK 语音补统一代理、Selenium 回退，以及 Chromium 崩溃检测与自动重启重连。"""

    def __init__(
        self,
        config: OopzConfig,
        *,
        proxy_value: object = None,
        max_recovery_attempts: int = _DEFAULT_MAX_RECOVERY_ATTEMPTS,
        recovery_backoff_base: float = _DEFAULT_RECOVERY_BACKOFF_BASE,
    ):
        super().__init__(config)
        self._proxy_value = proxy_value
        self._selenium_driver = None
        self._max_recovery_attempts = max(1, int(max_recovery_attempts))
        self._recovery_backoff_base = max(0.0, float(recovery_backoff_base))

        self._closing = False
        self._crashed = False
        self._recovering = False
        self._crash_reason = ""
        self._recovery_count = 0
        self._recovery_lock: asyncio.Lock | None = None
        self._recovery_lock_loop: asyncio.AbstractEventLoop | None = None
        self._start_lock: asyncio.Lock | None = None
        self._start_lock_loop: asyncio.AbstractEventLoop | None = None

        # 记录当前语音会话参数，Chromium 崩溃重启后自动重连并恢复音量与状态。
        self._last_join_params: dict[str, Any] | None = None
        self._last_identity: tuple[str, int] | None = None
        self._last_volume: int | None = None
        self._last_voice_state: tuple[bool, bool] | None = None

    @property
    def recovery_count(self) -> int:
        return self._recovery_count

    def _get_recovery_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._recovery_lock is None or self._recovery_lock_loop is not loop:
            self._recovery_lock = asyncio.Lock()
            self._recovery_lock_loop = loop
        return self._recovery_lock

    def _get_start_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._start_lock is None or self._start_lock_loop is not loop:
            self._start_lock = asyncio.Lock()
            self._start_lock_loop = loop
        return self._start_lock

    async def start(self) -> None:
        async with self._get_start_lock():
            if self._started and self._init_done.is_set() and not self._init_error:
                return
            await super().start()

    async def play_url(self, url: str) -> dict[str, Any]:
        # 仅走浏览器直载，禁止 SDK 内部裸 aiohttp 回退与 stop_audio，
        # 避免切歌被 superseded 时反向掐断新歌并绕过 SafeRemoteFetcher。
        result = await self._prepare_and_play("agoraPlayAudio", url)
        return result if isinstance(result, dict) else {"ok": False, "error": "empty result"}

    def _clear_session_state(self) -> None:
        self._last_join_params = None
        self._last_identity = None
        self._last_voice_state = None

    def _mark_crashed(self, reason: str) -> None:
        if self._closing:
            return
        already_crashed = self._crashed
        self._crashed = True
        if not self._crash_reason:
            self._crash_reason = reason
        self._available = False
        if not already_crashed:
            logger.warning("检测到语音浏览器异常退出或崩溃: %s", reason)

    def _attach_playwright_crash_listeners(self, browser: Any, page: Any) -> None:
        if hasattr(browser, "on"):
            browser.on(
                "disconnected",
                lambda *_args: self._mark_crashed("Playwright Chromium 进程已断开"),
            )
        if hasattr(page, "on"):
            page.on(
                "crash",
                lambda *_args: self._mark_crashed("Playwright 语音页面发生崩溃"),
            )
            page.on(
                "close",
                lambda *_args: self._mark_crashed("Playwright 语音页面异常关闭"),
            )

    def _is_browser_healthy(self) -> bool:
        if self._crashed or not self._started:
            return False
        if self._thread is not None and not self._thread.is_alive():
            return False
        if self._thread_loop is not None and self._thread_loop.is_closed():
            return False
        if self._selenium_driver is None:
            browser = self._browser
            if browser is not None and hasattr(browser, "is_connected"):
                try:
                    if not browser.is_connected():
                        return False
                except Exception:
                    return False
            page = self._page
            if page is not None and hasattr(page, "is_closed"):
                try:
                    if page.is_closed():
                        return False
                except Exception:
                    return False
        return True

    async def _init_browser(self) -> None:
        try:
            await self._init_playwright_browser()
            return
        except Exception as exc:
            # Playwright 缺包、greenlet/动态库损坏或 Chromium 启动失败都可以由
            # Selenium 接管。清理已创建的 Playwright 对象后在同一浏览器线程启动。
            logger.warning("SDK Playwright 语音后端不可用，回退 Selenium: %s", exc)
            self._init_done.clear()
            self._init_error = None
            try:
                await super()._shutdown_browser()
            except Exception:
                logger.debug("清理失败的 Playwright 后端时出现异常", exc_info=True)
        self._init_selenium_browser()
        self._init_done.set()

    async def _init_playwright_browser(self) -> None:
        try:
            from playwright.async_api import async_playwright
        except ModuleNotFoundError as exc:
            # 不在此处提前 set _init_done，交由外层 _init_browser 回退 Selenium 后再通知主线程。
            raise RuntimeError(
                "playwright is required for voice browser backend. "
                "Install with: pip install playwright && playwright install chromium"
            ) from exc

        self._playwright = await async_playwright().start()
        launch_kwargs: dict[str, Any] = {
            "headless": self.config.voice_browser_headless,
            "args": list(_DEFAULT_BROWSER_ARGS),
        }
        proxy = get_playwright_proxy(self._proxy_value)
        if proxy:
            launch_kwargs["proxy"] = proxy

        if self.config.voice_browser_executable_path:
            launch_kwargs["executable_path"] = self.config.voice_browser_executable_path
        else:
            launch_kwargs["channel"] = "chromium"

        self._browser = await self._playwright.chromium.launch(**launch_kwargs)
        page = await self._browser.new_page()
        page.set_default_timeout(60_000)
        await page.add_init_script(
            f"window.AGORA_SDK_URL = {self.config.voice_agora_sdk_url!r};"
        )

        html_path = self._voice_html_path()
        await page.goto(html_path.as_uri())
        warmup = await page.evaluate("() => window.agoraWarmup()")
        if not warmup or not warmup.get("ok"):
            raise RuntimeError(
                f"Agora SDK 预热失败: {(warmup or {}).get('error') or 'empty result'}"
            )
        self._page = page
        self._attach_playwright_crash_listeners(self._browser, page)
        self._init_done.set()

    @staticmethod
    def _voice_html_path() -> Path:
        return Path(__file__).resolve().parent / "assets" / "voice" / "agora_player.html"

    def _init_selenium_browser(self) -> None:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service as ChromeService

        options = Options()
        options.add_argument("--headless=new")
        for argument in _DEFAULT_BROWSER_ARGS:
            options.add_argument(argument)
        proxy_argument = get_selenium_proxy_argument(self._proxy_value)
        if proxy_argument:
            options.add_argument(proxy_argument)
        if self.config.voice_browser_executable_path:
            options.binary_location = self.config.voice_browser_executable_path

        driver = None
        last_error: BaseException | None = None
        try:
            from webdriver_manager.chrome import ChromeDriverManager

            driver = webdriver.Chrome(
                service=ChromeService(ChromeDriverManager().install()),
                options=options,
            )
        except Exception as exc:
            last_error = exc

        if driver is None:
            try:
                driver = webdriver.Chrome(options=options)
            except Exception as exc:
                last_error = exc

        if driver is None:
            raise RuntimeError(f"Selenium Chromium 启动失败: {last_error}") from last_error

        try:
            driver.set_script_timeout(60)
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": (
                        "window.AGORA_SDK_URL = "
                        + repr(str(self.config.voice_agora_sdk_url))
                        + ";"
                    )
                },
            )
            driver.get(self._voice_html_path().as_uri())
            warmup = driver.execute_async_script(
                """
                const done = arguments[arguments.length - 1];
                Promise.resolve(window.agoraWarmup())
                    .then(done)
                    .catch((error) => done({ok: false, error: String(error)}));
                """
            )
            if not warmup or not warmup.get("ok"):
                raise RuntimeError(
                    f"Agora SDK 预热失败: {(warmup or {}).get('error') or 'empty result'}"
                )
        except Exception:
            driver.quit()
            raise
        self._selenium_driver = driver

    async def join(
        self,
        *,
        app_id: str | int | None,
        token: str,
        room_id: str,
        uid: str | int,
        oopz_uid: str | None = None,
    ) -> bool:
        ok = await super().join(
            app_id=app_id,
            token=token,
            room_id=room_id,
            uid=uid,
            oopz_uid=oopz_uid,
        )
        if ok:
            self._last_join_params = {
                "app_id": self._normalize_app_id(app_id),
                "token": token,
                "room_id": room_id,
                "uid": int(uid),
                "oopz_uid": self._oopz_uid,
            }
        return ok

    async def leave(self) -> None:
        self._clear_session_state()
        if self._crashed or not self._is_browser_healthy():
            self._agora_uid = None
            self._joined_room = None
            self._joined_uid = None
            return
        await super().leave()

    async def send_identity(
        self,
        oopz_uid: str,
        agora_uid: str | int | None = None,
    ) -> bool:
        ok = await super().send_identity(oopz_uid, agora_uid)
        effective_agora = agora_uid if agora_uid is not None else self._agora_uid
        if ok and effective_agora is not None:
            self._last_identity = (str(oopz_uid), int(effective_agora))
        return ok

    async def set_voice_state(
        self,
        *,
        mic_muted: bool,
        speaker_muted: bool = False,
    ) -> bool:
        ok = await super().set_voice_state(
            mic_muted=mic_muted,
            speaker_muted=speaker_muted,
        )
        if ok:
            self._last_voice_state = (bool(mic_muted), bool(speaker_muted))
        return ok

    async def set_volume(self, volume: int) -> bool:
        ok = await super().set_volume(volume)
        if ok:
            self._last_volume = int(volume)
        return ok

    async def _teardown_for_recovery(self, *, keep_closing: bool = False) -> None:
        previous_closing = self._closing
        self._closing = True
        try:
            loop = self._thread_loop
            if loop is not None and not loop.is_closed():
                if loop.is_running():
                    fut = asyncio.run_coroutine_threadsafe(self._shutdown_browser(), loop)
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(
                            asyncio.wrap_future(fut),
                            timeout=_RECOVERY_SHUTDOWN_TIMEOUT,
                        )
                    with contextlib.suppress(Exception):
                        loop.call_soon_threadsafe(loop.stop)
            elif self._selenium_driver is not None:
                driver = self._selenium_driver
                self._selenium_driver = None
                with contextlib.suppress(Exception):
                    driver.quit()

            thread = self._thread
            if thread is not None and thread.is_alive():
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(thread.join, _RECOVERY_SHUTDOWN_TIMEOUT)

            self._page = None
            self._browser = None
            self._playwright = None
            self._selenium_driver = None
            self._thread = None
            self._thread_loop = None
            self._available = False
            self._started = False
            self._crashed = False
            self._crash_reason = ""
        finally:
            self._closing = True if keep_closing else previous_closing

    async def _replay_session_after_recovery(
        self,
        join_params: dict[str, Any],
        identity: tuple[str, int] | None,
        volume: int | None,
        voice_state: tuple[bool, bool] | None,
    ) -> None:
        result = await self._eval_on_browser(
            "agoraJoin",
            join_params["app_id"],
            join_params["token"],
            join_params["room_id"],
            join_params["uid"],
        )
        if not (result and result.get("ok")):
            raise RuntimeError(f"恢复后重连 Agora 房间失败: {result}")

        self._agora_uid = str(join_params["uid"])
        self._joined_room = str(join_params["room_id"])
        self._joined_uid = str(join_params["uid"])
        if join_params.get("oopz_uid"):
            self._oopz_uid = str(join_params["oopz_uid"])

        target_identity = identity
        if target_identity is None and self._oopz_uid:
            target_identity = (self._oopz_uid, int(join_params["uid"]))
        if target_identity is not None:
            with contextlib.suppress(Exception):
                await self._eval_on_browser(
                    "agoraSetVoiceIdentity",
                    target_identity[0],
                    target_identity[1],
                )
        if volume is not None:
            with contextlib.suppress(Exception):
                await self._eval_on_browser("agoraSetVolume", int(volume))
        target_state = voice_state if voice_state is not None else (False, False)
        with contextlib.suppress(Exception):
            await self._eval_on_browser(
                "agoraSetVoiceState",
                target_state[0],
                target_state[1],
            )

    async def _recover_browser(self, *, reason: str, replay_session: bool = True) -> None:
        lock = self._get_recovery_lock()
        async with lock:
            if self._closing:
                raise RuntimeError("语音浏览器正在关闭，跳过崩溃恢复")
            if self._is_browser_healthy():
                return

            join_params = (
                dict(self._last_join_params)
                if (replay_session and self._last_join_params is not None)
                else None
            )
            identity = self._last_identity
            volume = self._last_volume
            voice_state = self._last_voice_state

            last_error: BaseException | None = None
            self._recovering = True
            try:
                for attempt in range(1, self._max_recovery_attempts + 1):
                    if self._closing:
                        raise RuntimeError("语音浏览器正在关闭，跳过崩溃恢复")
                    logger.warning(
                        "语音浏览器异常 (%s)，开始第 %d/%d 次重启恢复",
                        reason,
                        attempt,
                        self._max_recovery_attempts,
                    )
                    await self._teardown_for_recovery()
                    if self._closing:
                        raise RuntimeError("语音浏览器正在关闭，跳过崩溃恢复")
                    try:
                        await self.start()
                        if self._closing:
                            await self._teardown_for_recovery(keep_closing=True)
                            raise RuntimeError("语音浏览器正在关闭，跳过崩溃恢复")
                        if join_params is not None:
                            await self._replay_session_after_recovery(
                                join_params,
                                identity,
                                volume,
                                voice_state,
                            )
                            logger.info(
                                "语音浏览器重启恢复成功并已自动重连房间: room=%s",
                                join_params["room_id"],
                            )
                        else:
                            logger.info("语音浏览器重启恢复成功")
                        self._recovery_count += 1
                        return
                    except Exception as exc:
                        if self._closing:
                            raise RuntimeError("语音浏览器正在关闭，跳过崩溃恢复") from exc
                        last_error = exc
                        self._available = False
                        self._started = False
                        self._crashed = True
                        self._crash_reason = str(exc)
                        logger.warning(
                            "语音浏览器第 %d/%d 次重启恢复失败: %s",
                            attempt,
                            self._max_recovery_attempts,
                            exc,
                        )
                        if attempt < self._max_recovery_attempts and self._recovery_backoff_base > 0:
                            delay = self._recovery_backoff_base * (2 ** (attempt - 1))
                            await asyncio.sleep(delay)
                            if self._closing:
                                raise RuntimeError("语音浏览器正在关闭，跳过崩溃恢复") from exc

                raise RuntimeError(
                    f"语音浏览器重启恢复失败（已重试 {self._max_recovery_attempts} 次）: {last_error}"
                ) from last_error
            finally:
                self._recovering = False

    async def get_state(self) -> str:
        if not self._started and not self._recovering and not self._crashed:
            return "idle"
        result = await self._run_on_browser("agoraState")
        return str(result or "idle")

    async def get_status(self) -> dict[str, Any]:
        if not self._started and not self._recovering and not self._crashed:
            return {
                "state": "idle",
                "hasClient": False,
                "currentOopzUid": self._oopz_uid,
                "currentAgoraUid": self._agora_uid,
            }
        result = await self._run_on_browser("agoraGetStatus")
        if isinstance(result, dict):
            return result
        return {
            "state": str(result or "unknown"),
            "currentOopzUid": self._oopz_uid,
            "currentAgoraUid": self._agora_uid,
        }

    async def _eval_on_browser(self, method: str, *args: Any) -> Any:
        await self.start()
        driver = self._selenium_driver
        if driver is None:
            return await super()._run_on_browser(method, *args)
        if self._thread_loop is None:
            raise RuntimeError("Selenium 语音浏览器尚未就绪")

        async def invoke() -> Any:
            script = """
                const done = arguments[arguments.length - 1];
                const method = arguments[0];
                const values = Array.prototype.slice.call(arguments, 1, -1);
                try {
                    Promise.resolve(window[method](...values))
                        .then(done)
                        .catch((error) => done({ok: false, error: String(error)}));
                } catch (error) {
                    done({ok: false, error: String(error)});
                }
            """
            return driver.execute_async_script(script, method, *args)

        future = asyncio.run_coroutine_threadsafe(invoke(), self._thread_loop)
        return await asyncio.wrap_future(future)

    async def _run_on_browser(self, method: str, *args: Any) -> Any:
        if self._closing:
            return await self._eval_on_browser(method, *args)

        replay_session = method != "agoraJoin"
        if self._recovering or self._crashed or (self._started and not self._is_browser_healthy()):
            await self._recover_browser(
                reason=self._crash_reason or "浏览器实例不可用",
                replay_session=replay_session,
            )

        try:
            return await self._eval_on_browser(method, *args)
        except Exception as exc:
            if self._closing or not (self._crashed or _is_crash_error(exc)):
                raise
            self._mark_crashed(f"执行 {method} 时检测到浏览器异常: {exc}")
            await self._recover_browser(
                reason=self._crash_reason or str(exc),
                replay_session=replay_session,
            )
            return await self._eval_on_browser(method, *args)

    async def close(self) -> None:
        self._closing = True
        self._clear_session_state()
        lock = self._get_recovery_lock()
        async with lock:
            try:
                if self._crashed or (self._started and not self._is_browser_healthy()):
                    await self._teardown_for_recovery(keep_closing=True)
                else:
                    await super().close()
            finally:
                self._crashed = False
                self._crash_reason = ""
                self._closing = False

    async def _shutdown_browser(self) -> None:
        driver = self._selenium_driver
        self._selenium_driver = None
        if driver is not None:
            with contextlib.suppress(Exception):
                driver.quit()
            return
        await super()._shutdown_browser()
