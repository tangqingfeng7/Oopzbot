"""音频下载、预加载、Agora 推流播放状态监测与 Web 播放器链接生成。"""

from __future__ import annotations

import asyncio
import inspect
import socket
import time
import urllib.request
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast
from urllib.parse import urlencode, urlparse, urlsplit

from infrastructure.config.constants import HTTP_TIMEOUT_DOWNLOAD, HTTP_TIMEOUT_PROBE
from infrastructure.config.logger import get_logger
from infrastructure.config.settings import WEB_PLAYER_CONFIG
from infrastructure.http.remote_fetch import SafeRemoteFetcher
from interfaces.web.web_link_token import ensure_token
from interfaces.web.web_player_config import on_config_refresh

logger = get_logger("MusicPlayback")

MAX_AUDIO_BYTES = 100 * 1024 * 1024
_PLAY_POLL_INTERVAL = 0.5
_PLAY_POLL_MAX_FAILURES = 3
_ACTIVE_PLAYBACK_STATES = frozenset({"playing", "paused"})
_WARMUP_WAIT_TIMEOUT = 60.0
_NETEASE_REMOTE_AUDIO_SUFFIXES = ("music.126.net", "music.163.com")


class PlaybackAbortedError(RuntimeError):
    """音频准备或推流前语音服务已关闭或播放会话已失效。"""


