import os
import re
import shutil
from typing import Awaitable, Callable, Dict, FrozenSet, Optional, Tuple

from transport_base import ActionResult, MediaSnapshot, MuteMemory

# Confirmed working ADB keyevents.
# Do NOT use 89/90 (they only open the seek bar).
ADB_KEY_BACK = "21"
ADB_KEY_FORWARD = "22"
ADB_KEY_PLAY_PAUSE = "85"
ADB_KEY_PLAY = "126"
ADB_KEY_PAUSE = "127"

ADB_SUPPORTED_ACTIONS: FrozenSet[str] = frozenset(
    {
        "playPause",
        "back",
        "forward",
        "volumeUp",
        "volumeDown",
        "mute",
    }
)

KNOWN_ANDROID_APPS: Dict[str, Tuple[str, bool]] = {
    "com.google.android.apps.nbu.files": ("Google Files", True),
    "com.sec.android.app.myfiles": ("Samsung My Files", True),
    "com.mi.android.globalFileexplorer": ("Mi File Manager", True),
    "com.alphainventor.filemanager": ("File Manager +", True),
    "nextapp.fx": ("FX File Explorer", True),
    "com.lonelycatgames.Xplore": ("X-plore", True),
    "org.videolan.vlc": ("VLC", False),
    "com.mxtech.videoplayer.ad": ("MX Player", False),
    "com.mxtech.videoplayer.pro": ("MX Player Pro", False),
    "com.google.android.apps.photos": ("Google Photos", False),
    "com.google.android.youtube": ("YouTube", False),
}


def parse_adb_foreground_app(dumpsys_output: str) -> Tuple[Optional[str], bool]:
    """Extract friendly foreground app name and whether it looks like a file manager."""
    m = re.search(
        r"mCurrentFocus=Window\{[^\}]*\s([A-Za-z0-9._]+)/([A-Za-z0-9._$]+)", dumpsys_output
    )
    if not m:
        m = re.search(
            r"mFocusedApp=ActivityRecord\{[^\}]*\s([A-Za-z0-9._]+)/([A-Za-z0-9._$]+)",
            dumpsys_output,
        )
    if not m:
        return None, False
    pkg, activity = m.group(1), m.group(2)
    if pkg in KNOWN_ANDROID_APPS:
        return KNOWN_ANDROID_APPS[pkg]
    low = f"{pkg} {activity}".lower()
    is_fm = any(tok in low for tok in ("filemanager", "filepreview", "myfiles", "files", "explorer"))
    label = pkg.rsplit(".", 1)[-1].replace("_", " ").title()
    return label, is_fm


def adb_screen_ignores_skips(dumpsys_output: str) -> bool:
    """Whether arrow keys would move a file list or home screen instead of skipping.

    Only clear cases count: unknown apps, and file managers showing a video preview, may
    well be players.
    """
    m = re.search(
        r"(?:mCurrentFocus|mFocusedApp)=\w+\{[^\}]*\s([A-Za-z0-9._]+)/([A-Za-z0-9._$]+)",
        dumpsys_output,
    )
    if not m:
        return False
    if "launcher" in m.group(1).lower():
        return True
    _, is_file_manager = parse_adb_foreground_app(dumpsys_output)
    is_viewer = any(tok in m.group(2).lower() for tok in ("preview", "player", "video"))
    return is_file_manager and not is_viewer


def parse_adb_volume(output: str) -> Optional[Tuple[int, int]]:
    m = re.search(r"volume is\s+(\d+)\s+in range\s+\[0\.\.(\d+)\]", output)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


