import asyncio
import inspect
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from oopz_sdk.exceptions import OopzApiError, OopzRateLimitError
from oopz_sdk.exceptions.auth import AUTH_FAILURE_STATUS_CODES
from oopz_sdk.models import AreaOperateLogEntry

from core.constants import build_mention
from core.logger import get_logger
from core.settings import OOPZ_CONFIG
from oopz.area_events import parse_member_event as _parse_member_event
from oopz.sender_gateway import SenderGateway

logger = get_logger("AreaJoinNotifier")


EVENT_SOURCE_OPERATE_LOGS = "operate_logs"
EVENT_SOURCE_MEMBER_SNAPSHOT = "member_snapshot"
EVENT_SOURCE_CHOICES = (EVENT_SOURCE_OPERATE_LOGS, EVENT_SOURCE_MEMBER_SNAPSHOT)
OPERATE_LOG_MEMBER_OP_TYPES = ["AREA_SUBSCRIBE", "AREA_UNSUBSCRIBE"]
# 401 单次不足以判定无权限：连续这么多轮都失败才切换到成员快照。
# 轮询间隔约 5s，5 轮 ≈ 半分钟，足以跨过一次凭据续期或网络抖动。
OPERATE_LOG_AUTH_FAILURE_LIMIT = 5
# 因无权限或连续鉴权失败切到成员快照后，每隔该时长重新探测一次管理日志是否已恢复授权。
OPERATE_LOG_REPROBE_SECONDS = 300.0
OPERATE_LOG_PERMISSION_DENIED_KEYWORDS = (
    "暂无进行此操作的权限",
    "没有权限",
    "无权限",
    "权限不足",
    "permission",
    "forbidden",
)
_JOIN_CONTENT = "\u52a0\u5165\u57df"
_LEAVE_CONTENT = "\u9000\u51fa\u57df"


@dataclass(frozen=True)
class AreaMemberChange:
    action: str
    area: str
    uid: str
    create_time: int
    content: str

    @property
    def key(self) -> tuple[int, str, str, str]:
        return (self.create_time, self.uid, self.action, self.content)


class AreaOperateLogCursor:
    """记录已消费的域管理日志，避免重复触发成员事件。"""

    def __init__(self, max_seen_per_area: int = 200):
        self.max_seen_per_area = max(20, int(max_seen_per_area))
        self._initialized: set[str] = set()
        self._seen: dict[str, set[tuple[int, str, str, str]]] = {}
        self._order: dict[str, list[tuple[int, str, str, str]]] = {}

    def consume(self, area: str, changes: list[AreaMemberChange]) -> list[AreaMemberChange]:
        area = str(area or "").strip()
        ordered = sorted(changes, key=lambda c: (c.create_time, c.uid, c.action))
        if not area:
            return []
        if area not in self._initialized:
            for change in ordered:
                self._mark_seen(area, change.key)
            self._initialized.add(area)
            logger.info("域成员管理日志检测已就绪 area=%s，已跳过 %d 条历史记录", area, len(ordered))
            return []

        fresh: list[AreaMemberChange] = []
        seen = self._seen.setdefault(area, set())
        for change in ordered:
            if change.key in seen:
                continue
            fresh.append(change)
            self._mark_seen(area, change.key)
        return fresh

    def _mark_seen(self, area: str, key: tuple[int, str, str, str]) -> None:
        seen = self._seen.setdefault(area, set())
        order = self._order.setdefault(area, [])
        if key in seen:
            return
        seen.add(key)
        order.append(key)
        while len(order) > self.max_seen_per_area:
            old = order.pop(0)
            seen.discard(old)


_UID_LIKE = re.compile(
    r"^[0-9a-fA-F]{8}([0-9a-fA-F]*|[\.…]+)$|^[0-9a-fA-F]{1,12}[\.…]+$"
)


def _looks_like_uid(name: str) -> bool:
    if not name or len(name) > 32:
        return False
    s = name.strip()
    if not s:
        return False
    return bool(_UID_LIKE.match(s))


async def _resolve_display_name(
    sender: SenderGateway,
    uid: str,
    cached: str | None = None,
) -> str:
    from oopz.name_resolver import get_resolver

    resolver = get_resolver()
    try:
        names = await resolver.ensure_users([uid])
        name = names.get(uid)
        if name and not _looks_like_uid(name):
            return name
    except Exception:
        logger.debug("获取通知用户名称失败 uid=%s", uid, exc_info=True)
    return cached or resolver.user(uid)



_area_channel_cache: dict = {"area": "", "channel": "", "ts": 0.0}
_AREA_CHANNEL_CACHE_TTL = 300.0  # 5 分钟
def _read_area_channel_cache(now: float) -> tuple[str, str] | None:
    if _area_channel_cache["area"] and _area_channel_cache["channel"] \
            and now - _area_channel_cache["ts"] < _AREA_CHANNEL_CACHE_TTL:
        return _area_channel_cache["area"], _area_channel_cache["channel"]
    return None


