"""Web 播放器配置管理 — 配置分组、校验、运行时辅助与 YAML 持久化。"""

from __future__ import annotations

import copy
import ipaddress
import math
import re

import infrastructure.config.settings as settings_store
from infrastructure.config.file_store import config_file_write_lock
from infrastructure.config.logger import get_logger
from infrastructure.config.paths import SETTINGS_FILE
from infrastructure.redis.keys import ADMIN_SESSION as KEY_ADMIN_SESSION
from infrastructure.redis.keys import ADMIN_SESSION_COOKIE

logger = get_logger("WebPlayerConfig")

# ---------------------------------------------------------------------------
# 路径常量
# ---------------------------------------------------------------------------

CONFIG_FILE_PATH = SETTINGS_FILE
CONFIG_SOURCE_NAME = "config/settings.yaml"

# 分组名 → settings.yaml 中的对应段名（保持同名，供校验与测试映射）
CONFIG_GROUP_SOURCES: dict[str, str] = {
    "web_player": "web_player",
    "auto_recall": "auto_recall",
    "area_join_notify": "area_join_notify",
    "oopz": "oopz",
    "netease": "netease",
    "redis": "redis",
    "music": "music",
    "command_cooldown": "command_cooldown",
    "qq_music": "qq_music",
    "bilibili_music": "bilibili_music",
    "playing_state": "playing_state",
}

# ---------------------------------------------------------------------------
# 配置字段规范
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
        "message_template": {"type": "str", "max_len": 200, "default": "欢迎 {name} 加入域～\n请阅读频道规则，祝你玩得开心！"},  # noqa: RUF001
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
        "proxy": {"type": "str", "max_len": 300, "format": "proxy", "default": ""},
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
    "playing_state": {
        "enabled": {"type": "bool", "default": True},
        "sync_music": {"type": "bool", "default": True},
        "default_display": {"type": "str", "max_len": 16, "format": "playing_state_display", "default": ""},
        "default_text": {"type": "str", "max_len": 64, "default": ""},
        "default_game_id": {"type": "int", "min": 0, "max": 999999, "default": 0},
        "default_music_app": {"type": "str", "max_len": 32, "default": "网易云音乐"},
    },
}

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
    target = settings_store.SECTION_CONTAINERS.get(group)
    if isinstance(target, dict):
        return target
    return group_defaults(group)


# ---------------------------------------------------------------------------
# 运行时配置引用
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
PLAYING_STATE_CONFIG = _GROUP_TARGETS["playing_state"]

CONFIG_GROUPS: dict[str, dict] = {
    group: {"target": _GROUP_TARGETS[group], "fields": CONFIG_FIELD_SCHEMA[group]}
    for group in CONFIG_FIELD_SCHEMA
}


def config_field_schema() -> dict:
    """供前端表单下发的字段规范：每字段的 type / default / 数值边界。"""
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


def env_locked_fields() -> dict[str, dict[str, str]]:
    """返回当前被环境变量覆盖的配置字段，供后台提示只读/覆盖来源。"""
    return settings_store.get_env_locked_fields()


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


_active_web_listen: tuple[str, int] | None = None


def set_active_web_listen(host: str, port: int) -> None:
    """记录当前进程实际绑定的 Web 监听地址与端口。"""
    global _active_web_listen
    resolved_host = str(host or "").strip() or str(config_default("web_player", "host"))
    _active_web_listen = (resolved_host, int(port))


def clear_active_web_listen() -> None:
    """清理当前进程记录的 Web 监听地址与端口。"""
    global _active_web_listen
    _active_web_listen = None


def active_web_host() -> str:
    """返回当前生效的监听地址（已启动时以真实绑定值为准）。"""
    if _active_web_listen is not None:
        return _active_web_listen[0]
    return web_host()


def active_web_port() -> int:
    """返回当前生效的监听端口（已启动时以真实绑定值为准）。"""
    if _active_web_listen is not None:
        return _active_web_listen[1]
    return web_port()


