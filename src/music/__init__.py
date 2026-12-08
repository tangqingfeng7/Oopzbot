from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .area_resolution import (
        AreaResolution,
        PlaybackAreaResolver,
        PlaybackAreaUnavailable,
    )
    from .control_service import PlaybackControlService, playback_area_unavailable_result
    from .web_command import (
        AreaAction,
        AreaId,
        AreaWebCommand,
        GlobalAction,
        GlobalWebCommand,
        PlaybackSessionSnapshot,
        WebCommand,
        WebCommandDecodeError,
        decode_web_command,
        encode_web_command,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AreaAction": ("music.web_command", "AreaAction"),
    "AreaId": ("music.web_command", "AreaId"),
    "AreaResolution": ("music.area_resolution", "AreaResolution"),
    "AreaWebCommand": ("music.web_command", "AreaWebCommand"),
    "GlobalAction": ("music.web_command", "GlobalAction"),
    "GlobalWebCommand": ("music.web_command", "GlobalWebCommand"),
    "PlaybackAreaResolver": ("music.area_resolution", "PlaybackAreaResolver"),
    "PlaybackAreaUnavailable": ("music.area_resolution", "PlaybackAreaUnavailable"),
    "PlaybackControlService": ("music.control_service", "PlaybackControlService"),
    "PlaybackSessionSnapshot": ("music.web_command", "PlaybackSessionSnapshot"),
    "WebCommand": ("music.web_command", "WebCommand"),
    "WebCommandDecodeError": ("music.web_command", "WebCommandDecodeError"),
    "decode_web_command": ("music.web_command", "decode_web_command"),
    "encode_web_command": ("music.web_command", "encode_web_command"),
    "playback_area_unavailable_result": (
        "music.control_service",
        "playback_area_unavailable_result",
    ),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module = importlib.import_module(target[0])
    value = getattr(module, target[1])
    globals()[name] = value
    return value


__all__ = [
    "AreaAction",
    "AreaId",
    "AreaResolution",
    "AreaWebCommand",
    "GlobalAction",
    "GlobalWebCommand",
    "PlaybackAreaResolver",
    "PlaybackAreaUnavailable",
    "PlaybackControlService",
    "PlaybackSessionSnapshot",
    "WebCommand",
    "WebCommandDecodeError",
    "decode_web_command",
    "encode_web_command",
    "playback_area_unavailable_result",
]
