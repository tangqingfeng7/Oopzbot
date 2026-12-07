import asyncio
import time

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from oopz_sdk.models import AreaMemberInfo, UserInfo

from infrastructure.runtime.cache import blocks_response_cache as _blocks_resp_cache
from interfaces.web.admin.shared import (
    TtlCache,
    _get_plugin_runtime,
    _get_sender,
    _invalidate_members_cache,
    _members_resp_cache,
    _render_admin_page,
    _require_sender,
    _resolve_area_async,
    get_resolver,
    logger,
    read_json_body,
    require_sender,
)

router = APIRouter()


@router.get("/admin/members", response_class=HTMLResponse)
def admin_members_page():
    return _render_admin_page("members")


_AREAS_CACHE_TTL = 120.0
_AREA_META_CACHE_TTL = 120.0
_areas_cache = TtlCache(_AREAS_CACHE_TTL, maxsize=1)
# 按域分槽：单槽缓存在多域间来回切时会互相挤掉，导致每次切域都要回源。
_area_meta_cache = TtlCache(_AREA_META_CACHE_TTL)
_inflight_tasks: dict[str, asyncio.Task] = {}


async def _coalesce(key: str, factory):
    """合并同一缓存键的并发在途请求，避免同时重复打上游接口。"""
    existing = _inflight_tasks.get(key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)
    task = asyncio.create_task(factory())
    _inflight_tasks[key] = task
    try:
        return await asyncio.shield(task)
    finally:
        if _inflight_tasks.get(key) is task:
            _inflight_tasks.pop(key, None)


async def _joined_areas(sender) -> list[dict]:
    areas = _areas_cache.get("all")
    if areas is None:
        request_bot = sender.bot

        async def _fetch() -> list[dict]:
            result = [
                {"id": a.area_id, "name": a.name, "code": a.code, "avatar": a.avatar}
                for a in await request_bot.areas.get_joined_areas()
            ]
            if sender.bot is request_bot:
                _areas_cache.set("all", result)
            return result

        areas = await _coalesce(f"joined_areas:{id(request_bot)}", _fetch)
    return areas


async def _get_area_meta_cached(sender, area_id: str) -> dict:
    cached = _area_meta_cache.get(area_id)
    if cached is not None:
        return cached

    async def _fetch() -> dict:
        area_info = await sender.bot.areas.get_area_info(area_id)
        roles = [{
            "id": str(role.role_id), "name": role.name, "sort": role.sort, "type": role.type,
        } for role in area_info.role_list]
        roles.sort(key=lambda item: (-item["sort"], item["name"], item["id"]))
        resp = {
            "ok": True,
            "area": area_id,
            "home_page_channel_id": area_info.home_page_channel_id,
            "roles": roles,
        }
        _area_meta_cache.set(area_id, resp)
        return resp

    return await _coalesce(f"area_meta:{area_id}", _fetch)


@router.get("/admin/api/areas")
async def admin_areas_list():
    """返回 Bot 已加入的域列表,供前端域选择器使用。"""
    sender = _get_sender()
    if not sender:
        return JSONResponse({"ok": False, "error": "sender 未初始化"}, status_code=503)
    try:
        areas = await _joined_areas(sender)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    return JSONResponse({"ok": True, "areas": areas})


@router.get("/admin/api/areas/{area_id}/meta")
async def admin_area_meta(area_id: str):
    """返回域的表单辅助数据，如身份组列表。"""
    resolved_area = area_id.strip() or await _resolve_area_async()
    if not resolved_area:
        return JSONResponse({"ok": False, "error": "未找到可用域 ID"})

    sender = _get_sender()
    if not sender:
        return JSONResponse({"ok": False, "error": "sender 未初始化"}, status_code=503)

    try:
        resp = await _get_area_meta_cached(sender, resolved_area)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    return JSONResponse(resp)


ALL_AREAS = "__all__"
# 跨域聚合时每个域最多取这么多人。上限由平台决定：实测 offset_end 取到 100 正常，
# 再往上（149 / 199）服务端直接回「查询数量超过限制」，整域取数会失败。
_CROSS_AREA_FETCH_LIMIT = 100
_PERSON_BATCH_SIZE = 30
_PERSON_BATCH_CONCURRENCY = 4


async def _area_name_map() -> dict[str, str]:
    """域 ID -> 域名，用于给跨域结果标注来源。"""
    sender = _get_sender()
    if not sender:
        return {}
    return {a["id"]: (a["name"] or a["id"]) for a in await _joined_areas(sender) if a["id"]}


