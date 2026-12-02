from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from infrastructure.config.logger import get_logger
from infrastructure.config.paths import PROJECT_ROOT_PATH
from interfaces.web import web_player_config as cfg

logger = get_logger("PlayingState")

_SAVE_PATH = "/person/v1/playingState/save"
_GET_SELECTORS_PATH = "/person/v1/playingState/getSelectors"
_SAVE_SELECTOR_PATH = "/person/v1/playingState/saveSelector"
_DEL_SELECTOR_PATH = "/person/v1/playingState/delSelector"
_PRIVACY_QUERY_PATH = "/client/v1/person/v1/privacy/v1/query"
_GAME_ICONS_FILE = PROJECT_ROOT_PATH / "data" / "game_icons.json"

_PLATFORM_MUSIC_APP: dict[str, str] = {
    "netease": "网易云音乐",
    "qq": "QQ音乐",
    "kugou": "酷狗音乐",
    "kuwo": "酷我音乐",
    "bilibili": "哔哩哔哩",
}

KNOWN_MUSIC_APPS: tuple[str, ...] = (
    "网易云音乐",
    "QQ音乐",
    "酷狗音乐",
    "酷我音乐",
    "汽水音乐",
    "哔哩哔哩",
)


@dataclass(frozen=True)
class GameIconPreset:
    """经实测验证的 Oopz 官方游戏图标 ID 映射。"""

    game_id: int
    name: str
    icon_url: str
    aliases: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "game_id": self.game_id,
            "name": self.name,
            "icon_url": self.icon_url,
            "aliases": list(self.aliases),
        }


def _load_game_icon_presets(path: Path = _GAME_ICONS_FILE) -> tuple[GameIconPreset, ...]:
    if not path.is_file():
        logger.warning("未找到游戏图标预设文件 %s，将使用空预设列表", path)
        return ()
    raw_items = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw_items, list):
        raise ValueError(f"{path.name} 顶层必须是 JSON 数组")
    presets: list[GameIconPreset] = []
    for index, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ValueError(f"{path.name}[{index}] 必须是对象")
        game_id = item.get("game_id")
        name = item.get("name")
        icon_url = item.get("icon_url")
        aliases = item.get("aliases", [])
        if isinstance(game_id, bool) or not isinstance(game_id, int) or game_id <= 0:
            raise ValueError(f"{path.name}[{index}].game_id 必须是正整数")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{path.name}[{index}].name 必须是非空字符串")
        if not isinstance(icon_url, str) or not icon_url.strip():
            raise ValueError(f"{path.name}[{index}].icon_url 必须是非空字符串")
        if not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
            raise ValueError(f"{path.name}[{index}].aliases 必须是字符串数组")
        presets.append(
            GameIconPreset(
                game_id=game_id,
                name=name.strip(),
                icon_url=icon_url.strip(),
                aliases=tuple(a.strip() for a in aliases if a.strip()),
            )
        )
    return tuple(presets)


GAME_ICON_PRESETS: tuple[GameIconPreset, ...] = _load_game_icon_presets()

_PRESETS_BY_ID: dict[int, GameIconPreset] = {p.game_id: p for p in GAME_ICON_PRESETS}
_PRESETS_BY_KEY: dict[str, GameIconPreset] = {}
for _preset in GAME_ICON_PRESETS:
    _PRESETS_BY_KEY[_preset.name.lower()] = _preset
    for _alias in _preset.aliases:
        _PRESETS_BY_KEY[_alias.lower()] = _preset

_PROBED_ICON_CACHE: dict[int, str] = {}

_MAX_TEXT_LEN = 64
_MAX_APP_LEN = 32
_MAX_GAME_ID = 999999
_READY_RESYNC_DELAY = 0.5
_TRAILING_ICON_RE = re.compile(r"^(.*?)\s+[#\uFF03]([^\s#\uFF03][^#\uFF03]*)$")


def normalize_display_type(raw: object) -> str:
    """规范化展示类型：返回 ``""``、``"GAME"`` 或 ``"MUSIC"``。"""
    text = str(raw or "").strip().upper()
    if text in {"", "NONE", "OFF", "CLEAR"}:
        return ""
    if text in {"GAME", "PLAY", "PLAYING", "游戏", "玩"}:
        return "GAME"
    if text in {"MUSIC", "SONG", "LISTEN", "音乐", "听", "听歌"}:
        return "MUSIC"
    raise ValueError(f"不支持的动态类型: {raw!r}（仅支持 GAME / MUSIC / 空）")