def web_listen_status(
    *,
    active_host: str | None = None,
    active_port: int | None = None,
) -> dict[str, object]:
    """比较已保存的监听配置与当前进程实际生效值。"""
    saved_host = web_host()
    saved_port = web_port()
    if active_host is not None and active_port is not None:
        running = True
        effective_host = str(active_host).strip() or saved_host
        effective_port = int(active_port)
    elif _active_web_listen is not None:
        running = True
        effective_host, effective_port = _active_web_listen
    else:
        running = False
        effective_host = saved_host
        effective_port = saved_port

    restart_fields: list[str] = []
    if running and effective_host != saved_host:
        restart_fields.append("web_player.host")
    if running and effective_port != saved_port:
        restart_fields.append("web_player.port")
    return {
        "running": running,
        "active_host": effective_host,
        "active_port": effective_port,
        "saved_host": saved_host,
        "saved_port": saved_port,
        "restart_required": bool(restart_fields),
        "restart_fields": restart_fields,
    }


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
        if meta.get("format") == "proxy":
            from infrastructure.http.proxy import resolve_proxy_settings

            resolve_proxy_settings(text)
            return text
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
# 管理后台配置更新与持久化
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
        # 仅在后台隐藏展示的只写密码字段（expose_in_admin=False）留空表示不修改；
        # 后台明文展示的可见敏感字段（如 Cookie、登录手机号）允许显式清空。
        if meta.get("sensitive") and not meta.get("expose_in_admin") and (
            raw is None or str(raw).strip() == ""
        ):
            continue
        try:
            values[field] = coerce_config_value(meta, raw)
        except (ValueError, TypeError, OverflowError) as exc:
            errors.append(f"配置项 {group_name}.{field} 校验失败: {exc}")
    return values, errors


def apply_config_updates(updates: dict, *, persist: bool = False) -> tuple[dict, list[str], dict]:
    with config_file_write_lock():
        changes: dict[str, dict] = {}
        requested: dict[str, dict] = {}
        errors: list[str] = []
        locked_fields = env_locked_fields()
        for name, patch in (updates or {}).items():
            values, invalid = _validate_config_patch(name, patch)
            errors.extend(invalid)
            if not values:
                continue
            target = CONFIG_GROUPS[name]["target"]
            changed = {
                key: value for key, value in values.items()
                if key not in target or type(target[key]) is not type(value) or target[key] != value
            }
            locked_group = locked_fields.get(name, {})
            if locked_group:
                for key in list(changed):
                    if key in locked_group:
                        changed.pop(key)
                        errors.append(
                            f"配置项 {name}.{key} 已被环境变量 {locked_group[key]} 锁定，无法通过后台修改"
                        )
            if changed:
                changes[name] = changed
            writable = {key: value for key, value in values.items() if key not in locked_group}
            if writable:
                requested[name] = writable

        if errors:
            return {}, errors, {}
        persist_payload = {}
        if persist and requested:
            try:
                persist_payload = persist_config_updates(requested)
            except Exception as exc:
                logger.warning("保存配置到 %s 失败: %s", CONFIG_SOURCE_NAME, exc)
                return {}, [f"保存 {CONFIG_SOURCE_NAME} 失败: {exc}"], {}

        applied = {}
        for name, fields in changes.items():
            group = CONFIG_GROUPS[name]
            group["target"].update(fields)
            applied[name] = {
                key: "***" if group["fields"][key].get("sensitive") else value
                for key, value in fields.items()
            }
        if "oopz" in applied:
            from infrastructure.config.area_config import get_area_registry

            get_area_registry().sync_global_defaults()
        return applied, errors, persist_payload


def persist_config_updates(updates: dict, path: str | None = None) -> dict:
    """把后台保存的配置原子写入 config/settings.yaml。"""
    with config_file_write_lock():
        return settings_store.persist_settings_updates(updates, path=path or CONFIG_FILE_PATH)