async def _person_map(sender, uids: list[str]) -> dict:
    unique_uids = list(dict.fromkeys(uid for uid in uids if uid))
    if not unique_uids:
        return {}
    if len(unique_uids) <= _PERSON_BATCH_SIZE:
        try:
            return {person.uid: person for person in await sender.bot.person.get_person_infos_batch(unique_uids)}
        except Exception:
            logger.debug("批量获取用户信息失败", exc_info=True)
            return {}

    sem = asyncio.Semaphore(_PERSON_BATCH_CONCURRENCY)
    chunks = [
        unique_uids[i:i + _PERSON_BATCH_SIZE]
        for i in range(0, len(unique_uids), _PERSON_BATCH_SIZE)
    ]

    async def _fetch_chunk(chunk: list[str]) -> list:
        async with sem:
            try:
                return await sender.bot.person.get_person_infos_batch(chunk)
            except Exception:
                logger.debug("分批获取用户信息失败", exc_info=True)
                return []

    results = await asyncio.gather(*(_fetch_chunk(c) for c in chunks))
    merged: dict = {}
    for batch in results:
        for person in batch:
            if person.uid:
                merged[person.uid] = person
    return merged


async def _area_role_names(sender, area: str) -> dict[int, str]:
    try:
        meta = await _get_area_meta_cached(sender, area)
    except Exception:
        logger.debug("获取域信息失败 (area=%s)", area[:8])
        return {}
    out: dict[int, str] = {}
    for role in meta.get("roles", []):
        try:
            out[int(role["id"])] = role.get("name", "")
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _member_sort_key(member: dict) -> tuple[bool, int, bool]:
    """成员排序键：在线优先，其次按身份组权重降序，再将有当前动态的排在前面。"""
    return (
        not bool(member.get("online")),
        -int(member.get("roleSort") or 0),
        not bool(member.get("playingState")),
    )


@router.get("/admin/api/members")
async def admin_members_list(
    offset: int = Query(0, ge=0),
    # 上限放宽到 500 是给跨域聚合用的：那条路径从内存池切片、不回源，一次多给点
    # 才能把各域成员一起铺出来。单域仍受平台分页限制约束（见 _CROSS_AREA_FETCH_LIMIT）。
    limit: int = Query(50, ge=1, le=500),
    keyword: str = Query(""),
    area: str = Query(""),
    refresh: bool = Query(False),
):
    if area.strip() == ALL_AREAS:
        return await _members_across_all_areas(offset=offset, limit=limit, keyword=keyword, refresh=refresh)
    limit = min(limit, _CROSS_AREA_FETCH_LIMIT)

    resolved_area = area.strip() or await _resolve_area_async()
    if not resolved_area:
        return JSONResponse({"ok": False, "error": "未找到可用域 ID，请检查配置"})
    sender = _get_sender()
    if not sender:
        return JSONResponse({"ok": False, "error": "sender 未初始化"}, status_code=503)

    cache_key = f"{resolved_area}:pool"

    async def _fetch_pool() -> dict:
        members, role_names = await asyncio.gather(
            sender.bot.areas.get_all_area_members(resolved_area, page_size=_CROSS_AREA_FETCH_LIMIT, force=refresh),
            _area_role_names(sender, resolved_area),
        )
        rows = [{
            "uid": member.uid,
            "online": member.online == 1,
            "role": member.role,
            "roleName": role_names.get(member.role, "") if member.role else "",
            "roleSort": member.role_sort,
            "playingState": member.playing_state,
            "displayType": member.display_type,
        } for member in members]
        rows.sort(key=_member_sort_key)
        pool = {"members": rows, "online": sum(row["online"] for row in rows)}
        _members_resp_cache.set(cache_key, pool)
        return pool

    try:
        pool = None if refresh else _members_resp_cache.get(cache_key)
        if pool is None:
            pool = await _coalesce(f"members:{cache_key}:{refresh}", _fetch_pool)
        members = pool["members"]
        total = len(members)
        start, end = (0, total) if keyword else (offset, offset + limit)
        page = members[start:end]
        missing = [row for row in page if "name" not in row]
        if missing:
            # 搜索需要姓名和 PID，普通翻页只补当前页；刷新前后的成员池各自合并请求。
            async def _fill_profiles() -> None:
                people = await _person_map(sender, [row["uid"] for row in missing])
                resolver = get_resolver()
                for row in missing:
                    uid = row["uid"]
                    person = people.get(uid)
                    row.update(
                        name=resolver.user_cached(uid, fallback=False) or (person.name if person else "") or uid[:8],
                        avatar=person.avatar if person else "",
                        pid=person.pid if person else "",
                    )

            await _coalesce(f"member_profiles:{id(members)}:{start}:{end}", _fill_profiles)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    if keyword:
        kw = keyword.lower()
        matches = [row for row in page if any(kw in row[key].lower() for key in ("name", "uid", "pid"))]
        total = len(matches)
        page = matches[offset:offset + limit]

    from infrastructure.config.settings import ADMIN_UIDS
    admin_set = set(ADMIN_UIDS)
    return JSONResponse({
        "ok": True,
        "members": [{**row, "is_bot_admin": row["uid"] in admin_set} for row in page],
        "total": total,
        "online": pool["online"],
        "offset": offset,
        "limit": limit,
    })