def normalize_game_id(raw: object) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    text = str(raw).strip()
    if not text:
        return 0
    try:
        value = int(text)
    except (TypeError, ValueError):
        return 0
    return max(0, min(value, _MAX_GAME_ID))


def resolve_game_icon(token: object) -> GameIconPreset | None:
    """按游戏 ID、游戏名或别名匹配内置官方图标预设。"""
    if token is None or isinstance(token, bool):
        return None
    if isinstance(token, int):
        return _PRESETS_BY_ID.get(token)
    raw = str(token).strip()
    if not raw:
        return None
    if raw.startswith(("#", "\uFF03")):
        raw = raw[1:].strip()
    if raw.isdigit():
        return _PRESETS_BY_ID.get(int(raw))
    return _PRESETS_BY_KEY.get(raw.lower())


def resolve_game_id_token(token: object) -> tuple[int | None, str]:
    """将用户输入解析为 ``(game_id, error)``；支持 ``0/clear/none``、正整数或预设游戏名。"""
    if token is None or isinstance(token, bool):
        return None, "请输入游戏图标编号或游戏名"
    raw = str(token).strip()
    if raw.startswith(("#", "\uFF03")):
        raw = raw[1:].strip()
    lower = raw.lower()
    if lower in {"0", "none", "clear", "off", "无", "清空", "默认"}:
        return 0, ""
    if raw.isdigit():
        gid = int(raw)
        if gid > _MAX_GAME_ID:
            return None, f"游戏图标编号不能超过 {_MAX_GAME_ID}"
        return gid, ""
    preset = _PRESETS_BY_KEY.get(lower)
    if preset is not None:
        return preset.game_id, ""
    return None, f"未识别的游戏图标「{raw}」，可发 /status icons 查看内置图标，或直接填数字编号（如 #116）"


def split_text_and_icon_suffix(raw: str) -> tuple[str, int | None, str]:
    """拆分 ``<自定义文案> #<游戏ID或游戏名>``，返回 ``(clean_text, explicit_game_id, error)``。"""
    text = (raw or "").strip()
    match = _TRAILING_ICON_RE.match(text)
    if not match:
        return text, None, ""
    body, icon_token = match.group(1).strip(), match.group(2).strip()
    if not body:
        return text, None, ""
    game_id, error = resolve_game_id_token(icon_token)
    if error:
        if len(icon_token.split()) > 1:
            return text, None, ""
        return text, None, error
    return body, game_id, ""


def game_icon_url_for_id(game_id: int) -> str:
    if game_id <= 0:
        return ""
    preset = _PRESETS_BY_ID.get(game_id)
    if preset is not None:
        return preset.icon_url
    return _PROBED_ICON_CACHE.get(game_id, "")


def game_icon_presets_payload() -> list[dict[str, Any]]:
    return [preset.to_dict() for preset in GAME_ICON_PRESETS]


def _clean_text(value: object, *, max_len: int = _MAX_TEXT_LEN) -> str:
    text = " ".join(str(value or "").strip().split())
    if len(text) > max_len:
        text = text[:max_len].rstrip()
    return text


def music_app_for_platform(platform: object, fallback: str = "网易云音乐") -> str:
    key = str(platform or "").strip().lower()
    if key in _PLATFORM_MUSIC_APP:
        return _PLATFORM_MUSIC_APP[key]
    return _clean_text(fallback, max_len=_MAX_APP_LEN) or "网易云音乐"


