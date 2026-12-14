from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
from urllib.parse import urlparse

import aiohttp

from core.logger import setup_logger
from core.paths import PROJECT_ROOT_PATH
from core.settings import NETEASE_CLOUD

logger = setup_logger("NeteaseApiRuntime")


class NeteaseApiRuntime:
    def __init__(self) -> None:
        self._process: asyncio.subprocess.Process | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        self._stop_event.clear()
        directory = str(NETEASE_CLOUD.get("auto_start_path") or "").strip()
        if not directory:
            return
        base_url = str(NETEASE_CLOUD.get("base_url") or "http://127.0.0.1:3000").rstrip("/")
        endpoint = urlparse(base_url)
        if endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}:
            return
        binary = PROJECT_ROOT_PATH / directory / ("ncm-server.exe" if os.name == "nt" else "ncm-server")
        if not binary.is_file():
            logger.warning("找不到网易云 API 程序 %s，请运行部署脚本安装", binary)
            return

        # 本机根路径不请求上游，未监听的端口也只需短暂探测。
        timeout = aiohttp.ClientTimeout(total=0.25)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            if await self._api_is_ready(session, base_url):
                logger.info("网易云 API 已在运行，跳过重复启动。")
                return
            env = os.environ.copy()
            env["NCM_HOST"] = "[::1]" if endpoint.hostname == "::1" else "127.0.0.1"
            env["NCM_PORT"] = str(endpoint.port or 80)
            logger.info("正在启动网易云 API %s", binary)
            try:
                process = await asyncio.create_subprocess_exec(
                    str(binary),
                    cwd=str(binary.parent),
                    env=env,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            except OSError as exc:
                logger.warning("启动网易云 API 失败: %s", exc)
                return

            self._process = process
            for _ in range(30):
                if self._stop_event.is_set():
                    return
                if process.returncode is not None:
                    logger.warning("网易云 API 已退出 (code=%s)", process.returncode)
                    return
                if await self._api_is_ready(session, base_url):
                    logger.info("网易云 API 已就绪。")
                    return
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=0.1)
            logger.warning("网易云 API 启动超时，音乐功能可能不可用。")

    @staticmethod
    async def _api_is_ready(session: aiohttp.ClientSession, base_url: str) -> bool:
        try:
            async with session.get(f"{base_url}/") as response:
                return response.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    async def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        process = self._process
        self._process = None
        if process is None or process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=max(0.0, timeout))
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
        except ProcessLookupError:
            pass
        except Exception as exc:
            logger.warning("停止网易云 API 时出现异常: %s", exc)
        finally:
            logger.info("网易云 API 已停止。")
