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
from infrastructure.config.settings import NETEASE_CLOUD, WEB_PLAYER_CONFIG
from infrastructure.http.remote_fetch import SafeRemoteFetcher
from interfaces.web.web_link_token import ensure_token
from interfaces.web.web_player_config import active_web_port, on_config_refresh

logger = get_logger("MusicPlayback")

MAX_AUDIO_BYTES = 100 * 1024 * 1024
_PLAY_POLL_INTERVAL = 0.5
_PLAY_POLL_MAX_FAILURES = 3
_ACTIVE_PLAYBACK_STATES = frozenset({"playing", "paused"})
_WARMUP_WAIT_TIMEOUT = 60.0
_NETEASE_REMOTE_AUDIO_SUFFIXES = ("music.126.net", "music.163.com")
_DEFAULT_NETEASE_DOWNLOAD_TIMEOUT = 120
_DEFAULT_NETEASE_DOWNLOAD_RETRIES = 2


def _netease_download_options() -> tuple[int, int]:
    """读取网易云音频下载的读超时（秒）与失败重试次数。"""
    try:
        timeout = int(
            NETEASE_CLOUD.get("audio_download_timeout", _DEFAULT_NETEASE_DOWNLOAD_TIMEOUT)
        )
    except (TypeError, ValueError):
        timeout = _DEFAULT_NETEASE_DOWNLOAD_TIMEOUT
    try:
        retries = int(
            NETEASE_CLOUD.get("audio_download_retries", _DEFAULT_NETEASE_DOWNLOAD_RETRIES)
        )
    except (TypeError, ValueError):
        retries = _DEFAULT_NETEASE_DOWNLOAD_RETRIES
    return max(5, min(600, timeout)), max(0, min(10, retries))


class PlaybackAbortedError(RuntimeError):
    """音频准备或推流前语音服务已关闭或播放会话已失效。"""


