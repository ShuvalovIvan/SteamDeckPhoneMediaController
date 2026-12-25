import asyncio
from collections import deque
import datetime
import json
import os
import re
import shutil
import signal
import sys
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

import decky

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from send_to_phone import SendToPhoneManager

SETTINGS_FILE = os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json")
DEFAULT_SKIP_SECONDS = 10
MIN_SKIP_SECONDS = 5
MAX_SKIP_SECONDS = 60
DEFAULT_VOLUME_STEP = 4  # 4% = 1 exact Android step on Pixel 9 (0..25)
MIN_VOLUME_STEP = 4
MAX_VOLUME_STEP = 20
MAX_LOG_ENTRIES = 50
SEEK_COALESCE_DELAY = 0.22
SEEK_MAX_WAIT = 0.65

VALID_TRIGGERS = (
    "None",
    # Single presses
    "L4",
    "L5",
    "R4",
    "R5",
    # Cross-hand & ergonomic chords (Hold modifier + tap button)
    "L4+R4",
    "L4+R5",
    "L4+L5",
    "R4+L4",
    "R4+L5",
    "R4+R5",
    # Long presses (>= 450 ms)
    "Hold L4",
    "Hold L5",
    "Hold R4",
    "Hold R5",
    # Double taps (within 280 ms)
    "2x L4",
    "2x L5",
    "2x R4",
    "2x R5",
)

VALID_ACTIONS = (
    "back",
    "forward",
    "playPause",
    "volumeUp",
    "volumeDown",
    "mute",
    "nextTrack",
    "prevTrack",
)

ACTION_LABELS = {
    "back": "Seek back",
    "forward": "Seek forward",
    "playPause": "Play/Pause",
    "volumeUp": "Volume up",
    "volumeDown": "Volume down",
    "mute": "Mute/Unmute",
    "nextTrack": "Next track",
    "prevTrack": "Previous track",
}

# Recommended conflict-free defaults:
# - L5 / R5 / R4 stay 0 ms instant with rapid repeat seeking preserved.
# - L4 acts as a cross-hand Shift key (tap alone = Mute/Unmute).
# - L4 + R4 (upper right) = Volume Up, L4 + R5 (lower right) = Volume Down.
DEFAULT_BINDINGS: Dict[str, str] = {
    "back": "L5",
    "forward": "R5",
    "playPause": "R4",
    "volumeUp": "L4+R4",
    "volumeDown": "L4+R5",
    "mute": "L4",
    "nextTrack": "None",
    "prevTrack": "None",
}

MPRIS_PREFIX = "org.mpris.MediaPlayer2.kdeconnect.mpris_"
KDECONNECT_DEST = "org.kde.kdeconnect"
KDECONNECT_DAEMON_PATH = "/modules/kdeconnect"
KDECONNECT_DAEMON_IFACE = "org.kde.kdeconnect.daemon"
KDECONNECT_DEVICE_IFACE = "org.kde.kdeconnect.device"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_ROOT_IFACE = "org.mpris.MediaPlayer2"
MPRIS_PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

# Confirmed working ADB keyevents.
# Do NOT use 89/90 (they only open the seek bar).
ADB_KEY_BACK = "21"
ADB_KEY_FORWARD = "22"
ADB_KEY_PLAY_PAUSE = "85"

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


def _parse_adb_foreground_app(dumpsys_output: str) -> Tuple[Optional[str], bool]:
    """Extract friendly foreground app name and whether it looks like a file manager."""
    m = re.search(r"mCurrentFocus=Window\{[^\}]*\s([A-Za-z0-9._]+)/([A-Za-z0-9._$]+)", dumpsys_output)
    if not m:
        m = re.search(r"mFocusedApp=ActivityRecord\{[^\}]*\s([A-Za-z0-9._]+)/([A-Za-z0-9._$]+)", dumpsys_output)
    if not m:
        return None, False
    pkg, activity = m.group(1), m.group(2)
    if pkg in KNOWN_ANDROID_APPS:
        return KNOWN_ANDROID_APPS[pkg]
    low = f"{pkg} {activity}".lower()
    is_fm = any(tok in low for tok in ("filemanager", "filepreview", "myfiles", "files", "explorer"))
    label = pkg.rsplit(".", 1)[-1].replace("_", " ").title()
    return label, is_fm


