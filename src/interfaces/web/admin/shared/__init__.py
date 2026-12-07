"""管理后台共享依赖和辅助函数。

历史上这些工具集中在单个 ``web/admin/shared.py``（1100+ 行）；现按主题拆分为
子模块（运行时访问器 / OOPZ 热更新 / 域上下文 / 调试工具 / 网易云 / B 站 /
页面渲染 / 会话令牌 / 概览快照），这里把它们重新聚合到包命名空间，并保留被各
路由模块依赖的领域聚合符号（如 ``cfg``、``Statistics``、``HttpClientError``
等）。标准库 / ``typing`` / ``fastapi`` 等通用依赖不再经此转发，由各消费方直接导入。
"""
# pyright: reportMissingModuleSource=false

from __future__ import annotations

from aiohttp import ClientError as HttpClientError

import interfaces.web.web_player_config as cfg
from infrastructure.config.logger import get_logger
from infrastructure.oopz.name_resolver import get_resolver
from infrastructure.redis.client import get_redis_client
from infrastructure.redis.keys import (
    CURRENT as KEY_CURRENT,
)
from infrastructure.redis.keys import (
    PLAY_STATE as KEY_PLAY_STATE,
)
from infrastructure.redis.keys import (
    QUEUE as KEY_QUEUE,
)
from infrastructure.redis.keys import (
    area_key as _area_key,
)
from infrastructure.runtime.cache import TtlCache
from infrastructure.storage.database import (
    DB_PATH,
    SongCache,
    Statistics,
    db_connection,
)
from interfaces.web.web_link_token import (
    clear_token,
    ensure_token,
    get_active_area,
    get_token,
)

from ._area import (
    _invalidate_members_cache,
    _members_resp_cache,
    _music_area_context,
    _playback_area_unavailable_payload,
    _require_music_area,
    _resolve_area,
    _resolve_area_async,
    _resolved_area_cache,
)
from ._bilibili import (
    _BILIBILI_QR_GENERATE_PATH,
    _BILIBILI_QR_POLL_PATH,
    _bilibili_account_status,
    _bilibili_api_get,
    _bilibili_cookie_from_poll,
    _bilibili_login_message,
    _bilibili_qr_code,
    _bilibili_response_data,
    _make_qr_data_uri,
)
from ._debug import (
    _cookie_debug_summary,
    _debug_profile_text,
    _mask_debug_token,
)
from ._netease import (
    _cookie_from_response,
    _netease_account_status,
    _netease_api_get,
    _netease_login_message,
    _netease_qr_code,
    _netease_response_data,
    _netease_timestamp_params,
    _normalize_netease_base_url,
)
from ._oopz import (
    _oopz_login_lock,
    _refresh_oopz_runtime,
)
from ._pages import (
    _render_admin_page,
)
from ._requests import read_json_body
from ._runtime import (
    _add_song_to_queue,
    _admin_enabled,
    _execute_control_action,
    _execute_queue_action,
    _get_netease,
    _get_plugin_runtime,
    _get_redis,
    _get_sender,
    _get_started_at,
    _require_sender,
    _set_liked_ids_cache,
    require_sender,
)
from ._session import _clear_admin_session_token, _set_admin_session_token
from ._snapshots import (
    _current_song_snapshot,
    _overview_payload,
    _queue_snapshot,
    _tail_file,
    _top_song_leader_plays,
    _top_songs_from_play_history,
)

logger = get_logger("WebPlayerAdmin")

# 共享包的公共面保持显式，新增依赖时由评审决定是否对路由层公开。
__all__ = [
    "DB_PATH",
    "KEY_CURRENT",
    "KEY_PLAY_STATE",
    "KEY_QUEUE",
    "_BILIBILI_QR_GENERATE_PATH",
    "_BILIBILI_QR_POLL_PATH",
    "HttpClientError",
    "SongCache",
    "Statistics",
    "TtlCache",
    "_add_song_to_queue",
    "_admin_enabled",
    "_area_key",
    "_bilibili_account_status",
    "_bilibili_api_get",
    "_bilibili_cookie_from_poll",
    "_bilibili_login_message",
    "_bilibili_qr_code",
    "_bilibili_response_data",
    "_clear_admin_session_token",
    "_cookie_debug_summary",
    "_cookie_from_response",
    "_current_song_snapshot",
    "_debug_profile_text",
    "_execute_control_action",
    "_execute_queue_action",
    "_get_netease",
    "_get_plugin_runtime",
    "_get_redis",
    "_get_sender",
    "_get_started_at",
    "_invalidate_members_cache",
    "_make_qr_data_uri",
    "_mask_debug_token",
    "_members_resp_cache",
    "_music_area_context",
    "_netease_account_status",
    "_netease_api_get",
    "_netease_login_message",
    "_netease_qr_code",
    "_netease_response_data",
    "_netease_timestamp_params",
    "_normalize_netease_base_url",
    "_oopz_login_lock",
    "_overview_payload",
    "_playback_area_unavailable_payload",
    "_queue_snapshot",
    "_refresh_oopz_runtime",
    "_render_admin_page",
    "_require_music_area",
    "_require_sender",
    "_resolve_area",
    "_resolve_area_async",
    "_resolved_area_cache",
    "_set_admin_session_token",
    "_set_liked_ids_cache",
    "_tail_file",
    "_top_song_leader_plays",
    "_top_songs_from_play_history",
    "cfg",
    "clear_token",
    "db_connection",
    "ensure_token",
    "get_active_area",
    "get_logger",
    "get_redis_client",
    "get_resolver",
    "get_token",
    "logger",
    "read_json_body",
    "require_sender",
]
