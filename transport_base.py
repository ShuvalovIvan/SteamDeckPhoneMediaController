from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Optional, Protocol

ActionName = str
DEFAULT_UNMUTE_PERCENT = 40

ALL_MEDIA_ACTIONS: FrozenSet[str] = frozenset(
    {
        "playPause",
        "back",
        "forward",
        "seekTo",
        "volumeUp",
        "volumeDown",
        "mute",
        "nextTrack",
        "prevTrack",
    }
)


@dataclass
class ActionResult:
    ok: bool
    transport: str
    message: str = ""
    should_fallback: bool = False
    unsupported: bool = False
    volume_percent: Optional[int] = None
    position_seconds: Optional[float] = None
    # The command may have reached the phone (e.g. it timed out), so sending a relative
    # one again by another method could apply it twice.
    uncertain: bool = False
    # Play/Pause only: what the user wants, so a fallback can ask for it explicitly.
    desired_status: Optional[str] = None  # "Playing" | "Paused"


@dataclass
class MuteMemory:
    """Volume to restore on unmute, shared by all methods."""

    percent: Optional[int] = None

    def restore_percent(self) -> int:
        return self.percent if self.percent else DEFAULT_UNMUTE_PERCENT


def may_have_run(rc: int, err: str) -> bool:
    """Whether a failed command may still have reached the phone."""
    return rc != 0 and (err.startswith("Timed out") or "NoReply" in err)


@dataclass
class MediaSnapshot:
    connected: bool = False
    phone_name: Optional[str] = None
    player_name: Optional[str] = None
    title: Optional[str] = None
    artist: Optional[str] = None
    playback_status: str = "Unknown"  # "Playing" | "Paused" | "Stopped" | "Unknown"
    position_seconds: float = 0.0
    duration_seconds: float = 0.0
    can_seek: bool = False
    volume_percent: Optional[int] = None
    foreground_app: Optional[str] = None
    is_file_manager: bool = False
    extra: Dict[str, object] = field(default_factory=dict)


class MediaTransport(Protocol):
    name: str
    display_name: str
    enabled: bool

    def supported_actions(self) -> FrozenSet[str]:
        ...

    def is_connected(self) -> bool:
        ...

    def status_summary(self) -> str:
        ...

    def media_snapshot(self) -> MediaSnapshot:
        ...

    async def enable(self) -> None:
        ...

    async def disable(self) -> None:
        ...

    async def refresh(self) -> MediaSnapshot:
        ...

    async def play_pause(self, desired: Optional[str] = None) -> ActionResult:
        ...

    async def skip(self, direction: int, skip_seconds: int) -> ActionResult:
        ...

    async def seek_to(self, seconds: float) -> ActionResult:
        ...

    async def adjust_volume(self, delta_pct: int) -> ActionResult:
        ...

    async def toggle_mute(self) -> ActionResult:
        ...

    async def next_track(self) -> ActionResult:
        ...

    async def prev_track(self) -> ActionResult:
        ...