class ADBTransport:
    name = "adb"
    display_name = "ADB"

    def __init__(
        self,
        *,
        user_home: str,
        run_cmd: Callable[..., Awaitable[Tuple[int, str, str]]],
        log: Callable[[str, str], Awaitable[None]],
    ) -> None:
        self._user_home = user_home
        self._run_cmd = run_cmd
        self._log = log

        self.enabled: bool = False
        self.adb_available: bool = False
        self.device_serial: Optional[str] = None
        self.foreground_app: Optional[str] = None
        self.is_file_manager: bool = False
        self.volume_percent: Optional[int] = None
        self.mute_memory = MuteMemory()

    def supported_actions(self) -> FrozenSet[str]:
        return ADB_SUPPORTED_ACTIONS

    def find_adb(self) -> Optional[str]:
        found = shutil.which("adb")
        if found:
            return found
        for candidate in (
            os.path.join(self._user_home, ".local", "bin", "adb"),
            os.path.join(self._user_home, ".local", "opt", "platform-tools", "adb"),
        ):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return None

    def find_adb_if_enabled(self) -> Optional[str]:
        if not self.enabled:
            return None
        return self.find_adb()

    def is_connected(self) -> bool:
        return self.enabled and self.device_serial is not None

    def status_summary(self) -> str:
        if not self.enabled:
            return "Off"
        if not self.adb_available:
            return "Not installed"
        if self.device_serial:
            if self.foreground_app:
                return f"Ready ({self.foreground_app})"
            return "Ready"
        return "Not connected"

    def media_snapshot(self) -> MediaSnapshot:
        return MediaSnapshot(
            connected=self.is_connected(),
            player_name=self.foreground_app,
            playback_status="Unknown",
            can_seek=False,
            volume_percent=self.volume_percent,
            foreground_app=self.foreground_app,
            is_file_manager=self.is_file_manager,
        )

    async def enable(self) -> None:
        if self.enabled:
            return
        self.enabled = True
        self.adb_available = self.find_adb() is not None
        await self.refresh()

    async def disable(self) -> None:
        """Disable ADB cleanly without running any adb commands."""
        self.enabled = False
        self.device_serial = None
        self.foreground_app = None
        self.is_file_manager = False
        self.volume_percent = None

    async def get_device(self) -> Optional[str]:
        if not self.enabled:
            return None
        adb = self.find_adb()
        if not adb:
            return None
        rc, out, _ = await self._run_cmd([adb, "devices"], timeout=2.5, use_user_env=True)
        if rc != 0:
            return None
        for line in out.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == "device":
                return parts[0]
        return None

    async def connect_mdns(self) -> Optional[str]:
        if not self.enabled:
            return None
        adb = self.find_adb()
        if not adb:
            return None
        dev = await self.get_device()
        if dev:
            return dev
        rc, out, _ = await self._run_cmd([adb, "mdns", "services"], timeout=4.0, use_user_env=True)
        if rc != 0:
            return None
        for line in out.splitlines():
            if "_adb-tls-connect._tcp" in line:
                parts = line.strip().split()
                if parts:
                    endpoint = parts[-1]
                    if ":" in endpoint:
                        await self._run_cmd(
                            [adb, "connect", endpoint], timeout=5.0, use_user_env=True
                        )
                        dev = await self.get_device()
                        if dev:
                            return dev
        return None

    async def reconnect(self) -> ActionResult:
        if not self.enabled:
            return ActionResult(ok=False, transport=self.name, message="ADB is disabled")
        self.adb_available = self.find_adb() is not None
        if not self.adb_available:
            return ActionResult(ok=False, transport=self.name, message="ADB is not installed")
        dev = await self.connect_mdns()
        await self.refresh()
        if dev:
            await self._log("info", "ADB connected")
            return ActionResult(ok=True, transport=self.name, message="ADB connected")
        return ActionResult(ok=False, transport=self.name, message="ADB phone not found")

    async def _read_focus(self, adb: str, serial: str) -> str:
        rc, out, _ = await self._run_cmd(
            [adb, "-s", serial, "shell", "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'"],
            timeout=3.0,
            use_user_env=True,
        )
        return out if rc == 0 else ""

    async def _get_foreground_app(self, adb: str, serial: str) -> Tuple[Optional[str], bool]:
        return parse_adb_foreground_app(await self._read_focus(adb, serial))

    async def _get_volume_raw(self) -> Optional[Tuple[int, int]]:
        if not self.enabled:
            return None
        adb = self.find_adb()
        serial = await self.get_device() if adb else None
        if not adb or not serial:
            return None
        rc, out, _ = await self._run_cmd(
            [adb, "-s", serial, "shell", "cmd", "media_session", "volume", "--stream", "3", "--get"],
            timeout=3.0,
            use_user_env=True,
        )
        if rc != 0:
            return None
        return parse_adb_volume(out)

    async def refresh(self) -> MediaSnapshot:
        self.adb_available = self.find_adb() is not None
        if not self.enabled:
            return self.media_snapshot()
        if not self.adb_available:
            self.device_serial = None
            self.foreground_app = None
            self.is_file_manager = False
            self.volume_percent = None
            return self.media_snapshot()

        serial = await self.get_device()
        self.device_serial = serial
        if not serial:
            self.foreground_app = None
            self.is_file_manager = False
            self.volume_percent = None
            return self.media_snapshot()

        adb = self.find_adb()
        if adb:
            self.foreground_app, self.is_file_manager = await self._get_foreground_app(adb, serial)
            info = await self._get_volume_raw()
            self.volume_percent = (
                round((info[0] / info[1]) * 100) if info and info[1] > 0 else None
            )
        return self.media_snapshot()

    async def _send_keyevent(self, keyevent: str, label: str) -> ActionResult:
        if not self.enabled:
            return ActionResult(
                ok=False, transport=self.name, message="ADB is disabled", should_fallback=True
            )
        adb = self.find_adb()
        if not adb:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="ADB not installed",
                should_fallback=True,
            )
        serial = await self.get_device()
        if not serial:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="ADB not connected",
                should_fallback=True,
            )
        rc, _, err = await self._run_cmd(
            [adb, "-s", serial, "shell", "input", "keyevent", keyevent],
            timeout=3.0,
            use_user_env=True,
        )
        if rc != 0:
            msg = err or f"exit {rc}"
            await self._log("error", f"ADB keyevent {keyevent} failed: {msg}")
            return ActionResult(ok=False, transport=self.name, message=msg, should_fallback=True)
        await self._log("info", f"ADB {label}: keyevent {keyevent}")
        return ActionResult(ok=True, transport=self.name, message=f"ADB {label}")

    async def play_pause(self, desired: Optional[str] = None) -> ActionResult:
        # An earlier method may already have worked: ask for the state, don't toggle it.
        if desired == "Playing":
            return await self._send_keyevent(ADB_KEY_PLAY, "Play")
        if desired == "Paused":
            return await self._send_keyevent(ADB_KEY_PAUSE, "Pause")
        return await self._send_keyevent(ADB_KEY_PLAY_PAUSE, "PlayPause")

    async def skip(self, direction: int, _skip_seconds: int) -> ActionResult:
        keyevent = ADB_KEY_FORWARD if direction > 0 else ADB_KEY_BACK
        label = "forward" if direction > 0 else "back"
        adb = self.find_adb_if_enabled()
        serial = await self.get_device() if adb else None
        if adb and serial and adb_screen_ignores_skips(await self._read_focus(adb, serial)):
            return ActionResult(
                ok=False,
                transport=self.name,
                message="No video player is open on the phone",
                should_fallback=True,
                unsupported=True,
            )
        return await self._send_keyevent(keyevent, label)

    async def seek_to(self, _seconds: float) -> ActionResult:
        return ActionResult(
            ok=False,
            transport=self.name,
            message="Seek bar requires KDE Connect",
            should_fallback=True,
            unsupported=True,
        )

    async def adjust_volume(self, delta_pct: int) -> ActionResult:
        if not self.enabled:
            return ActionResult(
                ok=False, transport=self.name, message="ADB is disabled", should_fallback=True
            )
        adb = self.find_adb()
        serial = await self.get_device() if adb else None
        if not adb or not serial:
            return ActionResult(
                ok=False, transport=self.name, message="ADB not connected", should_fallback=True
            )
        direction = "raise" if delta_pct > 0 else "lower"
        steps = max(1, round(abs(delta_pct) / 4))
        for _ in range(steps):
            rc, _, err = await self._run_cmd(
                [
                    adb,
                    "-s",
                    serial,
                    "shell",
                    "cmd",
                    "media_session",
                    "volume",
                    "--stream",
                    "3",
                    "--adj",
                    direction,
                ],
                timeout=3.0,
                use_user_env=True,
            )
            if rc != 0:
                return ActionResult(
                    ok=False,
                    transport=self.name,
                    message=err or f"exit {rc}",
                    should_fallback=True,
                )
        info = await self._get_volume_raw()
        if info and info[1] > 0:
            self.volume_percent = round((info[0] / info[1]) * 100)
        sign = "+" if delta_pct > 0 else ""
        vol_txt = f" → {self.volume_percent}%" if self.volume_percent is not None else ""
        await self._log("info", f"ADB volume {sign}{delta_pct}%{vol_txt}")
        return ActionResult(ok=True, transport=self.name, volume_percent=self.volume_percent)

    async def toggle_mute(self) -> ActionResult:
        if not self.enabled:
            return ActionResult(
                ok=False, transport=self.name, message="ADB is disabled", should_fallback=True
            )
        adb = self.find_adb()
        serial = await self.get_device() if adb else None
        info = await self._get_volume_raw() if adb and serial else None
        if not adb or not serial or not info:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="ADB volume unavailable",
                should_fallback=True,
            )
        cur_raw, max_vol = info
        if max_vol <= 0:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="ADB volume unavailable",
                should_fallback=True,
            )
        cur_pct = round((cur_raw / max_vol) * 100)
        if cur_raw > 0:
            self.mute_memory.percent = cur_pct
            target_pct = 0
            label = "Muted"
        else:
            target_pct = self.mute_memory.restore_percent()
            label = f"Unmuted → {target_pct}%"
        target_raw = max(0, min(max_vol, round((target_pct / 100.0) * max_vol)))
        rc, _, err = await self._run_cmd(
            [
                adb,
                "-s",
                serial,
                "shell",
                "cmd",
                "media_session",
                "volume",
                "--stream",
                "3",
                "--set",
                str(target_raw),
            ],
            timeout=3.0,
            use_user_env=True,
        )
        if rc != 0:
            return ActionResult(
                ok=False,
                transport=self.name,
                message=err or f"exit {rc}",
                should_fallback=True,
            )
        self.volume_percent = target_pct
        await self._log("info", f"ADB {label}")
        return ActionResult(ok=True, transport=self.name, volume_percent=target_pct)

    async def next_track(self) -> ActionResult:
        return ActionResult(
            ok=False,
            transport=self.name,
            message="Next track is not supported over ADB",
            should_fallback=True,
            unsupported=True,
        )

    async def prev_track(self) -> ActionResult:
        return ActionResult(
            ok=False,
            transport=self.name,
            message="Previous track is not supported over ADB",
            should_fallback=True,
            unsupported=True,
        )
