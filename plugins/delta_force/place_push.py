from __future__ import annotations

from typing import Any

from infrastructure.config.area_config import get_area_registry
from infrastructure.config.logger import get_logger
from plugins._shared.background import IntervalWorker

from .api import describe_common_failure

logger = get_logger("DeltaForcePlacePush")


class DeltaForcePlacePushManager(IntervalWorker):
    _NAME = "DeltaForcePlacePush"

    def __init__(self, config: dict, api_client, store) -> None:
        self._config = config or {}
        self._api = api_client
        self._store = store
        super().__init__(int(self._config.get("place_push_interval_sec", 60)))
        self._handler: Any = None

    def ensure_started(self, handler) -> None:
        self._handler = handler
        self._start_task()

    async def stop(self, timeout: float = 2.0) -> None:
        await super().stop(timeout=timeout)

    async def subscribe(
        self, user_id: str, channel_id: str, area_id: str, initial_snapshot: list[dict], *, token: str
    ) -> bool:
        return await self._store.upsert_place_push_subscription(
            user_id, channel_id, area_id, initial_snapshot, token=token
        )

    async def unsubscribe(self, user_id: str, channel_id: str, area_id: str) -> None:
        await self._store.remove_place_push_subscription(user_id, channel_id, area_id)

    async def is_subscribed(self, user_id: str, channel_id: str, area_id: str) -> bool:
        return await self._store.has_place_push_subscription(user_id, channel_id, area_id)

    async def _tick(self) -> None:
        if not self._handler:
            return
        # 同一用户可在多个频道订阅，每轮只查一次其特勤处状态。
        status_by_user: dict[str, dict | None] = {}
        for sub in await self._store.list_place_push_subscriptions():
            if self.stopping:
                return
            try:
                await self._process_subscription(sub, status_by_user)
            except Exception:
                logger.exception("特勤处推送失败: 域=%s 频道=%s 用户=%s", sub["area_id"], sub["channel_id"], sub["user_id"])

    async def _process_subscription(self, sub: dict, status_by_user: dict[str, dict | None]) -> None:
        user_id = str(sub.get("user_id") or "")
        channel_id = str(sub.get("channel_id") or "")
        area_id = str(sub.get("area_id") or "")
        if not user_id or not channel_id or not area_id:
            return
        if not get_area_registry().is_plugin_enabled(area_id, "delta_force"):
            return
        token = sub["framework_token"]
        if not token:
            return
        if user_id not in status_by_user:
            try:
                status_by_user[user_id] = await self._api.get_place_status(token)
            except Exception:
                logger.exception("特勤处状态查询失败: 用户=%s", user_id)
                status_by_user[user_id] = None
        payload = status_by_user[user_id]
        previous_tasks = sub["last_snapshot"]
        current_tasks = previous_tasks
        messages = sub["pending_messages"]
        data = payload.get("data") if payload and not describe_common_failure(payload) else None
        if payload and isinstance(data, dict) and isinstance(data.get("places"), list):
            current_tasks = self.extract_active_tasks(payload)
            messages.extend(self.find_completed_messages(previous_tasks, current_tasks))
        if not messages and current_tasks == previous_tasks:
            return
        if not get_area_registry().is_plugin_enabled(area_id, "delta_force"):
            return
        # 先保存本轮观察和待发提醒，重试时即使同一物品重新制造也能送达。
        saved = await self._store.update_place_push_snapshot(
            user_id, channel_id, area_id, token, current_tasks, messages
        )
        if saved and messages and get_area_registry().is_plugin_enabled(area_id, "delta_force"):
            await self._handler.sender.send_message("\n".join(messages), channel=channel_id, area=area_id)
            await self._store.update_place_push_snapshot(user_id, channel_id, area_id, token, current_tasks, [])

    @staticmethod
    def extract_active_tasks(payload: dict) -> list[dict]:
        data = payload.get("data") if isinstance(payload, dict) else {}
        data = data if isinstance(data, dict) else {}
        raw_places = data.get("places")
        places = raw_places if isinstance(raw_places, list) else []
        tasks: list[dict] = []
        for place in places:
            if not isinstance(place, dict):
                continue
            detail = place.get("objectDetail")
            if not isinstance(detail, dict):
                continue
            object_name = str(detail.get("objectName") or detail.get("name") or "未知物品")
            place_name = str(place.get("placeName") or place.get("placeType") or "未知设施")
            level = int(place.get("level") or 0)
            try:
                left_time = max(0, int(float(place.get("leftTime") or 0)))
            except (TypeError, ValueError):
                left_time = 0
            tasks.append(
                {
                    "key": f"{place_name}|{level}|{object_name}",
                    "place_name": place_name,
                    "level": level,
                    "object_name": object_name,
                    "left_time": left_time,
                }
            )
        return tasks

    @staticmethod
    def find_completed_messages(previous_tasks: list[dict], current_tasks: list[dict]) -> list[str]:
        previous_map = {}
        for item in previous_tasks:
            if isinstance(item, dict) and item.get("key"):
                previous_map[str(item.get("key"))] = item
        current_map = {}
        for item in current_tasks:
            if isinstance(item, dict) and item.get("key"):
                current_map[str(item.get("key"))] = item

        messages: list[str] = []
        for key, prev in previous_map.items():
            curr = current_map.get(key)
            if curr is None:
                if int(prev.get("left_time") or 0) == 0:
                    continue
                messages.append(
                    f"【三角洲特勤处】{prev.get('place_name') or '设施'} Lv.{prev.get('level') or 0} 的 "
                    f"{prev.get('object_name') or '物品'} 已制造完成。"
                )
                continue
            prev_left = int(prev.get("left_time") or 0)
            curr_left = int(curr.get("left_time") or 0)
            if prev_left > 0 and curr_left == 0:
                messages.append(
                    f"【三角洲特勤处】{curr.get('place_name') or '设施'} Lv.{curr.get('level') or 0} 的 "
                    f"{curr.get('object_name') or '物品'} 已制造完成。"
                )
        return messages
