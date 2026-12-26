import asyncio
from collections import deque
import datetime
import json
import os
import sys
from typing import Any, Deque, Dict, List, Optional, Tuple

import decky

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from adb_transport import (
    ADB_KEY_BACK,
    ADB_KEY_FORWARD,
    ADB_KEY_PLAY_PAUSE,
    ADBTransport,
    parse_adb_foreground_app,
    parse_adb_volume,
)
from bluetooth_transport import BluetoothTransport, sanitize_bt_text
from kdeconnect_transport import (
    KDEConnectTransport,
    parse_gdbus_bool,
    parse_gdbus_double,
    parse_gdbus_int64,
    parse_gdbus_meta_artist,
    parse_gdbus_meta_string,
    parse_gdbus_metadata_length,
    parse_gdbus_metadata_trackid,
    parse_gdbus_string,
    parse_gdbus_string_list,
)
from phone_library import PhoneLibrary
from send_to_phone import SendToPhoneManager
from transport_base import ALL_MEDIA_ACTIONS, ActionResult, MediaSnapshot, MuteMemory

SETTINGS_FILE = os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json")
DEFAULT_SKIP_SECONDS = 10
MIN_SKIP_SECONDS = 5
MAX_SKIP_SECONDS = 60
DEFAULT_VOLUME_STEP = 4  # 4% = 1 exact Android step on Pixel 9 (0..25)
MIN_VOLUME_STEP = 4
MAX_VOLUME_STEP = 20
MAX_LOG_ENTRIES = 50
SKIP_UNSUPPORTED_MSG = "This app doesn't support skipping"

# KDE Connect jumps to exact positions and confirms Play/Pause, so it goes first for media.
# Bluetooth covers it when there is no Wi-Fi, but many apps (e.g. YouTube) ignore its skips.
MEDIA_ORDER = ("kdeconnect", "bluetooth", "adb")
# Bluetooth sets the volume directly and needs no media player.
VOLUME_ORDER = ("bluetooth", "kdeconnect", "adb")
VOLUME_ACTIONS = frozenset({"volumeUp", "volumeDown", "mute"})
# Order for starting, stopping and refreshing methods.
TRANSPORT_ORDER = ("bluetooth", "kdeconnect", "adb")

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

# Re-export parser helpers for existing tests and diagnostics.
_parse_gdbus_string = parse_gdbus_string
_parse_gdbus_bool = parse_gdbus_bool
_parse_gdbus_string_list = parse_gdbus_string_list
_parse_gdbus_int64 = parse_gdbus_int64
_parse_gdbus_double = parse_gdbus_double
_parse_gdbus_metadata_trackid = parse_gdbus_metadata_trackid
_parse_gdbus_metadata_length = parse_gdbus_metadata_length
_parse_gdbus_meta_string = parse_gdbus_meta_string
_parse_gdbus_meta_artist = parse_gdbus_meta_artist
_parse_adb_foreground_app = parse_adb_foreground_app
_parse_adb_volume = parse_adb_volume


def _sanitize_bindings(raw: Any) -> Dict[str, str]:
    bindings = dict(DEFAULT_BINDINGS)
    if not isinstance(raw, dict):
        return bindings
    used: set[str] = set()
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


def _action_disabled_reason(
    action: str,
    enabled_transports: List[Any],
    supporting_enabled: List[Any],
) -> str:
    if not enabled_transports:
        return "All methods are off"
    if not supporting_enabled:
        if action == "seekTo":
            return "Requires KDE Connect"
        if action in ("nextTrack", "prevTrack"):
            return "Not supported by ADB"
        return "No enabled method supports this"
    if action == "seekTo":
        return "No KDE Connect player"
    return "No connected method"


