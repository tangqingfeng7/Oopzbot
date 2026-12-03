"""
跨模块共享的常量
"""

from __future__ import annotations

import json
from typing import Any


class Msg:
    """消息状态前缀（事实上的消息样式枚举）。"""

    OK = "[ok]"
    ERR = "[x]"
    WARN = "[!]"
    INFO = "[info]"
    SYNC = "[sync]"
    SEARCH = "[search]"


# ---------------------------------------------------------------------------
# Oopz @提及编码
# ---------------------------------------------------------------------------

MENTION_TEMPLATE = "(met){uid}(met)"
# 从文本中提取被提及的 uid
MENTION_PATTERN = r"\(met\)(\w+)\(met\)"
# Oopz 用户 uid 形态（32 位十六进制）
UID_PATTERN = r"[a-f0-9]{32}"


def build_mention(uid: str) -> str:
    """构造 Oopz @提及标记。"""
    return MENTION_TEMPLATE.format(uid=uid)


# ---------------------------------------------------------------------------
# HTTP User-Agent
# ---------------------------------------------------------------------------

# 统一的浏览器 UA，供各处出站 HTTP 请求复用，避免 Chrome 版本号在多文件漂移。
# 与 config.DEFAULT_HEADERS 中的 UA 保持一致。
CHROME_VERSION = "140.0.0.0"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    f"Chrome/{CHROME_VERSION} Safari/537.36"
)


# ---------------------------------------------------------------------------
# 插件
# ---------------------------------------------------------------------------

BOT_VERSION = "1.0.0"
PLUGIN_UI_API_VERSION = 1
PLUGINS_DIR_NAME = "data/plugins"
DEFAULT_PLUGIN_CONFIG_FILENAME = "config.json"
DEFAULT_PLUGIN_REGISTRY_URL = (
    "https://github.com/tangqingfeng7/Oopzbot-plugins/releases/latest/download/registry.json"
)


# ---------------------------------------------------------------------------
# HTTP 超时常量（秒）
# ---------------------------------------------------------------------------

HTTP_TIMEOUT_HEALTH = 2
HTTP_TIMEOUT_PROBE = 3
HTTP_TIMEOUT_DEFAULT = 10
HTTP_TIMEOUT_MEDIA = 15
HTTP_TIMEOUT_LOGIN = 20
HTTP_TIMEOUT_DOWNLOAD = 30
HTTP_CONNECT_TIMEOUT = 5

HttpTimeout = float | tuple[float, float] | None

HTTP_TIMEOUT_API: tuple[float, float] = (HTTP_CONNECT_TIMEOUT, HTTP_TIMEOUT_DEFAULT)
HTTP_TIMEOUT_API_SLOW: tuple[float, float] = (HTTP_CONNECT_TIMEOUT, HTTP_TIMEOUT_MEDIA)


# ---------------------------------------------------------------------------
# JSON 序列化工具
# ---------------------------------------------------------------------------


def compact_json(obj: Any) -> str:
    """紧凑 JSON：无多余空格分隔符，保留非 ASCII 原字符。"""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
