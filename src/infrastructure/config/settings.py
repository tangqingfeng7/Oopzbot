from __future__ import annotations

import ast
import copy
import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization

from infrastructure.config.constants import DEFAULT_PLUGIN_REGISTRY_URL, PLUGINS_DIR_NAME
from infrastructure.config.file_store import config_file_write_lock, replace_text_files_atomically
from infrastructure.config.logger import get_logger
from infrastructure.config.paths import (
    CONFIG_DIR,
    CONFIG_PLUGINS_DIR,
    DATA_DIR,
    PRIVATE_KEY_FILE,
    PROJECT_ROOT,
    SETTINGS_FILE,
)

logger = get_logger("Settings")

SETTINGS_PATH: str = SETTINGS_FILE
PRIVATE_KEY_PATH: str = PRIVATE_KEY_FILE
LEGACY_CONFIG_PATHS: tuple[str, ...] = (
    os.path.join(CONFIG_DIR, "runtime.py"),
    os.path.join(PROJECT_ROOT, "config.py"),
)
LEGACY_PRIVATE_KEY_PATHS: tuple[str, ...] = (
    os.path.join(CONFIG_DIR, "private_key.py"),
    os.path.join(PROJECT_ROOT, "private_key.py"),
)
LEGACY_AREA_OVERRIDES_PATH: str = os.path.join(DATA_DIR, "area_configs_override.json")

# 旧版 config.py 顶层变量名 → settings.yaml 分组键
LEGACY_VAR_TO_SECTION: dict[str, str] = {
    "OOPZ_CONFIG": "oopz",
    "PROXY_ALIAS_CONFIG": "proxy_alias",
    "DEFAULT_HEADERS": "default_headers",
    "REDIS_CONFIG": "redis",
    "NETEASE_CLOUD": "netease",
    "QQ_MUSIC_CONFIG": "qq_music",
    "BILIBILI_MUSIC_CONFIG": "bilibili_music",
    "WEB_PLAYER_CONFIG": "web_player",
    "ONEBOT_V11_CONFIG": "onebot_v11",
    "AUTO_RECALL_CONFIG": "auto_recall",
    "AREA_JOIN_NOTIFY": "area_join_notify",
    "PLAYING_STATE_CONFIG": "playing_state",
    "MUSIC_CONFIG": "music",
    "COMMAND_COOLDOWN_CONFIG": "command_cooldown",
    "AREA_CONFIGS": "area_configs",
    "ADMIN_UIDS": "admin_uids",
    "NAME_MAP": "name_map",
}

