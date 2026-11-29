"""Web 播放器配置管理 — 配置分组、校验、运行时辅助函数。"""

from __future__ import annotations

import ast
import copy
import importlib
import ipaddress
import json
import math
import os
import re

import config as runtime_config
from core.config_file_store import (
    config_file_write_lock,
    replace_text_files_atomically,
)
from core.logger_config import get_logger
from core.paths import PROJECT_ROOT
from core.redis_keys import ADMIN_SESSION as KEY_ADMIN_SESSION
from core.redis_keys import ADMIN_SESSION_COOKIE

logger = get_logger("WebPlayerConfig")

# ---------------------------------------------------------------------------
# 路径常量
# ---------------------------------------------------------------------------

CONFIG_FILE_PATH = os.path.join(PROJECT_ROOT, "config.py")

# 分组名 → config.py 中的源变量名
CONFIG_GROUP_SOURCES: dict[str, str] = {
    "web_player": "WEB_PLAYER_CONFIG",
    "auto_recall": "AUTO_RECALL_CONFIG",
    "area_join_notify": "AREA_JOIN_NOTIFY",
    "oopz": "OOPZ_CONFIG",
    "netease": "NETEASE_CLOUD",
    "redis": "REDIS_CONFIG",
    "music": "MUSIC_CONFIG",
    "command_cooldown": "COMMAND_COOLDOWN_CONFIG",
    "qq_music": "QQ_MUSIC_CONFIG",
    "bilibili_music": "BILIBILI_MUSIC_CONFIG",
    "message_stats": "MESSAGE_STATS_CONFIG",
    "playing_state": "PLAYING_STATE_CONFIG",
    "screen_share": "SCREEN_SHARE_CONFIG",
}

# ---------------------------------------------------------------------------
# 配置字段规范（CONFIG_FIELD_SCHEMA）—— 配置默认值与校验规则的【单一来源】。
#
# 每个字段的 type/min/max/max_len/sensitive 以及 default 都只在此声明一次：
#   - 运行时兜底默认（config.py 缺该分组时）由此派生；
#   - 后台保存的类型转换 / 范围校验读取此处；
#   - 前端表单的字段类型与默认值通过 config_field_schema() 下发，不再在 JS / HTML 里另写一份。
# default 必须与 config.example.py 中对应分组的取值保持一致。
# ---------------------------------------------------------------------------