def persist_admin_uids(uids: list, path: str | None = None) -> None:
    """把 Bot 管理员 UID 列表原子写入 config/settings.yaml。"""
    with config_file_write_lock():
        settings_store.persist_admin_uids(uids, path=path or CONFIG_FILE_PATH)


def reload_config_from_file(path: str | None = None) -> set[str]:
    """发布通过环境覆盖和校验的文件配置，返回实际变化的分组。"""
    from application.runtime import apply_runtime_overrides, validate_runtime_config
    from infrastructure.config.area_config import get_area_registry

    with config_file_write_lock():
        candidate = settings_store.read_settings_dict(path=path or CONFIG_FILE_PATH)
        locked = apply_runtime_overrides(candidate)
        validate_runtime_config(candidate)
        for name, schema in CONFIG_FIELD_SCHEMA.items():
            section = candidate[name]
            values, errors = _validate_config_patch(name, {field: section[field] for field in schema})
            if errors:
                raise ValueError("，".join(errors))
            section.update(values)
        changed = {
            name for name, value in settings_store.SECTION_CONTAINERS.items()
            if candidate[name] != value
        }
        get_area_registry().reload(candidate)
        settings_store.apply_settings(candidate)
        settings_store.set_env_locked_fields(locked)
        return changed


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
    if "oopz" in applied_groups:
        from infrastructure.config.area_config import get_area_registry

        get_area_registry().sync_global_defaults()
    if "redis" not in applied_groups and "web_player" not in applied_groups:
        return
    for cb in _refresh_callbacks:
        try:
            cb()
        except Exception as e:
            logger.debug("Config refresh callback failed: %s", e)


def display_web_base_url(*, host: str | None = None, port: int | None = None) -> str:
    configured = str(WEB_PLAYER_CONFIG.get("url", "") or "").strip()
    if configured:
        return configured.rstrip("/")
    resolved_host = str(host if host is not None else active_web_host() or "127.0.0.1").strip()
    if resolved_host in {"", "0.0.0.0", "::"}:
        resolved_host = "127.0.0.1"
    resolved_port = int(port) if port is not None else active_web_port()
    host_part = f"[{resolved_host}]" if ":" in resolved_host and not resolved_host.startswith("[") else resolved_host
    return f"http://{host_part}:{resolved_port}"


# ---------------------------------------------------------------------------
# 会话管理辅助
# ---------------------------------------------------------------------------


def admin_session_key(token: str) -> str:
    return f"{KEY_ADMIN_SESSION}:{token}"


# ---------------------------------------------------------------------------
# 域配置持久化
# ---------------------------------------------------------------------------


def read_area_overrides(path: str | None = None) -> dict:
    """读取已持久化的多域独立配置（settings.yaml 的 area_configs）。"""
    data = settings_store.read_settings_dict(path=path or CONFIG_FILE_PATH)
    areas = data.get("area_configs")
    return copy.deepcopy(areas) if isinstance(areas, dict) else {}


def write_area_overrides(payload: dict, path: str | None = None) -> None:
    """将多域独立配置原子写入 settings.yaml 的 area_configs。"""
    settings_store.persist_area_configs(payload, path=path or CONFIG_FILE_PATH)


def bootstrap_area_overrides() -> None:
    """启动时将 settings.yaml（或尚未迁移的旧配置）中的域配置同步到 AreaConfigRegistry。"""
    saved = read_area_overrides()
    if not saved:
        return
    try:
        from infrastructure.config.area_config import get_area_registry

        reg = get_area_registry()
        loaded = 0
        for area_id, raw in saved.items():
            if isinstance(raw, dict):
                reg.update_config(area_id, raw)
                loaded += 1
        if loaded:
            logger.info("已加载 %d 个域配置", loaded)
    except Exception as e:
        logger.warning("恢复域配置失败: %s", e)