def _store_area_channel_cache(area: str, channel: str, ts: float) -> None:
    _area_channel_cache.update(area=area, channel=channel, ts=ts)


def clear_area_channel_cache() -> None:
    """清理默认域/频道缓存，确保后台改完默认域后立即使用新配置。"""
    _area_channel_cache.update(area="", channel="", ts=0.0)


def _is_text_channel(channel_type: str) -> bool:
    """仅将显式文字频道（TEXT）视作自动通知目标，避免未来新增频道类型被误选。"""
    return channel_type.strip().upper() == "TEXT"


async def _get_default_area_channel(
    sender: SenderGateway,
    quiet: bool = False,
) -> tuple[str, str]:
    """获取默认域 ID 和文字频道 ID（与 WS 通知逻辑一致）。quiet=True 时不打域/频道列表日志。"""
    default_area = (OOPZ_CONFIG.get("default_area") or "").strip()
    default_channel = (OOPZ_CONFIG.get("default_channel") or "").strip()
    if default_area and default_channel:
        return default_area, default_channel

    now = time.time()
    cached = _read_area_channel_cache(now)
    if cached is not None and (not default_area or cached[0] == default_area):
        return cached

    if not default_area:
        areas = await sender.bot.areas.get_joined_areas()
        if areas:
            default_area = areas[0].area_id.strip()
    if default_area:
        for group in await sender.bot.areas.get_area_channels(default_area):
            for ch in group.channels:
                if _is_text_channel(ch.channel_type):
                    default_channel = ch.channel_id.strip()
                    if default_channel:
                        _store_area_channel_cache(default_area, default_channel, now)
                        return default_area, default_channel
    if default_area and default_channel:
        _store_area_channel_cache(default_area, default_channel, now)
    return default_area, default_channel


async def _resolve_area_channel(sender: SenderGateway, area: str) -> str:
    """只在目标域内解析文字频道，禁止回退到其他域的频道。"""
    from core.area_config import get_area_registry

    registry = get_area_registry()
    channel = registry.get(area).default_channel
    if not channel and area == registry.global_default_area:
        channel = registry.global_default_channel
    if channel:
        return channel
    for group in await sender.bot.areas.get_area_channels(area):
        for item in group.channels:
            if _is_text_channel(item.channel_type):
                channel = item.channel_id.strip()
                if channel:
                    return channel
    return ""


def _next_poll_interval(base_interval: int, current_interval: int, rate_limited: int) -> int:
    """根据是否被限流，计算下一次轮询间隔。"""
    base = max(5, int(base_interval))
    current = max(base, int(current_interval))
    if not rate_limited:
        return base
    return max(min(max(current * 2, base), 60), rate_limited)


async def fetch_member_uid_snapshot(
    sender: SenderGateway,
    area: str,
    member_fetch_max: int = 5000,
) -> tuple[set[str] | None, int, bool]:
    """分页拉取域成员快照。

    返回 ``(uids, rate_limited, truncated)``：
    - uids 为 None 表示本次拉取失败（rate_limited 为限流重试秒数，0 表示未限流）；
    - truncated=True 表示成员数超过 member_fetch_max、快照不完整，
      调用方必须跳过本轮对比，否则窗口外成员会被误判为加入/退出。
    """
    page_size = 100
    uids: set[str] = set()
    start = 0
    while start < member_fetch_max:
        end = min(start + page_size, member_fetch_max)
        try:
            page = await sender.bot.areas.get_area_members(
                area=area, offset_start=start, offset_end=end - 1, force=True,
            )
        except OopzRateLimitError as exc:
            return None, max(1, exc.retry_after), False
        except Exception as exc:
            logger.warning("成员快照查询失败 area=%s: %s", area, exc)
            return None, 0, False
        members = page.members
        uids.update(member.uid for member in members if member.uid)
        if len(members) < end - start:
            return uids, 0, False
        total = page.total_count
        if total and len(uids) >= total:
            return uids, 0, False
        start += page_size
    return uids, 0, True


def parse_area_operate_log_changes(area: str, logs: list[AreaOperateLogEntry]) -> list[AreaMemberChange]:
    """从 SDK 日志模型中筛选成员加入/退出事件。"""
    changes: list[AreaMemberChange] = []
    for item in logs:
        uid = item.operator_uid.strip()
        content = item.content.strip()
        if not uid or not content:
            continue
        if content == _JOIN_CONTENT:
            action = "join"
        elif content == _LEAVE_CONTENT:
            action = "leave"
        else:
            continue
        changes.append(
            AreaMemberChange(
                action=action,
                area=area,
                uid=uid,
                create_time=item.create_time,
                content=content,
            )
        )
    return changes