async def _members_across_all_areas(*, offset: int, limit: int, keyword: str, refresh: bool = False) -> JSONResponse:
    """聚合全部已加入域的成员，用于全域搜索与合并列表。

    各域并发拉取，结果按域标注来源，再统一做关键词过滤与分页。没有关键词时也缓存，
    这样在合并列表里翻页、按域筛选都不必反复回源。
    """
    sender = _get_sender()
    if not sender:
        return JSONResponse({"ok": False, "error": "sender 未初始化"}, status_code=503)

    cache_key = f"{ALL_AREAS}:pool"
    pool = None if refresh else _members_resp_cache.get(cache_key)
    if pool is None:
        async def _build_pool() -> dict:
            names = await _area_name_map()
            if not names:
                return {"empty_areas": True}

            async def one(area_id: str) -> tuple[str, list[AreaMemberInfo] | None]:
                try:
                    return area_id, await sender.bot.areas.get_all_area_members(
                        area_id,
                        page_size=_CROSS_AREA_FETCH_LIMIT,
                        force=refresh,
                    )
                except Exception as exc:
                    logger.debug("跨域取成员失败 area=%s: %s", area_id[:8], exc)
                    return area_id, None

            results = await asyncio.gather(*(one(aid) for aid in names))

            # 同一个人可能同时在多个域，按 uid 合并成一行并记录全部所属域。
            by_uid: dict[str, dict] = {}
            failed = [names.get(area_id, area_id) for area_id, result in results if result is None]
            fetched = [(area_id, result) for area_id, result in results if result is not None]
            person_map = await _person_map(
                sender, list(dict.fromkeys(m.uid for _, area_members in fetched for m in area_members if m.uid)),
            )
            resolver = get_resolver()
            for area_id, area_members in fetched:
                for m in area_members:
                    uid = m.uid
                    if not uid:
                        continue
                    membership = {
                        "areaId": area_id,
                        "areaName": names.get(area_id, area_id),
                        "role": m.role,
                        "roleSort": m.role_sort,
                    }
                    entry = by_uid.get(uid)
                    if entry is None:
                        info = person_map.get(uid)
                        by_uid[uid] = {
                            "uid": uid,
                            "name": resolver.user_cached(uid, fallback=False) or (info.name if info else "") or uid[:8],
                            "avatar": (info.avatar if info else ""),
                            "pid": (info.pid if info else ""),
                            "online": m.online == 1,
                            "role": m.role,
                            "roleName": "",
                            "roleSort": m.role_sort,
                            "playingState": m.playing_state,
                            "displayType": m.display_type,
                            "areas": [membership],
                        }
                        continue
                    entry["areas"].append(membership)
                    # 在任一域在线就算在线；权限取各域中最高的，避免合并后被低权限域盖掉
                    if m.online == 1:
                        entry["online"] = True
                        if m.playing_state:
                            entry["playingState"] = m.playing_state
                            entry["displayType"] = m.display_type
                    if m.role_sort > entry["roleSort"]:
                        entry["roleSort"] = m.role_sort
                        entry["role"] = m.role

            merged = list(by_uid.values())
            for entry in merged:
                entry["areas"].sort(key=lambda a: -a["roleSort"])
                entry["areaId"] = entry["areas"][0]["areaId"]
                entry["areaName"] = entry["areas"][0]["areaName"]
            merged.sort(key=_member_sort_key)
            built = {"members": merged, "failed": failed}
            if not failed:
                _members_resp_cache.set(cache_key, built)
            return built

        try:
            pool = await _coalesce(f"members_pool:{'1' if refresh else '0'}", _build_pool)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

        if pool.get("empty_areas"):
            return JSONResponse({"ok": False, "error": "未找到任何已加入的域"})

    from infrastructure.config.settings import ADMIN_UIDS

    admin_set = set(ADMIN_UIDS)
    items = list(pool["members"])
    if keyword:
        kw = keyword.lower()
        items = [
            m for m in items
            if kw in m["name"].lower() or kw in m["uid"].lower() or kw in (m["pid"] or "").lower()
        ]

    total = len(items)
    page = items[offset:offset + limit]
    for m in page:
        m["is_bot_admin"] = m["uid"] in admin_set

    resp: dict = {
        "ok": True,
        "members": page,
        "total": total,
        "online": sum(1 for m in items if m["online"]),
        "offset": offset,
        "limit": limit,
        "crossArea": True,
    }
    if pool["failed"]:
        resp["partial"] = pool["failed"]
    return JSONResponse(resp)


