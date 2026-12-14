import asyncio
import threading
import time
from collections import OrderedDict
from typing import Generic, TypeVar
from urllib.parse import urlparse

from aiohttp import ClientResponseError

from core.constants import HTTP_TIMEOUT_DEFAULT
from core.logger import get_logger
from core.settings import NETEASE_CLOUD
from storage.http_client import ManagedHttpClient

logger = get_logger("Netease")

_CacheValue = TypeVar("_CacheValue")


def _mask_audio_url(url: object) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlparse(text)
        tail = parsed.path.rsplit("/", 1)[-1] if parsed.path else ""
        suffix = "?..." if parsed.query else ""
        return f"{parsed.scheme}://{parsed.netloc}/.../{tail}{suffix}"
    except Exception:
        no_query = text.split("?", 1)[0]
        return no_query[:120] + ("..." if len(no_query) > 120 else "")


def _compact_trial_value(value):
    if not isinstance(value, dict):
        return value
    keys = (
        "start",
        "end",
        "type",
        "resConsumable",
        "userConsumable",
        "listenType",
        "cannotListenReason",
        "playReason",
        "freeLimitTagType",
    )
    return {key: value.get(key) for key in keys if key in value}


def _song_url_debug_summary(item: object) -> dict:
    if not isinstance(item, dict):
        return {"type": type(item).__name__}
    return {
        "id": item.get("id"),
        "code": item.get("code"),
        "level": item.get("level"),
        "encodeType": item.get("encodeType"),
        "type": item.get("type"),
        "br": item.get("br"),
        "size": item.get("size"),
        "time": item.get("time"),
        "fee": item.get("fee"),
        "payed": item.get("payed"),
        "flag": item.get("flag"),
        "urlSource": item.get("urlSource"),
        "rightSource": item.get("rightSource"),
        "freeTrialInfo": _compact_trial_value(item.get("freeTrialInfo")),
        "freeTrialPrivilege": _compact_trial_value(item.get("freeTrialPrivilege")),
        "freeTimeTrialPrivilege": _compact_trial_value(item.get("freeTimeTrialPrivilege")),
        "url": _mask_audio_url(item.get("url")),
    }