def is_operate_log_permission_denied(error: Exception | str) -> bool:
    """判断域管理日志接口失败是否由权限不足导致。"""
    text = str(error or "").strip()
    lower_text = text.lower()
    return any(keyword in text or keyword in lower_text for keyword in OPERATE_LOG_PERMISSION_DENIED_KEYWORDS)


def is_operate_log_auth_failure(error: Exception | str) -> bool:
    """判断失败是否为鉴权类（401/428）。

    平台对「本账号读不了该域的管理日志」也回 401，与凭据失效同码，单次响应
    无法区分，因此调用方需要按连续次数判定，不能一次就永久停掉该域。
    """
    if isinstance(error, OopzApiError) and error.status_code in AUTH_FAILURE_STATUS_CODES:
        return True
    text = str(error or "")
    lower_text = text.lower()
    if "authentication failed" in lower_text or "unauthorized" in lower_text:
        return True
    return any(f"HTTP {code}" in text for code in AUTH_FAILURE_STATUS_CODES)


async def fetch_operate_log_changes(
    sender: SenderGateway,
    area: str,
) -> tuple[list[AreaMemberChange] | None, int, Exception | str]:
    """在轮询边界处理 SDK 异常，保留限流等待时间与权限错误类型。"""
    try:
        logs = await sender.bot.areas.get_area_operate_logs(
            area=area, offset=0, op_types=OPERATE_LOG_MEMBER_OP_TYPES,
        )
    except OopzRateLimitError as exc:
        return None, max(1, exc.retry_after), exc
    except Exception as exc:
        return None, 0, exc
    return parse_area_operate_log_changes(area, logs), 0, ""


def _build_member_mention(uid: str) -> tuple[str, list]:
    """构造 Oopz 的 @ 用户正文片段和 mentionList。"""
    uid = (uid or "").strip()
    if not uid:
        return "", []
    return (
        f" {build_mention(uid)}",
        [{
            "person": uid,
            "isBot": False,
            "botType": "",
            "offset": -1,
        }],
    )


async def _resolve_role_id(
    sender: SenderGateway,
    uid: str,
    area: str,
    auto_role_id: str,
    auto_role_name: str,
) -> int | None:
    """将配置中的 role_id / role_name 解析为数字 role_id。"""
    if auto_role_id:
        try:
            return int(auto_role_id)
        except (ValueError, TypeError):
            logger.warning("auto_assign_role_id 非法: %s", auto_role_id)
            return None
    if not auto_role_name:
        return None
    try:
        roles = await sender.bot.areas.get_area_can_give_list(area, uid)
        for r in roles:
            if r.name.strip() == auto_role_name.strip():
                return r.role_id or None
    except Exception as e:
        logger.warning("按名称查找身份组失败 (name=%s): %s", auto_role_name, e)
    return None


async def _try_assign_role(
    sender: SenderGateway,
    uid: str,
    area: str,
    auto_role_id: str,
    auto_role_name: str,
) -> None:
    """为新成员自动分配身份组，失败仅记录日志。"""
    if not auto_role_id and not auto_role_name:
        return
    role_id = await _resolve_role_id(sender, uid, area, auto_role_id, auto_role_name)
    if role_id is None:
        logger.warning("新人身份组分配跳过: 未能解析 role_id (id=%s, name=%s)", auto_role_id, auto_role_name)
        return
    try:
        result = await sender.edit_user_role(uid, role_id, add=True, area=area)
        if not result.ok:
            logger.warning("新人身份组分配失败 uid=%s role=%s: %s", uid, role_id, result.message)
        else:
            logger.info("新人身份组分配成功 uid=%s role=%s", uid, role_id)
    except Exception as e:
        logger.warning("新人身份组分配异常 uid=%s role=%s: %s", uid, role_id, e)


async def _wait_or_stop(stop_event: asyncio.Event, delay: float) -> bool:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=max(0.0, delay))
    except asyncio.TimeoutError:
        return False
    return True


def _resolve_live_bot_uid(sender: SenderGateway | None, fallback: str = "") -> str:
    bot = getattr(sender, "bot", None)
    bot_config = getattr(bot, "config", None)
    uid = getattr(bot_config, "person_uid", None)
    if isinstance(uid, str):
        return uid.strip()
    return fallback.strip() or str(OOPZ_CONFIG.get("person_uid") or "").strip()