CONFIG_FIELD_SCHEMA: dict[str, dict[str, dict]] = {
    "web_player": {
        "url": {"type": "str", "max_len": 300, "default": ""},
        "host": {"type": "str", "max_len": 64, "default": "0.0.0.0"},
        "port": {"type": "int", "min": 1, "max": 65535, "default": 8080},
        "token_ttl_seconds": {"type": "int", "min": 0, "max": 7 * 24 * 3600, "default": 86400},
        "cookie_max_age_seconds": {"type": "int", "min": 0, "max": 30 * 24 * 3600, "default": 86400},
        "cookie_secure": {"type": "bool", "default": False},
        "send_link_enabled": {"type": "bool", "default": True},
        "link_idle_release_seconds": {"type": "int", "min": 0, "max": 30 * 24 * 3600, "default": 1800},
        "admin_enabled": {"type": "bool", "default": False},
        "admin_path": {"type": "str", "max_len": 100, "format": "admin_path", "default": "/admin"},
        "admin_password": {"type": "str", "max_len": 128, "sensitive": True, "default": ""},
        "admin_session_ttl_seconds": {"type": "int", "min": 0, "max": 30 * 24 * 3600, "default": 43200},
        "admin_cookie_secure": {"type": "bool", "default": False},
        "admin_login_max_failures": {"type": "int", "min": 0, "max": 100, "default": 5},
        "admin_login_lock_seconds": {"type": "int", "min": 0, "max": 24 * 3600, "default": 300},
        "trusted_proxy_cidrs": {
            "type": "str_list",
            "item_format": "cidr",
            "max_len": 1000,
            "default": ["127.0.0.1/32", "::1/128"],
        },
    },
    "auto_recall": {
        "enabled": {"type": "bool", "default": False},
        "delay": {"type": "int", "min": 1, "max": 3600, "default": 30},
    },
    "area_join_notify": {
        "enabled": {"type": "bool", "default": False},
        "event_source": {"type": "str", "max_len": 32, "default": "operate_logs"},
        "message_template": {"type": "str", "max_len": 200, "default": "欢迎 {name} 加入域～\n请阅读频道规则，祝你玩得开心！"},
        "message_template_leave": {"type": "str", "max_len": 200, "default": "{name} 已退出域"},
        "poll_interval_seconds": {"type": "int", "min": 2, "max": 3600, "default": 2},
        "auto_assign_role_id": {"type": "str", "max_len": 128, "default": ""},
        "auto_assign_role_name": {"type": "str", "max_len": 128, "default": ""},
        "member_fetch_max": {"type": "int", "min": 200, "max": 100000, "default": 5000},
    },
    "oopz": {
        "login_phone": {"type": "str", "max_len": 128, "sensitive": True, "expose_in_admin": True, "default": ""},
        "login_password": {"type": "str", "max_len": 256, "sensitive": True, "default": ""},
        "default_area": {"type": "str", "max_len": 128, "default": ""},
        "default_channel": {"type": "str", "max_len": 128, "default": ""},
        "use_announcement_style": {"type": "bool", "default": False},
        "proxy": {"type": "str", "max_len": 300, "default": ""},
        "agora_app_id": {"type": "str", "max_len": 128, "default": "358eebceadb94c2a9fd91ecd7b341602"},
        "agora_init_timeout": {"type": "int", "min": 10, "max": 7200, "default": 1800},
    },
    "netease": {
        "base_url": {"type": "str", "max_len": 300, "default": "http://localhost:3000"},
        "cookie": {"type": "str", "max_len": 6000, "sensitive": True, "expose_in_admin": True, "default": ""},
        "audio_download_timeout": {"type": "int", "min": 5, "max": 600, "default": 120},
        "audio_download_retries": {"type": "int", "min": 0, "max": 10, "default": 2},
        "audio_quality": {"type": "str", "max_len": 20, "default": "standard"},
    },
    "redis": {
        "host": {"type": "str", "max_len": 200, "default": "127.0.0.1"},
        "port": {"type": "int", "min": 1, "max": 65535, "default": 6379},
        "password": {"type": "str", "max_len": 256, "sensitive": True, "default": ""},
        "db": {"type": "int", "min": 0, "max": 15, "default": 0},
        "decode_responses": {"type": "bool", "default": True},
        "socket_connect_timeout": {"type": "float", "min": 0.1, "max": 60, "default": 3.0},
        "socket_timeout": {"type": "float", "min": 0.1, "max": 300, "default": 5.0},
        "health_check_interval": {"type": "int", "min": 1, "max": 3600, "default": 30},
    },
    "music": {
        "auto_play_enabled": {"type": "bool", "default": True},
        "default_volume": {"type": "int", "min": 0, "max": 100, "default": 50},
    },
    "command_cooldown": {
        "enabled": {"type": "bool", "default": False},
        "default_seconds": {"type": "int", "min": 0, "max": 300, "default": 3},
        "exempt_admins": {"type": "bool", "default": True},
    },
    "qq_music": {
        "enabled": {"type": "bool", "default": False},
        "base_url": {"type": "str", "max_len": 300, "default": "http://localhost:3300"},
        "cookie": {"type": "str", "max_len": 3000, "sensitive": True, "expose_in_admin": True, "default": ""},
    },
    "bilibili_music": {
        "enabled": {"type": "bool", "default": False},
        "cookie": {"type": "str", "max_len": 3000, "sensitive": True, "expose_in_admin": True, "default": ""},
    },
    "message_stats": {
        "enabled": {"type": "bool", "default": True},
    },
    "playing_state": {
        "enabled": {"type": "bool", "default": True},
        "sync_music": {"type": "bool", "default": True},
        "default_display": {"type": "str", "max_len": 16, "format": "playing_state_display", "default": ""},
        "default_text": {"type": "str", "max_len": 64, "default": ""},
        "default_game_id": {"type": "int", "min": 0, "max": 999999, "default": 0},
        "default_music_app": {"type": "str", "max_len": 32, "default": "网易云音乐"},
    },
    "screen_share": {
        "enabled": {"type": "bool", "default": False},
        "agora_app_id": {"type": "str", "max_len": 32, "default": ""},
        "agora_app_certificate": {"type": "str", "max_len": 32, "sensitive": True, "default": ""},
        "presenter_link_ttl_seconds": {"type": "int", "min": 60, "max": 3600, "default": 600},
        "session_max_seconds": {"type": "int", "min": 300, "max": 86400, "default": 14400},
        "rtc_token_ttl_seconds": {"type": "int", "min": 300, "max": 86400, "default": 3600},
        "default_quality": {"type": "str", "max_len": 16, "default": "1080p"},
    },
}