class AudioPlayback:
    """音乐音频下载、预加载、播放状态与结束通知。"""

    def __init__(self, voice_service, *, proxy_value=None, supervisor=None) -> None:
        self.service = voice_service
        self._fetcher = SafeRemoteFetcher(proxy_value=proxy_value)
        self._supervisor = supervisor
        self._preloaded: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self._preload_tasks: dict[str, asyncio.Task[None]] = {}
        self._playing = False
        self._playback_watch: asyncio.Task[None] | None = None
        self.playback_ended = asyncio.Event()
        self._warmup_started = False
        self._warmup_done = asyncio.Event()
        self._closed = False

    @property
    def available(self) -> bool:
        return not self._closed

    def bind_service(self, voice_service, *, proxy_value=None) -> None:
        """在旧会话关闭后绑定新 SDK 语音服务。"""
        self.service = voice_service
        self._fetcher = SafeRemoteFetcher(proxy_value=proxy_value)
        self._playing = False
        self._closed = False
        self._warmup_started = False
        self._warmup_done.clear()
        self.playback_ended.set()

    async def warmup(self) -> None:
        if self._closed:
            return
        from application.runtime import env_flag

        raw_app_id = getattr(getattr(self.service, "_config", None), "agora_app_id", None)
        if env_flag("BOT_DISABLE_VOICE") or (isinstance(raw_app_id, str) and not raw_app_id.strip()):
            self._warmup_done.set()
            return
        self._warmup_started = True
        started = time.monotonic()
        try:
            await self.service.start()
        except Exception as exc:
            logger.warning("语音浏览器预热失败，首次进入语音频道可能变慢: %s", exc)
        else:
            logger.info("语音浏览器预热完成，耗时 %.1fs", time.monotonic() - started)
        finally:
            self._warmup_done.set()

    async def wait_for_warmup(self) -> None:
        if not self._warmup_started or self._warmup_done.is_set():
            return
        try:
            await asyncio.wait_for(self._warmup_done.wait(), timeout=_WARMUP_WAIT_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("等待语音浏览器预热超时，仍继续进入语音频道")

    @property
    def is_playing(self) -> bool:
        return self._playing

    def set_playing(self, playing: bool) -> None:
        """同步播放状态，并启动或停止曲目结束监测。"""
        self._playing = playing
        if playing:
            self._watch_playback_end()
        else:
            self._cancel_playback_watch()

    def preload_audio(self, url: str, *, headers: Mapping[str, str] | None = None) -> None:
        url = str(url or "").strip()
        if self._closed or not url or url in self._preloaded or url in self._preload_tasks:
            return
        coroutine = self._preload(url, headers=headers)
        task = (
            self._supervisor.create(coroutine, name="voice-audio-preload")
            if self._supervisor is not None
            else asyncio.create_task(coroutine, name="voice-audio-preload")
        )
        self._preload_tasks[url] = task
        task.add_done_callback(lambda _task, key=url: self._preload_tasks.pop(key, None))

    async def _preload(self, url: str, *, headers: Mapping[str, str] | None = None) -> None:
        try:
            payload = await asyncio.to_thread(
                self._fetcher.fetch,
                url,
                max_bytes=MAX_AUDIO_BYTES,
                timeout=(10, HTTP_TIMEOUT_DOWNLOAD),
                headers=headers,
            )
        except Exception as exc:
            logger.debug("语音预加载失败: %s", exc)
            return
        if self._closed:
            return
        self._preloaded[url] = payload
        self._preloaded.move_to_end(url)
        while len(self._preloaded) > 3:
            self._preloaded.popitem(last=False)

    def _ensure_can_publish(self, should_play: Callable[[], bool] | None) -> None:
        if self._closed:
            raise PlaybackAbortedError("语音播放服务已关闭")
        if should_play is not None and not should_play():
            raise PlaybackAbortedError("播放会话已失效")

    async def play_audio(
        self,
        url: str,
        on_started=None,
        *,
        headers: Mapping[str, str] | None = None,
        prefer_remote: bool = False,
        should_play: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        url = str(url or "").strip()
        if not url:
            raise ValueError("音频 URL 不能为空")
        self._ensure_can_publish(should_play)
        pending = self._preload_tasks.get(url)
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        self._ensure_can_publish(should_play)
        cached = self._preloaded.pop(url, None)
        if cached is None and prefer_remote and self._is_netease_remote_audio(url):
            play_url = getattr(self.service, "play_url", None)
            if callable(play_url):
                started = time.monotonic()
                try:
                    self._ensure_can_publish(should_play)
                    pending_result = play_url(url)
                    if not inspect.isawaitable(pending_result):
                        raise TypeError("voice play_url() must return an awaitable")
                    result = await cast(Awaitable[dict[str, Any]], pending_result)
                except PlaybackAbortedError:
                    raise
                except Exception as exc:
                    logger.debug("浏览器直载网易云音频失败，回退安全下载: %s", exc)
                else:
                    if result and result.get("ok", False):
                        self._ensure_can_publish(should_play)
                        logger.info(
                            "网易云音频由语音浏览器直接加载，耗时 %.1fs",
                            time.monotonic() - started,
                        )
                        if on_started is not None:
                            callback_result = on_started()
                            if inspect.isawaitable(callback_result):
                                await callback_result
                        self._playing = True
                        self.playback_ended.clear()
                        self._watch_playback_end()
                        return result
                    logger.debug(
                        "浏览器直载网易云音频未成功，回退安全下载: %s",
                        (result or {}).get("error") or "empty result",
                    )
        if cached is None:
            started = time.monotonic()
            cached = await asyncio.to_thread(
                self._fetcher.fetch,
                url,
                max_bytes=MAX_AUDIO_BYTES,
                timeout=(10, HTTP_TIMEOUT_DOWNLOAD),
                headers=headers,
            )
            logger.debug("音频未命中预加载，现下载耗时 %.1fs", time.monotonic() - started)
        self._ensure_can_publish(should_play)
        data, mime_type = cached
        publish_started = time.monotonic()
        result = await self.service.play_bytes(data, mime_type=mime_type or "audio/mpeg")
        if not result or not result.get("ok", False):
            raise RuntimeError(str((result or {}).get("error") or "SDK 语音播放失败"))
        self._ensure_can_publish(should_play)
        logger.debug("推流到语音频道耗时 %.1fs", time.monotonic() - publish_started)
        self._playing = True
        self.playback_ended.clear()
        self._watch_playback_end()
        if on_started is not None:
            callback_result = on_started()
            if inspect.isawaitable(callback_result):
                await callback_result
        return result

    @staticmethod
    def _is_netease_remote_audio(url: str) -> bool:
        """只允许网易云自有音频域名绕过 Python→Base64 的重复搬运。"""
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").lower().rstrip(".")
        except ValueError:
            return False
        if parsed.scheme not in {"http", "https"} or not host:
            return False
        return any(
            host == suffix or host.endswith("." + suffix)
            for suffix in _NETEASE_REMOTE_AUDIO_SUFFIXES
        )

    def _watch_playback_end(self) -> None:
        self._cancel_playback_watch()
        coroutine = self._await_playback_end()
        self._playback_watch = (
            self._supervisor.create(coroutine, name="voice-playback-end")
            if self._supervisor is not None
            else asyncio.create_task(coroutine, name="voice-playback-end")
        )

    def _cancel_playback_watch(self) -> None:
        task = self._playback_watch
        self._playback_watch = None
        if task is not None and not task.done():
            task.cancel()

    async def _await_playback_end(self) -> None:
        failures = 0
        while self._playing and not self._closed:
            await asyncio.sleep(_PLAY_POLL_INTERVAL)
            if not self._playing or self._closed:
                return
            try:
                state = await self.service.get_state()
            except Exception as exc:
                failures += 1
                if failures >= _PLAY_POLL_MAX_FAILURES:
                    logger.debug("连续查询播放状态失败，按已停止处理: %s", exc)
                    self._mark_playback_ended()
                    return
                continue
            failures = 0
            if state in _ACTIVE_PLAYBACK_STATES:
                continue
            logger.info("语音推流播放完成 (state=%s)", state)
            self._mark_playback_ended()
            return

    def _mark_playback_ended(self) -> None:
        self._playing = False
        self.playback_ended.set()

    async def destroy(self, timeout: float = 5.0) -> None:
        if self._closed:
            return
        self._closed = True
        self._playing = False
        self._cancel_playback_watch()
        for task in tuple(self._preload_tasks.values()):
            task.cancel()
        if self._preload_tasks:
            await asyncio.gather(*self._preload_tasks.values(), return_exceptions=True)
        self._preload_tasks.clear()
        self._preloaded.clear()
        try:
            await asyncio.wait_for(self.service.leave(), timeout=max(0.1, timeout))
        except Exception as exc:
            logger.warning("关停时退出语音频道失败，服务端可能残留成员状态: %s", exc)
        await asyncio.wait_for(self.service.close(), timeout=max(0.1, timeout))


_resolved_web_url: str | None = None


def reset_web_player_url_cache() -> None:
    global _resolved_web_url
    _resolved_web_url = None


on_config_refresh(reset_web_player_url_cache)


async def _get_web_player_url() -> str:
    """获取 Web 播放器 URL，自动检测 IP（公网优先，回退内网）。"""
    global _resolved_web_url
    if _resolved_web_url is not None:
        return _resolved_web_url

    url = WEB_PLAYER_CONFIG.get("url", "")
    if url:
        parsed = urlparse(str(url).strip())
        host = (parsed.hostname or "").strip().lower()
        if host in ("0.0.0.0", "::"):
            logger.warning("WEB_PLAYER_CONFIG.url 配置为监听地址 %s，已忽略并改为自动检测", host)
        else:
            _resolved_web_url = str(url).rstrip("/")
            return _resolved_web_url

    port = WEB_PLAYER_CONFIG.get("port", 8080)
    ip = await asyncio.to_thread(_detect_ip)
    if ip:
        host_part = f"[{ip}]" if ":" in ip else ip
        _resolved_web_url = f"http://{host_part}:{port}"
        logger.info("Web 播放器地址自动检测: %s", _resolved_web_url)
        return _resolved_web_url
    return ""


def _detect_ip() -> str:
    """检测本机 IP：优先公网 IPv4，回退公网 IPv6、内网。"""

    def _query(url: str) -> str:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/7.0"})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_PROBE) as resp:
                return resp.read().decode().strip()
        except Exception as e:
            logger.debug("IP 探测服务请求失败 (%s): %s", url, e)
            return ""

    for svc in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com"):
        ip = _query(svc)
        if ip and ":" not in ip:
            return ip

    for svc in ("https://api6.ipify.org", "https://ipv6.icanhazip.com"):
        ip = _query(svc)
        if ip:
            return ip

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception as e:
        logger.debug("内网 IPv4 探测失败: %s", e)

    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        try:
            s.connect(("2001:4860:4860::8888", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception as e:
        logger.debug("内网 IPv6 探测失败: %s", e)
    return ""


async def _web_player_link(redis_client=None, area: str = "") -> str:
    url = await _get_web_player_url()
    if not url:
        return ""
    try:
        token_ttl = int(WEB_PLAYER_CONFIG.get("token_ttl_seconds", 86400) or 0)
    except (TypeError, ValueError):
        token_ttl = 86400
        logger.warning("WEB_PLAYER_CONFIG.token_ttl_seconds 非法，已回退为 86400 秒")
    token = await ensure_token(redis_client=redis_client, ttl_seconds=token_ttl)
    area_id = str(area or "").strip()
    query = f"?{urlencode({'area': area_id})}" if area_id else ""
    if token:
        return f"[▶ 网页播放器]({url}/w/{token}{query})"
    return f"[▶ 网页播放器]({url}{query})"


__all__ = [
    "MAX_AUDIO_BYTES",
    "AudioPlayback",
    "PlaybackAbortedError",
    "_detect_ip",
    "_get_web_player_url",
    "_web_player_link",
    "reset_web_player_url_cache",
]