class _RecentMemberEventDeduper:
    """WS 与轮询双通道的短期去重表，避免同一成员进退域重复播报。"""

    def __init__(self, ttl_seconds: float = 60.0, max_entries: int = 512) -> None:
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._seen: dict[tuple[str, str, str], tuple[float, set[str]]] = {}

    def claim(self, action: str, area_id: str, uid: str, source: str = "poll") -> bool:
        now = time.monotonic()
        key = (action, area_id, uid)
        if len(self._seen) >= self._max_entries:
            expired = [k for k, (ts, _) in self._seen.items() if now - ts > self._ttl]
            for k in expired:
                self._seen.pop(k, None)
            while len(self._seen) >= self._max_entries:
                self._seen.pop(next(iter(self._seen)))
        last = self._seen.get(key)
        if last is not None and now - last[0] <= self._ttl:
            # 同一来源在一次退出后可以再次报加入，另一来源迟到的同一批事件只记一次。
            opposite = "leave" if action == "join" else "join"
            other = self._seen.get((opposite, area_id, uid))
            if not other or other[0] <= last[0] or source not in last[1]:
                last[1].add(source)
                return False
        self._seen[key] = (now, {source})
        return True


async def _run_join_poll_loop(
    sender: SenderGateway,
    message_template_join: str,
    interval_seconds: int,
    bot_uid: str,
    auto_role_id: str = "",
    auto_role_name: str = "",
    message_template_leave: str = "",
    on_member_change: Callable[..., Awaitable[None] | None] | None = None,
    member_fetch_max: int = 5000,
    event_source: str = EVENT_SOURCE_OPERATE_LOGS,
    stop_event: asyncio.Event | None = None,
    deduper: _RecentMemberEventDeduper | None = None,
) -> None:
    """异步轮询域成员事件，所有网络与等待均在应用事件循环内。"""
    from core.area_config import get_area_registry

    last_uids_map: dict[str, set[str]] = {}
    first_run_set: set[str] = set()
    truncated_warned: set[str] = set()
    operate_log_cursor = AreaOperateLogCursor()
    operate_log_retry_after: dict[str, float] = {}
    operate_log_auth_failures: dict[str, int] = {}
    source = event_source if event_source in EVENT_SOURCE_CHOICES else EVENT_SOURCE_OPERATE_LOGS
    stop_event = stop_event or asyncio.Event()
    base_interval = max(5 if source == EVENT_SOURCE_MEMBER_SNAPSHOT else 2, int(interval_seconds))
    current_interval = base_interval
    accepts_channel_arg = _callback_accepts_channel(on_member_change)

    async def handle_operate_log(area_id: str, channel: str, area_cfg, *, reprobe: bool = False) -> int:
        changes, rate_limited, error = await fetch_operate_log_changes(sender, area_id)
        if changes is None:
            if is_operate_log_permission_denied(error):
                operate_log_retry_after[area_id] = time.monotonic() + OPERATE_LOG_REPROBE_SECONDS
                operate_log_auth_failures.pop(area_id, None)
                if not reprobe:
                    logger.warning("域管理日志无权限，切换成员快照检测 area=%s: %s", area_id[:8], error)
                return await handle_snapshot(area_id, channel, area_cfg)
            if is_operate_log_auth_failure(error):
                if reprobe:
                    operate_log_retry_after[area_id] = time.monotonic() + OPERATE_LOG_REPROBE_SECONDS
                    return await handle_snapshot(area_id, channel, area_cfg)
                # 401 既可能是「本账号读不了该域的管理日志」，也可能是凭据真的失效。
                # 单次无从区分，连续多轮失败才切换成员快照。
                streak = operate_log_auth_failures.get(area_id, 0) + 1
                operate_log_auth_failures[area_id] = streak
                if streak >= OPERATE_LOG_AUTH_FAILURE_LIMIT:
                    operate_log_retry_after[area_id] = time.monotonic() + OPERATE_LOG_REPROBE_SECONDS
                    operate_log_auth_failures.pop(area_id, None)
                    logger.warning(
                        "域管理日志连续 %d 轮鉴权失败，切换成员快照检测 area=%s: %s",
                        streak,
                        area_id[:8],
                        error,
                    )
                    return await handle_snapshot(area_id, channel, area_cfg)
                else:
                    logger.warning(
                        "域管理日志鉴权失败（第 %d/%d 轮），暂时跳过 area=%s: %s",
                        streak,
                        OPERATE_LOG_AUTH_FAILURE_LIMIT,
                        area_id[:8],
                        error,
                    )
                return False
            logger.warning("域管理日志轮询失败，跳过本轮 area=%s: %s", area_id[:8], error)
            if reprobe:
                operate_log_retry_after[area_id] = time.monotonic() + OPERATE_LOG_REPROBE_SECONDS
                return max(rate_limited, await handle_snapshot(area_id, channel, area_cfg))
            return rate_limited
        operate_log_auth_failures.pop(area_id, None)
        if area_id in operate_log_retry_after:
            operate_log_retry_after.pop(area_id, None)
            truncated_warned.discard(area_id)
            logger.info("域管理日志权限已恢复，切回管理日志检测 area=%s", area_id[:8])
        current_bot_uid = _resolve_live_bot_uid(sender, bot_uid)
        for change in operate_log_cursor.consume(area_id, changes):
            if not change.uid or change.uid == current_bot_uid:
                continue
            if change.action in {"join", "leave"}:
                await _handle_member_event(
                    sender,
                    change.action,
                    area_id,
                    channel,
                    change.uid,
                    area_cfg,
                    message_template_join=message_template_join,
                    message_template_leave=message_template_leave,
                    auto_role_id=auto_role_id,
                    auto_role_name=auto_role_name,
                    on_member_change=on_member_change,
                    accepts_channel_arg=accepts_channel_arg,
                    deduper=deduper,
                )
        return False

    async def handle_snapshot(area_id: str, channel: str, area_cfg) -> int:
        current_uids, rate_limited, truncated = await fetch_member_uid_snapshot(
            sender,
            area_id,
            member_fetch_max,
        )
        if current_uids is None:
            return rate_limited
        if truncated:
            if area_id not in truncated_warned:
                truncated_warned.add(area_id)
                logger.warning(
                    "域 %s 成员数量超过 member_fetch_max=%d，暂停该域快照检测",
                    area_id[:8],
                    member_fetch_max,
                )
            return False
        if area_id not in first_run_set:
            last_uids_map[area_id] = current_uids
            first_run_set.add(area_id)
            logger.info("域成员快照检测已就绪 area=%s，现有成员 %d 人", area_id, len(current_uids))
            return False
        previous = last_uids_map.get(area_id, set())
        last_uids_map[area_id] = current_uids
        current_bot_uid = _resolve_live_bot_uid(sender, bot_uid)
        for uid in current_uids - previous:
            if uid and uid != current_bot_uid:
                await _handle_member_event(
                    sender,
                    "join",
                    area_id,
                    channel,
                    uid,
                    area_cfg,
                    message_template_join=message_template_join,
                    message_template_leave=message_template_leave,
                    auto_role_id=auto_role_id,
                    auto_role_name=auto_role_name,
                    on_member_change=on_member_change,
                    accepts_channel_arg=accepts_channel_arg,
                    deduper=deduper,
                )
        for uid in previous - current_uids:
            if uid and uid != current_bot_uid:
                await _handle_member_event(
                    sender,
                    "leave",
                    area_id,
                    channel,
                    uid,
                    area_cfg,
                    message_template_join=message_template_join,
                    message_template_leave=message_template_leave,
                    on_member_change=on_member_change,
                    accepts_channel_arg=accepts_channel_arg,
                    deduper=deduper,
                )
        return False

    async def poll_areas() -> list[str]:
        configured = get_area_registry().get_all_area_ids()
        if configured:
            return configured
        area, _channel = await _get_default_area_channel(sender, quiet=True)
        return [area] if area else []

    while not stop_event.is_set():
        try:
            areas = await poll_areas()
            if not areas:
                logger.warning("域成员加入轮询: 未获取到任何域，请配置 AREA_CONFIGS 或 default_area")
                await _wait_or_stop(stop_event, current_interval)
                continue
            registry = get_area_registry()
            any_rate_limited = 0
            for area in areas:
                if stop_event.is_set():
                    return
                area_id = area
                if not area_id:
                    continue
                try:
                    channel = await _resolve_area_channel(sender, area_id)
                except Exception as exc:
                    logger.warning("域成员通知频道查询失败 area=%s: %s", area_id, exc)
                    continue
                area_cfg = registry.get(area_id)
                if source == EVENT_SOURCE_MEMBER_SNAPSHOT:
                    rate_limited = await handle_snapshot(area_id, channel, area_cfg)
                elif area_id in operate_log_retry_after:
                    if time.monotonic() >= operate_log_retry_after[area_id]:
                        rate_limited = await handle_operate_log(area_id, channel, area_cfg, reprobe=True)
                    else:
                        rate_limited = await handle_snapshot(area_id, channel, area_cfg)
                else:
                    rate_limited = await handle_operate_log(area_id, channel, area_cfg)
                any_rate_limited = max(any_rate_limited, rate_limited)
            if any_rate_limited:
                current_interval = _next_poll_interval(base_interval, current_interval, any_rate_limited)
            elif current_interval != base_interval:
                current_interval = base_interval
                logger.info("域成员加入轮询: 成员接口已恢复，轮询间隔恢复为 %ss", current_interval)
            await _wait_or_stop(stop_event, current_interval)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("域成员加入轮询异常: %s", exc)
            await _wait_or_stop(stop_event, current_interval)