# 旧版混在核心配置中的插件分组 → 目标插件名（仅用于首次自动迁移到 config/plugins/<name>/config.json）
_LEGACY_PLUGIN_VARS: dict[str, str] = {
    "SCREEN_SHARE_CONFIG": "screen_share",
    "MESSAGE_STATS_CONFIG": "stats",
}
_LEGACY_SETTINGS_PLUGIN_SECTIONS: dict[str, str] = {
    "screen_share": "screen_share",
    "message_stats": "stats",
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "oopz": {
        "app_version": "69514",
        "channel": "Web",
        "platform": "windows",
        "web": True,
        "base_url": "https://gateway.oopz.cn",
        "ws_url": "",
        "login_phone": "",
        "login_password": "",
        "device_id": "",
        "person_uid": "",
        "jwt_token": "",
        "credential_phone": "",
        "default_area": "",
        "default_channel": "",
        "voice_chat": True,
        "use_announcement_style": False,
        "agora_app_id": "358eebceadb94c2a9fd91ecd7b341602",
        "agora_init_timeout": 1800,
        "proxy": "",
    },
    "proxy_alias": {
        "host": "127.0.0.1",
        "http_port": 7890,
        "socks_port": 7891,
        "fake_ip_ranges": ["198.18.0.0/15", "fdfe:dcba:9876::/64"],
        "trusted_doh_url": "https://cloudflare-dns.com/dns-query",
    },
    "default_headers": {
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate, br, zstd",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Cache-Control": "no-cache",
        "Content-Type": "application/json;charset=utf-8",
        "Origin": "https://web.oopz.cn",
        "Pragma": "no-cache",
        "Priority": "u=1, i",
        "Sec-Ch-Ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-site",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/140.0.0.0 Safari/537.36"
        ),
    },
    "redis": {
        "host": "127.0.0.1",
        "port": 6379,
        "password": "",
        "db": 0,
        "decode_responses": True,
        "socket_connect_timeout": 3.0,
        "socket_timeout": 5.0,
        "health_check_interval": 30,
    },
    "netease": {
        "base_url": "http://localhost:3000",
        "cookie": "",
        "auto_start_path": "NeteaseCloudMusicApi",
        "audio_download_timeout": 120,
        "audio_download_retries": 2,
        "audio_quality": "standard",
    },
    "qq_music": {
        "enabled": False,
        "base_url": "http://localhost:3300",
        "cookie": "",
    },
    "bilibili_music": {
        "enabled": False,
        "cookie": "",
    },
    "web_player": {
        "url": "",
        "host": "0.0.0.0",
        "port": 8080,
        "token_ttl_seconds": 86400,
        "cookie_max_age_seconds": 86400,
        "cookie_secure": False,
        "send_link_enabled": True,
        "link_idle_release_seconds": 1800,
        "admin_enabled": False,
        "admin_path": "/admin",
        "admin_password": "",
        "admin_session_ttl_seconds": 43200,
        "admin_cookie_secure": False,
        "admin_login_max_failures": 5,
        "admin_login_lock_seconds": 300,
        "trusted_proxy_cidrs": ["127.0.0.1/32", "::1/128"],
    },
    "onebot_v11": {
        "enabled": False,
        "host": "127.0.0.1",
        "port": 6700,
        "access_token": "",
        "secret": "",
        "db_path": "data/onebot_v11.sqlite3",
        "enable_http": True,
        "enable_ws": True,
        "enable_http_post": False,
        "http_post_urls": [],
        "http_post_timeout": 0.0,
        "enable_ws_reverse": False,
        "ws_reverse_url": "",
        "ws_reverse_api_url": "",
        "ws_reverse_event_url": "",
        "ws_reverse_reconnect_interval": 3.0,
        "send_connect_event": True,
        "enable_area_scoped_group_ban": False,
        "enable_set_group_kick_as_area_kick": False,
        "enable_set_group_leave_as_area_leave": False,
    },
    "auto_recall": {
        "enabled": False,
        "delay": 30,
        "max_pending": 1000,
    },
    "area_join_notify": {
        "enabled": False,
        "event_source": "operate_logs",
        "message_template": "欢迎 {name} 加入域～\n请阅读频道规则，祝你玩得开心！",  # noqa: RUF001
        "message_template_leave": "{name} 已退出域",
        "poll_interval_seconds": 2,
        "auto_assign_role_id": "",
        "auto_assign_role_name": "",
        "member_fetch_max": 5000,
    },
    "playing_state": {
        "enabled": True,
        "sync_music": True,
        "default_display": "",
        "default_text": "",
        "default_game_id": 0,
        "default_music_app": "网易云音乐",
    },
    "music": {
        "auto_play_enabled": True,
        "default_volume": 50,
    },
    "command_cooldown": {
        "enabled": False,
        "default_seconds": 3,
        "exempt_admins": True,
    },
    "plugin_market": {
        "plugins_dir": PLUGINS_DIR_NAME,
        "proxy": "",
        "github_mirror": "",
        "cache_ttl_seconds": 300,
        "sources": [
            {
                "id": "official",
                "name": "官方插件仓库",
                "url": DEFAULT_PLUGIN_REGISTRY_URL,
                "enabled": True,
            }
        ],
    },
    "area_configs": {},
    "admin_uids": [],
    "name_map": {
        "users": {},
        "channels": {},
        "areas": {},
    },
}

_DICT_SECTIONS: frozenset[str] = frozenset(
    key for key, value in DEFAULT_SETTINGS.items() if isinstance(value, dict)
)