# 由 schema 派生的「每分组默认值字典」—— 运行时兜底与默认值查询的唯一出处。
GROUP_DEFAULTS: dict[str, dict] = {
    group: {
        field: copy.deepcopy(meta["default"])
        for field, meta in fields.items()
        if "default" in meta
    }
    for group, fields in CONFIG_FIELD_SCHEMA.items()
}


def group_defaults(group: str) -> dict:
    """返回某分组的默认值字典副本（schema 派生）。"""
    return copy.deepcopy(GROUP_DEFAULTS.get(group, {}))


def config_default(group: str, field: str):
    """读取单个字段的默认值（schema 派生）。"""
    return GROUP_DEFAULTS[group][field]


def _resolve_group_target(group: str) -> dict:
    """从 config.py 读取分组配置；缺失时回退到 schema 派生的默认值。"""
    value = getattr(runtime_config, CONFIG_GROUP_SOURCES[group], None)
    if isinstance(value, dict):
        return value
    return group_defaults(group)


# ---------------------------------------------------------------------------
# 运行时配置引用（与 config.py 中的 dict 为同一对象，支持就地热更新）
# ---------------------------------------------------------------------------

_GROUP_TARGETS: dict[str, dict] = {group: _resolve_group_target(group) for group in CONFIG_FIELD_SCHEMA}

WEB_PLAYER_CONFIG = _GROUP_TARGETS["web_player"]
AUTO_RECALL_CONFIG = _GROUP_TARGETS["auto_recall"]
AREA_JOIN_NOTIFY = _GROUP_TARGETS["area_join_notify"]
OOPZ_CONFIG = _GROUP_TARGETS["oopz"]
NETEASE_CLOUD = _GROUP_TARGETS["netease"]
REDIS_CONFIG = _GROUP_TARGETS["redis"]
MUSIC_CONFIG = _GROUP_TARGETS["music"]
COMMAND_COOLDOWN_CONFIG = _GROUP_TARGETS["command_cooldown"]
QQ_MUSIC_CONFIG = _GROUP_TARGETS["qq_music"]
BILIBILI_MUSIC_CONFIG = _GROUP_TARGETS["bilibili_music"]
MESSAGE_STATS_CONFIG = _GROUP_TARGETS["message_stats"]
PLAYING_STATE_CONFIG = _GROUP_TARGETS["playing_state"]
SCREEN_SHARE_CONFIG = _GROUP_TARGETS["screen_share"]

# ---------------------------------------------------------------------------
# 配置分组定义（target=运行时 dict，fields=schema；二者均派生自上方单一来源）
# ---------------------------------------------------------------------------

CONFIG_GROUPS: dict[str, dict] = {
    group: {"target": _GROUP_TARGETS[group], "fields": CONFIG_FIELD_SCHEMA[group]}
    for group in CONFIG_FIELD_SCHEMA
}

CONFIG_BASELINES: dict[str, dict] = {
    group: copy.deepcopy(CONFIG_GROUPS[group]["target"])
    for group in CONFIG_GROUPS
    if isinstance(CONFIG_GROUPS[group].get("target"), dict)
}


def config_field_schema() -> dict:
    """供前端表单下发的字段规范：每字段的 type / default / 数值边界。

    敏感字段不下发 default（其默认即空串，且明文由 config_snapshot 单独控制）。
    """
    schema: dict[str, dict] = {}
    for group, fields in CONFIG_FIELD_SCHEMA.items():
        section: dict[str, dict] = {}
        for field, meta in fields.items():
            entry: dict = {"type": meta["type"]}
            if not meta.get("sensitive") and "default" in meta:
                entry["default"] = copy.deepcopy(meta["default"])
            for bound in ("min", "max"):
                if bound in meta:
                    entry[bound] = meta[bound]
            section[field] = entry
        schema[group] = section
    return schema

# ---------------------------------------------------------------------------
# 配置辅助函数
# ---------------------------------------------------------------------------

_DEFAULT_COOKIE_MAX_AGE = 7 * 24 * 3600  # 7 days