@dataclass(frozen=True, slots=True)
class AreaJoinNotifySpec:
    """域成员加入/退出通知的规范化运行配置快照。"""

    message_template_join: str
    message_template_leave: str
    poll_interval_seconds: int
    auto_assign_role_id: str
    auto_assign_role_name: str
    member_fetch_max: int
    event_source: str


def read_area_join_notify_spec(
    *,
    message_template_join: str = "欢迎 {name} 加入域~",
    message_template_leave: str = "{name} 已退出域",
) -> AreaJoinNotifySpec | None:
    """从当前 settings 读取并规范化域成员通知配置；未启用返回 None。"""
    try:
        import core.settings as _config

        config = getattr(_config, "AREA_JOIN_NOTIFY", None)
    except Exception:
        config = None

    if not config or not config.get("enabled", False):
        return None

    msg_join = str(config.get("message_template", message_template_join) or message_template_join)
    if "{name}" not in msg_join and "{uid}" not in msg_join:
        msg_join = "欢迎 {name} 加入域~"
    # 显式留空（"" 或 None）= 不在频道发退出提示，但 OneBot group_decrease 仍会推送。
    raw_leave = config.get("message_template_leave", message_template_leave)
    if raw_leave is None or (isinstance(raw_leave, str) and not raw_leave.strip()):
        msg_leave = ""
    else:
        msg_leave = str(raw_leave)

    try:
        poll_interval = max(2, int(config.get("poll_interval_seconds", 10)))
    except (TypeError, ValueError):
        poll_interval = 10
    auto_role_id = str(config.get("auto_assign_role_id") or "").strip()
    auto_role_name = str(config.get("auto_assign_role_name") or "").strip()
    try:
        member_fetch_max = max(200, int(config.get("member_fetch_max", 5000)))
    except (TypeError, ValueError):
        member_fetch_max = 5000
    event_source = str(config.get("event_source") or EVENT_SOURCE_OPERATE_LOGS).strip()
    if event_source not in EVENT_SOURCE_CHOICES:
        logger.warning(
            "AREA_JOIN_NOTIFY.event_source=%s 无效，使用 %s",
            event_source,
            EVENT_SOURCE_OPERATE_LOGS,
        )
        event_source = EVENT_SOURCE_OPERATE_LOGS

    return AreaJoinNotifySpec(
        message_template_join=msg_join,
        message_template_leave=msg_leave,
        poll_interval_seconds=poll_interval,
        auto_assign_role_id=auto_role_id,
        auto_assign_role_name=auto_role_name,
        member_fetch_max=member_fetch_max,
        event_source=event_source,
    )