@router.get("/admin/api/members/blocks")
@require_sender
async def admin_members_blocks(area: str = Query(""), refresh: bool = Query(False)):
    sender = _require_sender()
    area = area.strip() or await _resolve_area_async()
    if not area:
        return JSONResponse({"ok": False, "error": "未找到可用域 ID"}, status_code=400)

    if not refresh:
        cached = _blocks_resp_cache.get(area)
        if cached is not None:
            return JSONResponse(cached)

    def _parse(data: list[UserInfo], area_id: str, area_name: str) -> list[dict]:
        resolver = get_resolver()
        parsed = []
        for item in data:
            uid = item.uid
            name = resolver.user(uid) if uid else ""
            parsed.append({
                "uid": uid,
                "name": name or uid[:12],
                "areaId": area_id,
                "areaName": area_name,
            })
        return parsed

    if area == ALL_AREAS:
        try:
            names = await _area_name_map()
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
        if not names:
            return JSONResponse({"ok": True, "blocks": [], "error_hint": "未找到任何已加入的域"})

        async def one(area_id: str) -> tuple[str, list, str]:
            try:
                return area_id, await sender.bot.moderation.get_area_blocks(area_id), ""
            except Exception as exc:
                return area_id, [], str(exc)

        blocks: list[dict] = []
        failed = []
        for area_id, data, error in await asyncio.gather(*(one(aid) for aid in names)):
            if error:
                failed.append({"areaId": area_id, "areaName": names[area_id], "error": error})
            else:
                blocks.extend(_parse(data, area_id, names[area_id]))
        if len(failed) == len(names):
            return JSONResponse({"ok": False, "error": "所有域的封禁列表查询失败", "partial": failed}, status_code=502)
        resp = {"ok": True, "blocks": blocks, "crossArea": True, "partial": failed}
        if not failed:
            _blocks_resp_cache.set(area, resp)
        return JSONResponse(resp)

    try:
        data, names = await asyncio.gather(
            sender.bot.moderation.get_area_blocks(area),
            _area_name_map(),
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    resp = {"ok": True, "blocks": _parse(data, area, names.get(area, ""))}
    _blocks_resp_cache.set(area, resp)
    return JSONResponse(resp)


@router.get("/admin/api/members/{uid}")
@require_sender
async def admin_member_detail(uid: str, area: str = Query("")):
    sender = _require_sender()
    area = area.strip() or await _resolve_area_async()
    if not area:
        return JSONResponse({"ok": False, "error": "未找到域 ID"}, status_code=400)
    runtime = _get_plugin_runtime()
    stats_db = runtime.get_capability("message_stats") if runtime is not None else None
    try:
        detail, person, assignable = await asyncio.gather(
            sender.bot.areas.get_area_user_detail(area, uid),
            sender.bot.person.get_person_info(uid),
            sender.bot.areas.get_area_can_give_list(area, uid),
        )
        user_msg_count = (
            await stats_db.get_user_total(area, uid, days=7)
            if stats_db is not None
            else None
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)

    person_data = {
        "name": person.name or uid[:8],
        "avatar": person.avatar,
        "pid": person.pid or person.user_common_id,
        "online": person.online,
        "introduction": person.introduction,
    }
    roles_out = [{"roleID": role.role_id, "name": role.name} for role in detail.roles]
    disable_text_to = int(detail.disable_text_to or 0)
    disable_voice_to = int(detail.disable_voice_to or 0)
    now_ms = int(time.time() * 1000)
    is_muted = disable_text_to > now_ms
    is_mic_muted = disable_voice_to > now_ms

    from infrastructure.config.settings import ADMIN_UIDS
    is_bot_admin = uid in ADMIN_UIDS

    return JSONResponse({
        "ok": True,
        "uid": uid,
        "person": person_data,
        "roles": roles_out,
        "muted": is_muted,
        "muted_until": int(disable_text_to) if is_muted else 0,
        "mic_muted": is_mic_muted,
        "mic_muted_until": int(disable_voice_to) if is_mic_muted else 0,
        "assignable_roles": [role.model_dump(by_alias=True, exclude_none=True) for role in assignable],
        "messages_7d": user_msg_count,
        "is_bot_admin": is_bot_admin,
    })


async def _extract_area(body: dict) -> str:
    return (body.get("area") or "").strip() or await _resolve_area_async()


async def _moderate(
    uid: str, request: Request, operation: str, done: str, *, default_duration: int | None = None,
) -> JSONResponse:
    sender = _require_sender()
    body = await read_json_body(request)
    area = await _extract_area(body)
    kwargs = {}
    picked = None
    if default_duration is not None:
        raw_duration = body.get("duration", default_duration)
        if isinstance(raw_duration, bool):
            return JSONResponse({"ok": False, "error": "duration 必须为正整数（分钟）"}, status_code=400)
        try:
            duration = int(raw_duration)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "duration 必须为正整数（分钟）"}, status_code=400)
        if duration <= 0:
            return JSONResponse({"ok": False, "error": "duration 必须大于 0（分钟）"}, status_code=400)
        from oopz_sdk.models.moderation import TextMuteInterval, VoiceMuteInterval

        interval_cls = VoiceMuteInterval if operation == "mute_mic" else TextMuteInterval
        picked = interval_cls.pick(duration)
        kwargs["duration"] = picked.minutes
    try:
        result = await getattr(sender.bot.moderation, operation)(area, uid, **kwargs)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)})
    if not result.ok:
        return JSONResponse({"ok": False, "error": result.message or "操作被拒绝"})
    _invalidate_members_cache(area)
    payload: dict = {"ok": True, "message": result.message or done}
    if picked is not None:
        if not result.message:
            payload["message"] = f"{done}（{picked.label}）"
        elif picked.label not in result.message:
            payload["message"] = f"{result.message}（{picked.label}）"
        payload["duration_minutes"] = picked.minutes
        payload["duration_label"] = picked.label
    return JSONResponse(payload)


