"""原生语音轨的初始音量。"""

from __future__ import annotations

from collections.abc import Callable

from oopz_sdk.transport.agora import AgoraSession
from oopz_sdk.transport.voice_audio import AudioPlayer


class MusicSession(AgoraSession):
    # 重连时 SDK 先重新发布原音轨，再绑定新会话。原音轨已经带有当前音量。
    get_volume: Callable[[], int] | None = None

    async def publish(self, player: AudioPlayer) -> None:
        if self.get_volume is not None:
            player.set_volume(self.get_volume())
        await super().publish(player)