def token_ttl_seconds() -> int:
    default = config_default("web_player", "token_ttl_seconds")
    try:
        ttl = int(WEB_PLAYER_CONFIG.get("token_ttl_seconds", default) or 0)
    except (TypeError, ValueError):
        ttl = default
    return ttl if ttl > 0 else 0


def cookie_max_age_seconds() -> int:
    configured = WEB_PLAYER_CONFIG.get("cookie_max_age_seconds")
    if configured is not None:
        try:
            v = int(configured)
            return v if v > 0 else _DEFAULT_COOKIE_MAX_AGE
        except (TypeError, ValueError):
            pass
    ttl = token_ttl_seconds()
    return ttl if ttl > 0 else _DEFAULT_COOKIE_MAX_AGE


def cookie_secure() -> bool:
    return bool(WEB_PLAYER_CONFIG.get("cookie_secure", False))


_ADMIN_PATH_RE = re.compile(r"^/[A-Za-z0-9][A-Za-z0-9/_-]{0,95}$")
_RESERVED_ADMIN_PREFIXES = (
    "/api",
    "/w",
    "/health",
    "/player-assets",
    "/admin-assets",
    "/screen-share",
)


def normalize_admin_path(raw: object) -> str:
    """规范化并校验管理后台路径前缀（默认 /admin）。"""
    text = "" if raw is None else str(raw).strip()
    if not text:
        return "/admin"
    if not text.startswith("/"):
        text = "/" + text
    text = text.rstrip("/")
    if not text:
        raise ValueError("后台路径不能为根路径 /")
    if "//" in text or ".." in text.split("/"):
        raise ValueError("后台路径不能包含连续斜杠或 ..")
    if not _ADMIN_PATH_RE.fullmatch(text):
        raise ValueError("后台路径仅支持字母、数字、/、-、_，且需以字母或数字开头")
    lower = text.lower()
    for prefix in _RESERVED_ADMIN_PREFIXES:
        if lower == prefix or lower.startswith(prefix + "/"):
            raise ValueError(f"后台路径不能与保留路径 {prefix} 冲突")
    return text


def admin_enabled() -> bool:
    return bool(WEB_PLAYER_CONFIG.get("admin_enabled", False))


def admin_path() -> str:
    default = config_default("web_player", "admin_path")
    return normalize_admin_path(WEB_PLAYER_CONFIG.get("admin_path", default))


def admin_password() -> str:
    value = WEB_PLAYER_CONFIG.get("admin_password", "")
    return str(value).strip() if value is not None else ""


def admin_session_ttl_seconds() -> int:
    default = config_default("web_player", "admin_session_ttl_seconds")
    try:
        ttl = int(WEB_PLAYER_CONFIG.get("admin_session_ttl_seconds", default) or 0)
    except (TypeError, ValueError):
        ttl = default
    return ttl if ttl > 0 else 0


def admin_cookie_secure() -> bool:
    return bool(WEB_PLAYER_CONFIG.get("admin_cookie_secure", cookie_secure()))


def admin_login_max_failures() -> int:
    default = config_default("web_player", "admin_login_max_failures")
    try:
        return max(0, int(WEB_PLAYER_CONFIG.get("admin_login_max_failures", default)))
    except (TypeError, ValueError):
        return default


def admin_login_lock_seconds() -> int:
    default = config_default("web_player", "admin_login_lock_seconds")
    try:
        return max(0, int(WEB_PLAYER_CONFIG.get("admin_login_lock_seconds", default)))
    except (TypeError, ValueError):
        return default


def trusted_proxy_cidrs() -> tuple[str, ...]:
    """返回通过语法校验的可信反向代理网段。"""
    default = config_default("web_player", "trusted_proxy_cidrs")
    raw = WEB_PLAYER_CONFIG.get("trusted_proxy_cidrs", default)
    if not isinstance(raw, (list, tuple)):
        raise ValueError("WEB_PLAYER_CONFIG.trusted_proxy_cidrs 必须是字符串列表")
    result: list[str] = []
    for item in raw:
        text = str(item).strip()
        if not text:
            continue
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError as exc:
            raise ValueError(f"无效的可信代理网段: {text}") from exc
        result.append(str(network))
    return tuple(result)


def admin_cookie_name() -> str:
    return ADMIN_SESSION_COOKIE


def default_music_volume() -> int:
    default = config_default("music", "default_volume")
    try:
        volume = int(MUSIC_CONFIG.get("default_volume", default))
    except (TypeError, ValueError):
        volume = default
    return max(0, min(100, volume))