class AudioPlayback:
    """音乐音频下载、预加载、播放状态与结束通知。"""

    def __init__(self, voice_service, *, proxy_value=None, supervisor=None) -> None:
        self.service = voice_service
        self._fetcher = SafeRemoteFetcher(proxy_value=proxy_value)
        self._supervisor = supervisor
        # None 表示该地址已用完下载次数，正式播放仍可尝试浏览器直载。
        self._preloaded: OrderedDict[str, tuple[bytes, str] | None] = OrderedDict()
        self._preload_tasks: dict[str, asyncio.Task[None]] = {}
        self._playing = False
        self._playback_watch: asyncio.Task[None] | None = None
        self.playback_ended = asyncio.Event()
        self._warmup_started = False
        self._warmup_done = asyncio.Event()
        self._closed = False
        self._publish_seq = 0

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
        self._publish_seq += 1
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

    def preload_audio(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        platform_name: str | None = None,
    ) -> None:
        url = str(url or "").strip()
        if self._closed or not url or url in self._preloaded or url in self._preload_tasks:
            return
        coroutine = self._preload(url, headers=headers, platform_name=platform_name)
        task = (
            self._supervisor.create(coroutine, name="voice-audio-preload")
            if self._supervisor is not None
            else asyncio.create_task(coroutine, name="voice-audio-preload")
        )
        self._preload_tasks[url] = task
        def finished(done: asyncio.Task[None]) -> None:
            if self._preload_tasks.get(url) is done:
                self._preload_tasks.pop(url)

        task.add_done_callback(finished)

    def cancel_preloads(self, *, keep_url: str = "") -> None:
        """切歌保留即将使用的预加载，退房时释放全部下载和缓存。"""
        for url, task in tuple(self._preload_tasks.items()):
            if url != keep_url:
                self._preload_tasks.pop(url)
                task.cancel()
        for url, payload in tuple(self._preloaded.items()):
            if not keep_url or (url != keep_url and payload is None):
                self._preloaded.pop(url)

    def _is_netease_download(
        self,
        url: str,
        *,
        platform_name: str | None = None,
        prefer_remote: bool = False,
    ) -> bool:
        if platform_name is not None and str(platform_name).strip():
            return str(platform_name).strip().lower() == "netease"
        return prefer_remote or self._is_netease_remote_audio(url)

    async def _fetch_audio_bytes(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        is_netease: bool = False,
        allow_retries: bool = True,
        should_play: Callable[[], bool] | None = None,
    ) -> tuple[bytes, str]:
        if is_netease:
            read_timeout, configured_retries = _netease_download_options()
            max_retries = configured_retries if allow_retries else 0
        else:
            read_timeout = HTTP_TIMEOUT_DOWNLOAD
            max_retries = 0

        attempts = max_retries + 1
        for attempt in range(attempts):
            self._ensure_can_publish(should_play)
            try:
                return await asyncio.to_thread(
                    self._fetcher.fetch,
                    url,
                    max_bytes=MAX_AUDIO_BYTES,
                    timeout=(10, read_timeout),
                    headers=headers,
                )
            except (asyncio.CancelledError, PlaybackAbortedError):
                raise
            except Exception as exc:
                if attempt + 1 >= attempts:
                    raise
                self._ensure_can_publish(should_play)
                logger.debug(
                    "音频下载失败，准备第 %d/%d 次重试: %s",
                    attempt + 1,
                    max_retries,
                    exc,
                )
        raise RuntimeError("音频下载失败")

    async def _preload(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        platform_name: str | None = None,
    ) -> None:
        is_netease = self._is_netease_download(url, platform_name=platform_name)
        try:
            payload = await self._fetch_audio_bytes(
                url,
                headers=headers,
                is_netease=is_netease,
                allow_retries=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("语音预加载失败: %s", exc)
            if not is_netease:
                return
            payload = None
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

    async def _audio_started(self, on_started: Callable[[], object] | None) -> None:
        self.playback_ended.clear()
        self.set_playing(True)
        if on_started is not None:
            result = on_started()
            if inspect.isawaitable(result):
                await result

    async def _stop_aborted_publish(self, publish_seq: int) -> None:
        """推流返回成功后才发现会话已过期：仅在没有更新推流接管时主动停掉浏览器音频。"""
        if self._closed or self._publish_seq != publish_seq:
            return
        self._playing = False
        stop_fn = getattr(self.service, "stop", None)
        if callable(stop_fn):
            try:
                pending = stop_fn()
                if inspect.isawaitable(pending):
                    await pending
            except Exception as exc:
                logger.debug("中止过期推流时停止音频失败: %s", exc)

    async def play_audio(
        self,
        url: str,
        on_started=None,
        *,
        headers: Mapping[str, str] | None = None,
        prefer_remote: bool = False,
        platform_name: str | None = None,
        allow_retries: bool = True,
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
        preloaded = url in self._preloaded
        cached = self._preloaded.pop(url, None)
        if cached is None and prefer_remote and self._is_netease_remote_audio(url):
            play_url = getattr(self.service, "play_url", None)
            if callable(play_url):
                started = time.monotonic()
                self._publish_seq += 1
                publish_seq = self._publish_seq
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
                        try:
                            self._ensure_can_publish(should_play)
                        except PlaybackAbortedError:
                            await self._stop_aborted_publish(publish_seq)
                            raise
                        logger.info(
                            "网易云音频由语音浏览器直接加载，耗时 %.1fs",
                            time.monotonic() - started,
                        )
                        await self._audio_started(on_started)
                        return result
                    logger.debug(
                        "浏览器直载网易云音频未成功，回退安全下载: %s",
                        (result or {}).get("error") or "empty result",
                    )
                    self._ensure_can_publish(should_play)
        if cached is None:
            if preloaded:
                raise RuntimeError("网易云预加载已用完该地址的下载次数")
            started = time.monotonic()
            cached = await self._fetch_audio_bytes(
                url,
                headers=headers,
                is_netease=self._is_netease_download(
                    url,
                    platform_name=platform_name,
                    prefer_remote=prefer_remote,
                ),
                allow_retries=allow_retries,
                should_play=should_play,
            )
            logger.debug("音频未命中预加载，现下载耗时 %.1fs", time.monotonic() - started)
        self._ensure_can_publish(should_play)
        data, mime_type = cached
        publish_started = time.monotonic()
        self._publish_seq += 1
        publish_seq = self._publish_seq
        result = await self.service.play_bytes(data, mime_type=mime_type or "audio/mpeg")
        if not result or not result.get("ok", False):
            raise RuntimeError(str((result or {}).get("error") or "SDK 语音播放失败"))
        try:
            self._ensure_can_publish(should_play)
        except PlaybackAbortedError:
            await self._stop_aborted_publish(publish_seq)
            raise
        logger.debug("推流到语音频道耗时 %.1fs", time.monotonic() - publish_started)
        await self._audio_started(on_started)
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
        pending = tuple(self._preload_tasks.values())
        self.cancel_preloads()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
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

    port = active_web_port()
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