def _unescape_gdbus_string(raw: str, quote: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        ch = match.group(1)
        if ch in ("\\", "'", '"'):
            return ch
        if ch == "n":
            return "\n"
        if ch == "t":
            return "\t"
        if ch == "r":
            return "\r"
        return match.group(0)

    return re.sub(r"\\(.)", _repl, raw)


_GDBUS_STR_RE = re.compile(r"'((?:\\.|[^'\\])*)'|\"((?:\\.|[^\"\\])*)\"")


def _parse_gdbus_string(output: str) -> Optional[str]:
    m = _GDBUS_STR_RE.search(output)
    if not m:
        return None
    if m.group(1) is not None:
        return _unescape_gdbus_string(m.group(1), "'")
    return _unescape_gdbus_string(m.group(2), '"')


def _parse_gdbus_bool(output: str) -> Optional[bool]:
    if "true" in output.lower():
        return True
    if "false" in output.lower():
        return False
    return None


def _parse_gdbus_string_list(output: str) -> List[str]:
    items: List[str] = []
    for m in _GDBUS_STR_RE.finditer(output):
        if m.group(1) is not None:
            items.append(_unescape_gdbus_string(m.group(1), "'"))
        else:
            items.append(_unescape_gdbus_string(m.group(2), '"'))
    return items


def _parse_gdbus_int64(output: str) -> Optional[int]:
    m = re.search(r"int64\s+(-?\d+)", output)
    if not m:
        return None
    return int(m.group(1))


def _parse_gdbus_double(output: str) -> Optional[float]:
    m = re.search(r"(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", output)
    if not m:
        return None
    return float(m.group(1))


def _parse_gdbus_metadata_trackid(output: str) -> str:
    m = re.search(r"'mpris:trackid':\s*<objectpath\s+'([^']+)'>", output)
    return m.group(1) if m else MPRIS_PATH


def _parse_gdbus_metadata_length(output: str) -> Optional[int]:
    m = re.search(r"'mpris:length':\s*<int64\s+(\d+)>", output)
    return int(m.group(1)) if m else None


def _parse_gdbus_meta_string(output: str, key: str) -> Optional[str]:
    m = re.search(
        rf"'{re.escape(key)}':\s*<(?:'((?:\\.|[^'\\])*)'|\"((?:\\.|[^\"\\])*)\")>",
        output,
    )
    if not m:
        return None
    if m.group(1) is not None:
        return _unescape_gdbus_string(m.group(1), "'").strip()
    return _unescape_gdbus_string(m.group(2), '"').strip()


def _parse_gdbus_meta_artist(output: str) -> Optional[str]:
    m = re.search(r"'xesam:artist':\s*<\[(.*?)\]>", output)
    if not m:
        return None
    items = [s.strip() for s in _parse_gdbus_string_list(m.group(1))]
    items = [i for i in items if i]
    return ", ".join(items) if items else None


def _parse_adb_volume(output: str) -> Optional[Tuple[int, int]]:
    m = re.search(r"volume is\s+(\d+)\s+in range\s+\[0\.\.(\d+)\]", output)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _seek_moved_position(
    pos_before: int,
    pos_after: int,
    offset_us: int,
    length_us: Optional[int],
    elapsed_s: float,
) -> bool:
    natural_us = int(max(0.0, elapsed_s) * 1_000_000)
    delta = pos_after - pos_before
    if offset_us > 0:
        if length_us is not None and length_us > 0 and pos_before >= length_us - 2_000_000:
            return True
        threshold = natural_us + min(int(offset_us * 0.4), 3_000_000) + 1_000_000
        return delta >= threshold
    if pos_before <= 2_000_000:
        return True
    return delta <= -1_000_000


def _sanitize_bindings(raw: Any) -> Dict[str, str]:
    bindings = dict(DEFAULT_BINDINGS)
    if not isinstance(raw, dict):
        return bindings
    used: set[str] = set()
    # Apply explicit values from saved settings first, filling missing actions with defaults only if unused.
    for action in VALID_ACTIONS:
        val = raw.get(action, DEFAULT_BINDINGS[action])
        if val not in VALID_TRIGGERS:
            val = DEFAULT_BINDINGS[action]
        if val != "None" and val in used:
            val = "None"
        if val != "None":
            used.add(val)
        bindings[action] = val
    return bindings


KDECONNECT_RESTART_BACKOFFS = (1.0, 2.0, 5.0, 10.0, 30.0)
KDECONNECT_HEALTHY_UPTIME = 60.0


class Plugin:
    def __init__(self) -> None:
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.enabled: bool = False
        self.skip_seconds: int = DEFAULT_SKIP_SECONDS
        self.volume_step: int = DEFAULT_VOLUME_STEP
        self.bindings: Dict[str, str] = dict(DEFAULT_BINDINGS)
        self.phone_status: str = "Off"
        self.phone_name: Optional[str] = None
        self.player_name: Optional[str] = None
        self.volume_percent: Optional[int] = None
        self.title: Optional[str] = None
        self.artist: Optional[str] = None
        self.playback_status: str = "Unknown"
        self.position_seconds: float = 0.0
        self.duration_seconds: float = 0.0
        self.can_seek: bool = False
        self.kdeconnect_running: bool = False
        self.adb_available: bool = False
        self.adb_device: Optional[str] = None
        self.foreground_app: Optional[str] = None
        self.is_file_manager: bool = False

        self._pre_mute_volume: Optional[int] = None
        self._logs: Deque[Dict[str, str]] = deque(maxlen=MAX_LOG_ENTRIES)
        self._kdeconnect_proc: Optional[asyncio.subprocess.Process] = None
        self._kdeconnect_monitor_task: Optional[asyncio.Task[None]] = None
        self._kdeconnect_stderr: Deque[str] = deque(maxlen=20)
        self._kdeconnect_restart_attempt: int = 0
        self._started_kdeconnect: bool = False
        self._startup_refresh_task: Optional[asyncio.Task[None]] = None

        self._pending_seek_steps: int = 0
        self._first_pending_ts: Optional[float] = None
        self._seek_flush_task: Optional[asyncio.Task[None]] = None
        self._command_lock = asyncio.Lock()

        self._cached_mpris_svc: Optional[str] = None
        self._seek_noop_players: set[str] = set()
        self.sender = SendToPhoneManager(
            user_home=decky.DECKY_USER_HOME or os.environ.get("HOME", "/home/deck"),
            find_adb=self._find_adb,
            get_adb_device=self._get_adb_device,
            list_paired_phones=self._list_paired_phones,
            is_kdeconnect_on_bus=self._is_kdeconnect_on_bus,
            run_cmd=self._run_cmd,
            user_env=self._user_env,
            log=self._log,
            emit_send_state=self._emit_send_state,
        )

    async def _emit_send_state(self, state: Dict[str, Any]) -> None:
        try:
            await decky.emit("pmc_send_state", state)
        except Exception:
            decky.logger.exception("Failed to emit pmc_send_state")

    def _find_adb(self) -> Optional[str]:
        found = shutil.which("adb")
        if found:
            return found
        home = decky.DECKY_USER_HOME or os.environ.get("HOME", "/home/deck")
        for candidate in (
            os.path.join(home, ".local", "bin", "adb"),
            os.path.join(home, ".local", "opt", "platform-tools", "adb"),
        ):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return None

    def _user_env(self) -> Dict[str, str]:
        uid = os.getuid()
        runtime_dir = f"/run/user/{uid}"
        env = dict(os.environ)
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime_dir}/bus"
        env["XDG_RUNTIME_DIR"] = runtime_dir
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["HOME"] = decky.DECKY_USER_HOME or env.get("HOME", "/home/deck")
        return env

    def _snapshot(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "skipSeconds": self.skip_seconds,
            "volumeStep": self.volume_step,
            "bindings": dict(self.bindings),
            "phoneStatus": self.phone_status,
            "phoneName": self.phone_name,
            "playerName": self.player_name,
            "volumePercent": self.volume_percent,
            "title": self.title,
            "artist": self.artist,
            "playbackStatus": self.playback_status,
            "positionSeconds": round(self.position_seconds, 1),
            "durationSeconds": round(self.duration_seconds, 1),
            "canSeek": self.can_seek,
            "kdeconnectRunning": self.kdeconnect_running,
            "adbAvailable": self.adb_available,
            "adbDevice": self.adb_device,
            "foregroundApp": self.foreground_app,
            "isFileManager": self.is_file_manager,
            "logs": list(self._logs),
        }

    async def _emit_state(self) -> None:
        try:
            await decky.emit("pmc_state", self._snapshot())
        except Exception:
            decky.logger.exception("Failed to emit pmc_state")

    def _add_log(self, level: str, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        entry = {"ts": ts, "level": level, "msg": msg}
        self._logs.append(entry)
        if level == "error":
            decky.logger.error(msg)
        elif level == "warn":
            decky.logger.warning(msg)
        else:
            decky.logger.info(msg)

    async def _log(self, level: str, msg: str) -> None:
        self._add_log(level, msg)
        await self._emit_state()

    def _load_settings(self) -> None:
        try:
            if os.path.exists(SETTINGS_FILE):
                with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.enabled = bool(data.get("enabled", False))
                raw_skip = int(data.get("skip_seconds", DEFAULT_SKIP_SECONDS))
                self.skip_seconds = max(MIN_SKIP_SECONDS, min(MAX_SKIP_SECONDS, raw_skip))
                raw_vol = int(data.get("volume_step", DEFAULT_VOLUME_STEP))
                self.volume_step = max(MIN_VOLUME_STEP, min(MAX_VOLUME_STEP, raw_vol))
                if "bindings" in data:
                    self.bindings = _sanitize_bindings(data["bindings"])
                if isinstance(data.get("videos_folder"), str):
                    self.sender.set_folder(data["videos_folder"])
                if "play_after_send" in data:
                    self.sender.set_play_after_send(bool(data["play_after_send"]))
        except Exception as exc:
            self._add_log("warn", f"Could not load settings: {exc}")

    def _save_settings(self) -> None:
        try:
            os.makedirs(decky.DECKY_PLUGIN_SETTINGS_DIR, exist_ok=True)
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "enabled": self.enabled,
                        "skip_seconds": self.skip_seconds,
                        "volume_step": self.volume_step,
                        "bindings": dict(self.bindings),
                        "videos_folder": self.sender.videos_folder,
                        "play_after_send": self.sender.play_after_send,
                    },
                    f,
                    indent=2,
                )
        except Exception as exc:
            self._add_log("warn", f"Could not save settings: {exc}")

    async def _run_cmd(
        self,
        args: List[str],
        timeout: float = 4.0,
        use_user_env: bool = True,
    ) -> Tuple[int, str, str]:
        env = self._user_env() if use_user_env else None
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                return -1, "", f"Timed out after {timeout}s"
            return (
                proc.returncode if proc.returncode is not None else -1,
                stdout_b.decode("utf-8", errors="replace").strip(),
                stderr_b.decode("utf-8", errors="replace").strip(),
            )
        except FileNotFoundError:
            return 127, "", f"Command not found: {args[0]}"
        except Exception as exc:
            return -1, "", str(exc)

    async def _gdbus_call(
        self,
        dest: str,
        obj_path: str,
        method: str,
        args: Optional[List[str]] = None,
        timeout: float = 3.0,
    ) -> Tuple[int, str, str]:
        cmd = [
            "gdbus",
            "call",
            "--session",
            "--dest",
            dest,
            "--object-path",
            obj_path,
            "--method",
            method,
        ]
        if args:
            cmd.append("--")
            cmd.extend(args)
        return await self._run_cmd(cmd, timeout=timeout)

    async def _get_adb_device(self) -> Optional[str]:
        adb = self._find_adb()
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

    async def _is_other_kdeconnect_running(self) -> bool:
        if await self._is_kdeconnect_on_bus():
            return False
        rc, out, _ = await self._run_cmd(["pgrep", "-x", "kdeconnectd"], timeout=2.0, use_user_env=False)
        return rc == 0 and bool(out.strip())

    async def _connect_adb_mdns(self) -> Optional[str]:
        adb = self._find_adb()
        if not adb:
            return None
        dev = await self._get_adb_device()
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
                        dev = await self._get_adb_device()
                        if dev:
                            return dev
        return None

    async def reconnect_phone(self) -> Dict[str, Any]:
        if not self.enabled:
            return self._snapshot()

        if not await self._is_kdeconnect_on_bus():
            if await self._is_other_kdeconnect_running():
                await self._log(
                    "info", "Taking over kdeconnectd from another session (port 1716)..."
                )
                await self._run_cmd(["pkill", "-x", "kdeconnectd"], timeout=2.5, use_user_env=False)
                await asyncio.sleep(0.6)
            await self._start_kdeconnect()
            await asyncio.sleep(0.8)

        if await self._is_kdeconnect_on_bus():
            await self._run_cmd(["kdeconnect-cli", "--refresh"], timeout=4.0, use_user_env=True)

        adb_dev = await self._connect_adb_mdns()
        if adb_dev:
            await self._log("info", "ADB connected")

        await self._refresh_status()
        if self._cached_mpris_svc:
            await self._log("info", f"Reconnected: {self.phone_status}")
        else:
            await self._log("info", f"Reconnect complete: {self.phone_status}")
        return self._snapshot()

    async def _is_kdeconnect_on_bus(self) -> bool:
        rc, out, _ = await self._gdbus_call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus.NameHasOwner",
            [KDECONNECT_DEST],
            timeout=2.0,
        )
        return rc == 0 and (_parse_gdbus_bool(out) is True)

    async def _monitor_kdeconnect(self, proc: asyncio.subprocess.Process) -> None:
        started_at = time.monotonic()
        try:
            if proc.stderr is not None:
                while True:
                    line = await proc.stderr.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", errors="replace").strip()
                    if text:
                        self._kdeconnect_stderr.append(text[:200])
            rc = await proc.wait()
        except asyncio.CancelledError:
            return

        if not self.enabled or not self._started_kdeconnect or self._kdeconnect_proc is not proc:
            return

        self._kdeconnect_proc = None
        self._started_kdeconnect = False
        self.kdeconnect_running = False
        self._cached_mpris_svc = None

        if time.monotonic() - started_at >= KDECONNECT_HEALTHY_UPTIME:
            self._kdeconnect_restart_attempt = 0

        idx = min(self._kdeconnect_restart_attempt, len(KDECONNECT_RESTART_BACKOFFS) - 1)
        delay = KDECONNECT_RESTART_BACKOFFS[idx]
        self._kdeconnect_restart_attempt += 1

        last_err = self._kdeconnect_stderr[-1] if self._kdeconnect_stderr else ""
        detail = f": {last_err}" if last_err else ""
        await self._log(
            "warn",
            f"kdeconnectd exited (code {rc}){detail}; restarting in {delay:.0f}s",
        )

        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

        if not self.enabled:
            return

        await self._start_kdeconnect()
        await self._refresh_status()
        await self._emit_state()

    async def _start_kdeconnect(self) -> None:
        if await self._is_kdeconnect_on_bus():
            self.kdeconnect_running = True
            self._started_kdeconnect = False
            self._add_log("info", "KDE Connect already running on user D-Bus")
            return

        if self._kdeconnect_proc and self._kdeconnect_proc.returncode is None:
            self.kdeconnect_running = True
            return

        if self._kdeconnect_monitor_task and not self._kdeconnect_monitor_task.done():
            current = asyncio.current_task()
            if self._kdeconnect_monitor_task is not current:
                self._kdeconnect_monitor_task.cancel()
            self._kdeconnect_monitor_task = None

        self._kdeconnect_stderr.clear()
        try:
            env = self._user_env()
            proc = await asyncio.create_subprocess_exec(
                "/usr/bin/kdeconnectd",
                "--replace",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
            self._kdeconnect_proc = proc
            self._started_kdeconnect = True
            self.kdeconnect_running = True
            self._add_log("info", f"Started kdeconnectd (PID {proc.pid})")
            loop = self.loop or asyncio.get_running_loop()
            self._kdeconnect_monitor_task = loop.create_task(self._monitor_kdeconnect(proc))
        except Exception as exc:
            self.kdeconnect_running = False
            self._add_log("error", f"Failed to start kdeconnectd: {exc}")

    async def _stop_kdeconnect(self) -> None:
        if self._startup_refresh_task and not self._startup_refresh_task.done():
            self._startup_refresh_task.cancel()
            self._startup_refresh_task = None

        if self._kdeconnect_monitor_task and not self._kdeconnect_monitor_task.done():
            self._kdeconnect_monitor_task.cancel()
            try:
                await self._kdeconnect_monitor_task
            except asyncio.CancelledError:
                pass
        self._kdeconnect_monitor_task = None
        self._kdeconnect_restart_attempt = 0

        self._cached_mpris_svc = None

        if self._started_kdeconnect and self._kdeconnect_proc:
            proc = self._kdeconnect_proc
            self._started_kdeconnect = False
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except Exception:
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.5)
                except asyncio.TimeoutError:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception:
                        pass
                self._add_log("info", f"Stopped kdeconnectd (PID {proc.pid})")
            self._kdeconnect_proc = None
        self.kdeconnect_running = await self._is_kdeconnect_on_bus()

    async def _list_paired_phones(self) -> List[Dict[str, Any]]:
        rc, out, _ = await self._gdbus_call(
            KDECONNECT_DEST,
            KDECONNECT_DAEMON_PATH,
            f"{KDECONNECT_DAEMON_IFACE}.devices",
            ["false", "true"],
            timeout=2.5,
        )
        if rc != 0:
            return []
        device_ids = _parse_gdbus_string_list(out)
        phones: List[Dict[str, Any]] = []
        for dev_id in device_ids:
            dev_path = f"{KDECONNECT_DAEMON_PATH}/devices/{dev_id}"
            rc_t, out_t, _ = await self._gdbus_call(
                KDECONNECT_DEST, dev_path, f"{PROPS_IFACE}.Get", [KDECONNECT_DEVICE_IFACE, "type"]
            )
            if rc_t != 0 or _parse_gdbus_string(out_t) != "phone":
                continue
            rc_n, out_n, _ = await self._gdbus_call(
                KDECONNECT_DEST, dev_path, f"{PROPS_IFACE}.Get", [KDECONNECT_DEVICE_IFACE, "name"]
            )
            rc_r, out_r, _ = await self._gdbus_call(
                KDECONNECT_DEST,
                dev_path,
                f"{PROPS_IFACE}.Get",
                [KDECONNECT_DEVICE_IFACE, "isReachable"],
            )
            phones.append(
                {
                    "id": dev_id,
                    "name": _parse_gdbus_string(out_n) or dev_id,
                    "reachable": _parse_gdbus_bool(out_r) is True,
                }
            )
        return phones

    async def _list_mpris_services(self) -> List[str]:
        rc, out, _ = await self._gdbus_call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus.ListNames",
            timeout=2.5,
        )
        if rc != 0:
            return []
        return [s for s in _parse_gdbus_string_list(out) if s.startswith(MPRIS_PREFIX)]

    async def _find_phone_mpris(
        self, phones: Optional[List[Dict[str, Any]]] = None
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        if phones is None:
            phones = await self._list_paired_phones()
        phone_names = [p["name"] for p in phones if p["reachable"]] or [p["name"] for p in phones]

        svcs = await self._list_mpris_services()
        if not svcs:
            self._cached_mpris_svc = None
            return None, None, None

        if self._cached_mpris_svc in svcs:
            svcs.remove(self._cached_mpris_svc)
            svcs.insert(0, self._cached_mpris_svc)

        matches: List[Tuple[str, str, str]] = []
        fallback_candidates: List[Tuple[str, str, str]] = []
        for svc in svcs:
            rc, out, _ = await self._gdbus_call(
                svc, MPRIS_PATH, f"{PROPS_IFACE}.Get", [MPRIS_ROOT_IFACE, "Identity"], timeout=2.0
            )
            if rc != 0:
                continue
            identity = _parse_gdbus_string(out) or ""
            player = identity.rsplit(" - ", 1)[0] if " - " in identity else identity
            matched_phone: Optional[str] = None
            for name in phone_names:
                if identity.endswith(f" - {name}") or identity == name:
                    matched_phone = name
                    break
            if matched_phone is not None:
                matches.append((svc, matched_phone, player))
            elif len(phone_names) == 0:
                fallback_candidates.append((svc, identity, player))

        candidates = matches or fallback_candidates
        if not candidates:
            self._cached_mpris_svc = None
            return None, None, None

        if len(candidates) > 1:
            for svc, phone, player in candidates:
                rc_s, out_s, _ = await self._gdbus_call(
                    svc,
                    MPRIS_PATH,
                    f"{PROPS_IFACE}.Get",
                    [MPRIS_PLAYER_IFACE, "PlaybackStatus"],
                    timeout=2.0,
                )
                if rc_s == 0 and _parse_gdbus_string(out_s) == "Playing":
                    self._cached_mpris_svc = svc
                    return svc, phone, player

        chosen = candidates[0]
        self._cached_mpris_svc = chosen[0]
        return chosen

    async def _get_mpris_volume(self, svc: str) -> Optional[int]:
        rc, out, _ = await self._gdbus_call(
            svc,
            MPRIS_PATH,
            f"{PROPS_IFACE}.Get",
            [MPRIS_PLAYER_IFACE, "Volume"],
            timeout=2.0,
        )
        if rc != 0:
            return None
        val = _parse_gdbus_double(out)
        if val is None or val < 0:
            return None
        return max(0, min(100, round(val * 100)))

    async def _set_mpris_volume(self, svc: str, percent: int) -> bool:
        clamped = max(0, min(100, int(percent)))
        rc, _, _ = await self._gdbus_call(
            svc,
            MPRIS_PATH,
            f"{PROPS_IFACE}.Set",
            [MPRIS_PLAYER_IFACE, "Volume", f"<double {clamped / 100.0:.2f}>"],
            timeout=2.5,
        )
        return rc == 0

    async def _get_adb_volume(self) -> Optional[Tuple[int, int]]:
        adb = self._find_adb()
        serial = await self._get_adb_device() if adb else None
        if not adb or not serial:
            return None
        rc, out, _ = await self._run_cmd(
            [adb, "-s", serial, "shell", "cmd", "media_session", "volume", "--stream", "3", "--get"],
            timeout=3.0,
            use_user_env=True,
        )
        if rc != 0:
            return None
        return _parse_adb_volume(out)

    async def _set_adb_volume_percent(self, percent: int) -> bool:
        adb = self._find_adb()
        serial = await self._get_adb_device() if adb else None
        info = await self._get_adb_volume()
        if not adb or not serial or not info:
            return False
        _, max_vol = info
        target = max(0, min(max_vol, round((max(0, min(100, percent)) / 100.0) * max_vol)))
        rc, _, _ = await self._run_cmd(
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
                str(target),
            ],
            timeout=3.0,
            use_user_env=True,
        )
        return rc == 0

    async def _adjust_adb_volume(self, delta_pct: int) -> bool:
        adb = self._find_adb()
        serial = await self._get_adb_device() if adb else None
        if not adb or not serial:
            return False
        direction = "raise" if delta_pct > 0 else "lower"
        steps = max(1, round(abs(delta_pct) / 4))
        for _ in range(steps):
            rc, _, _ = await self._run_cmd(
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
                return False
        info = await self._get_adb_volume()
        if info and info[1] > 0:
            self.volume_percent = round((info[0] / info[1]) * 100)
        return True

    def _clear_media_state(self) -> None:
        self.title = None
        self.artist = None
        self.playback_status = "Unknown"
        self.position_seconds = 0.0
        self.duration_seconds = 0.0
        self.can_seek = False

    async def _refresh_media_state(self, svc: str) -> None:
        rc_m, out_m, _ = await self._gdbus_call(
            svc,
            MPRIS_PATH,
            f"{PROPS_IFACE}.GetAll",
            [MPRIS_PLAYER_IFACE],
            timeout=2.0,
        )
        if rc_m != 0:
            self._clear_media_state()
            return
        self.title = _parse_gdbus_meta_string(out_m, "xesam:title") or None
        self.artist = _parse_gdbus_meta_artist(out_m)
        status_m = re.search(
            r"'PlaybackStatus':\s*<(?:'([^']*)'|\"([^\"]*)\")>", out_m
        )
        self.playback_status = (
            (status_m.group(1) if status_m.group(1) is not None else status_m.group(2))
            if status_m
            else "Unknown"
        )
        pos_m = re.search(r"'Position':\s*<int64\s+(-?\d+)>", out_m)
        self.position_seconds = max(0.0, int(pos_m.group(1)) / 1_000_000.0) if pos_m else 0.0
        length_us = _parse_gdbus_metadata_length(out_m)
        self.duration_seconds = max(0.0, length_us / 1_000_000.0) if length_us else 0.0
        can_seek_m = re.search(r"'CanSeek':\s*<(true|false)>", out_m)
        self.can_seek = (can_seek_m.group(1) == "true") if can_seek_m else False
        vol_m = re.search(r"'Volume':\s*<(-?\d+(?:\.\d+)?)>", out_m)
        if vol_m:
            v = float(vol_m.group(1))
            if v >= 0:
                self.volume_percent = max(0, min(100, round(v * 100)))

    async def _get_adb_foreground_app(self) -> Tuple[Optional[str], bool]:
        adb = self._find_adb()
        serial = self.adb_device
        if not adb or not serial:
            return None, False
        rc, out, _ = await self._run_cmd(
            [adb, "-s", serial, "shell", "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'"],
            timeout=3.0,
            use_user_env=True,
        )
        if rc != 0:
            return None, False
        return _parse_adb_foreground_app(out)

    async def _refresh_status(self) -> None:
        self.adb_available = self._find_adb() is not None

        if not self.enabled:
            self.adb_device = None
            self.foreground_app = None
            self.is_file_manager = False
            self.kdeconnect_running = await self._is_kdeconnect_on_bus()
            self.phone_status = "Off"
            self.phone_name = None
            self.player_name = None
            self.volume_percent = None
            self._clear_media_state()
            return

        self.adb_device = await self._get_adb_device() if self.adb_available else None

        on_bus = await self._is_kdeconnect_on_bus()
        self.kdeconnect_running = on_bus
        if not on_bus:
            if self._kdeconnect_proc and self._kdeconnect_proc.returncode is not None:
                if self._kdeconnect_stderr:
                    self._add_log("error", f"kdeconnectd exited: {self._kdeconnect_stderr[-1][:140]}")
                self._kdeconnect_proc = None
                self._started_kdeconnect = False
            self.foreground_app, self.is_file_manager = (
                await self._get_adb_foreground_app() if self.adb_device else (None, False)
            )
            if self.foreground_app:
                self.phone_status = f"{self.foreground_app} (ADB)"
            elif await self._is_other_kdeconnect_running():
                self.phone_status = "KDE Connect busy (other session — tap Reconnect)"
            else:
                self.phone_status = "KDE Connect unavailable (tap Reconnect)"
            self.phone_name = None
            self.player_name = None
            self.volume_percent = None
            self._clear_media_state()
            return

        phones = await self._list_paired_phones()
        reachable = [p for p in phones if p["reachable"]]
        svc, mpris_phone, player = await self._find_phone_mpris(phones)

        if svc:
            self.phone_name = mpris_phone
            self.player_name = player
            self.foreground_app = player
            self.is_file_manager = False
            self.phone_status = f"Connected: {mpris_phone} ({player})"
            await self._refresh_media_state(svc)
        elif reachable:
            self.phone_name = reachable[0]["name"]
            self.player_name = None
            self.foreground_app, self.is_file_manager = (
                await self._get_adb_foreground_app() if self.adb_device else (None, False)
            )
            if self.foreground_app:
                self.phone_status = f"{reachable[0]['name']} · {self.foreground_app} (ADB)"
            else:
                self.phone_status = f"Reachable: {reachable[0]['name']} (no player)"
            self._clear_media_state()
            info = await self._get_adb_volume()
            self.volume_percent = round((info[0] / info[1]) * 100) if info and info[1] > 0 else None
        elif phones:
            self.phone_name = phones[0]["name"]
            self.player_name = None
            self.foreground_app = None
            self.is_file_manager = False
            self.phone_status = f"Unreachable: {phones[0]['name']}"
            self._clear_media_state()
            self.volume_percent = None
        else:
            self.phone_name = None
            self.player_name = None
            self.foreground_app = None
            self.is_file_manager = False
            self.phone_status = "No paired phone found"
            self._clear_media_state()
            self.volume_percent = None

    async def _startup_refresh_burst(self) -> None:
        try:
            for delay in (0.6, 1.2, 2.0, 3.0):
                await asyncio.sleep(delay)
                if not self.enabled:
                    return
                await self._refresh_status()
                await self._emit_state()
                if self._cached_mpris_svc:
                    return
        except asyncio.CancelledError:
            return

    async def _try_adb_seek(self, steps: int) -> bool:
        adb = self._find_adb()
        if not adb:
            await self._log(
                "warn",
                "ADB fallback not installed (optional: fixes seek in apps without MPRIS support)",
            )
            return False

        serial = await self._get_adb_device()
        if not serial:
            await self._log(
                "warn",
                "ADB fallback not connected (connect via Wireless Debugging + Reconnect to fix seek in apps without MPRIS)",
            )
            return False

        keyevent = ADB_KEY_FORWARD if steps > 0 else ADB_KEY_BACK
        count = abs(steps)
        direction = "forward" if steps > 0 else "back"
        for _ in range(count):
            rc, _, err = await self._run_cmd(
                [adb, "-s", serial, "shell", "input", "keyevent", keyevent],
                timeout=3.0,
                use_user_env=True,
            )
            if rc != 0:
                await self._log("error", f"ADB keyevent {keyevent} failed: {err or f'exit {rc}'}")
                return False
        await self._log("info", f"ADB fallback {direction}: keyevent {keyevent} x{count} ({serial})")
        return True

    async def _get_mpris_position(self, svc: str) -> Optional[int]:
        rc, out, _ = await self._gdbus_call(
            svc,
            MPRIS_PATH,
            f"{PROPS_IFACE}.Get",
            [MPRIS_PLAYER_IFACE, "Position"],
            timeout=2.0,
        )
        if rc != 0:
            return None
        return _parse_gdbus_int64(out)

    async def _get_mpris_metadata(self, svc: str) -> Tuple[str, Optional[int]]:
        rc, out, _ = await self._gdbus_call(
            svc,
            MPRIS_PATH,
            f"{PROPS_IFACE}.Get",
            [MPRIS_PLAYER_IFACE, "Metadata"],
            timeout=2.0,
        )
        if rc != 0:
            return MPRIS_PATH, None
        return _parse_gdbus_metadata_trackid(out), _parse_gdbus_metadata_length(out)

    async def _try_mpris_set_position(
        self,
        svc: str,
        phone: Optional[str],
        player: Optional[str],
        offset_us: int,
        label: str,
        pos_before: Optional[int] = None,
        track_id: Optional[str] = None,
        length_us: Optional[int] = None,
    ) -> bool:
        if pos_before is None:
            pos_before = await self._get_mpris_position(svc)
        if pos_before is None:
            return False
        if track_id is None:
            track_id, meta_len = await self._get_mpris_metadata(svc)
            if length_us is None:
                length_us = meta_len
        target = max(0, pos_before + offset_us)
        if length_us is not None and length_us > 0:
            target = min(target, length_us)
        rc, _, err = await self._gdbus_call(
            svc,
            MPRIS_PATH,
            f"{MPRIS_PLAYER_IFACE}.SetPosition",
            [track_id, str(target)],
            timeout=3.0,
        )
        if rc == 0:
            await self._log("info", f"MPRIS SetPosition {label} ({phone} / {player})")
            return True
        await self._log(
            "warn", f"MPRIS SetPosition {label} failed ({err or f'exit {rc}'}), trying ADB"
        )
        return False

    async def _execute_seek(self, steps: int) -> None:
        if steps == 0:
            return
        total_seconds = steps * self.skip_seconds
        offset_us = int(total_seconds * 1_000_000)
        label = f"+{total_seconds}s" if total_seconds > 0 else f"{total_seconds}s"

        async with self._command_lock:
            svc, phone, player = await self._find_phone_mpris()
            if svc:
                rc_cs, out_cs, _ = await self._gdbus_call(
                    svc,
                    MPRIS_PATH,
                    f"{PROPS_IFACE}.Get",
                    [MPRIS_PLAYER_IFACE, "CanSeek"],
                    timeout=2.0,
                )
                can_seek = _parse_gdbus_bool(out_cs) if rc_cs == 0 else None
                if can_seek is False:
                    await self._log(
                        "warn", f"MPRIS CanSeek=false on {phone} ({player}), trying ADB"
                    )
                    await self._try_adb_seek(steps)
                    return

                player_key = f"{phone or ''}:{player or ''}"
                if player_key in self._seek_noop_players:
                    if await self._try_mpris_set_position(svc, phone, player, offset_us, label):
                        return
                    await self._try_adb_seek(steps)
                    return

                pos_before = await self._get_mpris_position(svc)
                track_id, length_us = await self._get_mpris_metadata(svc)
                t_before = time.monotonic()

                rc, _, err = await self._gdbus_call(
                    svc,
                    MPRIS_PATH,
                    f"{MPRIS_PLAYER_IFACE}.Seek",
                    [str(offset_us)],
                    timeout=3.0,
                )
                if rc == 0:
                    if pos_before is not None:
                        await asyncio.sleep(0.45)
                        pos_after = await self._get_mpris_position(svc)
                        elapsed = time.monotonic() - t_before
                        if pos_after is not None and not _seek_moved_position(
                            pos_before, pos_after, offset_us, length_us, elapsed
                        ):
                            self._seek_noop_players.add(player_key)
                            await self._log(
                                "warn",
                                f"MPRIS Seek ignored by {phone} / {player}; switching to SetPosition",
                            )
                            if await self._try_mpris_set_position(
                                svc,
                                phone,
                                player,
                                offset_us,
                                label,
                                pos_before=pos_after,
                                track_id=track_id,
                                length_us=length_us,
                            ):
                                return
                            await self._try_adb_seek(steps)
                            return
                    await self._log("info", f"MPRIS Seek {label} ({phone} / {player})")
                    return

                await self._log(
                    "warn", f"MPRIS Seek {label} failed ({err or f'exit {rc}'}), trying SetPosition"
                )
                if await self._try_mpris_set_position(
                    svc,
                    phone,
                    player,
                    offset_us,
                    label,
                    pos_before=pos_before,
                    track_id=track_id,
                    length_us=length_us,
                ):
                    return
            else:
                await self._log("warn", f"No phone MPRIS player for Seek {label}, trying ADB")

            await self._try_adb_seek(steps)

    async def _flush_pending_seek(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        steps = self._pending_seek_steps
        self._pending_seek_steps = 0
        self._first_pending_ts = None
        self._seek_flush_task = None
        if steps != 0 and self.enabled:
            await self._execute_seek(steps)

    async def _execute_volume_delta(self, delta_pct: int) -> None:
        async with self._command_lock:
            svc, phone, _ = await self._find_phone_mpris()
            if svc:
                cur = await self._get_mpris_volume(svc)
                if cur is not None:
                    target = max(0, min(100, cur + delta_pct))
                    if await self._set_mpris_volume(svc, target):
                        self.volume_percent = target
                        await self._log("info", f"Volume {cur}% → {target}% ({phone})")
                        return
            if await self._adjust_adb_volume(delta_pct):
                sign = "+" if delta_pct > 0 else ""
                vol_txt = f" → {self.volume_percent}%" if self.volume_percent is not None else ""
                await self._log("info", f"ADB Volume {sign}{delta_pct}%{vol_txt}")
                return
            await self._log("warn", "Volume adjustment failed (no MPRIS/ADB)")

    async def _execute_mute_toggle(self) -> None:
        async with self._command_lock:
            svc, phone, _ = await self._find_phone_mpris()
            cur: Optional[int] = await self._get_mpris_volume(svc) if svc else None
            if cur is None:
                info = await self._get_adb_volume()
                cur = round((info[0] / info[1]) * 100) if info and info[1] > 0 else None

            if cur is None:
                await self._log("warn", "Mute failed (could not read volume)")
                return

            if cur > 0:
                self._pre_mute_volume = cur
                target = 0
                action_word = "Muted"
            else:
                target = self._pre_mute_volume if self._pre_mute_volume and self._pre_mute_volume > 0 else 40
                action_word = f"Unmuted → {target}%"

            ok = False
            if svc:
                ok = await self._set_mpris_volume(svc, target)
            if not ok:
                ok = await self._set_adb_volume_percent(target)

            if ok:
                self.volume_percent = target
                where = f" ({phone})" if phone else ""
                await self._log("info", f"{action_word}{where}")
            else:
                await self._log("warn", "Mute/Unmute failed (no MPRIS/ADB)")

    async def _try_adb_keyevent(self, keyevent: str, label: str) -> bool:
        adb = self._find_adb()
        if not adb:
            await self._log(
                "warn",
                f"ADB fallback not installed for {label} (optional: fixes apps like file managers without MPRIS)",
            )
            return False

        serial = await self._get_adb_device()
        if not serial:
            await self._log(
                "warn",
                f"ADB fallback not connected for {label} (connect via Wireless Debugging + Reconnect to fix apps like file managers)",
            )
            return False

        rc, _, err = await self._run_cmd(
            [adb, "-s", serial, "shell", "input", "keyevent", keyevent],
            timeout=3.0,
            use_user_env=True,
        )
        if rc != 0:
            await self._log("error", f"ADB keyevent {keyevent} failed: {err or f'exit {rc}'}")
            return False
        await self._log("info", f"ADB fallback {label}: keyevent {keyevent}")
        return True

    async def _execute_simple_mpris(self, method: str, label: str) -> None:
        async with self._command_lock:
            svc, phone, player = await self._find_phone_mpris()
            if not svc:
                if method == "PlayPause":
                    await self._log("warn", "No phone MPRIS player for PlayPause, trying ADB")
                    await self._try_adb_keyevent(ADB_KEY_PLAY_PAUSE, "PlayPause")
                else:
                    await self._log("warn", f"No phone MPRIS player for {label}")
                return
            rc, _, err = await self._gdbus_call(
                svc,
                MPRIS_PATH,
                f"{MPRIS_PLAYER_IFACE}.{method}",
                timeout=3.0,
            )
            if rc == 0:
                await self._log("info", f"MPRIS {label} ({phone} / {player})")
            elif method == "PlayPause":
                await self._log(
                    "warn", f"MPRIS PlayPause failed ({err or f'exit {rc}'}), trying ADB"
                )
                await self._try_adb_keyevent(ADB_KEY_PLAY_PAUSE, "PlayPause")
            else:
                await self._log("error", f"MPRIS {label} failed: {err or f'exit {rc}'}")

    async def _dispatch_action(self, action: str) -> None:
        if action == "back":
            await self._queue_seek(-1)
        elif action == "forward":
            await self._queue_seek(1)
        elif action == "playPause":
            await self._execute_simple_mpris("PlayPause", "PlayPause")
        elif action == "volumeUp":
            await self._execute_volume_delta(self.volume_step)
        elif action == "volumeDown":
            await self._execute_volume_delta(-self.volume_step)
        elif action == "mute":
            await self._execute_mute_toggle()
        elif action == "nextTrack":
            await self._execute_simple_mpris("Next", "Next")
        elif action == "prevTrack":
            await self._execute_simple_mpris("Previous", "Previous")

    async def handle_trigger(self, trigger: str) -> None:
        if not self.enabled or trigger not in VALID_TRIGGERS or trigger == "None":
            return
        action = next((act for act, bound in self.bindings.items() if bound == trigger), None)
        if action:
            await self._dispatch_action(action)

    async def handle_button_press(self, button: str) -> None:
        await self.handle_trigger(button)

    async def adjust_volume(self, direction: int) -> Dict[str, Any]:
        if direction == 0:
            return self._snapshot()
        await self._execute_volume_delta(self.volume_step if direction > 0 else -self.volume_step)
        return self._snapshot()

    async def toggle_mute(self) -> Dict[str, Any]:
        await self._execute_mute_toggle()
        return self._snapshot()

    async def seek_to_position(self, seconds: float) -> Dict[str, Any]:
        async with self._command_lock:
            svc, phone, player = await self._find_phone_mpris()
            if not svc:
                await self._log("warn", "No phone MPRIS player for Seek")
                return self._snapshot()
            track_id, length_us = await self._get_mpris_metadata(svc)
            target_us = max(0, int(float(seconds) * 1_000_000))
            if length_us is not None and length_us > 0:
                target_us = min(target_us, length_us)
            rc, _, err = await self._gdbus_call(
                svc,
                MPRIS_PATH,
                f"{MPRIS_PLAYER_IFACE}.SetPosition",
                [track_id, str(target_us)],
                timeout=3.0,
            )
            if rc == 0:
                self.position_seconds = target_us / 1_000_000.0
                mins, secs = divmod(int(self.position_seconds), 60)
                await self._log("info", f"Seek to {mins}:{secs:02d} ({phone} / {player})")
            else:
                await self._log("error", f"Seek failed: {err or f'exit {rc}'}")
        return self._snapshot()

    async def media_action(self, action: str) -> Dict[str, Any]:
        if not self.enabled:
            return self._snapshot()
        if action == "back":
            await self._execute_seek(-1)
        elif action == "forward":
            await self._execute_seek(1)
        elif action == "playPause":
            await self._execute_simple_mpris("PlayPause", "PlayPause")
        elif action == "nextTrack":
            await self._execute_simple_mpris("Next", "Next")
        elif action == "prevTrack":
            await self._execute_simple_mpris("Previous", "Previous")
        await self._refresh_status()
        await self._emit_state()
        return self._snapshot()

    async def _queue_seek(self, step: int) -> None:
        now = time.monotonic()
        self._pending_seek_steps += step
        if self._first_pending_ts is None:
            self._first_pending_ts = now

        if self._seek_flush_task and not self._seek_flush_task.done():
            self._seek_flush_task.cancel()

        elapsed = now - self._first_pending_ts
        remaining_cap = max(0.0, SEEK_MAX_WAIT - elapsed)
        delay = min(SEEK_COALESCE_DELAY, remaining_cap)
        if self.loop is None:
            self.loop = asyncio.get_running_loop()
        self._seek_flush_task = self.loop.create_task(self._flush_pending_seek(delay))

    async def get_state(self) -> Dict[str, Any]:
        await self._refresh_status()
        return self._snapshot()

    async def set_enabled(self, enabled: bool) -> Dict[str, Any]:
        target = bool(enabled)
        if target == self.enabled:
            await self._refresh_status()
            return self._snapshot()

        self.enabled = target
        self._save_settings()
        if self._seek_flush_task and not self._seek_flush_task.done():
            self._seek_flush_task.cancel()
        self._pending_seek_steps = 0
        self._first_pending_ts = None

        if self.enabled:
            await self._start_kdeconnect()
            await self._refresh_status()
            if self.loop and not self._cached_mpris_svc:
                self._startup_refresh_task = self.loop.create_task(self._startup_refresh_burst())
        else:
            await self._stop_kdeconnect()
            self.phone_status = "Off"
            self.phone_name = None
            self.player_name = None
            self.volume_percent = None
            self._add_log("info", "Controller disabled")

        await self._emit_state()
        return self._snapshot()

    async def set_skip_seconds(self, seconds: int) -> Dict[str, Any]:
        clamped = max(MIN_SKIP_SECONDS, min(MAX_SKIP_SECONDS, int(seconds)))
        self.skip_seconds = clamped
        self._save_settings()
        await self._log("info", f"Skip length set to {clamped}s")
        return self._snapshot()

    async def set_volume_step(self, step: int) -> Dict[str, Any]:
        clamped = max(MIN_VOLUME_STEP, min(MAX_VOLUME_STEP, int(step)))
        self.volume_step = clamped
        self._save_settings()
        await self._log("info", f"Volume step set to {clamped}%")
        return self._snapshot()

    async def set_binding(self, action: str, trigger: str) -> Dict[str, Any]:
        if action not in VALID_ACTIONS or trigger not in VALID_TRIGGERS:
            return self._snapshot()
        old_trigger = self.bindings[action]
        if old_trigger == trigger:
            return self._snapshot()

        swapped_action: Optional[str] = None
        if trigger != "None":
            for other in VALID_ACTIONS:
                if other != action and self.bindings[other] == trigger:
                    self.bindings[other] = old_trigger
                    swapped_action = other
                    break
        self.bindings[action] = trigger
        self._save_settings()

        if swapped_action:
            await self._log(
                "info",
                f"Bind: {ACTION_LABELS[action]} → {trigger} (swapped {ACTION_LABELS[swapped_action]} → {old_trigger})",
            )
        else:
            await self._log("info", f"Bind: {ACTION_LABELS[action]} → {trigger}")
        return self._snapshot()

    async def reset_bindings(self) -> Dict[str, Any]:
        self.bindings = dict(DEFAULT_BINDINGS)
        self._save_settings()
        await self._log("info", "Keybinds reset to recommended defaults")
        return self._snapshot()

    async def clear_logs(self) -> Dict[str, Any]:
        self._logs.clear()
        await self._emit_state()
        return self._snapshot()

    async def log_frontend_event(self, level: str, msg: str) -> None:
        safe_level = level if level in ("info", "warn", "error") else "info"
        await self._log(safe_level, str(msg)[:200])

    async def get_send_state(self) -> Dict[str, Any]:
        return {
            **self.sender.snapshot(),
            "videos": self.sender.get_videos(),
        }

    async def set_videos_folder(self, folder: str) -> Dict[str, Any]:
        self.sender.set_folder(folder)
        self._save_settings()
        await self._log("info", f"Videos folder set to {self.sender.videos_folder}")
        return await self.get_send_state()

    async def set_play_after_send(self, enabled: bool) -> Dict[str, Any]:
        self.sender.set_play_after_send(enabled)
        self._save_settings()
        return await self.get_send_state()

    async def send_video(self, path: str) -> Dict[str, Any]:
        snap = await self.sender.start_send_video(path)
        return {**snap, "videos": self.sender.get_videos()}

    async def cancel_send_video(self) -> Dict[str, Any]:
        snap = await self.sender.cancel_transfer()
        return {**snap, "videos": self.sender.get_videos()}

    async def open_copied_link(self, url: Optional[str] = None) -> Dict[str, Any]:
        snap = await self.sender.open_link(url)
        return {**snap, "videos": self.sender.get_videos()}

    async def _main(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._load_settings()
        self.adb_available = self._find_adb() is not None
        self.adb_device = None
        self._add_log("info", "Plugin loaded")
        if self.enabled:
            await self._start_kdeconnect()
            await self._refresh_status()
            if not self._cached_mpris_svc:
                self._startup_refresh_task = self.loop.create_task(self._startup_refresh_burst())
        else:
            self.phone_status = "Off"
        await self._emit_state()

    async def _unload(self) -> None:
        if self._seek_flush_task and not self._seek_flush_task.done():
            self._seek_flush_task.cancel()
        await self.sender.shutdown()
        await self._stop_kdeconnect()
        decky.logger.info("Phone Media Controller unloaded")

    async def _uninstall(self) -> None:
        await self.sender.shutdown()
        await self._stop_kdeconnect()
        decky.logger.info("Phone Media Controller uninstalled")