def _active_onebot_v11_adapters(sender: SenderGateway | None) -> list:
    bot = getattr(sender, "bot", None)
    raw_adapters = getattr(bot, "adapters", None)
    if not isinstance(raw_adapters, (list, tuple)):
        return []
    return [
        adapter
        for adapter in raw_adapters
        if getattr(adapter, "protocol", None) == "onebot.v11"
    ]


async def _publish_onebot_v11_payload(adapter, payload: dict) -> None:
    """将已构造的 OneBot v11 事件写入适配器队列并分发给全部事件接收器。

    说明：oopz_sdk 0.17.0 的 OneBotV11Adapter.emit_event 仅转换消息/撤回/好友请求，
    尚未提供公开的通用原始事件发布方法（如 emit_payload）。若未来 SDK 新增公开方法则优先使用。
    """
    public_emit = getattr(adapter, "emit_payload", None)
    if callable(public_emit):
        result = public_emit(payload)
        if inspect.isawaitable(result):
            await result
        return

    queue = getattr(adapter, "_event_queue", None)
    if queue is not None and hasattr(queue, "append"):
        queue.append(payload)

    sinks = getattr(adapter, "_event_sinks", None)
    if not isinstance(sinks, (list, tuple)):
        return
    for sink in list(sinks):
        try:
            result = sink(payload)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("推送 OneBot v11 成员变更事件到接收器失败")


