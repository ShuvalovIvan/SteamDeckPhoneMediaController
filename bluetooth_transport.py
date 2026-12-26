import asyncio
import re
import time
from typing import Any, Awaitable, Callable, Dict, FrozenSet, List, Optional, Tuple

from transport_base import ActionResult, MediaSnapshot, MuteMemory, may_have_run

BLUEZ_DEST = "org.bluez"
BLUEZ_DEVICE_IFACE = "org.bluez.Device1"
BLUEZ_PLAYER_IFACE = "org.bluez.MediaPlayer1"
BLUEZ_TRANSPORT_IFACE = "org.bluez.MediaTransport1"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
OBJMGR_IFACE = "org.freedesktop.DBus.ObjectManager"

# Confirmed working AVRCP passthrough keys on BlueZ MediaPlayer1.Press(y).
# Never use FastForward, Rewind, Next, or Previous for skips.
BT_KEY_BACK = 72
BT_KEY_FORWARD = 73

BT_VOL_MAX = 127
BT_PHONE_MAJOR_CLASS = 0x0200
BT_SEEK_DEFAULT_STEP_S = 10.0
BT_SEEK_MIN_STEP_S = 3.0
BT_SEEK_MAX_STEP_S = 30.0
BT_SEEK_MAX_TOTAL_PRESSES = 300
BT_SEEK_MAX_ROUNDS = 4  # One step-size probe plus corrections.

# Presses are only ever sent while the player is PAUSED. A press during playback makes
# VLC for Android flush a live audio track, which can deadlock it: playback stops for good
# while its MediaSession keeps reporting "playing" and advancing fake positions. Even one
# press can trigger it; on a Pixel 9, 36-300 rapid ones did, versus none in 800+ paused.
BT_PAUSE_SETTLE_S = 0.25
BT_PRESS_SPACING_S = 0.08
BT_RESUME_SETTLE_S = 0.7
BT_RESUME_ATTEMPTS = 3
BT_SKIP_RESUME_DELAY_S = 0.4
# After this many skips in a row that did nothing (as on YouTube), stop trying on this track.
BT_IGNORED_SKIPS_LIMIT = 2

# Android suspends the A2DP stream ~3s after audio stops.
BT_AUDIO_SUSPEND_S = 4.5
BT_AUDIO_POLL_S = 0.5
BT_HUNG_MSG = "Player stopped responding. Close and reopen the video on your phone."

BT_SUPPORTED_ACTIONS: FrozenSet[str] = frozenset(
    {
        "playPause",
        "back",
        "forward",
        "volumeUp",
        "volumeDown",
        "mute",
        "nextTrack",
        "prevTrack",
    }
)

_MAC_RE = re.compile(r"\b[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}\b")
_DEV_PATH_RE = re.compile(r"/org/bluez/hci\d+/dev_[0-9A-Fa-f_]{17}")
_OBJ_SPLIT_RE = re.compile(r"objectpath\s+'([^']+)'")


def sanitize_bt_text(text: str) -> str:
    """Strip Bluetooth MAC addresses and device paths from user-visible text/logs."""
    if not text:
        return ""
    cleaned = _DEV_PATH_RE.sub("/org/bluez/dev/[hidden]", text)
    cleaned = _MAC_RE.sub("[hidden]", cleaned)
    return cleaned


def is_ignored_player_path(path: str) -> bool:
    """Ignore NowPlaying and Filesystem sub-objects under a player."""
    return "/NowPlaying" in path or "/Filesystem" in path


def is_phone_device_props(props: Dict[str, Any]) -> bool:
    """Accept only phones (not headphones, speakers, or computers)."""
    icon = str(props.get("Icon", "")).lower()
    if icon == "phone":
        return True
    dev_class = props.get("Class")
    if isinstance(dev_class, int) and (dev_class & 0x1F00) == BT_PHONE_MAJOR_CLASS:
        return True
    return False


def bt_volume_to_percent(raw_vol: int) -> int:
    return max(0, min(100, round((max(0, min(BT_VOL_MAX, raw_vol)) / BT_VOL_MAX) * 100)))


def percent_to_bt_volume(percent: int) -> int:
    return max(0, min(BT_VOL_MAX, round((max(0, min(100, percent)) / 100) * BT_VOL_MAX)))


def evaluate_bt_skip_outcome(
    pos_before_ms: Optional[int],
    pos_after_ms: Optional[int],
    pos_changed: bool,
    direction: int,
    duration_ms: Optional[int],
    elapsed_ms: int,
    is_playing: bool,
) -> str:
    """Classify a Bluetooth Press(72/73) skip outcome.

    Returns one of:
    - "moved": position jumped in the expected direction (or clamped at start/end).
    - "did_not_move": position updated and clearly followed normal playback instead of skipping.
    - "ambiguous": position update was slow/missing; do NOT fall back (prevents double skips).
    """
    if pos_before_ms is None or pos_after_ms is None:
        return "ambiguous"
    if not pos_changed:
        return "ambiguous"

    natural_ms = max(0, elapsed_ms) if is_playing else 0
    net_jump = (pos_after_ms - pos_before_ms) - natural_ms

    if direction > 0:
        if duration_ms is not None and duration_ms > 0 and pos_before_ms >= duration_ms - 2500:
            return "moved"
        if net_jump >= 2500:
            return "moved"
        if abs(net_jump) <= 1800:
            return "did_not_move"
        return "ambiguous"

    if pos_before_ms <= 2500:
        return "moved"
    if net_jump <= -2500:
        return "moved"
    if abs(net_jump) <= 1800:
        return "did_not_move"
    return "ambiguous"


def _unescape_gvariant(raw: str) -> str:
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


def _extract_dict_str(text: str, key: str) -> Optional[str]:
    m = re.search(
        rf"'{re.escape(key)}':\s*<(?:'((?:\\.|[^'\\])*)'|\"((?:\\.|[^\"\\])*)\")>",
        text,
    )
    if not m:
        return None
    raw = m.group(1) if m.group(1) is not None else m.group(2)
    return _unescape_gvariant(raw).strip()


def _extract_dict_int(text: str, key: str) -> Optional[int]:
    m = re.search(
        rf"'{re.escape(key)}':\s*<(?:uint16|uint32|uint64|int16|int32|int64|byte)?\s*(-?\d+)>",
        text,
    )
    if not m:
        return None
    return int(m.group(1))


def _extract_dict_bool(text: str, key: str) -> Optional[bool]:
    m = re.search(rf"'{re.escape(key)}':\s*<(true|false)>", text)
    if not m:
        return None
    return m.group(1) == "true"


def _extract_dict_objpath(text: str, key: str) -> Optional[str]:
    m = re.search(rf"'{re.escape(key)}':\s*<objectpath\s+'([^']+)'>", text)
    return m.group(1) if m else None