@dataclass(frozen=True)
class PlayingActivity:
    """一次提交给 Oopz 的动态载荷。"""

    display: str = ""
    playing_state: str = ""
    music_state: str = ""
    song_state: str = ""
    game_id: int = 0
    source: str = "empty"  # empty | default | music | disabled | probe

    def to_api_payload(self) -> dict[str, Any]:
        if self.display == "GAME" and self.playing_state:
            payload: dict[str, Any] = {
                "display": "GAME",
                "playingState": self.playing_state,
                "musicState": "",
                "songState": "",
            }
            if self.game_id > 0:
                payload["gameId"] = self.game_id
            return payload
        if self.display == "MUSIC" and (self.music_state or self.song_state):
            return {
                "display": "MUSIC",
                "playingState": "",
                "musicState": self.music_state or "网易云音乐",
                "songState": self.song_state,
            }
        return {
            "display": "",
            "playingState": "",
            "musicState": "",
            "songState": "",
        }

    @property
    def is_empty(self) -> bool:
        return self.to_api_payload()["display"] == ""

    def describe(self) -> str:
        payload = self.to_api_payload()
        display = payload["display"]
        if display == "GAME":
            text = str(payload["playingState"])
            if self.game_id > 0:
                preset = _PRESETS_BY_ID.get(self.game_id)
                if preset is not None and preset.name.lower() == text.lower():
                    return f"正在玩 {text} [图标 #{self.game_id}]"
                icon_label = f"{preset.name} #{self.game_id}" if preset is not None else f"#{self.game_id}"
                return f"正在玩 {text} [借用图标: {icon_label}]"
            return f"正在玩 {text}"
        if display == "MUSIC":
            app = str(payload["musicState"] or "网易云音乐")
            song = str(payload["songState"])
            if song:
                return f"正在听 {song}（{app}）"
            return f"正在听歌中（{app}）"
        return "未展示动态"

    def to_dict(self) -> dict[str, Any]:
        payload = self.to_api_payload()
        preset = _PRESETS_BY_ID.get(self.game_id) if self.game_id > 0 else None
        icon_url = game_icon_url_for_id(self.game_id) if payload["display"] == "GAME" else ""
        return {
            "display": payload["display"],
            "playing_state": payload["playingState"],
            "music_state": payload["musicState"],
            "song_state": payload["songState"],
            "game_id": self.game_id if payload["display"] == "GAME" else 0,
            "game_icon_name": preset.name if preset is not None and payload["display"] == "GAME" else "",
            "icon_url": icon_url,
            "source": self.source,
            "summary": self.describe(),
        }


def build_music_activity(song: Mapping[str, Any], *, default_music_app: str = "网易云音乐") -> PlayingActivity:
    """将当前播放歌曲转换为 Oopz ``MUSIC`` 动态。"""
    app = music_app_for_platform(song.get("platform"), fallback=default_music_app)
    song_name = _clean_text(song.get("name"), max_len=_MAX_TEXT_LEN)
    return PlayingActivity(
        display="MUSIC",
        music_state=app,
        song_state=song_name,
        source="music",
    )