# 稳定内存容器：全项目共享同一对象引用，热更新与重载时原地修改。
OOPZ_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["oopz"])
PROXY_ALIAS_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["proxy_alias"])
DEFAULT_HEADERS: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["default_headers"])
REDIS_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["redis"])
NETEASE_CLOUD: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["netease"])
QQ_MUSIC_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["qq_music"])
BILIBILI_MUSIC_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["bilibili_music"])
WEB_PLAYER_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["web_player"])
ONEBOT_V11_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["onebot_v11"])
AUTO_RECALL_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["auto_recall"])
AREA_JOIN_NOTIFY: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["area_join_notify"])
PLAYING_STATE_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["playing_state"])
MUSIC_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["music"])
COMMAND_COOLDOWN_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["command_cooldown"])
PLUGIN_MARKET_CONFIG: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["plugin_market"])
AREA_CONFIGS: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["area_configs"])
ADMIN_UIDS: list[str] = copy.deepcopy(DEFAULT_SETTINGS["admin_uids"])
NAME_MAP: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS["name_map"])

SECTION_CONTAINERS: dict[str, dict[str, Any] | list[str]] = {
    "oopz": OOPZ_CONFIG,
    "proxy_alias": PROXY_ALIAS_CONFIG,
    "default_headers": DEFAULT_HEADERS,
    "redis": REDIS_CONFIG,
    "netease": NETEASE_CLOUD,
    "qq_music": QQ_MUSIC_CONFIG,
    "bilibili_music": BILIBILI_MUSIC_CONFIG,
    "web_player": WEB_PLAYER_CONFIG,
    "onebot_v11": ONEBOT_V11_CONFIG,
    "auto_recall": AUTO_RECALL_CONFIG,
    "area_join_notify": AREA_JOIN_NOTIFY,
    "playing_state": PLAYING_STATE_CONFIG,
    "music": MUSIC_CONFIG,
    "command_cooldown": COMMAND_COOLDOWN_CONFIG,
    "plugin_market": PLUGIN_MARKET_CONFIG,
    "area_configs": AREA_CONFIGS,
    "admin_uids": ADMIN_UIDS,
    "name_map": NAME_MAP,
}

# 当前进程中被环境变量覆盖的字段：{group: {field: env_var_name}}
ENV_LOCKED_FIELDS: dict[str, dict[str, str]] = {}


def set_env_locked_fields(locked: Mapping[str, Mapping[str, str]]) -> None:
    ENV_LOCKED_FIELDS.clear()
    for group, fields in locked.items():
        if fields:
            ENV_LOCKED_FIELDS[str(group)] = {str(k): str(v) for k, v in fields.items()}


def get_env_locked_fields() -> dict[str, dict[str, str]]:
    return {group: dict(fields) for group, fields in ENV_LOCKED_FIELDS.items()}


def _default_settings_copy() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_SETTINGS)


def _migrate_legacy_area_entry(raw: Mapping[str, Any]) -> dict[str, Any]:
    """将旧版 area_configs 中的顶层插件字段归位到 plugin_settings。"""
    entry = copy.deepcopy(dict(raw))
    legacy_roles = entry.pop("screen_share_role_ids", None)
    if legacy_roles is not None and isinstance(legacy_roles, (list, tuple, set)):
        role_ids: set[int] = set()
        for item in legacy_roles:
            try:
                rid = int(item)
            except (TypeError, ValueError):
                continue
            if rid > 0:
                role_ids.add(rid)
        plugin_settings = entry.get("plugin_settings")
        if not isinstance(plugin_settings, dict):
            plugin_settings = {}
            entry["plugin_settings"] = plugin_settings
        screen_share_section = plugin_settings.get("screen_share")
        if not isinstance(screen_share_section, dict):
            screen_share_section = {}
            plugin_settings["screen_share"] = screen_share_section
        screen_share_section.setdefault("role_ids", sorted(role_ids))
    return entry