def _split_top_level_objects(managed_output: str) -> List[Tuple[str, str]]:
    """Split gdbus GetManagedObjects output into top-level (object_path, body_text) pairs.

    Tracks brace depth so nested `<objectpath '...'>` values (such as 'Device') are
    never mistaken for top-level object keys.
    """
    results: List[Tuple[str, str]] = []
    # Find the outer dict opening brace '{'.
    root = managed_output.find("{")
    if root < 0:
        return results

    depth = 0
    in_quote: Optional[str] = None
    escaped = False
    i = root
    n = len(managed_output)
    while i < n:
        ch = managed_output[i]
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue
        if depth == 1 and (
            managed_output.startswith("objectpath", i)
            or (ch in ("'", '"') and managed_output.startswith("/org/", i + 1))
        ):
            path: Optional[str] = None
            key_end = i
            if managed_output.startswith("objectpath", i):
                m = _OBJ_SPLIT_RE.match(managed_output, i)
                if m:
                    path = m.group(1)
                    key_end = m.end()
            elif ch in ("'", '"') and managed_output.startswith("/org/", i + 1):
                end_q = managed_output.find(ch, i + 1)
                if end_q > i + 1:
                    path = managed_output[i + 1 : end_q]
                    key_end = end_q + 1
            if path is not None:
                colon = managed_output.find(":", key_end)
                brace = managed_output.find("{", colon if colon >= 0 else key_end)
                if brace >= 0:
                    sub_depth = 0
                    sub_quote: Optional[str] = None
                    sub_esc = False
                    j = brace
                    while j < n:
                        sc = managed_output[j]
                        if sub_quote:
                            if sub_esc:
                                sub_esc = False
                            elif sc == "\\":
                                sub_esc = True
                            elif sc == sub_quote:
                                sub_quote = None
                        else:
                            if sc in ("'", '"'):
                                sub_quote = sc
                            elif sc == "{":
                                sub_depth += 1
                            elif sc == "}":
                                sub_depth -= 1
                                if sub_depth == 0:
                                    results.append((path, managed_output[brace : j + 1]))
                                    i = j + 1
                                    break
                        j += 1
                    else:
                        results.append((path, managed_output[brace:]))
                        break
                    continue
        if ch in ("'", '"'):
            in_quote = ch
            i += 1
            continue
        if ch == "{":
            depth += 1
            i += 1
            continue
        if ch == "}":
            depth -= 1
            if depth <= 0:
                break
            i += 1
            continue
        i += 1
    return results


def _extract_interface_block(obj_body: str, iface: str) -> Optional[str]:
    m = re.search(rf"'{re.escape(iface)}':\s*<?\{{", obj_body)
    if not m:
        return None
    start = m.end() - 1
    depth = 0
    in_quote: Optional[str] = None
    escaped = False
    for i in range(start, len(obj_body)):
        ch = obj_body[i]
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return obj_body[start : i + 1]
    return obj_body[start:]


def parse_managed_objects(managed_output: str) -> Dict[str, Any]:
    """Parse BlueZ GetManagedObjects output into paired phones, active player, and transport."""
    devices: Dict[str, Dict[str, Any]] = {}
    players: List[Dict[str, Any]] = []
    transports: List[Dict[str, Any]] = []

    for path, body in _split_top_level_objects(managed_output):
        dev_blk = _extract_interface_block(body, BLUEZ_DEVICE_IFACE)
        if dev_blk is not None:
            props: Dict[str, Any] = {
                "path": path,
                "Name": _extract_dict_str(dev_blk, "Name") or "",
                "Alias": _extract_dict_str(dev_blk, "Alias") or "",
                "Icon": _extract_dict_str(dev_blk, "Icon") or "",
                "Class": _extract_dict_int(dev_blk, "Class"),
                "Paired": _extract_dict_bool(dev_blk, "Paired") is True,
                "Connected": _extract_dict_bool(dev_blk, "Connected") is True,
            }
            if props["Paired"] and is_phone_device_props(props):
                devices[path] = props

        if not is_ignored_player_path(path):
            pl_blk = _extract_interface_block(body, BLUEZ_PLAYER_IFACE)
            if pl_blk is not None:
                track_blk = _extract_interface_block(pl_blk, "Track") or ""
                dev_path = _extract_dict_objpath(pl_blk, "Device") or ""
                if not dev_path:
                    m = re.match(r"(/org/bluez/hci\d+/dev_[0-9A-Fa-f_]{17})", path)
                    dev_path = m.group(1) if m else ""
                players.append(
                    {
                        "path": path,
                        "device": dev_path,
                        "status": (_extract_dict_str(pl_blk, "Status") or "unknown").lower(),
                        "position_ms": _extract_dict_int(pl_blk, "Position"),
                        "name": _extract_dict_str(pl_blk, "Name") or "Bluetooth Player",
                        "title": _extract_dict_str(track_blk, "Title"),
                        "artist": _extract_dict_str(track_blk, "Artist"),
                        "duration_ms": _extract_dict_int(track_blk, "Duration"),
                    }
                )

        tr_blk = _extract_interface_block(body, BLUEZ_TRANSPORT_IFACE)
        if tr_blk is not None:
            dev_path = _extract_dict_objpath(tr_blk, "Device") or ""
            transports.append(
                {
                    "path": path,
                    "device": dev_path,
                    "state": (_extract_dict_str(tr_blk, "State") or "").lower(),
                    "volume": _extract_dict_int(tr_blk, "Volume"),
                }
            )

    return {
        "phones": devices,
        "players": players,
        "transports": transports,
    }


def _map_bt_status(status: str) -> str:
    low = (status or "").lower()
    if low == "playing":
        return "Playing"
    if low == "paused":
        return "Paused"
    if low == "stopped":
        return "Stopped"
    return "Unknown"