def web_host() -> str:
    """Web 播放器监听地址。"""
    return str(WEB_PLAYER_CONFIG.get("host", config_default("web_player", "host")))


def web_port() -> int:
    """Web 播放器监听端口。"""
    return int(WEB_PLAYER_CONFIG.get("port", config_default("web_player", "port")))


# ---------------------------------------------------------------------------
# 类型强转 / 校验
# ---------------------------------------------------------------------------

def to_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in {"1", "true", "yes", "on"}:
            return True
        if v in {"0", "false", "no", "off"}:
            return False
    raise ValueError("布尔值格式无效")


def normalize_playing_state_display(raw: object) -> str:
    """规范化并校验当前动态展示类型（空串 / GAME / MUSIC）。"""
    text = "" if raw is None else str(raw).strip().upper()
    if text in {"", "NONE", "OFF", "CLEAR"}:
        return ""
    if text in {"GAME", "PLAY", "PLAYING"}:
        return "GAME"
    if text in {"MUSIC", "SONG", "LISTEN"}:
        return "MUSIC"
    raise ValueError("动态类型仅支持留空、GAME 或 MUSIC")


def coerce_config_value(meta: dict, raw: object) -> object:
    value_type = meta.get("type")
    if value_type == "bool":
        return to_bool(raw)
    if value_type == "float":
        if isinstance(raw, bool):
            raise ValueError("浮点数格式无效")
        try:
            v = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError("浮点数格式无效") from exc
        if not math.isfinite(v):
            raise ValueError("浮点数必须是有限值")
        min_v = meta.get("min")
        max_v = meta.get("max")
        if min_v is not None and v < min_v:
            raise ValueError(f"必须 >= {min_v}")
        if max_v is not None and v > max_v:
            raise ValueError(f"必须 <= {max_v}")
        return v
    if value_type == "int":
        if isinstance(raw, bool):
            raise ValueError("整数格式无效")
        try:
            v = int(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError("整数格式无效") from exc
        min_v = meta.get("min")
        max_v = meta.get("max")
        if min_v is not None and v < min_v:
            raise ValueError(f"必须 >= {min_v}")
        if max_v is not None and v > max_v:
            raise ValueError(f"必须 <= {max_v}")
        return v
    if value_type == "str":
        text = "" if raw is None else str(raw)
        max_len = meta.get("max_len")
        if max_len is not None and len(text) > max_len:
            raise ValueError(f"长度不能超过 {max_len}")
        if meta.get("format") == "admin_path":
            return normalize_admin_path(text)
        if meta.get("format") == "playing_state_display":
            return normalize_playing_state_display(text)
        return text
    if value_type == "str_list":
        if isinstance(raw, str):
            items = [s.strip() for s in raw.split(",") if s.strip()]
        elif isinstance(raw, list):
            items = [str(s).strip() for s in raw if str(s).strip()]
        else:
            raise ValueError("需要字符串列表或逗号分隔的字符串")
        max_len = meta.get("max_len")
        joined = ",".join(items)
        if max_len is not None and len(joined) > max_len:
            raise ValueError(f"总长度不能超过 {max_len}")
        if meta.get("item_format") == "cidr":
            for item in items:
                try:
                    ipaddress.ip_network(item, strict=False)
                except ValueError as exc:
                    raise ValueError(f"无效网段: {item}") from exc
        return items
    raise ValueError(f"未知类型: {value_type}")


# ---------------------------------------------------------------------------
# 管理后台配置更新
# ---------------------------------------------------------------------------


def _validate_config_patch(group_name: str, patch: object) -> tuple[dict, list[str]]:
    group = CONFIG_GROUPS.get(group_name)
    if group is None:
        return {}, [f"未知配置分组: {group_name}"]
    if not isinstance(patch, dict):
        return {}, [f"配置分组 {group_name} 必须是对象"]
    values = {}
    errors: list[str] = []
    for field, raw in patch.items():
        meta = group["fields"].get(field)
        if not meta:
            errors.append(f"配置项不允许修改: {group_name}.{field}")
            continue
        if meta.get("sensitive") and (raw is None or str(raw).strip() == ""):
            continue
        try:
            values[field] = coerce_config_value(meta, raw)
        except (ValueError, TypeError, OverflowError) as exc:
            errors.append(f"配置项 {group_name}.{field} 校验失败: {exc}")
    return values, errors


def apply_config_updates(updates: dict, *, persist: bool = False) -> tuple[dict, list[str], dict]:
    with config_file_write_lock():
        changes: dict[str, dict] = {}
        persist_payload: dict[str, dict] = {}
        errors: list[str] = []
        for name, patch in (updates or {}).items():
            values, invalid = _validate_config_patch(name, patch)
            errors.extend(invalid)
            if not values or (name == "playing_state" and invalid):
                continue
            target = CONFIG_GROUPS[name]["target"]
            changed = {
                key: value for key, value in values.items()
                if key not in target or type(target[key]) is not type(value) or target[key] != value
            }
            if changed:
                changes[name] = changed
            to_write = changed
            if name == "playing_state" and persist:
                baseline = CONFIG_BASELINES[name]
                to_write = {key: value for key, value in values.items() if baseline.get(key) != value}
            if to_write:
                persist_payload[name] = to_write

        if persist and persist_payload:
            try:
                persist_config_updates(persist_payload)
            except Exception as exc:
                logger.warning("保存配置到 config.py 失败: %s", exc)
                errors.append(f"保存 config.py 失败: {exc}")
                changes.pop("playing_state", None)
                persist_payload = {}
            else:
                CONFIG_BASELINES["playing_state"].update(persist_payload.get("playing_state", {}))

        applied = {}
        for name, fields in changes.items():
            group = CONFIG_GROUPS[name]
            group["target"].update(fields)
            applied[name] = {
                key: "***" if group["fields"][key].get("sensitive") else value
                for key, value in fields.items()
            }
        return applied, errors, persist_payload


def _python_literal(value: object) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "True" if value else "False"
    if value is None:
        return "None"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("浮点数必须是有限值")
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_python_literal(item) for item in value) + "]"
    if isinstance(value, dict):
        parts = [
            f"{_python_literal(str(key))}: {_python_literal(item)}"
            for key, item in value.items()
        ]
        return "{" + ", ".join(parts) + "}"
    return json.dumps(str(value), ensure_ascii=False)