_YAML_SECTION_HEADERS: dict[str, str] = {
    "oopz": "Oopz 账号与连接",
    "admin_uids": "全局管理员 UID 列表",
    "web_player": "网页播放器与管理后台",
    "netease": "网易云音乐",
    "qq_music": "QQ 音乐",
    "bilibili_music": "B 站音乐",
    "music": "音乐播放",
    "redis": "Redis",
    "playing_state": "Bot 在线动态",
    "auto_recall": "自动撤回",
    "area_join_notify": "新人进退域通知",
    "command_cooldown": "命令冷却",
    "plugin_market": "云端插件仓库",
    "area_configs": "多域独立配置",
    "name_map": "名称映射",
    "onebot_v11": "OneBot v11 协议兼容层",
    "proxy_alias": "代理快捷别名",
    "default_headers": "默认请求头",
}


def _normalize_section_value(value: Any, default_value: Any) -> Any:
    """兼容 YAML 手动编辑常见写法（空值为 None、未加引号的纯数字手机号/版本号等）。"""
    if value is None:
        if isinstance(default_value, str):
            return ""
        if isinstance(default_value, list):
            return []
        if isinstance(default_value, dict):
            return {}
        return copy.deepcopy(default_value)
    if (
        isinstance(default_value, str)
        and isinstance(value, int)
        and not isinstance(value, bool)
    ):
        return str(value)
    return copy.deepcopy(value)


def _migrate_legacy_area_configs(raw_areas: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for area_id, item in raw_areas.items():
        if isinstance(item, Mapping):
            result[str(area_id)] = _migrate_legacy_area_entry(item)
    return result


def _merge_with_defaults(raw: Mapping[str, Any]) -> dict[str, Any]:
    merged = _default_settings_copy()
    for section, default_value in merged.items():
        if section not in raw:
            continue
        incoming = raw[section]
        if section == "admin_uids":
            if incoming is None:
                merged[section] = []
            elif isinstance(incoming, (list, tuple)):
                merged[section] = [
                    str(uid).strip()
                    for uid in incoming
                    if uid is not None and str(uid).strip()
                ]
        elif section == "area_configs":
            if incoming is None:
                merged[section] = {}
            elif isinstance(incoming, Mapping):
                merged[section] = _migrate_legacy_area_configs(incoming)
        elif section == "name_map":
            if isinstance(incoming, Mapping):
                result = copy.deepcopy(default_value)
                for sub_key in ("users", "channels", "areas"):
                    sub_val = incoming.get(sub_key)
                    if sub_val is None:
                        result[sub_key] = {}
                    elif isinstance(sub_val, Mapping):
                        result[sub_key] = {
                            str(k): str(v)
                            for k, v in sub_val.items()
                            if v is not None
                        }
                merged[section] = result
        elif isinstance(default_value, dict) and isinstance(incoming, Mapping):
            combined = copy.deepcopy(default_value)
            for k, v in incoming.items():
                key = str(k)
                if key in default_value:
                    combined[key] = _normalize_section_value(v, default_value[key])
                else:
                    combined[key] = copy.deepcopy(v)
            merged[section] = combined
    return merged


def apply_settings(merged: Mapping[str, Any]) -> None:
    """原地发布已读取的配置，保留业务模块持有的容器引用。"""
    for section, container in SECTION_CONTAINERS.items():
        value = merged.get(section)
        if isinstance(container, dict) and isinstance(value, Mapping):
            container.clear()
            container.update(copy.deepcopy(dict(value)))
        elif isinstance(container, list) and isinstance(value, list):
            container.clear()
            container.extend(str(item) for item in value)


def _parse_legacy_config_py(
    path: str | os.PathLike[str],
    *,
    var_map: Mapping[str, str] = LEGACY_VAR_TO_SECTION,
) -> dict[str, Any]:
    """用 AST 安全提取旧版 config.py 中的顶层配置字面量，不执行任意代码。"""
    source = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=os.fspath(path))
    extracted: dict[str, Any] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            section = var_map.get(target.id)
            if not section:
                continue
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, TypeError):
                logger.warning("忽略无法静态解析的旧配置项: %s (%s)", target.id, path)
                continue
            extracted[section] = value
    return extracted