def _looks_like_trial_audio(item: object, expected_duration_ms: int = 0) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("freeTrialInfo"):
        return True
    try:
        duration_ms = int(item.get("time") or 0)
    except (TypeError, ValueError):
        duration_ms = 0
    try:
        size = int(item.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    try:
        expected_ms = int(expected_duration_ms or 0)
    except (TypeError, ValueError):
        expected_ms = 0
    return expected_ms > 90_000 and 0 < duration_ms <= 65_000 and 0 < size < 2_000_000


def _trial_audio_message(song_name: str = "") -> str:
    label = f"《{song_name}》" if song_name else "该歌曲"
    return f"{label}只返回了 30 秒左右的试听音频，可能需要会员、单曲购买或受版权限制"


class _TtlCache(Generic[_CacheValue]):
    """按最近使用时间淘汰，条目到期后重新查询。"""

    def __init__(self, max_size: int = 128, ttl: int = 300):
        self._data: OrderedDict[str, tuple[float, _CacheValue]] = OrderedDict()
        self._max_size = max_size
        self._ttl = ttl
        self._lock = threading.Lock()

    def get(self, key: str) -> _CacheValue | None:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            ts, val = entry
            if time.time() - ts > self._ttl:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return val

    def put(self, key: str, val: _CacheValue) -> None:
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            elif len(self._data) >= self._max_size:
                self._data.popitem(last=False)
            self._data[key] = (time.time(), val)


_Lyrics = tuple[str | None, str | None]


class NeteaseRequestError(RuntimeError):
    """网易云音乐上游请求失败（区别于上游成功返回的空结果）。"""


class NeteaseCloud:
    """网易云音乐搜索与获取"""

    name = "netease"
    display_name = "网易云"

    def __init__(self, *, base_url: str | None = None, cookie: str | None = None):
        self.base_url = (NETEASE_CLOUD.get("base_url", "") if base_url is None else base_url).rstrip("/")
        self.cookie = NETEASE_CLOUD.get("cookie", "") if cookie is None else cookie
        self._search_cache: _TtlCache[dict] = _TtlCache()
        self._lyric_cache: _TtlCache[_Lyrics] = _TtlCache(max_size=200, ttl=3600)
        self._lyric_tasks: dict[int, asyncio.Task[_Lyrics]] = {}
        self._cloud_song_ids: set[int] = set()
        local = urlparse(self.base_url).hostname in {"127.0.0.1", "localhost", "::1", "netease-api"}
        self._http = ManagedHttpClient(proxy_value=False if local else None)
        self._last_song_url_error = ""
        self._user_id: int | None = None
        if not self.base_url:
            logger.warning("网易云 API 地址未配置 (NETEASE_CLOUD.base_url)")

    @property
    def last_song_url_error(self) -> str:
        return self._last_song_url_error

    async def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        raise_on_error: bool = False,
    ) -> dict | None:
        """只读查询。ncm-server 偶尔返回 500，同一请求再试一次。"""
        if not self.base_url:
            if raise_on_error:
                raise RuntimeError("网易云 API 地址未配置")
            return None
        post = method == "POST"
        data = dict(params or {}) if post else None
        headers = {}
        if self.cookie:
            if data is not None:
                data["cookie"] = self.cookie
            else:
                headers["Cookie"] = self.cookie
        for attempt in range(2):
            started = time.monotonic()
            try:
                result = await self._http.request_json(
                    method,
                    f"{self.base_url}{path}",
                    params=None if post else params,
                    data=data,
                    headers=headers,
                    timeout=HTTP_TIMEOUT_DEFAULT,
                )
                logger.debug("网易云 %s %s 耗时 %.2fs", method, path, time.monotonic() - started)
                return result
            except Exception as exc:
                if attempt == 0 and isinstance(exc, ClientResponseError) and exc.status == 500:
                    logger.debug("网易云 %s 返回 500，重试一次", path)
                    continue
                logger.error("网易云 %s 请求失败: %s", path, exc)
                if raise_on_error:
                    raise
                return None
        return None

    async def search(self, keyword: str, limit: int = 1) -> dict | None:
        """
        搜索歌曲

        返回格式::
            {
                "id": 歌曲ID,
                "name": "歌名",
                "artists": "歌手",
                "album": "专辑",
                "duration": 毫秒,
                "cover": "封面URL"
            }
        """
        cache_key = f"s:{keyword}:{limit}"
        cached = self._search_cache.get(cache_key)
        if cached is not None:
            return dict(cached)

        songs = await self.search_many(keyword, limit=limit)
        if not songs:
            return None
        self._search_cache.put(cache_key, dict(songs[0]))
        return songs[0]

    async def search_many(
        self,
        keyword: str,
        limit: int = 10,
        offset: int = 0,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """按播放器和音乐平台接口返回歌曲列表。"""
        results, _ = await self.search_page(keyword, limit, offset, raise_on_error=raise_on_error)
        return results

    async def search_page(
        self,
        keyword: str,
        limit: int,
        offset: int,
        *,
        raise_on_error: bool = True,
    ) -> tuple[list[dict], int]:
        """查询一页歌曲和匹配总数。"""
        data = await self._request(
            "GET",
            "/cloudsearch",
            params={
                "keywords": keyword,
                "limit": limit,
                "offset": max(0, int(offset or 0)),
                "type": 1,
            },
            raise_on_error=raise_on_error,
        )
        if not data or data.get("code") != 200:
            if raise_on_error:
                code = data.get("code") if isinstance(data, dict) else None
                raise NeteaseRequestError(f"网易云搜索服务返回异常 (code={code})")
            return [], 0

        page = data.get("result") or {}
        results = []
        for song in page.get("songs") or []:
            parsed = self._parse_song(song)
            if parsed:
                results.append(parsed)
        return results, int(page.get("songCount") or len(results))

    async def get_song_url(self, song_id: int, expected_duration_ms: int = 0, song_name: str = "") -> str | None:
        """按配置音质取播放链接，跳过串歌和试听结果。"""
        level = NETEASE_CLOUD.get("audio_quality", "standard")
        self._last_song_url_error = ""
        logger.debug(
            "网易云获取播放链接开始: song_id=%s level=%s expected_duration_ms=%s cookie_configured=%s",
            song_id,
            level,
            expected_duration_ms or 0,
            bool(str(self.cookie or "").strip()),
        )
        # 常规音质可按码率直接取链接。无损和更高音质需要 v1 的 level 参数。
        bitrate = {"standard": 128000, "higher": 192000, "exhigh": 320000}.get(level)
        by_level = ("/song/url/v1", {"id": song_id, "level": level})
        by_rate = ("/song/url", {"id": song_id, "br": bitrate} if bitrate else {"id": song_id})
        requests_to_try = (by_rate, by_level) if bitrate else (by_level, by_rate)
        method = "POST" if self.cookie else "GET"
        for path, params in requests_to_try:
            data = await self._request(method, path, params=params)
            if not data or data.get("code") != 200 or not data.get("data"):
                continue
            first = data["data"][0]
            if not isinstance(first, dict) or not first.get("url"):
                continue
            if str(first.get("id")) != str(song_id):
                logger.warning("网易云播放链接与请求歌曲不符，要求 %s，收到 %s", song_id, first.get("id"))
                self._last_song_url_error = "上游返回了错乱的 URL"
                continue
            if _looks_like_trial_audio(first, expected_duration_ms=expected_duration_ms):
                self._last_song_url_error = _trial_audio_message(song_name)
                logger.warning("网易云返回试听音频: %s", _song_url_debug_summary(first))
                continue
            self._last_song_url_error = ""
            logger.debug("网易云播放链接响应: path=%s summary=%s", path, _song_url_debug_summary(first))
            return first["url"]
        if self._last_song_url_error:
            logger.warning(
                "网易云播放链接被拒绝: song_id=%s level=%s reason=%s",
                song_id,
                level,
                self._last_song_url_error,
            )
        else:
            self._last_song_url_error = "无法获取播放链接"
            logger.warning("网易云未获取到播放链接: song_id=%s level=%s", song_id, level)
        return None

    async def get_account_profile(
        self,
        *,
        raise_on_error: bool = False,
    ) -> dict[str, str] | None:
        if not self.cookie:
            logger.debug("网易云账号身份查询跳过: 未配置 Cookie")
            return None
        data = await self._request(
            "POST",
            "/login/status",
            params={"timestamp": int(time.time() * 1000)},
        )
        if not isinstance(data, dict):
            if raise_on_error:
                raise NeteaseRequestError("网易云账号查询失败 (无响应)")
            logger.debug("网易云账号接口无响应: path=/login/status")
            return None
        status_code = data.get("code")
        if status_code != 200:
            if raise_on_error:
                raise NeteaseRequestError(f"网易云账号查询失败 (code={status_code})")
            logger.debug("网易云账号接口返回异常状态: path=/login/status code=%s", status_code)
            return None
        raw_profile = data.get("profile")
        if not isinstance(raw_profile, dict) or not raw_profile.get("userId"):
            logger.debug("网易云账号接口未返回可用身份: path=/login/status")
            return None
        logger.debug("网易云账号身份解析成功: path=/login/status")
        return {
            "user_id": str(raw_profile["userId"]),
            "nickname": str(raw_profile.get("nickname") or ""),
            "avatar_url": str(raw_profile.get("avatarUrl") or ""),
        }

    async def get_user_id(self, *, raise_on_error: bool = False) -> int | None:
        """获取当前登录用户的 ID；Cookie 只在构造时读取，成功结果可整个实例复用。"""
        if self._user_id is not None:
            return self._user_id
        profile = await self.get_account_profile(raise_on_error=raise_on_error)
        if not profile:
            return None
        self._user_id = int(profile["user_id"])
        return self._user_id

    async def get_liked_ids(self, uid: int) -> list:
        """获取用户喜欢的歌曲 ID 列表"""
        if not self.cookie:
            logger.debug("网易云喜欢列表查询跳过: 未配置 Cookie")
            return []
        data = await self._request(
            "POST",
            "/likelist",
            params={"uid": uid, "timestamp": int(time.time() * 1000)},
        )
        if not isinstance(data, dict) or data.get("code") != 200:
            logger.debug("网易云喜欢列表接口未成功: path=/likelist")
            return []
        ids = data.get("ids")
        if not isinstance(ids, list):
            logger.debug("网易云喜欢列表响应缺少 ids: path=/likelist")
            return []
        return ids

    async def get_song_detail(self, song_id: int) -> dict | None:
        """通过歌曲 ID 获取歌曲详细信息"""
        data = await self._request("GET", "/song/detail", params={"ids": str(song_id)})
        if not data or data.get("code") != 200:
            return None

        songs = data.get("songs", [])
        if not songs:
            return None

        return self._parse_song(songs[0])

    async def get_song_details_batch(
        self,
        song_ids: list,
        *,
        raise_on_error: bool = False,
    ) -> list:
        """批量获取歌曲详细信息（一次最多传 50 个 ID）。

        ``raise_on_error=True`` 时，上游请求失败或返回非 200 状态会抛出 ``NeteaseRequestError``，
        以便调用方区分「请求失败」与「上游成功返回空结果」。
        """
        if not song_ids:
            return []
        ids_str = ",".join(str(sid) for sid in song_ids)
        data = await self._request("GET", "/song/detail", params={"ids": ids_str})
        if not isinstance(data, dict) or data.get("code") != 200:
            if raise_on_error:
                code = data.get("code") if isinstance(data, dict) else None
                raise NeteaseRequestError(f"网易云歌曲详情请求失败 (code={code})")
            return []

        results = []
        for song in data.get("songs", []):
            try:
                parsed = self._parse_song(song)
                if parsed:
                    results.append(parsed)
            except Exception as e:
                logger.warning(f"解析歌曲失败 (id={song.get('id')}): {e}")
        return results

    async def get_all_liked_song_details(self, uid: int, max_songs: int = 5000,
                                   batch_size: int = 50) -> list[dict]:
        """拉取登录用户"我喜欢的音乐"全部歌曲详情，用于本地匹配。

        - 单次详情接口最多 50 个 ID，按 batch_size 分批
        - 用 max_songs 兜底，防止用户喜欢列表异常大把启动拖死
        - 任一批次失败不影响其它批次（容错）
        """
        ids = await self.get_liked_ids(uid)
        if not ids:
            return []
        total = len(ids)
        if max_songs > 0 and total > max_songs:
            logger.warning(
                "喜欢列表共 %d 首，超过上限 %d，仅加载前 %d 首到本地索引",
                total, max_songs, max_songs,
            )
            ids = ids[:max_songs]

        async def fetch_batch(offset: int) -> list[dict]:
            try:
                return await self.get_song_details_batch(ids[offset:offset + batch_size])
            except Exception as exc:
                logger.debug("喜欢列表详情拉取批次失败 (offset=%s): %s", offset, exc)
                return []

        out: list[dict] = []
        # 同时最多查三批，按喜欢列表的原始顺序合并。
        window = 3 * batch_size
        for start in range(0, len(ids), window):
            offsets = range(start, min(start + window, len(ids)), batch_size)
            for batch in await asyncio.gather(*(fetch_batch(i) for i in offsets)):
                out.extend(batch)
        if len(out) < len(ids):
            logger.debug(
                "喜欢列表详情接口返回不全: 请求 %d, 实际 %d", len(ids), len(out),
            )
        return out

    async def summarize_by_id(self, song_id: int) -> dict:
        """通过歌曲 ID 获取完整信息（详情 + URL）"""
        self.prefetch_lyrics(song_id)
        song_info = await self.get_song_detail(song_id)
        if not song_info:
            return {"code": "error", "message": f"无法获取歌曲信息: {song_id}", "data": None}

        url = await self.get_song_url(
            song_id,
            expected_duration_ms=song_info.get("duration", 0) or 0,
            song_name=song_info.get("name", ""),
        )
        if not url:
            detail = self.last_song_url_error or f"无法获取播放链接: {song_info['name']}"
            return {"code": "error", "message": detail, "data": None}

        song_info["url"] = url
        return {"code": "success", "message": "", "data": song_info}

    async def summarize(self, keyword: str) -> dict:
        """
        搜索并汇总歌曲信息（搜索 + 获取 URL），
        返回统一格式供 music.py 调用。
        """
        song_info = await self.search(keyword)
        if not song_info:
            return {"code": "error", "message": f"未找到: {keyword}", "data": None}

        self.prefetch_lyrics(song_info["id"])
        url = await self.get_song_url(
            song_info["id"],
            expected_duration_ms=song_info.get("duration", 0) or 0,
            song_name=song_info.get("name", ""),
        )
        if not url:
            detail = self.last_song_url_error or f"无法获取播放链接: {song_info['name']}"
            return {"code": "error", "message": detail, "data": None}

        song_info["url"] = url

        msg = (
            f"歌曲: {song_info['name']}\n"
            f"歌手: {song_info['artists']}\n"
            f"专辑: {song_info['album']}\n"
            f"时长: {song_info['durationText']}"
        )
        return {"code": "success", "message": msg, "data": song_info}

    def _start_lyric_request(self, song_id: int) -> asyncio.Task[_Lyrics]:
        task = self._lyric_tasks.get(song_id)
        if task is not None:
            return task

        def finished(done: asyncio.Task[_Lyrics]) -> None:
            self._lyric_tasks.pop(song_id, None)
            if done.cancelled():
                return
            error = done.exception()
            if error is None:
                self._lyric_cache.put(str(song_id), done.result())
            else:
                logger.debug("网易云歌词获取失败 (id=%s): %s", song_id, error)

        task = asyncio.create_task(self._fetch_lyrics(song_id), name=f"netease-lyrics-{song_id}")
        self._lyric_tasks[song_id] = task
        task.add_done_callback(finished)
        return task

    def prefetch_lyrics(self, song_id: int) -> None:
        if self._lyric_cache.get(str(song_id)) is None:
            self._start_lyric_request(int(song_id))

    async def get_lyrics(self, song_id: int, *, raise_on_error: bool = False) -> _Lyrics:
        cached = self._lyric_cache.get(str(song_id))
        if cached is not None:
            return cached
        try:
            # 切歌、关闭网页只取消当前等待，其他播放器仍能复用这次查询。
            return await asyncio.shield(self._start_lyric_request(int(song_id)))
        except NeteaseRequestError:
            if raise_on_error:
                raise
            return None, None

    async def _fetch_lyrics(self, song_id: int) -> _Lyrics:
        # 私人云盘曲目的普通歌词通常只有占位文本。
        cloud_first = song_id in self._cloud_song_ids
        cloud_error = None
        if cloud_first:
            try:
                cloud = await self.get_cloud_lyric(song_id, raise_on_error=True)
                if cloud:
                    return cloud, None
            except NeteaseRequestError as exc:
                cloud_error = exc
        data = await self._request("GET", "/lyric", params={"id": song_id})
        if not isinstance(data, dict) or data.get("code") != 200:
            code = data.get("code") if isinstance(data, dict) else None
            raise NeteaseRequestError(f"网易云歌词请求失败 (code={code})")
        lrc_text = (data.get("lrc") or {}).get("lyric", "")
        tlrc_text = (data.get("tlyric") or {}).get("lyric", "")
        lyric = lrc_text if lrc_text and "[" in lrc_text else None
        tlyric = tlrc_text if tlrc_text and "[" in tlrc_text else None

        if self._is_placeholder_lyric(lyric):
            if cloud_error is not None:
                raise cloud_error
            if not cloud_first:
                lyric = await self.get_cloud_lyric(song_id, raise_on_error=True) or lyric
        return lyric, tlyric

    @staticmethod
    def _is_placeholder_lyric(lyric: str | None) -> bool:
        """识别网易云无歌词时返回的带时间戳占位文本。"""
        if not lyric:
            return True
        text = lyric
        while "[" in text and "]" in text:
            start = text.find("[")
            end = text.find("]", start)
            if end < 0:
                break
            text = text[:start] + text[end + 1:]
        normalized = "".join(text.split())
        return normalized in {"", "暂无歌词", "纯音乐，请欣赏", "纯音乐,请欣赏"}

    async def get_cloud_lyric(
        self,
        song_id: int,
        *,
        raise_on_error: bool = False,
    ) -> str | None:
        """获取当前登录账号的云盘歌词。

        ``raise_on_error=True`` 时，云盘歌词上游请求失败或返回非 200 状态会抛出 ``NeteaseRequestError``，
        上游成功返回 200 但无有效歌词时仍返回 ``None``。
        """
        if not self.cookie:
            return None
        uid = await self.get_user_id(raise_on_error=raise_on_error)
        if uid is None:
            return None
        data = await self._request(
            "POST",
            "/cloud/lyric/get",
            params={"uid": uid, "sid": song_id},
        )
        if not isinstance(data, dict) or data.get("code") != 200:
            if raise_on_error:
                code = data.get("code") if isinstance(data, dict) else None
                raise NeteaseRequestError(f"网易云云盘歌词请求失败 (code={code})")
            return None
        raw_lrc = data.get("lrc")
        if isinstance(raw_lrc, dict):
            raw_lrc = raw_lrc.get("lyric")
        if not isinstance(raw_lrc, str) or "[" not in raw_lrc:
            return None
        return None if self._is_placeholder_lyric(raw_lrc) else raw_lrc

    async def get_lyric(self, song_id: int) -> str | None:
        """获取歌曲 LRC 歌词文本，无歌词返回 None。"""
        lyric, _ = await self.get_lyrics(song_id)
        return lyric

    async def get_tlyric(self, song_id: int) -> str | None:
        """获取歌曲翻译歌词，无翻译返回 None。"""
        _, tlyric = await self.get_lyrics(song_id)
        return tlyric

    async def close(self) -> None:
        pending = tuple(self._lyric_tasks.values())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self._http.close()

    def _parse_song(self, song: dict) -> dict | None:
        """从 API 返回的原始歌曲数据中提取标准化字段，防御所有 None 值"""
        if not song or not song.get("id"):
            return None
        if song.get("t") == 1 and song.get("pc"):
            self._cloud_song_ids.add(song["id"])
        ar = song.get("ar") or []
        artists = " / ".join(a.get("name") or "未知" for a in ar) or "未知"
        album = song.get("al") or {}
        duration_ms = song.get("dt") or 0
        return {
            "id": song["id"],
            "name": song.get("name") or "未知歌曲",
            "artists": artists,
            "album": album.get("name") or "",
            "duration": duration_ms,
            "durationText": self._format_duration(duration_ms),
            "cover": album.get("picUrl") or "",
        }

    @staticmethod
    def _format_duration(ms: int) -> str:
        s = (ms or 0) // 1000
        return f"{s // 60}:{s % 60:02d}"