def make_onebot_member_change_callback(
    sender: SenderGateway,
) -> Callable[..., Awaitable[None]]:
    """构造轮询成员变更 → OneBot v11 群成员增减事件转发回调。"""

    async def on_member_change(
        action: str,
        area_id: str,
        uid: str,
        channel: str = "",
    ) -> None:
        normalized_action = str(action or "").strip().lower()
        normalized_area = str(area_id or "").strip()
        normalized_uid = str(uid or "").strip()
        if normalized_action not in {"join", "leave"} or not normalized_area or not normalized_uid:
            return

        adapters = _active_onebot_v11_adapters(sender)
        if not adapters:
            return

        from oopz_sdk.adapters.onebot.v11.types import (
            make_group_source,
            make_self_source,
            make_user_source,
        )

        resolved_channel = str(channel or "").strip()
        if not resolved_channel:
            try:
                resolved_channel = await _resolve_area_channel(sender, normalized_area)
            except Exception as exc:
                logger.debug("OneBot 成员变更解析域频道失败 area=%s: %s", normalized_area[:8], exc)
                resolved_channel = ""

        group_source = make_group_source(area=normalized_area, channel=resolved_channel or normalized_area)
        user_source = make_user_source(normalized_uid)
        notice_type = "group_increase" if normalized_action == "join" else "group_decrease"
        sub_type = "approve" if normalized_action == "join" else "leave"
        now = int(time.time())

        for adapter in adapters:
            ids = getattr(adapter, "ids", None)
            if ids is None:
                continue
            self_ob_id = getattr(adapter, "self_id", None)
            if not isinstance(self_ob_id, int):
                self_uid = str(getattr(adapter, "self_oopz_id", "") or _resolve_live_bot_uid(sender))
                self_ob_id = ids.createId(make_self_source(self_uid)).number
            group_ob_id = ids.createId(group_source).number
            user_ob_id = ids.createId(user_source).number
            payload = {
                "time": now,
                "self_id": self_ob_id,
                "post_type": "notice",
                "notice_type": notice_type,
                "sub_type": sub_type,
                "group_id": group_ob_id,
                "user_id": user_ob_id,
                "operator_id": user_ob_id,
                "extra": {
                    "oopz_area_id": normalized_area,
                    "oopz_channel_id": resolved_channel,
                    "oopz_user_id": normalized_uid,
                },
            }
            await _publish_onebot_v11_payload(adapter, payload)

    return on_member_change


class AreaJoinNotifier:
    """同时承载 WebSocket 回调和可取消的异步成员轮询任务。"""

    def __init__(
        self,
        callback,
        poll_args: tuple,
        poll_kwargs: dict,
        *,
        config_spec: AreaJoinNotifySpec | None = None,
    ):
        self._callback = callback
        self._poll_args = poll_args
        self._poll_kwargs = poll_kwargs
        self._config_spec = config_spec
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def config_spec(self) -> AreaJoinNotifySpec | None:
        return self._config_spec

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def __call__(self, event: int, data: dict) -> None:
        await self._callback(event, data)

    def start(self, supervisor=None) -> None:
        if self._task is not None and not self._task.done():
            return
        coroutine = _run_join_poll_loop(
            *self._poll_args,
            **self._poll_kwargs,
            stop_event=self._stop_event,
        )
        self._task = (
            supervisor.create(coroutine, name="area-join-poll")
            if supervisor is not None
            else asyncio.create_task(coroutine, name="area-join-poll")
        )

    async def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        try:
            await asyncio.wait_for(task, timeout=max(0.0, timeout))
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            logger.warning("服务停止超时: AreaJoinPoll，任务已取消")
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except Exception as exc:
            logger.debug("AreaJoinPoll 停止时回收后台异常: %s", exc)


def _render_member_template(template: str, *, name: str, uid: str) -> str:
    """安全替换成员模板中的 ``{name}`` / ``{uid}`` 占位符，不因其余花括号抛错。"""
    return str(template).replace("{name}", str(name)).replace("{uid}", str(uid))