class Plugin:
    def __init__(self) -> None:
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.master_enabled: bool = True
        self.skip_seconds: int = DEFAULT_SKIP_SECONDS
        self.volume_step: int = DEFAULT_VOLUME_STEP
        self.bindings: Dict[str, str] = dict(DEFAULT_BINDINGS)
        self.skip_unsupported_message: Optional[str] = None
        # Saved per-method preferences (remembered when master Enabled is toggled off).
        self.method_prefs: Dict[str, bool] = {
            "bluetooth": False,
            "kdeconnect": False,
            "adb": False,
        }

        self._logs: Deque[Dict[str, str]] = deque(maxlen=MAX_LOG_ENTRIES)
        self._command_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        # Held while methods start or stop, so quick on/off changes can't overlap.
        self._power_lock = asyncio.Lock()
        self._skip_queue: asyncio.Queue[int] = asyncio.Queue()
        self._skip_worker_task: Optional[asyncio.Task[None]] = None

        user_home = decky.DECKY_USER_HOME or os.environ.get("HOME", "/home/deck")

        self.bt = BluetoothTransport(
            run_cmd=self._run_cmd,
            log=self._log,
            on_change=self._on_transport_change,
        )
        self.kc = KDEConnectTransport(
            user_home=user_home,
            run_cmd=self._run_cmd,
            log=self._log,
            on_change=self._on_transport_change,
        )
        self.adb = ADBTransport(
            user_home=user_home,
            run_cmd=self._run_cmd,
            log=self._log,
        )
        mute_memory = MuteMemory()
        self.bt.mute_memory = self.kc.mute_memory = self.adb.mute_memory = mute_memory
        self.transports: Dict[str, Any] = {
            "bluetooth": self.bt,
            "kdeconnect": self.kc,
            "adb": self.adb,
        }

        self.sender = SendToPhoneManager(
            user_home=user_home,
            find_adb=self.adb.find_adb_if_enabled,
            get_adb_device=self.adb.get_device,
            list_paired_phones=self.kc.list_paired_phones,
            is_kdeconnect_on_bus=self.kc.is_on_bus,
            run_cmd=self._run_cmd,
            user_env=self._user_env,
            log=self._log,
            emit_send_state=self._emit_send_state,
        )
        self.library = PhoneLibrary(
            find_adb=self.adb.find_adb_if_enabled,
            get_adb_device=self.adb.get_device,
            run_cmd=self._run_cmd,
            log=self._log,
        )

    @property
    def any_enabled(self) -> bool:
        return self.master_enabled and any(
            self.transports[name].enabled for name in TRANSPORT_ORDER
        )

    def _user_env(self) -> Dict[str, str]:
        return self.kc.build_env(os.environ)

    async def _on_transport_change(self) -> None:
        await self._emit_state()

    async def _emit_send_state(self, state: Dict[str, Any]) -> None:
        try:
            await decky.emit("pmc_send_state", state)
        except Exception:
            decky.logger.exception("Failed to emit pmc_send_state")

    def _add_log(self, level: str, msg: str) -> None:
        safe_msg = sanitize_bt_text(str(msg))
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self._logs.append({"ts": ts, "level": level, "msg": safe_msg})
        if level == "error":
            decky.logger.error(safe_msg)
        elif level == "warn":
            decky.logger.warning(safe_msg)
        else:
            decky.logger.info(safe_msg)

    async def _log(self, level: str, msg: str) -> None:
        self._add_log(level, msg)
        await self._emit_state()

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

    def _enabled_transports(self) -> List[Any]:
        return [
            self.transports[name]
            for name in TRANSPORT_ORDER
            if self.transports[name].enabled
        ]

    def _enabled_supporting(self, action: str) -> List[Any]:
        order = VOLUME_ORDER if action in VOLUME_ACTIONS else MEDIA_ORDER
        return [
            self.transports[name]
            for name in order
            if self.transports[name].enabled
            and action in self.transports[name].supported_actions()
        ]

    def _transport_ready_for(self, t: Any, action: str) -> bool:
        if not t.enabled or action not in t.supported_actions():
            return False
        if action in VOLUME_ACTIONS and t.name == "bluetooth":
            return t.has_audio_connected()
        if action == "seekTo":
            return t.name == "kdeconnect" and t.is_connected() and t.can_seek
        return t.is_connected()

    def _owner_for_action(self, action: str) -> Optional[Any]:
        for t in self._enabled_supporting(action):
            if self._transport_ready_for(t, action):
                return t
        return None

    def _active_media_transport(self) -> Optional[Any]:
        for name in MEDIA_ORDER:
            t = self.transports[name]
            if t.enabled and t.is_connected():
                return t
        return None

    def _action_capabilities(self) -> Dict[str, Dict[str, Any]]:
        enabled = self._enabled_transports()
        caps: Dict[str, Dict[str, Any]] = {}
        for action in sorted(ALL_MEDIA_ACTIONS):
            supporting = self._enabled_supporting(action)
            owner = self._owner_for_action(action)
            usable = owner is not None
            caps[action] = {
                "supported": usable,
                "owner": owner.name if owner else None,
                "reason": "" if usable else _action_disabled_reason(action, enabled, supporting),
            }
        return caps

    def _compute_seek_bar_state(self) -> Tuple[str, float, float, bool, Optional[str]]:
        """Return (mode, position_seconds, duration_seconds, can_seek, owner)."""
        if self.kc.enabled and self.kc.is_connected() and self.kc.duration_seconds > 0:
            if self.kc.can_seek:
                return (
                    "draggable",
                    self.kc.position_seconds,
                    self.kc.duration_seconds,
                    True,
                    "kdeconnect",
                )
        if self.bt.enabled and self.bt.is_connected():
            bt_snap = self.bt.media_snapshot()
            if bt_snap.duration_seconds > 0:
                return (
                    "approx",
                    bt_snap.position_seconds,
                    bt_snap.duration_seconds,
                    True,
                    "bluetooth",
                )
        if self.kc.enabled and self.kc.is_connected() and self.kc.duration_seconds > 0:
            return (
                "readonly",
                self.kc.position_seconds,
                self.kc.duration_seconds,
                False,
                "kdeconnect",
            )
        return "none", 0.0, 0.0, False, None

    def _build_phone_status(self, active: Optional[Any]) -> str:
        if not self.any_enabled:
            return "Off"
        if active is not None:
            return sanitize_bt_text(f"{active.display_name}: {active.status_summary()}")
        if self.bt.enabled and self.bt.has_audio_connected():
            return sanitize_bt_text(f"Bluetooth: {self.bt.status_summary()}")
        if self.kc.enabled and self.kc.has_reachable_phone():
            return f"KDE Connect: {self.kc.status_summary()}"
        return "No connected method"

    def _snapshot(self) -> Dict[str, Any]:
        active = self._active_media_transport()
        media = active.media_snapshot() if active is not None else MediaSnapshot()
        seek_mode, pos_s, dur_s, can_seek, seek_owner = self._compute_seek_bar_state()

        volume_owner = self._owner_for_action("volumeUp")
        volume_pct: Optional[int] = None
        if volume_owner is not None:
            volume_pct = volume_owner.media_snapshot().volume_percent
        if volume_pct is None:
            volume_pct = media.volume_percent

        # Skip length setting is only used when KDE Connect is handling skips.
        skip_owner = self._owner_for_action("forward") or self._owner_for_action("back")
        if skip_owner is not None:
            handles_skip_length = skip_owner.name == "kdeconnect"
        else:
            handles_skip_length = self.kc.enabled and not (
                self.bt.enabled and self.bt.has_audio_connected()
            )

        caps = self._action_capabilities()

        return {
            "enabled": self.any_enabled,
            "masterEnabled": self.master_enabled,
            "skipSeconds": self.skip_seconds,
            "volumeStep": self.volume_step,
            "bindings": dict(self.bindings),
            "activeTransport": active.name if active else None,
            "activeTransportLabel": active.display_name if active else None,
            "phoneStatus": self._build_phone_status(active),
            "phoneName": sanitize_bt_text(media.phone_name) if media.phone_name else None,
            "playerName": sanitize_bt_text(media.player_name) if media.player_name else None,
            "volumePercent": volume_pct,
            "volumeOwner": volume_owner.name if volume_owner else None,
            "title": media.title,
            "artist": media.artist,
            "playbackStatus": media.playback_status,
            "positionSeconds": round(pos_s, 1),
            "durationSeconds": round(dur_s, 1),
            "canSeek": can_seek,
            "seekBarMode": seek_mode,
            "seekBarOwner": seek_owner,
            "btApproxStepSeconds": (
                round(self.bt._measured_step_s, 1)
                if getattr(self.bt, "_measured_step_s", None) is not None
                else None
            ),
            "handlesSkipLength": handles_skip_length,
            "skipUnsupportedMessage": self.bt.hang_message or self.skip_unsupported_message,
            "actionCapabilities": caps,
            "transports": {
                "bluetooth": {
                    "enabled": self.method_prefs["bluetooth"],
                    "active": self.bt.enabled,
                    "connected": self.bt.is_connected(),
                    "deviceConnected": bool(self.master_enabled and self.bt.device_connected),
                    "audioConnected": self.bt.has_audio_connected(),
                    "hasPairedPhone": self.bt.paired_phone_path is not None,
                    "status": self.bt.status_summary(),
                    "supportedActions": sorted(self.bt.supported_actions()),
                },
                "kdeconnect": {
                    "enabled": self.method_prefs["kdeconnect"],
                    "active": self.kc.enabled,
                    "connected": self.kc.is_connected(),
                    "running": self.kc.running,
                    "sessionLabel": self.kc.session_label(),
                    "status": self.kc.status_summary(),
                    "supportedActions": sorted(self.kc.supported_actions()),
                },
                "adb": {
                    "enabled": self.method_prefs["adb"],
                    "active": self.adb.enabled,
                    "connected": self.adb.is_connected(),
                    "available": self.adb.adb_available,
                    "foregroundApp": self.adb.foreground_app,
                    "isFileManager": self.adb.is_file_manager,
                    "status": self.adb.status_summary(),
                    "supportedActions": sorted(self.adb.supported_actions()),
                },
            },
            # Legacy compatibility fields
            "kdeconnectRunning": self.kc.running,
            "kdeconnectSession": self.kc.session_label(),
            "adbAvailable": self.adb.adb_available,
            "adbDevice": "Ready" if self.adb.is_connected() else None,
            "foregroundApp": self.adb.foreground_app,
            "isFileManager": self.adb.is_file_manager,
            "logs": list(self._logs),
        }

    async def _emit_state(self) -> None:
        try:
            await decky.emit("pmc_state", self._snapshot())
        except Exception:
            decky.logger.exception("Failed to emit pmc_state")

    def _load_settings(self) -> Tuple[bool, bool, bool]:
        bt_en = False
        kc_en = False
        adb_en = False
        master_en = False
        try:
            if os.path.exists(SETTINGS_FILE):
                with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                legacy_enabled = bool(data.get("enabled", False))
                bt_en = bool(data.get("bluetooth_enabled", False))
                kc_en = bool(data.get("kdeconnect_enabled", legacy_enabled))
                adb_en = bool(data.get("adb_enabled", legacy_enabled))
                if "enabled" in data:
                    master_en = legacy_enabled
                else:
                    master_en = bt_en or kc_en or adb_en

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
        self.master_enabled = master_en
        self.method_prefs = {
            "bluetooth": bt_en,
            "kdeconnect": kc_en,
            "adb": adb_en,
        }
        return bt_en, kc_en, adb_en

    def _save_settings(self) -> None:
        tmp_path = f"{SETTINGS_FILE}.tmp"
        try:
            os.makedirs(decky.DECKY_PLUGIN_SETTINGS_DIR, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "enabled": self.master_enabled,
                        "bluetooth_enabled": self.method_prefs["bluetooth"],
                        "kdeconnect_enabled": self.method_prefs["kdeconnect"],
                        "adb_enabled": self.method_prefs["adb"],
                        "skip_seconds": self.skip_seconds,
                        "volume_step": self.volume_step,
                        "bindings": dict(self.bindings),
                        "videos_folder": self.sender.videos_folder,
                        "play_after_send": self.sender.play_after_send,
                    },
                    f,
                    indent=2,
                )
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, SETTINGS_FILE)
        except Exception as exc:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            self._add_log("warn", f"Could not save settings: {exc}")

    async def _refresh_enabled_transports(self) -> None:
        async with self._refresh_lock:
            for name in TRANSPORT_ORDER:
                t = self.transports[name]
                if t.enabled:
                    await t.refresh()
            if self.master_enabled and not self.bt.enabled:
                await self.bt.refresh_device_status()

    async def _ensure_skip_worker(self) -> None:
        if self._skip_worker_task is None or self._skip_worker_task.done():
            loop = self.loop or asyncio.get_running_loop()
            self._skip_worker_task = loop.create_task(self._skip_worker_loop())

    async def _clear_skip_queue(self) -> None:
        while not self._skip_queue.empty():
            try:
                self._skip_queue.get_nowait()
                self._skip_queue.task_done()
            except asyncio.QueueEmpty:
                break

    async def _skip_worker_loop(self) -> None:
        try:
            while True:
                net = await self._skip_queue.get()
                taken = 1
                # Presses made while the last skip was running become one larger jump.
                while not self._skip_queue.empty():
                    net += self._skip_queue.get_nowait()
                    taken += 1
                try:
                    if self.any_enabled and net:
                        await self._execute_skip_step(1 if net > 0 else -1, abs(net))
                finally:
                    for _ in range(taken):
                        self._skip_queue.task_done()
        except asyncio.CancelledError:
            return

    async def _queue_skip(self, direction: int) -> None:
        if direction == 0 or not self.any_enabled:
            return
        await self._ensure_skip_worker()
        await self._skip_queue.put(1 if direction > 0 else -1)

    def _skip_unsupported_message(self, tried: List[Any]) -> str:
        if not tried:
            return f"{SKIP_UNSUPPORTED_MSG} in the current configuration."
        tried_label = " / ".join(t.display_name for t in tried)
        disabled = [
            f"Use {self.transports[n].display_name}"
            for n in TRANSPORT_ORDER
            if not self.transports[n].enabled
        ]
        if disabled:
            hint = " or ".join(disabled)
            return f"{SKIP_UNSUPPORTED_MSG} over {tried_label}. Try turning on {hint}."
        return f"{SKIP_UNSUPPORTED_MSG} in the current configuration ({tried_label})."

    def _log_fallback(self, failed: List[ActionResult]) -> None:
        for r in failed:
            self._add_log("info", f"{self.transports[r.transport].display_name} not used: {r.message}")

    def _skip_failed_message(self, tried: List[Any], results: List[ActionResult]) -> str:
        """Say what actually went wrong: the app, a slow phone, or no connection."""
        if any(r.uncertain for r in results):
            return "The phone was slow to answer, so the skip may or may not have worked."
        unsupported = [t for t, r in zip(tried, results) if r.unsupported]
        offline = " / ".join(t.display_name for t, r in zip(tried, results) if not r.unsupported)
        if not unsupported:
            return f"Couldn't skip: nothing is playing, or the phone isn't connected over {offline}."
        msg = self._skip_unsupported_message(unsupported)
        return f"{msg} {offline} isn't connected." if offline else msg

    async def _skip_times(self, t: Any, direction: int, count: int) -> ActionResult:
        if t.name == "kdeconnect":
            return await t.skip(direction, self.skip_seconds * count)
        # Bluetooth and ADB can only send fixed steps.
        res = await t.skip(direction, self.skip_seconds)
        for _ in range(count - 1):
            if not res.ok:
                break
            again = await t.skip(direction, self.skip_seconds)
            if not again.ok:
                break  # Some steps worked; repeating them elsewhere would overshoot.
        return res

    async def _execute_skip_step(self, direction: int, count: int = 1) -> ActionResult:
        if hasattr(self.bt, "cancel_seek"):
            self.bt.cancel_seek()
        action = "forward" if direction > 0 else "back"
        async with self._command_lock:
            candidates = self._enabled_supporting(action)
            if not candidates:
                msg = self._skip_unsupported_message([])
                self.skip_unsupported_message = msg
                await self._log("warn", msg)
                return ActionResult(ok=False, transport="none", message=msg)

            last_result = ActionResult(
                ok=False, transport="none", message=SKIP_UNSUPPORTED_MSG
            )
            tried: List[Any] = []
            results: List[ActionResult] = []
            for t in candidates:
                tried.append(t)
                res = await self._skip_times(t, direction, count)
                results.append(res)
                last_result = res
                if res.ok:
                    self.skip_unsupported_message = None
                    self._log_fallback(results[:-1])
                    await self._emit_state()
                    return res
                if not res.should_fallback:
                    break

            msg = self._skip_failed_message(tried, results)
            self.skip_unsupported_message = msg
            await self._log("warn", msg)
            await self._log("info", "; ".join(f"{r.transport}: {r.message}" for r in results))
            return last_result

    async def _run_fallback_action(self, action: str, method_name: str, *args: Any) -> ActionResult:
        # Volume and mute don't affect position, so let a running seek finish.
        if action not in VOLUME_ACTIONS and hasattr(self.bt, "cancel_seek"):
            self.bt.cancel_seek()
        async with self._command_lock:
            candidates = self._enabled_supporting(action)
            if not candidates:
                return ActionResult(ok=False, transport="none", message=f"No enabled method for {action}")

            if action == "playPause" and getattr(self.bt, "resume_pending", False):
                # Paused by us for a skip and about to resume: only Bluetooth can call that off.
                candidates.sort(key=lambda t: t is not self.bt)

            last_res = ActionResult(ok=False, transport="none", message=f"{action} failed")
            desired: Optional[str] = None
            failed: List[ActionResult] = []
            for t in candidates:
                call = getattr(t, method_name)
                res: ActionResult = (
                    await call(desired=desired) if desired is not None else await call(*args)
                )
                desired = res.desired_status or desired
                last_res = res
                if res.ok:
                    if action == "playPause":
                        self.skip_unsupported_message = None
                    self._log_fallback(failed)
                    await self._emit_state()
                    return res
                failed.append(res)
                if not res.should_fallback:
                    break

            await self._log("warn", f"{action}: {last_res.message or 'No connected method'}")
            return last_res

    async def _dispatch_action(self, action: str) -> None:
        if not self.any_enabled:
            return
        if action == "back":
            await self._queue_skip(-1)
        elif action == "forward":
            await self._queue_skip(1)
        elif action == "playPause":
            await self._run_fallback_action("playPause", "play_pause")
        elif action == "volumeUp":
            await self._run_fallback_action("volumeUp", "adjust_volume", self.volume_step)
        elif action == "volumeDown":
            await self._run_fallback_action("volumeDown", "adjust_volume", -self.volume_step)
        elif action == "mute":
            await self._run_fallback_action("mute", "toggle_mute")
        elif action == "nextTrack":
            await self._run_fallback_action("nextTrack", "next_track")
        elif action == "prevTrack":
            await self._run_fallback_action("prevTrack", "prev_track")

    async def handle_trigger(self, trigger: str) -> None:
        if not self.any_enabled or trigger not in VALID_TRIGGERS or trigger == "None":
            return
        action = next((act for act, bound in self.bindings.items() if bound == trigger), None)
        if action:
            await self._dispatch_action(action)

    async def handle_button_press(self, button: str) -> None:
        await self.handle_trigger(button)

    async def adjust_volume(self, direction: int) -> Dict[str, Any]:
        if direction == 0 or not self.any_enabled:
            return self._snapshot()
        action = "volumeUp" if direction > 0 else "volumeDown"
        delta = self.volume_step if direction > 0 else -self.volume_step
        await self._run_fallback_action(action, "adjust_volume", delta)
        return self._snapshot()

    async def toggle_mute(self) -> Dict[str, Any]:
        if not self.any_enabled:
            return self._snapshot()
        await self._run_fallback_action("mute", "toggle_mute")
        return self._snapshot()

    async def seek_to_position(self, seconds: float) -> Dict[str, Any]:
        target = float(seconds)
        # Only use KDE Connect's exact jump if the bar's times are its own.
        owner = self._compute_seek_bar_state()[4]
        kde_result: Optional[ActionResult] = None
        if owner == "kdeconnect" and self.kc.can_seek:
            kde_result = await self._run_fallback_action("seekTo", "seek_to", target)
            if kde_result.ok:
                self.skip_unsupported_message = None
                await self._emit_state()
                return self._snapshot()
        may_try_bt = kde_result is None or kde_result.should_fallback
        # Runs WITHOUT _command_lock so Play/Pause, a skip or a new drag preempts it at once.
        if may_try_bt and self.bt.enabled and self.bt.is_connected():
            res = await self.bt.seek_to(target)
            if not res.ok:
                msg = self._skip_failed_message([self.bt], [res])
                self.skip_unsupported_message = msg
                await self._log("warn", msg)
            elif res.message != "Cancelled":
                self.skip_unsupported_message = None
        elif kde_result is not None:
            self.skip_unsupported_message = self._skip_failed_message([self.kc], [kde_result])
        await self._emit_state()
        return self._snapshot()

    async def media_action(self, action: str) -> Dict[str, Any]:
        if not self.any_enabled:
            return self._snapshot()
        if action == "back":
            await self._execute_skip_step(-1)
        elif action == "forward":
            await self._execute_skip_step(1)
        elif action == "playPause":
            await self._run_fallback_action("playPause", "play_pause")
        elif action == "nextTrack":
            await self._run_fallback_action("nextTrack", "next_track")
        elif action == "prevTrack":
            await self._run_fallback_action("prevTrack", "prev_track")
        await self._refresh_enabled_transports()
        await self._emit_state()
        return self._snapshot()

    async def _stop_transport(self, name: str) -> None:
        t = self.transports[name]
        if name == "adb" and self.sender.transport == "adb" and self.sender.status in ("checking", "sending"):
            await self.sender.cancel_transfer()
        if name == "kdeconnect" and self.sender.transport == "kdeconnect" and self.sender.status in ("checking", "sending"):
            await self.sender.cancel_transfer()
        await t.disable()

    async def set_transport_enabled(self, name: str, enabled: bool) -> Dict[str, Any]:
        if name not in self.transports:
            return self._snapshot()
        t = self.transports[name]
        target = bool(enabled)
        self.method_prefs[name] = target
        async with self._power_lock:
            if self.method_prefs[name] != target:
                return self._snapshot()  # Changed again while we waited.
            return await self._apply_transport_enabled(name, t, target)

    async def _apply_transport_enabled(self, name: str, t: Any, target: bool) -> Dict[str, Any]:
        if not self.master_enabled:
            self._save_settings()
            await self._log(
                "info",
                f"{t.display_name} preference set to {'On' if target else 'Off'} (controller is off)",
            )
            return self._snapshot()

        if target == t.enabled:
            if target:
                await t.refresh()
            self._save_settings()
            return self._snapshot()

        if target:
            await t.enable()
            await self._log("info", f"{t.display_name} enabled")
        else:
            await self._stop_transport(name)
            if not self.any_enabled:
                await self._clear_skip_queue()
                self.skip_unsupported_message = None
            await self._log("info", f"{t.display_name} disabled")

        self._save_settings()
        await self._emit_state()
        return self._snapshot()

    async def connect_bluetooth_phone(self) -> Dict[str, Any]:
        if not self.bt.enabled:
            return self._snapshot()
        await self.bt.connect_phone()
        await self._emit_state()
        return self._snapshot()

    async def set_bluetooth_audio_connected(self, connected: bool) -> Dict[str, Any]:
        if not self.master_enabled:
            return self._snapshot()
        if bool(connected):
            await self.bt.connect_phone(allow_when_disabled=True)
        else:
            await self.bt.disconnect_phone(allow_when_disabled=True)
        await self._emit_state()
        return self._snapshot()

    async def reconnect_transport(self, name: str) -> Dict[str, Any]:
        if name not in self.transports:
            return self._snapshot()
        t = self.transports[name]
        if not t.enabled:
            return self._snapshot()
        if name == "bluetooth":
            await self.bt.connect_phone()
        elif name == "kdeconnect":
            await self.kc.reconnect()
        elif name == "adb":
            await self.adb.reconnect()
        await self._emit_state()
        return self._snapshot()

    async def reconnect_phone(self) -> Dict[str, Any]:
        """Reconnect only currently enabled transports (never touches disabled ones)."""
        if not self.any_enabled:
            return self._snapshot()
        if self.bt.enabled and not self.bt.is_connected() and self.bt.paired_phone_path:
            await self.bt.connect_phone()
        if self.kc.enabled:
            await self.kc.reconnect()
        if self.adb.enabled:
            await self.adb.reconnect()
        await self._refresh_enabled_transports()
        await self._emit_state()
        return self._snapshot()

    async def set_enabled(self, enabled: bool) -> Dict[str, Any]:
        """Master on/off toggle: remembers each method's saved preference."""
        target = bool(enabled)
        if target == self.master_enabled:
            if target:
                await self._refresh_enabled_transports()
            return self._snapshot()

        self.master_enabled = target
        async with self._power_lock:
            if self.master_enabled != target:
                return self._snapshot()  # Changed again while we waited.
            return await self._apply_master_enabled(target)

    async def _apply_master_enabled(self, target: bool) -> Dict[str, Any]:
        if target:
            for name in TRANSPORT_ORDER:
                if not self.master_enabled:
                    break  # Turned off meanwhile; that call stops whatever we started.
                if self.method_prefs.get(name, False) and not self.transports[name].enabled:
                    await self.transports[name].enable()
            if not self.bt.enabled:
                await self.bt.refresh_device_status()
            await self._log("info", "Controller enabled")
        else:
            await self._clear_skip_queue()
            self.skip_unsupported_message = None
            for name in TRANSPORT_ORDER:
                if self.transports[name].enabled:
                    await self._stop_transport(name)
            await self._log("info", "Controller disabled")

        self._save_settings()
        await self._emit_state()
        return self._snapshot()

    async def get_state(self) -> Dict[str, Any]:
        # The panel polls this; if a slow refresh is still running, don't stack another.
        if not self._refresh_lock.locked():
            await self._refresh_enabled_transports()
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
        await self._log(safe_level, sanitize_bt_text(str(msg))[:200])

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

    async def get_phone_videos(self) -> Dict[str, Any]:
        return await self.library.list_folders()

    async def play_phone_video(self, video_id: int) -> Dict[str, Any]:
        self.bt.cancel_seek()
        # Not while a skip is between its pause and resume.
        async with self._command_lock:
            res = await self.library.play(video_id)
            if res["ok"]:
                self.kc.forget_position()
                self.skip_unsupported_message = None
        await self._emit_state()
        return res

    async def _main(self) -> None:
        self.loop = asyncio.get_running_loop()
        bt_en, kc_en, adb_en = self._load_settings()
        self.adb.adb_available = self.adb.find_adb() is not None
        self._add_log("info", "Plugin loaded")
        async with self._power_lock:
            for name, wanted in (("bluetooth", bt_en), ("kdeconnect", kc_en), ("adb", adb_en)):
                if not self.master_enabled:
                    break
                if wanted and self.method_prefs[name]:
                    await self.transports[name].enable()
                elif name == "bluetooth":
                    await self.bt.refresh_device_status()
        await self._emit_state()

    async def _shutdown_all(self) -> None:
        if self._skip_worker_task and not self._skip_worker_task.done():
            self._skip_worker_task.cancel()
            try:
                await self._skip_worker_task
            except asyncio.CancelledError:
                pass
        self._skip_worker_task = None
        await self.sender.shutdown()
        for name in TRANSPORT_ORDER:
            await self.transports[name].disable()

    async def _unload(self) -> None:
        await self._shutdown_all()
        decky.logger.info("Phone Media Controller unloaded")

    async def _uninstall(self) -> None:
        await self._shutdown_all()
        decky.logger.info("Phone Media Controller uninstalled")