def _line_offsets(lines: list[str]) -> list[int]:
    offsets: list[int] = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line)
    return offsets


def _byte_col_to_char_index(line: str, byte_col: int) -> int:
    total = 0
    for index, char in enumerate(line):
        total += len(char.encode("utf-8"))
        if total > byte_col:
            return index
        if total == byte_col:
            return index + 1
    return len(line)


def _node_span(lines: list[str], offsets: list[int], node: ast.expr) -> tuple[int, int]:
    end_lineno = node.end_lineno
    end_col_offset = node.end_col_offset
    if end_lineno is None or end_col_offset is None:
        raise RuntimeError("配置语法节点缺少结束位置信息")
    start_col = _byte_col_to_char_index(lines[node.lineno - 1], node.col_offset)
    end_col = _byte_col_to_char_index(lines[end_lineno - 1], end_col_offset)
    start = offsets[node.lineno - 1] + start_col
    end = offsets[end_lineno - 1] + end_col
    return start, end


def _dict_assignments(tree: ast.AST) -> dict[str, ast.Dict]:
    assignments: dict[str, ast.Dict] = {}
    for node in getattr(tree, "body", []):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Dict):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                assignments[target.id] = node.value
    return assignments


def _format_config_assignment(source_name: str, values: dict) -> str:
    lines = ["\n\n", f"{source_name} = {{\n"]
    for key, value in values.items():
        lines.append(f"    {_python_literal(str(key))}: {_python_literal(value)},\n")
    lines.append("}\n")
    return "".join(lines)


def _append_dict_fields(
    text: str, lines: list[str], offsets: list[int], node: ast.Dict, fields: list[str],
) -> list[tuple[int, int, str]]:
    """在字典结束处补字段，保留原有表达式、行尾注释与缩进。"""
    _, end = _node_span(lines, offsets, node)
    assert node.end_lineno is not None
    close = end - 1
    line_start = offsets[node.end_lineno - 1]
    prefix = text[line_start:close]
    if prefix.strip():
        separator = ""
        if node.keys:
            separator = " " if prefix.rstrip().endswith(",") else ", "
        return [(close, close, separator + ", ".join(fields))]

    edits = [(line_start, line_start, "".join(f"{prefix}    {field},\n" for field in fields))]
    if node.values:
        _, last_value_end = _node_span(lines, offsets, node.values[-1])
        # 最后一个值可能被括号包住，逗号应放在右括号之后、注释之前。
        last_token_end = pos = last_value_end
        for line in text[pos:line_start].splitlines(keepends=True):
            code = line.partition("#")[0].rstrip()
            if code:
                last_token_end = pos + len(code)
            pos += len(line)
        if text[last_token_end - 1] != ",":
            edits.append((last_token_end, last_token_end, ","))
    return edits