def _parse_legacy_private_key_py(path: str | os.PathLike[str]) -> str:
    """用 AST 安全提取旧版 private_key.py 中的 PRIVATE_KEY_PEM 文本。"""
    source = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=os.fspath(path))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "PRIVATE_KEY_PEM"
            for target in node.targets
        ):
            continue
        value = ast.literal_eval(node.value)
        if isinstance(value, bytes):
            return value.decode("utf-8").strip()
        if isinstance(value, str):
            return value.strip()
    return ""


def _read_legacy_area_overrides(path: str = LEGACY_AREA_OVERRIDES_PATH) -> dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("读取旧域配置覆盖文件失败 %s: %s", path, exc)
        return {}


def load_settings_yaml(text: str) -> dict[str, Any]:
    """解析 YAML 配置文本；空文件返回空字典。"""
    data = yaml.safe_load(text)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("配置文件顶层必须是映射对象")
    return data


def _read_settings_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    return load_settings_yaml(Path(path).read_text(encoding="utf-8"))


def _format_settings_json(data: Mapping[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _format_settings_yaml(data: Mapping[str, Any]) -> str:
    if not data:
        return "{}\n"
    ordered_keys: list[str] = [
        key for key in _YAML_SECTION_HEADERS if key in data
    ]
    for key in data:
        if key not in _YAML_SECTION_HEADERS:
            ordered_keys.append(str(key))

    blocks: list[str] = []
    for key in ordered_keys:
        value = data[key]
        dumped = yaml.safe_dump(
            {key: value},
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
            width=120,
        ).rstrip("\n")
        header = _YAML_SECTION_HEADERS.get(key)
        if header:
            blocks.append(f"# {header}\n{dumped}")
        else:
            blocks.append(dumped)
    return "# Oopz Bot 配置文件\n\n" + "\n\n".join(blocks) + "\n"


def _find_first_existing(paths: tuple[str, ...]) -> str | None:
    for candidate in paths:
        if os.path.isfile(candidate):
            return candidate
    return None


def _is_default_settings_target(path: str | None) -> bool:
    return path is None or os.path.abspath(path) == os.path.abspath(SETTINGS_PATH)


def read_settings_dict(
    path: str | None = None,
    *,
    legacy_paths: tuple[str, ...] | None = None,
    legacy_area_overrides_path: str | None = None,
) -> dict[str, Any]:
    """从 settings.yaml（或尚未迁移时的旧 config.py）读取并与默认值合并。"""
    target = path or SETTINGS_PATH
    use_default_fallbacks = _is_default_settings_target(path)
    legacy_area_path = (
        LEGACY_AREA_OVERRIDES_PATH
        if legacy_area_overrides_path is None
        else legacy_area_overrides_path
    )

    if os.path.isfile(target):
        raw = _read_settings_file(target)
        merged = _merge_with_defaults(raw)
        # 兼容保留未显式迁入主配置的旧域配置覆盖文件
        if "area_configs" not in raw and not merged["area_configs"] and legacy_area_path:
            legacy_areas = _read_legacy_area_overrides(legacy_area_path)
            if legacy_areas:
                merged["area_configs"] = _migrate_legacy_area_configs(legacy_areas)
        return merged

    candidates = (
        (LEGACY_CONFIG_PATHS if use_default_fallbacks else ())
        if legacy_paths is None
        else legacy_paths
    )
    legacy = _find_first_existing(candidates)
    if legacy is not None:
        raw = _parse_legacy_config_py(legacy)
        merged = _merge_with_defaults(raw)
        if legacy_area_path:
            legacy_areas = _read_legacy_area_overrides(legacy_area_path)
            if legacy_areas:
                merged["area_configs"].update(_migrate_legacy_area_configs(legacy_areas))
        return merged

    return _default_settings_copy()


def load_settings(path: str | None = None) -> dict[str, Any]:
    """读取配置并原地刷新所有运行时容器。"""
    merged = read_settings_dict(path=path)
    apply_settings(merged)
    return merged


def migrate_legacy_config_files(
    *,
    settings_path: str | None = None,
    private_key_path: str | None = None,
    plugin_config_dir: str | None = None,
    legacy_config_paths: tuple[str, ...] | None = None,
    legacy_private_key_paths: tuple[str, ...] | None = None,
    legacy_area_overrides_path: str | None = None,
) -> list[str]:
    """首次启动时把旧版 config.py / private_key.py 自动迁移为结构化文件。

    旧版混在核心配置里的插件配置（如 SCREEN_SHARE_CONFIG / MESSAGE_STATS_CONFIG）
    也会一并迁入 ``config/plugins/<name>/config.json``。
    旧文件保持原样不删除，方便用户回退核对。返回本次新生成的目标路径列表。
    """
    target_settings = settings_path or SETTINGS_PATH
    use_default_fallbacks = _is_default_settings_target(settings_path)
    target_key = private_key_path or PRIVATE_KEY_PATH
    target_plugins_dir = plugin_config_dir or CONFIG_PLUGINS_DIR
    cfg_candidates = (
        (LEGACY_CONFIG_PATHS if use_default_fallbacks else ())
        if legacy_config_paths is None
        else legacy_config_paths
    )
    key_candidates = (
        LEGACY_PRIVATE_KEY_PATHS if legacy_private_key_paths is None else legacy_private_key_paths
    )
    area_override_path = (
        LEGACY_AREA_OVERRIDES_PATH
        if legacy_area_overrides_path is None
        else legacy_area_overrides_path
    )

    migrated: list[str] = []
    writes: list[tuple[str, str]] = []
    plugin_payloads: dict[str, dict[str, Any]] = {}

    with config_file_write_lock():
        if not os.path.isfile(target_settings):
            legacy_cfg = _find_first_existing(cfg_candidates)
            if legacy_cfg is not None:
                raw = _parse_legacy_config_py(legacy_cfg)
                merged = _merge_with_defaults(raw)
                legacy_areas = _read_legacy_area_overrides(area_override_path)
                if legacy_areas:
                    merged["area_configs"].update(_migrate_legacy_area_configs(legacy_areas))
                Path(target_settings).parent.mkdir(parents=True, exist_ok=True)
                writes.append((target_settings, _format_settings_yaml(merged)))
                migrated.append(target_settings)
                logger.info("已检测到旧配置文件 %s，将自动迁移至 %s", legacy_cfg, target_settings)

                legacy_plugin_raw = _parse_legacy_config_py(
                    legacy_cfg,
                    var_map=_LEGACY_PLUGIN_VARS,
                )
                for plugin_name, section in legacy_plugin_raw.items():
                    if isinstance(section, Mapping):
                        plugin_payloads[plugin_name] = copy.deepcopy(dict(section))
        else:
            try:
                existing_doc = _read_settings_file(target_settings)
            except Exception:
                existing_doc = {}
            for section_key, plugin_name in _LEGACY_SETTINGS_PLUGIN_SECTIONS.items():
                section = existing_doc.get(section_key)
                if isinstance(section, Mapping):
                    plugin_payloads[plugin_name] = copy.deepcopy(dict(section))

        for plugin_name, section in plugin_payloads.items():
            plugin_path = os.path.join(target_plugins_dir, plugin_name, "config.json")
            if os.path.isfile(plugin_path):
                continue
            Path(plugin_path).parent.mkdir(parents=True, exist_ok=True)
            writes.append((plugin_path, _format_settings_json(section)))
            migrated.append(plugin_path)
            logger.info("已将旧插件配置 %s 自动迁移至 %s", plugin_name, plugin_path)

        if not os.path.isfile(target_key):
            legacy_key = _find_first_existing(key_candidates)
            if legacy_key is not None:
                pem = _parse_legacy_private_key_py(legacy_key)
                # 跳过未填写真实私钥的占位示例文本
                if pem and "BEGIN" in pem and "PRIVATE KEY" in pem and "..." not in pem:
                    Path(target_key).parent.mkdir(parents=True, exist_ok=True)
                    writes.append((target_key, pem + "\n"))
                    migrated.append(target_key)
                    logger.info(
                        "已检测到旧私钥文件 %s，将自动迁移至 %s", legacy_key, target_key
                    )

        if writes:
            replace_text_files_atomically(writes)

    if migrated and target_settings in migrated:
        load_settings(path=target_settings)
    return migrated


def _read_disk_document_for_update(path: str) -> tuple[dict[str, Any], bool]:
    """返回待更新的文档和 YAML 是否存在，首次保存时沿用旧配置或默认值。"""
    if os.path.isfile(path):
        return _read_settings_file(path), True
    if _is_default_settings_target(path):
        return read_settings_dict(path=path), False
    return _default_settings_copy(), False


def persist_settings_updates(
    updates: Mapping[str, Mapping[str, Any]],
    path: str | None = None,
) -> dict[str, dict[str, Any]]:
    """按磁盘配置比较，只写入有变化的字段并返回本次写入内容。"""
    if not updates:
        return {}
    target = path or SETTINGS_PATH
    with config_file_write_lock():
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        doc, from_disk = _read_disk_document_for_update(target)
        changed: dict[str, dict[str, Any]] = {}
        for group_name, values in updates.items():
            if not isinstance(values, Mapping) or not values:
                continue
            section = doc.get(group_name)
            existing = section if from_disk and isinstance(section, dict) else {}
            fields = {
                field: value for field, value in values.items()
                if field not in existing or type(existing[field]) is not type(value) or existing[field] != value
            }
            if not fields:
                continue
            if not isinstance(section, dict):
                default_section = DEFAULT_SETTINGS.get(group_name)
                section = (
                    copy.deepcopy(default_section)
                    if isinstance(default_section, dict)
                    else {}
                )
                doc[group_name] = section
            section.update(fields)
            changed[group_name] = fields
        if changed:
            replace_text_files_atomically(((target, _format_settings_yaml(doc)),))
        return changed


def persist_admin_uids(uids: list[str] | tuple[str, ...], path: str | None = None) -> None:
    """将管理员 UID 列表原子写入 config/settings.yaml。"""
    target = path or SETTINGS_PATH
    normalized = [str(uid).strip() for uid in uids if str(uid).strip()]
    with config_file_write_lock():
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        doc, _ = _read_disk_document_for_update(target)
        doc["admin_uids"] = normalized
        replace_text_files_atomically(((target, _format_settings_yaml(doc)),))


def persist_area_configs(area_configs: Mapping[str, Any], path: str | None = None) -> None:
    """将多域独立配置原子写入 config/settings.yaml，并同步内存 AREA_CONFIGS。"""
    target = path or SETTINGS_PATH
    normalized = copy.deepcopy(dict(area_configs))
    with config_file_write_lock():
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        doc, _ = _read_disk_document_for_update(target)
        doc["area_configs"] = normalized
        replace_text_files_atomically(((target, _format_settings_yaml(doc)),))
        AREA_CONFIGS.clear()
        AREA_CONFIGS.update(normalized)


def persist_plugin_market_config(
    plugin_market: Mapping[str, Any],
    path: str | None = None,
    *,
    locked_fields: Mapping[str, str] | set[str] | tuple[str, ...] | None = None,
    validator: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """按磁盘配置合并并写入云端插件仓库配置，保留环境变量锁定字段的原值与运行态覆盖。"""
    target = path or SETTINGS_PATH
    locked_names = (
        set(locked_fields.keys())
        if isinstance(locked_fields, Mapping)
        else set(locked_fields or ())
    )
    with config_file_write_lock():
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        doc, _ = _read_disk_document_for_update(target)
        base = copy.deepcopy(DEFAULT_SETTINGS["plugin_market"])
        existing_section = doc.get("plugin_market")
        if isinstance(existing_section, Mapping):
            base.update(copy.deepcopy(dict(existing_section)))
        for key, value in plugin_market.items():
            if key in locked_names:
                continue
            base[key] = copy.deepcopy(value)
        disk_normalized = validator(base) if validator is not None else base
        doc["plugin_market"] = copy.deepcopy(disk_normalized)
        replace_text_files_atomically(((target, _format_settings_yaml(doc)),))
        preserved_locked = {
            key: copy.deepcopy(PLUGIN_MARKET_CONFIG[key])
            for key in locked_names
            if key in PLUGIN_MARKET_CONFIG
        }
        PLUGIN_MARKET_CONFIG.clear()
        PLUGIN_MARKET_CONFIG.update(copy.deepcopy(disk_normalized))
        PLUGIN_MARKET_CONFIG.update(preserved_locked)
        return copy.deepcopy(disk_normalized)


def read_private_key_pem(
    path: str | None = None,
    *,
    legacy_paths: tuple[str, ...] | None = None,
) -> str:
    """读取 RSA 私钥 PEM 文本（优先 config/private_key.pem，未迁移时回退旧 private_key.py）。"""
    target = path or PRIVATE_KEY_PATH
    if os.path.isfile(target):
        return Path(target).read_text(encoding="utf-8").strip()

    candidates = LEGACY_PRIVATE_KEY_PATHS if legacy_paths is None else legacy_paths
    legacy = _find_first_existing(candidates)
    if legacy is not None:
        return _parse_legacy_private_key_py(legacy)
    return ""


def load_private_key(
    path: str | None = None,
    *,
    legacy_paths: tuple[str, ...] | None = None,
):
    """加载并返回 cryptography RSA 私钥对象；缺失或无效时抛异常。"""
    pem = read_private_key_pem(path=path, legacy_paths=legacy_paths)
    if not pem:
        raise FileNotFoundError(f"未找到 RSA 私钥文件: {path or PRIVATE_KEY_PATH}")
    return serialization.load_pem_private_key(
        pem.encode("utf-8"),
        password=None,
        backend=default_backend(),
    )


def build_updated_settings_yaml(
    updates: Mapping[str, Mapping[str, Any]],
    path: str | None = None,
) -> str:
    """在已持有写锁的前提下读取并生成合并后的 settings.yaml 文本（供多文件事务复用）。"""
    target = path or SETTINGS_PATH
    doc, _ = _read_disk_document_for_update(target)
    for group_name, values in updates.items():
        if not isinstance(values, Mapping) or not values:
            continue
        section = doc.get(group_name)
        if not isinstance(section, dict):
            default_section = DEFAULT_SETTINGS.get(group_name)
            section = (
                copy.deepcopy(default_section)
                if isinstance(default_section, dict)
                else {}
            )
            doc[group_name] = section
        for field, value in values.items():
            section[str(field)] = copy.deepcopy(value)
    return _format_settings_yaml(doc)


# 模块导入时自动从现有配置文件加载到内存（只读、无写盘副作用）。
try:
    load_settings()
except Exception as _exc:
    logger.warning("初始化加载配置失败，将使用默认值: %s", _exc)


__all__ = [
    "ADMIN_UIDS",
    "AREA_CONFIGS",
    "AREA_JOIN_NOTIFY",
    "AUTO_RECALL_CONFIG",
    "BILIBILI_MUSIC_CONFIG",
    "COMMAND_COOLDOWN_CONFIG",
    "DEFAULT_HEADERS",
    "DEFAULT_SETTINGS",
    "ENV_LOCKED_FIELDS",
    "LEGACY_AREA_OVERRIDES_PATH",
    "LEGACY_CONFIG_PATHS",
    "LEGACY_PRIVATE_KEY_PATHS",
    "LEGACY_VAR_TO_SECTION",
    "MUSIC_CONFIG",
    "NAME_MAP",
    "NETEASE_CLOUD",
    "ONEBOT_V11_CONFIG",
    "OOPZ_CONFIG",
    "PLAYING_STATE_CONFIG",
    "PLUGIN_MARKET_CONFIG",
    "PRIVATE_KEY_PATH",
    "PROXY_ALIAS_CONFIG",
    "QQ_MUSIC_CONFIG",
    "REDIS_CONFIG",
    "SECTION_CONTAINERS",
    "SETTINGS_PATH",
    "WEB_PLAYER_CONFIG",
    "apply_settings",
    "build_updated_settings_yaml",
    "get_env_locked_fields",
    "load_private_key",
    "load_settings",
    "load_settings_yaml",
    "migrate_legacy_config_files",
    "persist_admin_uids",
    "persist_area_configs",
    "persist_plugin_market_config",
    "persist_settings_updates",
    "read_private_key_pem",
    "read_settings_dict",
    "set_env_locked_fields",
]