def _callback_accepts_channel(
    on_member_change: Callable[..., Awaitable[None] | None] | None,
) -> bool:
    if on_member_change is None:
        return False
    try:
        params = list(inspect.signature(on_member_change).parameters.values())
        positional_count = sum(
            1
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
        return positional_count >= 4 or any(p.name == "channel" for p in params)
    except (TypeError, ValueError):
        return False


async def _handle_member_event(
    sender: SenderGateway,
    action: str,
    area_id: str,
    channel: str,
    uid: str,
    area_cfg,
    *,
    message_template_join: str = "",
    message_template_leave: str = "",
    auto_role_id: str = "",
    auto_role_name: str = "",
    on_member_change: Callable[..., Awaitable[None] | None] | None = None,
    accepts_channel_arg: bool = False,
    deduper: _RecentMemberEventDeduper | None = None,
    source: str = "poll",
) -> None:
    if deduper is not None and not deduper.claim(action, area_id, uid, source):
        return

    async def notify() -> None:
        if on_member_change is None:
            return
        try:
            result = (
                on_member_change(action, area_id, uid, channel)
                if accepts_channel_arg
                else on_member_change(action, area_id, uid)
            )
            if inspect.isawaitable(result):
                await result
        except Exception as exc:
            logger.warning(
                "成员变更回调失败 action=%s area=%s uid=%s: %s",
                action,
                area_id[:8],
                uid[:8],
                exc,
            )

    if action == "join":
        area_role_id = (area_cfg.auto_assign_role_id or "").strip()
        area_role_name = (area_cfg.auto_assign_role_name or "").strip()
        effective_role_id, effective_role_name = (
            (area_role_id, area_role_name)
            if (area_role_id or area_role_name)
            else (auto_role_id, auto_role_name)
        )
        await _try_assign_role(
            sender,
            uid,
            area_id,
            effective_role_id,
            effective_role_name,
        )
        await notify()
        if not channel:
            logger.warning("域成员欢迎跳过: 域 %s 未获取到文字频道 uid=%s", area_id[:8], uid[:8])
            return
        try:
            name = await _resolve_display_name(sender, uid)
            join_msg = area_cfg.welcome_message or message_template_join
            mention_text, mention_list = _build_member_mention(uid)
            await sender.send_message(
                f"{mention_text}\n{_render_member_template(join_msg, name=name, uid=uid)}",
                area=area_id,
                channel=channel,
                auto_recall=False,
                mentionList=mention_list,
            )
        except Exception as exc:
            logger.warning("域成员欢迎发送失败 area=%s uid=%s: %s", area_id[:8], uid[:8], exc)
        return

    try:
        leave_msg = area_cfg.leave_message or message_template_leave
        if leave_msg and channel:
            name = await _resolve_display_name(sender, uid)
            await sender.send_message(
                _render_member_template(leave_msg, name=name, uid=uid),
                area=area_id,
                channel=channel,
                auto_recall=False,
            )
            logger.info("域成员退出通知已发送 area=%s channel=%s uid=%s", area_id, channel, uid)
    except Exception as exc:
        logger.warning("域成员退出通知发送失败 area=%s uid=%s: %s", area_id[:8], uid[:8], exc)
    await notify()


def make_ws_handler(
    sender: SenderGateway,
    message_template_join: str,
    message_template_leave: str,
    *,
    auto_role_id: str = "",
    auto_role_name: str = "",
    on_member_change: Callable[..., Awaitable[None] | None] | None = None,
    deduper: _RecentMemberEventDeduper | None = None,
):
    from core.area_config import get_area_registry

    accepts_channel_arg = _callback_accepts_channel(on_member_change)

    async def on_other_event(event: int, data: dict) -> None:
        parsed = _parse_member_event(event, data)
        if not parsed:
            return
        action, area, uid = parsed
        if uid == _resolve_live_bot_uid(sender):
            return
        registry = get_area_registry()
        configured = registry.get_all_area_ids()
        if configured and area not in configured:
            return
        channel = await _resolve_area_channel(sender, area)
        area_cfg = registry.get(area)
        await _handle_member_event(
            sender,
            action,
            area,
            channel,
            uid,
            area_cfg,
            message_template_join=message_template_join,
            message_template_leave=message_template_leave,
            auto_role_id=auto_role_id,
            auto_role_name=auto_role_name,
            on_member_change=on_member_change,
            accepts_channel_arg=accepts_channel_arg,
            deduper=deduper,
            source="ws",
        )

    return on_other_event


def start_area_join_notifier(
    sender: SenderGateway | None = None,
    message_template_join: str = "欢迎 {name} 加入域~",
    message_template_leave: str = "{name} 已退出域",
    on_member_change: Callable[..., Awaitable[None] | None] | None = None,
    supervisor=None,
) -> AreaJoinNotifier | None:
    spec = read_area_join_notify_spec(
        message_template_join=message_template_join,
        message_template_leave=message_template_leave,
    )
    if spec is None:
        return None

    if sender is None:
        raise ValueError("启用域成员通知时必须注入 SenderGateway")
    s = sender
    bot_uid = _resolve_live_bot_uid(s)
    member_change_cb = (
        on_member_change
        if on_member_change is not None
        else make_onebot_member_change_callback(s)
    )
    if spec.auto_assign_role_id or spec.auto_assign_role_name:
        logger.info(
            "新人自动身份组已启用: id=%s, name=%s",
            spec.auto_assign_role_id or "(无)",
            spec.auto_assign_role_name or "(无)",
        )
    deduper = _RecentMemberEventDeduper()
    notifier = AreaJoinNotifier(
        make_ws_handler(
            s,
            spec.message_template_join,
            spec.message_template_leave,
            auto_role_id=spec.auto_assign_role_id,
            auto_role_name=spec.auto_assign_role_name,
            on_member_change=member_change_cb,
            deduper=deduper,
        ),
        (
            s,
            spec.message_template_join,
            spec.poll_interval_seconds,
            bot_uid,
            spec.auto_assign_role_id,
            spec.auto_assign_role_name,
            spec.message_template_leave,
            member_change_cb,
        ),
        {
            "member_fetch_max": spec.member_fetch_max,
            "event_source": spec.event_source,
            "deduper": deduper,
        },
        config_spec=spec,
    )
    notifier.start(supervisor)
    return notifier