def persist_config_updates(updates: dict, path: str | None = None) -> None:
    """把后台保存的配置写回 config.py；内存生效由 apply_config_updates 负责。"""
    with config_file_write_lock():
        _persist_config_updates_locked(updates, path)


def _persist_config_updates_locked(updates: dict, path: str | None = None) -> None:
    if not updates:
        return
    config_path = path or CONFIG_FILE_PATH
    if not os.path.exists(config_path):
        raise RuntimeError("config.py 不存在，无法保存配置")

    with open(config_path, encoding="utf-8", newline="") as f:
        text = f.read()
    try:
        tree = ast.parse(text, filename=config_path)
    except SyntaxError as exc:
        raise RuntimeError(f"config.py 语法错误，无法保存配置: {exc}") from exc

    lines = text.splitlines(keepends=True)
    offsets = _line_offsets(lines)
    assignments = _dict_assignments(tree)
    replacements: list[tuple[int, int, str]] = []
    insertions: dict[int, list[str]] = {}

    for group_name, values in (updates or {}).items():
        if not isinstance(values, dict) or not values:
            continue
        source_name = CONFIG_GROUP_SOURCES.get(group_name)
        if not source_name:
            continue
        dict_node = assignments.get(source_name)
        if dict_node is None:
            new_values = copy.deepcopy(CONFIG_BASELINES.get(group_name, {}))
            new_values.update(values)
            insertions.setdefault(len(text), []).append(
                _format_config_assignment(source_name, new_values)
            )
            continue

        existing_keys: dict[str, ast.expr] = {}
        for key_node, value_node in zip(dict_node.keys, dict_node.values, strict=False):
            if isinstance(key_node, ast.Constant) and isinstance(key_node.value, str):
                existing_keys[key_node.value] = value_node

        missing_fields: list[str] = []
        for field, value in values.items():
            literal = _python_literal(value)
            value_node = existing_keys.get(field)
            if value_node is not None:
                start, end = _node_span(lines, offsets, value_node)
                replacements.append((start, end, literal))
                continue

            missing_fields.append(f"{_python_literal(field)}: {literal}")
        if missing_fields:
            replacements.extend(_append_dict_fields(text, lines, offsets, dict_node, missing_fields))

    edits: list[tuple[int, int, str]] = replacements[:]
    for pos, chunks in insertions.items():
        edits.append((pos, pos, "".join(chunks)))
    if not edits:
        return

    for start, end, replacement in sorted(edits, key=lambda item: item[0], reverse=True):
        text = text[:start] + replacement + text[end:]

    replace_text_files_atomically(((config_path, text),))


def persist_admin_uids(uids: list, path: str | None = None) -> None:
    with config_file_write_lock():
        _persist_admin_uids_locked(uids, path)


def _persist_admin_uids_locked(uids: list, path: str | None = None) -> None:
    config_path = path or CONFIG_FILE_PATH
    if not os.path.exists(config_path):
        raise RuntimeError("config.py 不存在，无法保存管理员列表")

    with open(config_path, encoding="utf-8", newline="") as f:
        text = f.read()
    try:
        tree = ast.parse(text, filename=config_path)
    except SyntaxError as exc:
        raise RuntimeError(f"config.py 语法错误，无法保存管理员列表: {exc}") from exc

    lines = text.splitlines(keepends=True)
    offsets = _line_offsets(lines)
    replacement = _python_literal([str(uid) for uid in uids])
    for node in getattr(tree, "body", []):
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(target, ast.Name) and target.id == "ADMIN_UIDS" for target in node.targets):
            continue
        start, end = _node_span(lines, offsets, node.value)
        text = text[:start] + replacement + text[end:]
        replace_text_files_atomically(((config_path, text),))
        return
    raise RuntimeError("config.py 中找不到 ADMIN_UIDS")