@router.post("/admin/api/members/{uid}/mute")
@require_sender
async def admin_member_mute(uid: str, request: Request):
    return await _moderate(uid, request, "mute_user", "已禁言", default_duration=5)


@router.post("/admin/api/members/{uid}/unmute")
@require_sender
async def admin_member_unmute(uid: str, request: Request):
    return await _moderate(uid, request, "unmute_user", "已解除禁言")


@router.post("/admin/api/members/{uid}/mute-mic")
@require_sender
async def admin_member_mute_mic(uid: str, request: Request):
    return await _moderate(uid, request, "mute_mic", "已禁麦", default_duration=5)


@router.post("/admin/api/members/{uid}/unmute-mic")
@require_sender
async def admin_member_unmute_mic(uid: str, request: Request):
    return await _moderate(uid, request, "unmute_mic", "已解除禁麦")


@router.post("/admin/api/members/{uid}/kick")
@require_sender
async def admin_member_kick(uid: str, request: Request):
    return await _moderate(uid, request, "remove_from_area", "已踢出")


@router.post("/admin/api/members/{uid}/block")
@require_sender
async def admin_member_block(uid: str, request: Request):
    return await _moderate(uid, request, "block_user_in_area", "已封禁")


@router.post("/admin/api/members/{uid}/unblock")
@require_sender
async def admin_member_unblock(uid: str, request: Request):
    return await _moderate(uid, request, "unblock_user_in_area", "已解封")


@router.post("/admin/api/members/{uid}/role")
@require_sender
async def admin_member_role(uid: str, request: Request):
    sender = _require_sender()
    body = await read_json_body(request)
    area = await _extract_area(body)
    try:
        role_id = int(body.get("role_id", 0))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "role_id 必须为整数"}, status_code=400)
    action = str(body.get("action", "add"))
    if not role_id:
        return JSONResponse({"ok": False, "error": "role_id 不能为空"}, status_code=400)
    try:
        result = await sender.edit_user_role(uid, role_id, add=(action == "add"), area=area)
        if not result.ok:
            return JSONResponse({"ok": False, "error": result.message or "修改身份组被拒绝"}, status_code=502)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
    _invalidate_members_cache(area)
    return JSONResponse({"ok": True, "message": result.message or "角色已更新"})