class PlayingStateManager:
    """维护 Bot 自身 Oopz 当前动态：自定义配置、借用游戏图标、放歌联动、重连恢复。"""

    def __init__(self, sender: Any) -> None:
        self._sender = sender
        self._lock = asyncio.Lock()
        self._music_activity: PlayingActivity | None = None
        self._music_paused: bool = False
        # 放歌期间手动改动态时优先展示新设的自定义动态，直到下一首切歌或清空。
        self._prefer_default_over_current_song: bool = False
        self._confirmed: PlayingActivity | None = None
        self._sync_error = ""
        self._resync_task: asyncio.Task[None] | None = None

    @staticmethod
    def read_config() -> dict[str, Any]:
        raw = cfg.PLAYING_STATE_CONFIG
        enabled = bool(raw.get("enabled", True))
        sync_music = bool(raw.get("sync_music", True))
        try:
            default_display = normalize_display_type(raw.get("default_display", ""))
        except ValueError:
            default_display = ""
        default_text = _clean_text(raw.get("default_text", ""), max_len=_MAX_TEXT_LEN)
        default_game_id = normalize_game_id(raw.get("default_game_id", 0))
        default_music_app = (
            _clean_text(raw.get("default_music_app", "网易云音乐"), max_len=_MAX_APP_LEN)
            or "网易云音乐"
        )
        return {
            "enabled": enabled,
            "sync_music": sync_music,
            "default_display": default_display,
            "default_text": default_text,
            "default_game_id": default_game_id,
            "default_music_app": default_music_app,
        }

    def _build_default_activity(self, conf: Mapping[str, Any]) -> PlayingActivity:
        display = str(conf.get("default_display") or "")
        text = str(conf.get("default_text") or "")
        game_id = normalize_game_id(conf.get("default_game_id", 0))
        music_app = str(conf.get("default_music_app") or "网易云音乐")
        if display == "GAME" and text:
            if game_id <= 0:
                matched = resolve_game_icon(text)
                if matched is not None:
                    game_id = matched.game_id
            return PlayingActivity(
                display="GAME",
                playing_state=text,
                game_id=game_id,
                source="default",
            )
        if display == "MUSIC":
            return PlayingActivity(
                display="MUSIC",
                music_state=music_app,
                song_state=text,
                source="default",
            )
        return PlayingActivity(source="empty")

    def resolve_effective_activity(self) -> PlayingActivity:
        conf = self.read_config()
        if not conf["enabled"]:
            return PlayingActivity(source="disabled")
        if (
            conf["sync_music"]
            and self._music_activity is not None
            and not self._music_paused
            and not self._prefer_default_over_current_song
        ):
            return self._music_activity
        return self._build_default_activity(conf)

    def snapshot(self) -> dict[str, Any]:
        conf = self.read_config()
        effective = self.resolve_effective_activity()
        synced = self._is_confirmed(effective)
        pending = not synced and (bool(self._sync_error) or self._confirmed is not None or not effective.is_empty)
        if synced:
            summary = f"当前生效：{effective.describe()}"
        elif pending:
            summary = f"待同步：{effective.describe()}"
            if self._sync_error:
                summary += f"（{self._sync_error}）"
            if self._confirmed is not None:
                summary += f"；上次确认：{self._confirmed.describe()}"
        else:
            summary = "尚未上报动态"
        return {
            "config": conf,
            "effective": effective.to_dict(),
            "confirmed": self._confirmed.to_dict() if self._confirmed is not None else None,
            "synced": synced,
            "pending": pending,
            "sync_error": self._sync_error,
            "sync_summary": summary,
            "music_playing": self._music_activity is not None and not self._music_paused,
            "music_paused": self._music_paused,
            "music_track": self._music_activity.to_dict() if self._music_activity is not None else None,
        }

    def _transport(self) -> Any | None:
        bot = getattr(self._sender, "bot", None)
        rest = getattr(bot, "rest", None)
        return getattr(rest, "transport", None)

    def _is_confirmed(self, activity: PlayingActivity) -> bool:
        return (
            not self._sync_error and self._confirmed is not None
            and self._confirmed.to_api_payload() == activity.to_api_payload()
        )

    async def _push_activity(self, activity: PlayingActivity, *, force: bool = False) -> bool:
        if not force and self._is_confirmed(activity):
            self._confirmed = activity
            return True
        transport = self._transport()
        if transport is None:
            self._sync_error = "Bot 尚未连接"
            return False
        try:
            await transport.request_json("POST", _SAVE_PATH, body=activity.to_api_payload())
        except Exception as exc:
            self._sync_error = f"上报失败：{exc}"
            logger.warning("同步当前动态失败: %s", exc)
            return False
        self._confirmed = activity
        self._sync_error = ""
        logger.info("已同步 Bot 当前动态: %s", activity.describe())
        return True

    async def sync(self, *, force: bool = False) -> bool:
        """根据当前配置与播放状态计算并同步线上动态。"""
        async with self._lock:
            return await self._push_activity(self.resolve_effective_activity(), force=force)

    async def apply_config(self, *, force: bool = False) -> bool:
        """配置热更新后重新同步当前动态。"""
        self._prefer_default_over_current_song = False
        return await self.sync(force=force)

    async def update_and_persist(
        self,
        patch: Mapping[str, Any],
        *,
        persist: bool = True,
        prefer_over_song: bool = False,
        force: bool = True,
    ) -> tuple[dict[str, Any], list[str]]:
        async with self._lock:
            applied, errors, _ = await asyncio.to_thread(
                cfg.apply_config_updates, {"playing_state": dict(patch)}, persist=persist,
            )
            if not errors:
                self._prefer_default_over_current_song = prefer_over_song
                await self._push_activity(self.resolve_effective_activity(), force=force)
            return applied, errors

    async def probe_game_icon(self, game_id: int) -> dict[str, Any]:
        """查询指定 ``gameId`` 对应的 Oopz 官方图标 URL（优先命内置表/缓存，未命中则在线探测后还原原动态）。"""
        gid = normalize_game_id(game_id)
        if gid <= 0:
            return {"game_id": 0, "name": "", "icon_url": "", "found": False}
        preset = _PRESETS_BY_ID.get(gid)
        if preset is not None:
            return {"game_id": gid, "name": preset.name, "icon_url": preset.icon_url, "found": True}
        if gid in _PROBED_ICON_CACHE:
            cached_url = _PROBED_ICON_CACHE[gid]
            return {"game_id": gid, "name": "", "icon_url": cached_url, "found": bool(cached_url)}

        bot = getattr(self._sender, "bot", None)
        person_svc = getattr(bot, "person", None)
        uid = str(getattr(getattr(bot, "config", None), "person_uid", "") or "").strip()
        if self._transport() is None or person_svc is None or not uid:
            return {"game_id": gid, "name": "", "icon_url": "", "found": False, "error": "Bot 尚未连接"}

        icon_url = ""
        async with self._lock:
            probe = PlayingActivity(display="GAME", playing_state=f"icon-{gid}", game_id=gid, source="probe")
            probe_error = ""
            try:
                if await self._push_activity(probe, force=True):
                    detail = await person_svc.get_person_detail_full(uid, force=True)
                    icon_url = str(getattr(detail, "playing_game_image", "") or "").strip()
                    _PROBED_ICON_CACHE[gid] = icon_url
                else:
                    probe_error = self._sync_error
            except Exception as exc:
                probe_error = f"查询图标失败：{exc}"
                logger.debug("探测游戏图标失败 game_id=%s: %s", gid, exc)
            finally:
                restored = await self._push_activity(self.resolve_effective_activity(), force=True)
        return {
            "game_id": gid, "name": "", "icon_url": icon_url, "found": bool(icon_url),
            "restored": restored, "error": probe_error,
        }

    async def clear_online(self) -> None:
        """尽力清空线上动态（常用于 Bot 关停前清理）。"""
        async with self._lock:
            await self._push_activity(PlayingActivity(), force=True)

    async def on_song_started(self, song: Mapping[str, Any] | None) -> None:
        if not isinstance(song, Mapping):
            return
        conf = self.read_config()
        self._music_activity = build_music_activity(song, default_music_app=conf["default_music_app"])
        self._music_paused = False
        self._prefer_default_over_current_song = False
        await self.sync()

    async def on_song_paused(self) -> None:
        if self._music_activity is None and not self._music_paused:
            return
        self._music_paused = True
        await self.sync()

    async def on_song_resumed(self, song: Mapping[str, Any] | None = None) -> None:
        if isinstance(song, Mapping):
            conf = self.read_config()
            self._music_activity = build_music_activity(song, default_music_app=conf["default_music_app"])
        self._music_paused = False
        await self.sync()

    async def on_song_stopped(self) -> None:
        if self._music_activity is None and not self._music_paused:
            return
        self._music_activity = None
        self._music_paused = False
        self._prefer_default_over_current_song = False
        await self.sync()

    def on_session_ready(self, *, delay: float = _READY_RESYNC_DELAY) -> None:
        """WebSocket 首次就绪或断线重连后延迟重推当前动态。"""
        prev = self._resync_task
        if prev is not None and not prev.done():
            prev.cancel()

        async def _resync() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                activity = self.resolve_effective_activity()
                if not activity.is_empty or self._sync_error:
                    await self.sync(force=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("WebSocket 就绪后重推当前动态失败: %s", exc)

        self._resync_task = asyncio.create_task(_resync(), name="playing-state-resync")

    async def close(self) -> None:
        task, self._resync_task = self._resync_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.clear_online()

    async def get_selectors(self) -> list[dict[str, Any]]:
        transport = self._transport()
        if transport is None:
            return []
        response = await transport.request("GET", _GET_SELECTORS_PATH)
        data = response.json().get("data") if response.status_code == 200 else []
        return data if isinstance(data, list) else []

    async def save_selector(self, playing_state: str) -> bool:
        transport = self._transport()
        text = _clean_text(playing_state, max_len=_MAX_TEXT_LEN)
        if transport is None or not text:
            return False
        response = await transport.request("POST", _SAVE_SELECTOR_PATH, body={"playingState": text})
        body = response.json() if response.status_code == 200 else {}
        return bool(isinstance(body, dict) and body.get("status"))

    async def delete_selector(self, selector_id: int) -> bool:
        transport = self._transport()
        if transport is None:
            return False
        response = await transport.request("POST", _DEL_SELECTOR_PATH, body={"id": int(selector_id)})
        body = response.json() if response.status_code == 200 else {}
        return bool(isinstance(body, dict) and body.get("status"))

    async def ensure_privacy_display_enabled(self) -> bool | None:
        """查询当前账号的「显示当前动态」隐私开关，未开启时返回 False。"""
        transport = self._transport()
        if transport is None:
            return None
        response = await transport.request("GET", _PRIVACY_QUERY_PATH)
        if response.status_code != 200:
            return None
        data = response.json().get("data")
        if isinstance(data, dict) and "displayPlayingState" in data:
            return bool(data["displayPlayingState"])
        return None