def reload_config_from_file() -> None:
    """重新读取 config.py，并把值同步到现有字典引用，避免重启。"""
    with config_file_write_lock():
        old_admin_uids = getattr(runtime_config, "ADMIN_UIDS", None)
        importlib.invalidate_caches()
        importlib.reload(runtime_config)
        for group_name, source_name in CONFIG_GROUP_SOURCES.items():
            group = CONFIG_GROUPS.get(group_name)
            if not group:
                continue
            target = group.get("target")
            fresh = getattr(runtime_config, source_name, None)
            if group_name == "playing_state" and (fresh is None or fresh is target):
                fresh = group_defaults(group_name)
            if isinstance(target, dict) and isinstance(fresh, dict):
                target.clear()
                target.update(copy.deepcopy(fresh))
                setattr(runtime_config, source_name, target)
                if group_name == "playing_state":
                    CONFIG_BASELINES[group_name] = target.copy()
        fresh_admin_uids = getattr(runtime_config, "ADMIN_UIDS", None)
        if isinstance(old_admin_uids, list) and isinstance(fresh_admin_uids, list):
            old_admin_uids.clear()
            old_admin_uids.extend(str(uid) for uid in fresh_admin_uids)
            runtime_config.ADMIN_UIDS = old_admin_uids


def config_snapshot() -> dict:
    result: dict = {}
    for group_name, group in CONFIG_GROUPS.items():
        target = group.get("target")
        fields = group.get("fields", {})
        if not isinstance(target, dict):
            continue
        section: dict = {}
        for field, meta in fields.items():
            if meta.get("sensitive"):
                value = target.get(field, "")
                if group_name == "oopz" and field == "login_phone" and not value:
                    value = target.get("phone", "")
                if group_name == "oopz" and field == "login_password" and not value:
                    value = target.get("password", "")
                section[field] = value if meta.get("expose_in_admin") else ""
                section[f"{field}_configured"] = bool(value)
            else:
                section[field] = target.get(field, copy.deepcopy(meta.get("default")))
        result[group_name] = section
    return result


_refresh_callbacks: list = []


def on_config_refresh(callback) -> None:
    """注册配置变更后的回调，避免直接导入产生循环依赖。"""
    _refresh_callbacks.append(callback)


def refresh_runtime_dependents(applied_groups: set[str]) -> None:
    if "redis" not in applied_groups and "web_player" not in applied_groups:
        return
    for cb in _refresh_callbacks:
        try:
            cb()
        except Exception as e:
            logger.debug("Config refresh callback failed: %s", e)


def display_web_base_url() -> str:
    configured = str(WEB_PLAYER_CONFIG.get("url", "") or "").strip()
    if configured:
        return configured.rstrip("/")
    host = str(WEB_PLAYER_CONFIG.get("host", "127.0.0.1") or "127.0.0.1").strip()
    if host in {"0.0.0.0", "::"}:
        host = "127.0.0.1"
    port = WEB_PLAYER_CONFIG.get("port") or config_default("web_player", "port")
    return f"http://{host}:{port}"


# ---------------------------------------------------------------------------
# 会话管理辅助
# ---------------------------------------------------------------------------

def admin_session_key(token: str) -> str:
    return f"{KEY_ADMIN_SESSION}:{token}"


# ---------------------------------------------------------------------------
# 域配置持久化 (area_configs)
# ---------------------------------------------------------------------------

AREA_OVERRIDES_PATH = os.path.join(PROJECT_ROOT, "data", "area_configs_override.json")


def read_area_overrides() -> dict:
    if not os.path.exists(AREA_OVERRIDES_PATH):
        return {}
    try:
        with open(AREA_OVERRIDES_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning("读取域配置覆盖文件失败: %s", e)
        return {}


def write_area_overrides(payload: dict) -> None:
    os.makedirs(os.path.dirname(AREA_OVERRIDES_PATH), exist_ok=True)
    with open(AREA_OVERRIDES_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def bootstrap_area_overrides() -> None:
    """启动时加载域配置覆盖到 AreaConfigRegistry。"""
    saved = read_area_overrides()
    if not saved:
        return
    try:
        from core.area_config import get_area_registry
        reg = get_area_registry()
        loaded = 0
        for area_id, raw in saved.items():
            if isinstance(raw, dict):
                reg.update_config(area_id, raw)
                loaded += 1
        if loaded:
            logger.info("从覆盖文件恢复了 %d 个域配置", loaded)
    except Exception as e:
        logger.warning("恢复域配置覆盖失败: %s", e)