class BluetoothTransport:
    name = "bluetooth"
    display_name = "Bluetooth"

    def __init__(
        self,
        *,
        run_cmd: Callable[..., Awaitable[Tuple[int, str, str]]],
        log: Callable[[str, str], Awaitable[None]],
        on_change: Callable[[], Awaitable[None]],
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        start_monitor_fn: Optional[Callable[[], Awaitable[Optional[asyncio.subprocess.Process]]]] = None,
    ) -> None:
        self._run_cmd = run_cmd
        self._log = log
        self._on_change = on_change
        self._sleep_fn = sleep_fn
        self._start_monitor_fn = start_monitor_fn

        self.enabled: bool = False
        self.paired_phone_path: Optional[str] = None
        self.paired_phone_name: Optional[str] = None
        self.device_connected: bool = False
        self.player_path: Optional[str] = None
        self.transport_path: Optional[str] = None
        self.volume_raw: Optional[int] = None
        self.mute_memory = MuteMemory()

        self._raw_status: str = "unknown"
        self._position_ms: Optional[int] = None
        self._position_seq: int = 0
        self._position_ts: float = 0.0
        self._duration_ms: Optional[int] = None
        self._title: Optional[str] = None
        self._artist: Optional[str] = None
        self._player_name: Optional[str] = None

        self._monitor_proc: Optional[asyncio.subprocess.Process] = None
        self._monitor_task: Optional[asyncio.Task[None]] = None
        self._refresh_lock = asyncio.Lock()
        # Held for a whole pause/press/play sequence so a press never meets a Play in flight.
        self._press_lock = asyncio.Lock()
        self._measured_step_s: Optional[float] = None
        self._ignored_skips: int = 0
        self._seek_generation: int = 0
        self._transport_state: Optional[str] = None
        # Last Play/Pause we sent, until A2DP confirms or contradicts it.
        self._cmd_status: Optional[str] = None
        self._cmd_ts: float = 0.0
        # True while we paused the player to send presses and still owe it a Play.
        self._resume_pending: bool = False
        self._burst_had_audio: bool = False
        # Position counts presses sent while paused, which BlueZ doesn't know about.
        self._position_estimated: bool = False
        # Bumped to call off a delayed resume; the task itself is never cancelled mid-Play.
        self._skip_resume_gen: int = 0
        self._skip_resume_task: Optional[asyncio.Task[None]] = None
        self._hang_check_task: Optional[asyncio.Task[None]] = None
        self.hang_message: Optional[str] = None

    def supported_actions(self) -> FrozenSet[str]:
        return BT_SUPPORTED_ACTIONS

    def is_connected(self) -> bool:
        return self.enabled and self.device_connected and self.player_path is not None

    def has_audio_connected(self) -> bool:
        return self.enabled and self.device_connected and self.transport_path is not None

    def status_summary(self) -> str:
        if not self.enabled:
            return "Off"
        if self.is_connected():
            name = sanitize_bt_text(self.paired_phone_name or "Phone")
            return f"Connected ({name})"
        if self.device_connected:
            name = sanitize_bt_text(self.paired_phone_name or "Phone")
            return f"Audio connected ({name}, no player)"
        if self.paired_phone_path:
            name = sanitize_bt_text(self.paired_phone_name or "Phone")
            return f"Paired ({name}, disconnected)"
        return "No paired phone"

    def media_snapshot(self) -> MediaSnapshot:
        vol_pct = bt_volume_to_percent(self.volume_raw) if self.volume_raw is not None else None
        return MediaSnapshot(
            connected=self.is_connected(),
            phone_name=sanitize_bt_text(self.paired_phone_name) if self.paired_phone_name else None,
            player_name=sanitize_bt_text(self._player_name) if self._player_name else None,
            title=self._title,
            artist=self._artist,
            playback_status=_map_bt_status(self.effective_status()),
            position_seconds=(self._position_ms or 0) / 1000.0,
            duration_seconds=(self._duration_ms or 0) / 1000.0,
            can_seek=False,  # Read-only position on Bluetooth; draggable seek bar is KDE Connect only.
            volume_percent=vol_pct,
        )

    def effective_status(self) -> str:
        """Playback status corrected for Android not reporting Pause over AVRCP.

        BlueZ's Status can stay "playing" indefinitely after a Pause, so cross-check it
        with our own last command and with whether A2DP audio is actually streaming.
        """
        if self._raw_status != "playing":
            return self._raw_status
        if self._cmd_status == "paused":
            return "paused"
        if self._transport_state == "idle" and self._cmd_status != "playing":
            return "paused"
        return "playing"

    def _holding_position(self) -> bool:
        """Whether our Position is better than BlueZ's while the player is paused.

        BlueZ either missed the Pause and keeps advancing, or missed our paused presses.
        """
        return (
            self._position_ms is not None
            and self.effective_status() != "playing"
            and (self._raw_status == "playing" or self._position_estimated)
        )

    def _set_cmd_status(self, status: str) -> None:
        self._raw_status = status
        self._cmd_status = status
        self._cmd_ts = time.monotonic()

    def _set_transport_state(self, state: Optional[str]) -> None:
        restarted = self._transport_state == "idle" and state == "active"
        self._transport_state = state or None
        if state != "active":
            return
        self.hang_message = None
        # A stream that is still active well after our Pause means playback was resumed on
        # the phone; an active stream after our Play confirms it. Either way, trust A2DP.
        if (
            restarted
            or self._cmd_status == "playing"
            or time.monotonic() - self._cmd_ts > BT_AUDIO_SUSPEND_S
        ):
            self._cmd_status = None

    def cancel_seek(self) -> None:
        """Preempt any in-progress approximate Bluetooth seek."""
        self._seek_generation += 1

    def _cancel_task(self, task: Optional[asyncio.Task[None]]) -> None:
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _clear_active_media(self) -> None:
        self.cancel_seek()
        self.player_path = None
        self.transport_path = None
        self.volume_raw = None
        self._raw_status = "unknown"
        self._position_ms = None
        self._duration_ms = None
        self._title = None
        self._artist = None
        self._player_name = None
        self._measured_step_s = None
        self._ignored_skips = 0
        self._transport_state = None
        self._cmd_status = None
        self._resume_pending = False
        self._position_estimated = False
        self.hang_message = None

    async def enable(self) -> None:
        if self.enabled:
            return
        self.enabled = True
        await self.refresh()
        loop = asyncio.get_running_loop()
        if self._monitor_task is None or self._monitor_task.done():
            self._monitor_task = loop.create_task(self._run_monitor())

    async def disable(self) -> None:
        """Stop monitoring and clear state. Never disconnects Bluetooth audio."""
        self.cancel_seek()
        self._skip_resume_gen += 1
        async with self._press_lock:
            await self._resume_if_pending()
        self._cancel_task(self._hang_check_task)
        self._hang_check_task = None
        self.enabled = False
        if self._monitor_task and not self._monitor_task.done():
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
        self._monitor_task = None
        proc = self._monitor_proc
        self._monitor_proc = None
        if proc and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self.device_connected = False
        self._clear_active_media()

    async def _default_start_monitor(self) -> Optional[asyncio.subprocess.Process]:
        return await asyncio.create_subprocess_exec(
            "gdbus",
            "monitor",
            "--system",
            "--dest",
            BLUEZ_DEST,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def _run_monitor(self) -> None:
        starter = self._start_monitor_fn or self._default_start_monitor
        backoff = 1.0
        while self.enabled:
            try:
                proc = await starter()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                await self._log("warn", f"BlueZ monitor failed: {sanitize_bt_text(str(exc))}")
                await self._sleep_fn(backoff)
                backoff = min(30.0, backoff * 2)
                continue

            if proc is None:
                return
            self._monitor_proc = proc
            backoff = 1.0
            try:
                assert proc.stdout is not None
                pending_signal = ""
                while self.enabled:
                    line_b = await proc.stdout.readline()
                    if not line_b:
                        break
                    line = line_b.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    if (
                        "InterfacesAdded" in line
                        or "InterfacesRemoved" in line
                        or "org.bluez.MediaPlayer1" in line
                        or "org.bluez.MediaTransport1" in line
                        or "org.bluez.Device1" in line
                    ):
                        pending_signal = line
                        await self._handle_signal_line(pending_signal)
            except asyncio.CancelledError:
                return
            finally:
                self._monitor_proc = None
                if proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass

            if self.enabled:
                await self._sleep_fn(backoff)
                backoff = min(30.0, backoff * 2)

    async def _handle_signal_line(self, line: str) -> None:
        if not self.enabled:
            return
        if "InterfacesAdded" in line or "InterfacesRemoved" in line:
            # BlueZ also announces every nearby BLE advertiser here; ignore those.
            if not (
                BLUEZ_PLAYER_IFACE in line
                or BLUEZ_TRANSPORT_IFACE in line
                or "'phone'" in line
                or (self.paired_phone_path and f"'{self.paired_phone_path}'" in line)
            ):
                return
            await self.refresh()
            await self._on_change()
            return
        if "PropertiesChanged" in line:
            if (
                (self.player_path and self.player_path in line)
                or (self.transport_path and self.transport_path in line)
                or (self.paired_phone_path and self.paired_phone_path in line)
            ):
                changed = False
                pos = _extract_dict_int(line, "Position")
                if pos is not None:
                    self._position_ms = pos
                    self._position_estimated = False
                    self._position_seq += 1
                    self._position_ts = time.monotonic()
                    changed = True
                status = _extract_dict_str(line, "Status")
                if status is not None:
                    self._raw_status = status.lower()
                    if self._raw_status == "playing" and not self._resume_pending:
                        self._cmd_status = None  # Resumed on the phone.
                    changed = True
                vol = _extract_dict_int(line, "Volume")
                if vol is not None and self.transport_path and self.transport_path in line:
                    self.volume_raw = vol
                    changed = True
                state = _extract_dict_str(line, "State")
                if state is not None and self.transport_path and self.transport_path in line:
                    self._set_transport_state(state.lower())
                    changed = True
                if not changed:
                    await self.refresh()
                await self._on_change()

    async def refresh(self) -> MediaSnapshot:
        if not self.enabled:
            return self.media_snapshot()
        async with self._refresh_lock:
            rc, out, _ = await self._run_cmd(
                [
                    "gdbus",
                    "call",
                    "--system",
                    "--dest",
                    BLUEZ_DEST,
                    "--object-path",
                    "/",
                    "--method",
                    f"{OBJMGR_IFACE}.GetManagedObjects",
                ],
                timeout=3.0,
                use_user_env=False,
            )
            if rc != 0:
                if self._resume_pending:
                    return self.media_snapshot()  # Still owe a Play; don't forget the player.
                self.device_connected = False
                self._clear_active_media()
                return self.media_snapshot()

            parsed = parse_managed_objects(out)
            phones: Dict[str, Dict[str, Any]] = parsed["phones"]
            players: List[Dict[str, Any]] = parsed["players"]
            transports: List[Dict[str, Any]] = parsed["transports"]

            if not phones:
                self.paired_phone_path = None
                self.paired_phone_name = None
                self.device_connected = False
                self._clear_active_media()
                return self.media_snapshot()

            # Prefer a connected phone that has an active MediaPlayer1 (and prefer playing).
            phone_players = [p for p in players if p["device"] in phones]
            chosen_phone_path: Optional[str] = None
            chosen_player: Optional[Dict[str, Any]] = None

            if phone_players:
                playing = [p for p in phone_players if p["status"] == "playing"]
                chosen_player = playing[0] if playing else phone_players[0]
                chosen_phone_path = chosen_player["device"]
            else:
                connected_phones = [p for p, info in phones.items() if info["Connected"]]
                chosen_phone_path = (
                    connected_phones[0] if connected_phones else next(iter(phones.keys()))
                )

            phone_info = phones[chosen_phone_path]
            self.paired_phone_path = chosen_phone_path
            self.paired_phone_name = phone_info["Alias"] or phone_info["Name"] or "Phone"
            self.device_connected = bool(phone_info["Connected"])

            if not self.device_connected:
                self._clear_active_media()
                return self.media_snapshot()

            if chosen_player is not None:
                if (
                    chosen_player["path"] != self.player_path
                    or chosen_player["name"] != self._player_name
                    or chosen_player["title"] != self._title
                    or chosen_player["artist"] != self._artist
                ):
                    self._measured_step_s = None
                    self._ignored_skips = 0
                self.player_path = chosen_player["path"]
                self._player_name = chosen_player["name"]
                self._raw_status = chosen_player["status"]
                new_pos = chosen_player["position_ms"]
                # BlueZ keeps advancing Position when it missed a Pause; hold ours instead.
                if new_pos is not None and (
                    chosen_player["title"] != self._title or not self._holding_position()
                ):
                    self._position_estimated = False
                    if new_pos != self._position_ms:
                        self._position_seq += 1
                    self._position_ms = new_pos
                    self._position_ts = time.monotonic()
                self._duration_ms = chosen_player["duration_ms"]
                self._title = chosen_player["title"]
                self._artist = chosen_player["artist"]
            else:
                self.player_path = None
                self._player_name = None
                self._raw_status = "unknown"
                self._position_ms = None
                self._duration_ms = None
                self._title = None
                self._artist = None

            phone_transports = [
                t for t in transports if t["device"] == chosen_phone_path
            ]
            active_tr = [t for t in phone_transports if t["state"] == "active"]
            chosen_tr = active_tr[0] if active_tr else (phone_transports[0] if phone_transports else None)
            if chosen_tr is not None:
                self.transport_path = chosen_tr["path"]
                self.volume_raw = chosen_tr["volume"]
                self._set_transport_state(chosen_tr["state"])
            else:
                self._transport_state = None
                self.transport_path = None
                self.volume_raw = None

            return self.media_snapshot()

    async def refresh_device_status(self) -> None:
        """Lightweight single GetManagedObjects read for the Phone audio toggle.

        Does NOT start monitoring, populate MediaPlayer1, or enable BT media control.
        """
        async with self._refresh_lock:
            rc, out, _ = await self._run_cmd(
                [
                    "gdbus",
                    "call",
                    "--system",
                    "--dest",
                    BLUEZ_DEST,
                    "--object-path",
                    "/",
                    "--method",
                    f"{OBJMGR_IFACE}.GetManagedObjects",
                ],
                timeout=3.0,
                use_user_env=False,
            )
            if rc != 0:
                self.device_connected = False
                return
            parsed = parse_managed_objects(out)
            phones: Dict[str, Dict[str, Any]] = parsed["phones"]
            if not phones:
                self.paired_phone_path = None
                self.paired_phone_name = None
                self.device_connected = False
                return
            connected_phones = [p for p, info in phones.items() if info["Connected"]]
            chosen = connected_phones[0] if connected_phones else next(iter(phones.keys()))
            info = phones[chosen]
            self.paired_phone_path = chosen
            self.paired_phone_name = info["Alias"] or info["Name"] or "Phone"
            self.device_connected = bool(info["Connected"])

    async def connect_phone(self, *, allow_when_disabled: bool = False) -> ActionResult:
        """Call org.bluez.Device1.Connect on the already-paired phone."""
        if not self.enabled and not allow_when_disabled:
            return ActionResult(ok=False, transport=self.name, message="Bluetooth is disabled")
        if not self.paired_phone_path:
            if self.enabled:
                await self.refresh()
            else:
                await self.refresh_device_status()
        if not self.paired_phone_path:
            return ActionResult(ok=False, transport=self.name, message="No paired Bluetooth phone found")

        rc, _, err = await self._run_cmd(
            [
                "gdbus",
                "call",
                "--system",
                "--dest",
                BLUEZ_DEST,
                "--object-path",
                self.paired_phone_path,
                "--method",
                f"{BLUEZ_DEVICE_IFACE}.Connect",
            ],
            timeout=10.0,
            use_user_env=False,
        )
        if self.enabled:
            await self.refresh()
        else:
            await self.refresh_device_status()
        if rc == 0:
            name = sanitize_bt_text(self.paired_phone_name or "Phone")
            await self._log("info", f"Bluetooth connected: {name}")
            return ActionResult(ok=True, transport=self.name, message=f"Connected to {name}")
        safe_err = sanitize_bt_text(err or f"exit {rc}")
        await self._log("warn", f"Bluetooth connect failed: {safe_err}")
        return ActionResult(ok=False, transport=self.name, message=safe_err)

    async def disconnect_phone(self, *, allow_when_disabled: bool = False) -> ActionResult:
        """Explicitly call org.bluez.Device1.Disconnect when requested by the Phone audio toggle."""
        if not self.enabled and not allow_when_disabled:
            return ActionResult(ok=False, transport=self.name, message="Bluetooth is disabled")
        if not self.paired_phone_path:
            if self.enabled:
                await self.refresh()
            else:
                await self.refresh_device_status()
        if not self.paired_phone_path:
            return ActionResult(ok=False, transport=self.name, message="No paired Bluetooth phone found")

        rc, _, err = await self._run_cmd(
            [
                "gdbus",
                "call",
                "--system",
                "--dest",
                BLUEZ_DEST,
                "--object-path",
                self.paired_phone_path,
                "--method",
                f"{BLUEZ_DEVICE_IFACE}.Disconnect",
            ],
            timeout=10.0,
            use_user_env=False,
        )
        if self.enabled:
            await self.refresh()
        else:
            await self.refresh_device_status()
        if rc == 0:
            name = sanitize_bt_text(self.paired_phone_name or "Phone")
            await self._log("info", f"Bluetooth disconnected: {name}")
            return ActionResult(ok=True, transport=self.name, message=f"Disconnected from {name}")
        safe_err = sanitize_bt_text(err or f"exit {rc}")
        await self._log("warn", f"Bluetooth disconnect failed: {safe_err}")
        return ActionResult(ok=False, transport=self.name, message=safe_err)

    async def _read_position_ms(self) -> Optional[int]:
        if not self.player_path:
            return None
        if self._holding_position():
            return self._position_ms
        rc, out, _ = await self._run_cmd(
            [
                "gdbus",
                "call",
                "--system",
                "--dest",
                BLUEZ_DEST,
                "--object-path",
                self.player_path,
                "--method",
                f"{PROPS_IFACE}.Get",
                BLUEZ_PLAYER_IFACE,
                "Position",
            ],
            timeout=2.0,
            use_user_env=False,
        )
        if rc != 0:
            return None
        m = re.search(r"uint32\s+(\d+)", out)
        if not m:
            return None
        val = int(m.group(1))
        if val != self._position_ms:
            self._position_seq += 1
        self._position_ms = val
        self._position_ts = time.monotonic()
        return val

    async def _read_status(self) -> Optional[str]:
        if not self.player_path:
            return None
        rc, out, _ = await self._run_cmd(
            [
                "gdbus",
                "call",
                "--system",
                "--dest",
                BLUEZ_DEST,
                "--object-path",
                self.player_path,
                "--method",
                f"{PROPS_IFACE}.Get",
                BLUEZ_PLAYER_IFACE,
                "Status",
            ],
            timeout=2.0,
            use_user_env=False,
        )
        if rc != 0:
            return None
        m = re.search(r"'([^']+)'|\"([^\"]+)\"", out)
        if not m:
            return None
        val = (m.group(1) if m.group(1) is not None else m.group(2)).lower()
        self._raw_status = val
        return val

    @property
    def resume_pending(self) -> bool:
        """True while we paused the player for a skip or seek and are about to resume it."""
        return self._resume_pending

    def _failed(self, rc: int, err: str) -> ActionResult:
        uncertain = may_have_run(rc, err)
        return ActionResult(
            ok=False,
            transport=self.name,
            message=sanitize_bt_text(err or f"exit {rc}"),
            should_fallback=not uncertain,
            uncertain=uncertain,
        )

    async def play_pause(self, desired: Optional[str] = None) -> ActionResult:
        if not self.enabled or not self.player_path:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="Bluetooth player not connected",
                should_fallback=True,
            )
        if self._resume_pending and desired != "Playing":
            # We already paused it for a seek burst; the user's press makes that stick.
            self._resume_pending = False
            self._skip_resume_gen += 1
            await self._log("info", "Bluetooth Pause (during seek)")
            return ActionResult(ok=True, transport=self.name, message="Bluetooth Pause")
        async with self._press_lock:
            return await self._toggle_play(desired)

    async def _toggle_play(self, desired: Optional[str]) -> ActionResult:
        # Read live state so a stale cached status never gets stuck sending Pause.
        await self._read_status()
        await self._read_transport_state()
        if desired is None:
            desired = "Paused" if self.effective_status() == "playing" else "Playing"
        method = "Pause" if desired == "Paused" else "Play"
        rc, err = await self._send_player_method(method)
        if rc == 0:
            await self._log("info", f"Bluetooth {method} ({sanitize_bt_text(self.paired_phone_name or 'Phone')})")
            return ActionResult(ok=True, transport=self.name, message=f"Bluetooth {method}")
        res = self._failed(rc, err)
        res.should_fallback = True  # Safe: the next method is told which state to ask for.
        res.desired_status = desired
        return res

    async def _send_player_method(self, method: str) -> Tuple[int, str]:
        if not self.player_path:
            return -1, "Bluetooth player not connected"
        if method == "Pause":
            await self._read_position_ms()  # Last accurate Position until we resume.
        rc, _, err = await self._run_cmd(
            [
                "gdbus",
                "call",
                "--system",
                "--dest",
                BLUEZ_DEST,
                "--object-path",
                self.player_path,
                "--method",
                f"{BLUEZ_PLAYER_IFACE}.{method}",
            ],
            timeout=3.0,
            use_user_env=False,
        )
        if rc == 0 and method in ("Play", "Pause"):
            if method == "Play":
                self._position_estimated = False
            self._set_cmd_status("playing" if method == "Play" else "paused")
        return rc, err

    async def _read_transport_state(self) -> Optional[str]:
        if not self.transport_path:
            return None
        rc, out, _ = await self._run_cmd(
            [
                "gdbus",
                "call",
                "--system",
                "--dest",
                BLUEZ_DEST,
                "--object-path",
                self.transport_path,
                "--method",
                f"{PROPS_IFACE}.Get",
                BLUEZ_TRANSPORT_IFACE,
                "State",
            ],
            timeout=2.0,
            use_user_env=False,
        )
        m = re.search(r"'([^']+)'", out) if rc == 0 else None
        if not m:
            return None
        self._set_transport_state(m.group(1).lower())
        return self._transport_state

    async def _pause_for_presses(self) -> bool:
        """Make sure the player is paused before sending presses. False if Pause failed.

        "Paused" can be a wrong guess (e.g. phone audio routed elsewhere), so Pause is sent
        even then; playback is only resumed afterwards if we knew it was playing.
        """
        if self._resume_pending:
            return True
        was_playing = self.effective_status() == "playing"
        had_audio = self._transport_state == "active"
        if was_playing:
            self._resume_pending = True
            self._burst_had_audio = had_audio
        rc, _ = await self._send_player_method("Pause")
        if rc != 0:
            # It may still have reached the phone (e.g. a timeout), so undo it.
            await self._resume_if_pending()
            return False
        await self._sleep_fn(BT_PAUSE_SETTLE_S)
        return True

    async def _resume_if_pending(self) -> None:
        err = ""
        for _ in range(BT_RESUME_ATTEMPTS):
            if not self._resume_pending:
                return
            rc, err = await self._send_player_method("Play")
            if rc == 0:
                break
            await self._sleep_fn(BT_PAUSE_SETTLE_S)
        else:
            self._resume_pending = False
            await self._log("warn", f"Bluetooth could not resume: {sanitize_bt_text(err)}")
            return
        if not self._resume_pending:
            # The user pressed Play/Pause while our Play was in flight: they want a pause.
            await self._send_player_method("Pause")
            return
        self._resume_pending = False
        if self._burst_had_audio:
            self._cancel_task(self._hang_check_task)
            self._hang_check_task = asyncio.get_running_loop().create_task(self._check_hang())

    async def _check_hang(self) -> None:
        """After a resume, warn if no audio stream comes back (the player has hung)."""
        cmd_ts = self._cmd_ts
        waited = 0.0
        state: Optional[str] = None
        while waited < BT_AUDIO_SUSPEND_S:
            await self._sleep_fn(BT_AUDIO_POLL_S)
            waited += BT_AUDIO_POLL_S
            if not self.enabled or self._cmd_ts != cmd_ts or self._resume_pending:
                return
            # Keep polling to the end: a hung player's stream only goes idle after ~3s.
            state = await self._read_transport_state()
        if state == "idle":
            self.hang_message = BT_HUNG_MSG
            await self._log("warn", "Bluetooth: no audio after seeking; the phone's player has hung")

    async def _resume_after_skips(self, gen: int) -> None:
        await self._sleep_fn(BT_SKIP_RESUME_DELAY_S)
        async with self._press_lock:
            if gen != self._skip_resume_gen:
                return
            await self._resume_if_pending()
        await self._sleep_fn(BT_RESUME_SETTLE_S)
        await self._read_position_ms()
        await self._on_change()

    async def skip(self, direction: int, _skip_seconds: int) -> ActionResult:
        if not self.enabled or not self.player_path:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="Bluetooth player not connected",
                should_fallback=True,
            )
        if self._ignored_skips >= BT_IGNORED_SKIPS_LIMIT:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="This app ignores Bluetooth skips",
                should_fallback=True,
                unsupported=True,
            )
        key = BT_KEY_FORWARD if direction > 0 else BT_KEY_BACK
        label = "forward" if direction > 0 else "back"
        self._skip_resume_gen += 1
        async with self._press_lock:
            return await self._skip_locked(direction, key, label)

    async def _skip_locked(self, direction: int, key: int, label: str) -> ActionResult:
        if not self._resume_pending:
            await self._read_status()
            await self._read_transport_state()
            if self._raw_status == "stopped" and not self._duration_ms:
                return ActionResult(
                    ok=False,
                    transport=self.name,
                    message="Nothing is playing",
                    should_fallback=True,
                )
            if self.effective_status() != "playing":
                # Position isn't reported while paused: nothing to verify against.
                if not await self._pause_for_presses():
                    return ActionResult(
                        ok=False,
                        transport=self.name,
                        message="Bluetooth pause before skip failed",
                        should_fallback=True,
                    )
                return await self._unverified_skip(key, label)
        verify = self._measured_step_s is None and not self._resume_pending

        if not await self._pause_for_presses():
            return ActionResult(
                ok=False,
                transport=self.name,
                message="Bluetooth pause before skip failed",
                should_fallback=True,
            )
        if verify:
            return await self._verified_skip(direction, key, label)
        # This player is known to support skips: stay paused for any follow-up presses and
        # resume shortly after the last one.
        try:
            return await self._unverified_skip(key, label)
        finally:
            self._skip_resume_task = asyncio.get_running_loop().create_task(
                self._resume_after_skips(self._skip_resume_gen)
            )

    async def _verified_skip(self, direction: int, key: int, label: str) -> ActionResult:
        """First skip on a player: check it really moved, so unsupported apps fall back."""
        pos_before = self._position_ms
        rc, err = await self._press_key(key)
        await self._sleep_fn(BT_PRESS_SPACING_S)
        await self._resume_if_pending()
        if rc != 0 and not may_have_run(rc, err):
            return self._failed(rc, err)

        t_resumed = time.monotonic()
        await self._sleep_fn(BT_RESUME_SETTLE_S)
        pos_after = await self._read_position_ms()
        if not self.enabled or not self.player_path:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="Bluetooth disconnected",
                should_fallback=True,
            )
        elapsed_ms = int((time.monotonic() - t_resumed) * 1000)
        outcome = evaluate_bt_skip_outcome(
            pos_before_ms=pos_before,
            pos_after_ms=pos_after,
            pos_changed=pos_after != pos_before,
            direction=direction,
            duration_ms=self._duration_ms,
            elapsed_ms=elapsed_ms,
            is_playing=True,
        )
        if outcome == "did_not_move":
            self._ignored_skips += 1
            await self._log(
                "warn",
                f"Bluetooth skip {label} (key {key}) did not move position; trying next method",
            )
            return ActionResult(
                ok=False,
                transport=self.name,
                message="Bluetooth skip did not move",
                should_fallback=True,
                unsupported=True,
            )
        if outcome == "moved":
            self._ignored_skips = 0
        if outcome == "moved" and pos_before is not None and pos_after is not None:
            moved_s = abs(pos_after - pos_before - elapsed_ms) / 1000.0
            clamped = pos_after < 2000 or (
                self._duration_ms and pos_after > self._duration_ms - 2000
            )
            if moved_s >= BT_SEEK_MIN_STEP_S and not clamped:
                self._update_measured_step(moved_s)
        note = "Bluetooth skip" if outcome == "moved" else "Bluetooth skip sent (slow update)"
        await self._log("info", f"{note} {label} (Press {key})")
        return ActionResult(
            ok=True,
            transport=self.name,
            message=note,
            position_seconds=(pos_after / 1000.0) if pos_after is not None else None,
        )

    async def _unverified_skip(self, key: int, label: str) -> ActionResult:
        rc, err = await self._press_key(key)
        if rc != 0:
            return self._failed(rc, err)
        self._advance_position(1 if key == BT_KEY_FORWARD else -1)
        await self._sleep_fn(BT_PRESS_SPACING_S)
        await self._log("info", f"Bluetooth skip {label} (Press {key})")
        return ActionResult(ok=True, transport=self.name, message="Bluetooth skip")

    def _advance_position(self, direction: int) -> None:
        """Estimate Position for a press sent while paused (BlueZ won't report it)."""
        if self._position_ms is None:
            return
        step_ms = int((self._measured_step_s or BT_SEEK_DEFAULT_STEP_S) * 1000)
        pos = max(0, self._position_ms + direction * step_ms)
        self._position_ms = min(pos, self._duration_ms) if self._duration_ms else pos
        self._position_estimated = True

    async def _press_key(self, key: int) -> Tuple[int, str]:
        if not self.player_path:
            return -1, "Bluetooth player not connected"
        rc, _, err = await self._run_cmd(
            [
                "gdbus",
                "call",
                "--system",
                "--dest",
                BLUEZ_DEST,
                "--object-path",
                self.player_path,
                "--method",
                f"{BLUEZ_PLAYER_IFACE}.Press",
                str(key),
            ],
            timeout=3.0,
            use_user_env=False,
        )
        return rc, err

    def _update_measured_step(self, raw_step_s: float) -> float:
        clamped = max(BT_SEEK_MIN_STEP_S, min(BT_SEEK_MAX_STEP_S, raw_step_s))
        self._measured_step_s = round(clamped, 2)
        return self._measured_step_s

    async def seek_to(self, target_seconds: float) -> ActionResult:
        """Approximate Bluetooth seek: pause, send a counted burst of presses, play, verify.

        AVRCP has no absolute seek. Each round sends its presses while paused (see
        BT_PRESS_SPACING_S), resumes, and re-reads the real Position to correct any
        remaining error. The first round is one press if the step size is unknown. A new
        seek or button press cancels it; playback is still resumed in that case.
        Exact seeking always uses KDE Connect SetPosition when available.
        """
        if not self.enabled or not self.player_path:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="Bluetooth player not connected",
                should_fallback=True,
            )

        self._seek_generation += 1
        gen = self._seek_generation
        self._skip_resume_gen += 1
        # Take turns: the previous seek notices its cancellation and resumes playback first.
        async with self._press_lock:
            if gen != self._seek_generation:
                return ActionResult(ok=True, transport=self.name, message="Cancelled")
            try:
                return await self._seek_rounds(target_seconds, gen)
            finally:
                await self._resume_if_pending()

    async def _seek_rounds(self, target_seconds: float, gen: int) -> ActionResult:
        # A cancelled skip burst may have left the player paused; positions need playback.
        if self._resume_pending:
            await self._resume_if_pending()
            await self._sleep_fn(BT_RESUME_SETTLE_S)
        await self._read_status()
        await self._read_transport_state()
        was_playing = self.effective_status() == "playing"

        pos_ms = await self._read_position_ms()
        if gen != self._seek_generation:
            return ActionResult(ok=True, transport=self.name, message="Cancelled")
        if pos_ms is None:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="Could not read Bluetooth position",
                should_fallback=True,
                unsupported=True,
            )

        target_ms = max(0, int(float(target_seconds) * 1000))
        if self._duration_ms is not None and self._duration_ms > 0:
            target_ms = min(target_ms, self._duration_ms)

        last_pos = pos_ms
        sent = 0

        def cancelled() -> bool:
            return gen != self._seek_generation or not self.enabled or not self.player_path

        def result(message: str) -> ActionResult:
            return ActionResult(
                ok=True,
                transport=self.name,
                message=message,
                position_seconds=last_pos / 1000.0,
            )

        step_s = self._measured_step_s or BT_SEEK_DEFAULT_STEP_S
        for _round in range(BT_SEEK_MAX_ROUNDS):
            presses = self._presses_for(target_ms - last_pos, last_pos, step_s)
            presses = min(presses, BT_SEEK_MAX_TOTAL_PRESSES - sent)
            if presses <= 0:
                break
            probing = was_playing and self._measured_step_s is None
            if probing:
                presses = 1
            direction = 1 if target_ms > last_pos else -1
            key = BT_KEY_FORWARD if direction > 0 else BT_KEY_BACK

            if not await self._pause_for_presses():
                return ActionResult(
                    ok=False,
                    transport=self.name,
                    message="Bluetooth pause before seek failed",
                    should_fallback=True,
                )
            round_sent = 0
            for _ in range(presses):
                if cancelled():
                    return result("Cancelled")
                rc, _err = await self._press_key(key)
                if rc != 0:
                    break
                sent += 1
                round_sent += 1
                self._advance_position(direction)
                await self._sleep_fn(BT_PRESS_SPACING_S)
            if round_sent == 0:
                break

            expected = max(0, last_pos + int(direction * round_sent * step_s * 1000))
            if cancelled():
                return result("Cancelled")
            if not was_playing:
                # Paused players don't report Position over AVRCP; trust the press count.
                last_pos = expected
                self._position_ms = expected
                self._position_estimated = True
                break

            await self._resume_if_pending()
            await self._sleep_fn(BT_RESUME_SETTLE_S)
            pos_after_play = await self._read_position_ms()
            if cancelled():
                return result("Cancelled")
            if pos_after_play is None:
                last_pos = expected
                break
            moved_s = abs(pos_after_play - last_pos) / 1000.0
            if moved_s < BT_SEEK_MIN_STEP_S:
                await self._log(
                    "warn", f"Bluetooth seek stopped: player did not move ({sent}x Press {key})"
                )
                last_pos = pos_after_play
                return ActionResult(
                    ok=False,
                    transport=self.name,
                    message="Bluetooth skip did not move",
                    should_fallback=True,
                    unsupported=True,
                )
            # Only learn from bursts that didn't clamp at either end of the track.
            if pos_after_play > 1000 and (
                not self._duration_ms or pos_after_play < self._duration_ms - 1000
            ):
                step_s = self._update_measured_step(moved_s / round_sent)
            last_pos = pos_after_play

        mins, secs = divmod(int(last_pos / 1000.0), 60)
        t_mins, t_secs = divmod(int(target_ms / 1000.0), 60)
        await self._log(
            "info",
            f"Bluetooth seek → {mins}:{secs:02d} (target {t_mins}:{t_secs:02d}, {sent}x, ~{step_s:.1f}s/step)",
        )
        return result(f"Bluetooth seek ({sent}x)")

    def _presses_for(self, delta_ms: int, pos_ms: int, step_s: float) -> int:
        """Presses needed to get closest to the target without running off the end."""
        if abs(delta_ms) / 1000.0 < max(5.0, step_s * 0.6):
            return 0
        presses = round(abs(delta_ms) / 1000.0 / step_s)
        if delta_ms > 0 and self._duration_ms and self._duration_ms > 0:
            room_s = (self._duration_ms - pos_ms) / 1000.0 - 1.0
            presses = min(presses, max(0, int(room_s / step_s)))
        return presses

    async def _read_volume(self) -> Optional[int]:
        """Current volume, asking BlueZ if no change has been reported yet."""
        if self.volume_raw is None and self.transport_path:
            rc, out, _ = await self._run_cmd(
                [
                    "gdbus",
                    "call",
                    "--system",
                    "--dest",
                    BLUEZ_DEST,
                    "--object-path",
                    self.transport_path,
                    "--method",
                    f"{PROPS_IFACE}.Get",
                    BLUEZ_TRANSPORT_IFACE,
                    "Volume",
                ],
                timeout=2.0,
                use_user_env=False,
            )
            m = re.search(r"uint16\s+(\d+)", out) if rc == 0 else None
            self.volume_raw = int(m.group(1)) if m else None
        return self.volume_raw

    def _volume_unknown(self) -> ActionResult:
        return ActionResult(
            ok=False,
            transport=self.name,
            message="Bluetooth volume unknown",
            should_fallback=True,
        )

    async def _set_raw_volume(self, raw: int) -> Tuple[int, str]:
        if not self.transport_path:
            return -1, "Bluetooth audio transport not connected"
        clamped = max(0, min(BT_VOL_MAX, int(raw)))
        rc, _, err = await self._run_cmd(
            [
                "gdbus",
                "call",
                "--system",
                "--dest",
                BLUEZ_DEST,
                "--object-path",
                self.transport_path,
                "--method",
                f"{PROPS_IFACE}.Set",
                BLUEZ_TRANSPORT_IFACE,
                "Volume",
                f"<uint16 {clamped}>",
            ],
            timeout=2.5,
            use_user_env=False,
        )
        if rc == 0:
            self.volume_raw = clamped
        return rc, err

    async def adjust_volume(self, delta_pct: int) -> ActionResult:
        if not self.enabled or not self.transport_path:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="Bluetooth audio transport not connected",
                should_fallback=True,
            )
        cur_raw = await self._read_volume()
        if cur_raw is None:
            return self._volume_unknown()
        delta_raw = round((delta_pct / 100.0) * BT_VOL_MAX)
        if delta_raw == 0:
            delta_raw = 1 if delta_pct > 0 else -1
        target_raw = max(0, min(BT_VOL_MAX, cur_raw + delta_raw))
        rc, err = await self._set_raw_volume(target_raw)
        if rc == 0:
            pct = bt_volume_to_percent(target_raw)
            await self._log("info", f"Bluetooth volume → {pct}%")
            return ActionResult(ok=True, transport=self.name, volume_percent=pct)
        return self._failed(rc, err)

    async def toggle_mute(self) -> ActionResult:
        if not self.enabled or not self.transport_path:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="Bluetooth audio transport not connected",
                should_fallback=True,
            )
        cur_raw = await self._read_volume()
        if cur_raw is None:
            return self._volume_unknown()
        if cur_raw > 0:
            self.mute_memory.percent = bt_volume_to_percent(cur_raw)
            target_raw = 0
            label = "Muted"
        else:
            target_raw = percent_to_bt_volume(self.mute_memory.restore_percent())
            label = f"Unmuted → {bt_volume_to_percent(target_raw)}%"
        rc, err = await self._set_raw_volume(target_raw)
        if rc == 0:
            pct = bt_volume_to_percent(target_raw)
            await self._log("info", f"Bluetooth {label}")
            return ActionResult(ok=True, transport=self.name, volume_percent=pct)
        return self._failed(rc, err)

    async def _simple_call(self, method: str) -> ActionResult:
        if not self.enabled or not self.player_path:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="Bluetooth player not connected",
                should_fallback=True,
            )
        rc, _, err = await self._run_cmd(
            [
                "gdbus",
                "call",
                "--system",
                "--dest",
                BLUEZ_DEST,
                "--object-path",
                self.player_path,
                "--method",
                f"{BLUEZ_PLAYER_IFACE}.{method}",
            ],
            timeout=3.0,
            use_user_env=False,
        )
        if rc == 0:
            await self._log("info", f"Bluetooth {method}")
            return ActionResult(ok=True, transport=self.name, message=f"Bluetooth {method}")
        return self._failed(rc, err)

    async def next_track(self) -> ActionResult:
        return await self._simple_call("Next")

    async def prev_track(self) -> ActionResult:
        return await self._simple_call("Previous")
