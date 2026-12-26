import asyncio
import os
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Dict, FrozenSet, List, Optional, Tuple

from kdeconnect_session import KDEConnectSession, KDEConnectSessionResolver
from transport_base import (
    ALL_MEDIA_ACTIONS,
    ActionResult,
    MediaSnapshot,
    MuteMemory,
    may_have_run,
)

MPRIS_PREFIX = "org.mpris.MediaPlayer2.kdeconnect.mpris_"
KDECONNECT_DEST = "org.kde.kdeconnect"
KDECONNECT_DAEMON_PATH = "/modules/kdeconnect"
KDECONNECT_DAEMON_IFACE = "org.kde.kdeconnect.daemon"
KDECONNECT_DEVICE_IFACE = "org.kde.kdeconnect.device"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_ROOT_IFACE = "org.mpris.MediaPlayer2"
MPRIS_PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

KDECONNECT_SUPPORTED_ACTIONS: FrozenSet[str] = ALL_MEDIA_ACTIONS

# KDE Connect keeps listing a phone for a while after it drops off Wi-Fi, and accepts commands
# for it. A quick ping catches that, so the next method gets a chance.
PING_CACHE_S = 4.0
REDISCOVER_INTERVAL_S = 30.0
# After a reconnect (which our own refresh also causes), the daemon can show the phone as
# reachable but without its players until asked. The answer takes under 0.1s.
PLAYER_LIST_INTERVAL_S = 5.0
PLAYER_LIST_WAIT_S = 0.4
# The phone normally reports a new play state within ~0.1s, but VLC can drop a Pause while it
# is still busy with a jump. Play and Pause are safe to repeat, so resend until confirmed.
STATUS_CONFIRM_S = 2.5
STATUS_RESEND_POLLS = 7
STATUS_POLL_S = 0.1
# For a moment after a jump, players such as VLC can report the position from before it. Until
# then count from our own target, or quick skips would all start from the same old position.
JUMP_TRUST_S = 3.0
# VLC sometimes keeps reporting it for up to its next pause. For this long after a jump, a
# report that matches where the video would be without our latest jumps is treated as old. Any
# other position means it was moved on the phone.
STALE_REPORT_S = 60.0
STALE_MATCH_US = 3_000_000
# KDE Connect can briefly report 0 for a video that is minutes in. A skip counted from that
# would throw the user back to the start, so look again before believing it.
NEAR_START_US = 2_000_000
START_RECHECK_POLLS = 10
START_RECHECK_POLL_S = 0.1


@dataclass(frozen=True)
class _Jump:
    svc: str
    target_us: int  # Where the video was at `at`.
    at: float
    playing: bool
    jumped_at: float
    # Where a report from before this jump would be, relative to the target.
    old_offsets: Tuple[int, ...] = ()


_GDBUS_STR_RE = re.compile(r"'((?:\\.|[^'\\])*)'|\"((?:\\.|[^\"\\])*)\"")


def _unescape_gdbus_string(raw: str) -> str:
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


def parse_gdbus_string(output: str) -> Optional[str]:
    m = _GDBUS_STR_RE.search(output)
    if not m:
        return None
    if m.group(1) is not None:
        return _unescape_gdbus_string(m.group(1))
    return _unescape_gdbus_string(m.group(2))


def parse_gdbus_bool(output: str) -> Optional[bool]:
    if "true" in output.lower():
        return True
    if "false" in output.lower():
        return False
    return None


def parse_gdbus_string_list(output: str) -> List[str]:
    items: List[str] = []
    for m in _GDBUS_STR_RE.finditer(output):
        if m.group(1) is not None:
            items.append(_unescape_gdbus_string(m.group(1)))
        else:
            items.append(_unescape_gdbus_string(m.group(2)))
    return items


def parse_gdbus_int64(output: str) -> Optional[int]:
    m = re.search(r"int64\s+(-?\d+)", output)
    if not m:
        return None
    return int(m.group(1))


def parse_gdbus_double(output: str) -> Optional[float]:
    m = re.search(r"(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", output)
    if not m:
        return None
    return float(m.group(1))


def parse_gdbus_metadata_trackid(output: str) -> str:
    m = re.search(r"'mpris:trackid':\s*<objectpath\s+'([^']+)'>", output)
    return m.group(1) if m else MPRIS_PATH


def parse_gdbus_metadata_length(output: str) -> Optional[int]:
    m = re.search(r"'mpris:length':\s*<int64\s+(\d+)>", output)
    return int(m.group(1)) if m else None


def parse_gdbus_meta_string(output: str, key: str) -> Optional[str]:
    m = re.search(
        rf"'{re.escape(key)}':\s*<(?:'((?:\\.|[^'\\])*)'|\"((?:\\.|[^\"\\])*)\")>",
        output,
    )
    if not m:
        return None
    if m.group(1) is not None:
        return _unescape_gdbus_string(m.group(1)).strip()
    return _unescape_gdbus_string(m.group(2)).strip()


def parse_gdbus_meta_artist(output: str) -> Optional[str]:
    m = re.search(r"'xesam:artist':\s*<\[(.*?)\]>", output)
    if not m:
        return None
    items = [s.strip() for s in parse_gdbus_string_list(m.group(1))]
    items = [i for i in items if i]
    return ", ".join(items) if items else None


class KDEConnectTransport:
    name = "kdeconnect"
    display_name = "KDE Connect"

    def __init__(
        self,
        *,
        user_home: str,
        run_cmd: Callable[..., Awaitable[Tuple[int, str, str]]],
        log: Callable[[str, str], Awaitable[None]],
        on_change: Callable[[], Awaitable[None]],
        kc_session: Optional[KDEConnectSessionResolver] = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._run_cmd = run_cmd
        self._log = log
        self._on_change = on_change
        self._sleep_fn = sleep_fn

        self.kc_session = kc_session or KDEConnectSessionResolver(
            user_home=user_home,
            log=log,
            on_session_changed=self._on_session_changed,
        )

        self.enabled: bool = False
        self.running: bool = False
        self.phone_name: Optional[str] = None
        self.phone_reachable: bool = False
        self.player_name: Optional[str] = None
        self.title: Optional[str] = None
        self.artist: Optional[str] = None
        self.playback_status: str = "Unknown"
        self.position_seconds: float = 0.0
        self.duration_seconds: float = 0.0
        self.can_seek: bool = False
        self.volume_percent: Optional[int] = None
        self.mute_memory = MuteMemory()
        # (service, position we asked for, when, whether it was playing)
        self._last_jump: Optional[_Jump] = None
        # (service, track length) of the video last seen well past its start.
        self._seen_past_start: Optional[Tuple[str, Optional[int]]] = None
        self._phone_ids: Dict[str, str] = {}
        self._ping_at: float = float("-inf")
        self._ping_ok: bool = True
        self._rediscover_at: float = float("-inf")
        self._rediscover_task: Optional[asyncio.Task[None]] = None
        self._player_list_at: float = float("-inf")

        self._cached_mpris_svc: Optional[str] = None
        self._re_resolving: bool = False
        self._startup_refresh_task: Optional[asyncio.Task[None]] = None

    def supported_actions(self) -> FrozenSet[str]:
        return KDECONNECT_SUPPORTED_ACTIONS

    def is_connected(self) -> bool:
        return self.enabled and self._cached_mpris_svc is not None

    def has_reachable_phone(self) -> bool:
        return self.enabled and self.phone_reachable

    def session_label(self) -> str:
        if not self.enabled:
            return "Off"
        return self.kc_session.session_label()

    def build_env(self, base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        return self.kc_session.build_env(base_env if base_env is not None else os.environ)

    def status_summary(self) -> str:
        if not self.enabled:
            return "Off"
        if self._cached_mpris_svc and self.phone_name:
            if self.player_name:
                return f"Connected ({self.phone_name} / {self.player_name})"
            return f"Connected ({self.phone_name})"
        if not self.running:
            return "Daemon unavailable"
        if self.phone_reachable and self.phone_name:
            return f"Reachable ({self.phone_name}, no player)"
        if self.phone_name:
            return f"Unreachable ({self.phone_name})"
        return "No paired phone"

    def media_snapshot(self) -> MediaSnapshot:
        return MediaSnapshot(
            connected=self.is_connected(),
            phone_name=self.phone_name,
            player_name=self.player_name,
            title=self.title,
            artist=self.artist,
            playback_status=self.playback_status,
            position_seconds=self.position_seconds,
            duration_seconds=self.duration_seconds,
            can_seek=self.can_seek,
            volume_percent=self.volume_percent,
            extra={"sessionLabel": self.session_label()},
        )

    def _clear_media_state(self) -> None:
        self.title = None
        self.artist = None
        self.playback_status = "Unknown"
        self.position_seconds = 0.0
        self.duration_seconds = 0.0
        self.can_seek = False

    async def _on_session_changed(
        self,
        _old: Optional[KDEConnectSession],
        new: Optional[KDEConnectSession],
    ) -> None:
        self._cached_mpris_svc = None
        self.player_name = None
        self._clear_media_state()
        self.running = new is not None
        await self._on_change()

    async def enable(self) -> None:
        if self.enabled:
            return
        self.enabled = True
        sess = await self.kc_session.enable()
        self.running = sess is not None
        await self.refresh()
        if not self._cached_mpris_svc:
            loop = asyncio.get_running_loop()
            self._startup_refresh_task = loop.create_task(self._startup_refresh_burst())

    async def disable(self) -> None:
        """Stop only our own kdeconnectd (via resolver) and never contact D-Bus."""
        self.enabled = False
        if self._startup_refresh_task and not self._startup_refresh_task.done():
            self._startup_refresh_task.cancel()
            try:
                await self._startup_refresh_task
            except asyncio.CancelledError:
                pass
        self._startup_refresh_task = None
        if self._rediscover_task and not self._rediscover_task.done():
            self._rediscover_task.cancel()
        self._rediscover_task = None
        await self.kc_session.disable()
        self.running = False
        self._cached_mpris_svc = None
        self.phone_name = None
        self.phone_reachable = False
        self.player_name = None
        self.volume_percent = None
        self._clear_media_state()

    async def _startup_refresh_burst(self) -> None:
        try:
            for delay in (0.6, 1.2, 2.0, 3.0):
                await self._sleep_fn(delay)
                if not self.enabled:
                    return
                await self.refresh()
                await self._on_change()
                if self._cached_mpris_svc:
                    return
        except asyncio.CancelledError:
            return

    async def reconnect(self) -> ActionResult:
        if not self.enabled:
            return ActionResult(ok=False, transport=self.name, message="KDE Connect is disabled")
        await self.kc_session.resolve(
            allow_start=True, force_refresh=True, respect_backoff=False
        )
        await self.refresh()
        if self._cached_mpris_svc:
            return ActionResult(ok=True, transport=self.name, message=self.status_summary())
        return ActionResult(ok=self.running, transport=self.name, message=self.status_summary())

    async def _gdbus_call(
        self,
        dest: str,
        obj_path: str,
        method: str,
        args: Optional[List[str]] = None,
        timeout: float = 3.0,
        resolve_on_failure: bool = True,
    ) -> Tuple[int, str, str]:
        if not self.enabled:
            return -1, "", "KDE Connect is disabled"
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
        rc, out, err = await self._run_cmd(cmd, timeout=timeout, use_user_env=True)
        if (
            rc != 0
            and resolve_on_failure
            and self.enabled
            and not self._re_resolving
            and (dest == KDECONNECT_DEST or dest.startswith(MPRIS_PREFIX))
        ):
            self._re_resolving = True
            try:
                await self.kc_session.handle_command_failure()
            finally:
                self._re_resolving = False
        return rc, out, err

    async def is_on_bus(self) -> bool:
        if not self.enabled:
            return False
        rc, out, _ = await self._gdbus_call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus.NameHasOwner",
            [KDECONNECT_DEST],
            timeout=2.0,
        )
        return rc == 0 and (parse_gdbus_bool(out) is True)

    async def list_paired_phones(self) -> List[Dict[str, Any]]:
        if not self.enabled:
            return []
        rc, out, _ = await self._gdbus_call(
            KDECONNECT_DEST,
            KDECONNECT_DAEMON_PATH,
            f"{KDECONNECT_DAEMON_IFACE}.devices",
            ["false", "true"],
            timeout=2.5,
        )
        if rc != 0:
            return []
        device_ids = parse_gdbus_string_list(out)
        phones: List[Dict[str, Any]] = []
        for dev_id in device_ids:
            dev_path = f"{KDECONNECT_DAEMON_PATH}/devices/{dev_id}"
            rc_t, out_t, _ = await self._gdbus_call(
                KDECONNECT_DEST, dev_path, f"{PROPS_IFACE}.Get", [KDECONNECT_DEVICE_IFACE, "type"]
            )
            if rc_t != 0 or parse_gdbus_string(out_t) != "phone":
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
                    "name": parse_gdbus_string(out_n) or dev_id,
                    "reachable": parse_gdbus_bool(out_r) is True,
                }
            )
        self._phone_ids = {p["name"]: p["id"] for p in phones}
        if phones and not any(p["reachable"] for p in phones):
            self._rediscover_phones()
        return phones

    def _rediscover_phones(self) -> None:
        """Look for a paired phone that dropped off, without delaying the current action."""
        now = time.monotonic()
        if now - self._rediscover_at < REDISCOVER_INTERVAL_S:
            return
        self._rediscover_at = now
        self._rediscover_task = asyncio.get_running_loop().create_task(
            self.kc_session.refresh_devices()
        )

    async def _phone_answers(self, phone: Optional[str]) -> bool:
        """False only if the phone's known address clearly doesn't answer a ping."""
        if time.monotonic() - self._ping_at < PING_CACHE_S:
            return self._ping_ok
        dev_id = self._phone_ids.get(phone or "")
        if not dev_id:
            return True
        rc, out, _ = await self._gdbus_call(
            KDECONNECT_DEST,
            f"{KDECONNECT_DAEMON_PATH}/devices/{dev_id}",
            f"{PROPS_IFACE}.Get",
            [KDECONNECT_DEVICE_IFACE, "reachableAddresses"],
            timeout=2.0,
            resolve_on_failure=False,
        )
        addresses = [
            a for a in parse_gdbus_string_list(out) if re.fullmatch(r"\d+(?:\.\d+){3}", a)
        ]
        if rc != 0 or not addresses:
            return True  # Older KDE Connect, or a Bluetooth link: nothing to ping.
        self._ping_ok = False
        for _ in range(2):  # A sleeping phone can miss the first one.
            rc, _, _ = await self._run_cmd(["ping", "-c1", "-W1", addresses[0]], timeout=2.0)
            if rc != 1:  # 1 is "no reply"; other errors say nothing about the phone.
                self._ping_ok = True
                break
        self._ping_at = time.monotonic()
        return self._ping_ok

    async def _find_player(
        self,
    ) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[ActionResult]]:
        """Phone's player, or the reason to use another method instead."""
        message = "KDE Connect disabled"
        if self.enabled:
            svc, phone, player = await self.find_phone_mpris()
            if svc and await self._phone_answers(phone):
                return svc, phone, player, None
            message = f"{phone} is not answering on Wi-Fi" if svc else "No phone MPRIS player"
            if svc:
                self._rediscover_phones()
        return None, None, None, ActionResult(
            ok=False, transport=self.name, message=message, should_fallback=True
        )

    def _failed(self, rc: int, err: str) -> ActionResult:
        uncertain = may_have_run(rc, err)
        return ActionResult(
            ok=False,
            transport=self.name,
            message=err or f"exit {rc}",
            should_fallback=not uncertain,
            uncertain=uncertain,
        )

    async def list_mpris_services(self) -> List[str]:
        if not self.enabled:
            return []
        rc, out, _ = await self._gdbus_call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus.ListNames",
            timeout=2.5,
        )
        if rc != 0:
            return []
        return [s for s in parse_gdbus_string_list(out) if s.startswith(MPRIS_PREFIX)]

    async def find_phone_mpris(
        self, phones: Optional[List[Dict[str, Any]]] = None
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        if not self.enabled:
            self._cached_mpris_svc = None
            return None, None, None
        if phones is None:
            phones = await self.list_paired_phones()
        found = await self._match_player(phones)
        if found[0] is None and await self._request_player_lists(phones):
            waited = 0.0
            while found[0] is None and waited < PLAYER_LIST_WAIT_S:
                await self._sleep_fn(STATUS_POLL_S)
                waited += STATUS_POLL_S
                found = await self._match_player(phones)
        return found

    async def _request_player_lists(self, phones: List[Dict[str, Any]]) -> bool:
        reachable = [p for p in phones if p["reachable"]]
        now = time.monotonic()
        if not reachable or now - self._player_list_at < PLAYER_LIST_INTERVAL_S:
            return False
        self._player_list_at = now
        for p in reachable:
            await self._gdbus_call(
                KDECONNECT_DEST,
                f"{KDECONNECT_DAEMON_PATH}/devices/{p['id']}/mprisremote",
                f"{KDECONNECT_DEVICE_IFACE}.mprisremote.requestPlayerList",
                timeout=2.0,
                resolve_on_failure=False,
            )
        return True

    async def _match_player(
        self, phones: List[Dict[str, Any]]
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        phone_names = [p["name"] for p in phones if p["reachable"]]

        svcs = await self.list_mpris_services()
        if not svcs:
            self._cached_mpris_svc = None
            return None, None, None

        if self._cached_mpris_svc in svcs:
            svcs.remove(self._cached_mpris_svc)
            svcs.insert(0, self._cached_mpris_svc)

        # Strictly control paired phones only — never a computer's media.
        if not phone_names:
            self._cached_mpris_svc = None
            return None, None, None

        matches: List[Tuple[str, str, str]] = []
        for svc in svcs:
            rc, out, _ = await self._gdbus_call(
                svc, MPRIS_PATH, f"{PROPS_IFACE}.Get", [MPRIS_ROOT_IFACE, "Identity"], timeout=2.0
            )
            if rc != 0:
                continue
            identity = parse_gdbus_string(out) or ""
            player = identity.rsplit(" - ", 1)[0] if " - " in identity else identity
            for name in phone_names:
                if identity.endswith(f" - {name}") or identity == name:
                    matches.append((svc, name, player))
                    break

        if not matches:
            self._cached_mpris_svc = None
            return None, None, None

        if len(matches) > 1:
            for svc, phone, player in matches:
                rc_s, out_s, _ = await self._gdbus_call(
                    svc,
                    MPRIS_PATH,
                    f"{PROPS_IFACE}.Get",
                    [MPRIS_PLAYER_IFACE, "PlaybackStatus"],
                    timeout=2.0,
                )
                if rc_s == 0 and parse_gdbus_string(out_s) == "Playing":
                    self._cached_mpris_svc = svc
                    return svc, phone, player

        chosen = matches[0]
        self._cached_mpris_svc = chosen[0]
        return chosen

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
        self.title = parse_gdbus_meta_string(out_m, "xesam:title") or None
        self.artist = parse_gdbus_meta_artist(out_m)
        status_m = re.search(r"'PlaybackStatus':\s*<(?:'([^']*)'|\"([^\"]*)\")>", out_m)
        self.playback_status = (
            (status_m.group(1) if status_m.group(1) is not None else status_m.group(2))
            if status_m
            else "Unknown"
        )
        pos_m = re.search(r"'Position':\s*<int64\s+(-?\d+)>", out_m)
        position_us = (
            max(0, self._correct_position(svc, int(pos_m.group(1)), self.playback_status))
            if pos_m
            else 0
        )
        self.position_seconds = position_us / 1_000_000.0
        length_us = parse_gdbus_metadata_length(out_m)
        self.duration_seconds = max(0.0, length_us / 1_000_000.0) if length_us else 0.0
        if self.position_seconds * 1_000_000 >= NEAR_START_US:
            self._seen_past_start = (svc, length_us)
        can_seek_m = re.search(r"'CanSeek':\s*<(true|false)>", out_m)
        self.can_seek = (can_seek_m.group(1) == "true") if can_seek_m else False
        vol_m = re.search(r"'Volume':\s*<(-?\d+(?:\.\d+)?)>", out_m)
        if vol_m:
            v = float(vol_m.group(1))
            if v >= 0:
                self.volume_percent = max(0, min(100, round(v * 100)))

    async def refresh(self) -> MediaSnapshot:
        if not self.enabled:
            return self.media_snapshot()

        on_bus = await self.is_on_bus()
        self.running = on_bus
        if not on_bus:
            await self.kc_session.handle_command_failure()
            on_bus = await self.is_on_bus()
            self.running = on_bus
        if not on_bus:
            self._cached_mpris_svc = None
            self.phone_name = None
            self.phone_reachable = False
            self.player_name = None
            self.volume_percent = None
            self._clear_media_state()
            return self.media_snapshot()

        phones = await self.list_paired_phones()
        reachable = [p for p in phones if p["reachable"]]
        svc, mpris_phone, player = await self.find_phone_mpris(phones)

        if svc:
            self.phone_name = mpris_phone
            self.phone_reachable = True
            self.player_name = player
            await self._refresh_media_state(svc)
        elif reachable:
            self.phone_name = reachable[0]["name"]
            self.phone_reachable = True
            self.player_name = None
            self.volume_percent = None
            self._clear_media_state()
        elif phones:
            self.phone_name = phones[0]["name"]
            self.phone_reachable = False
            self.player_name = None
            self.volume_percent = None
            self._clear_media_state()
        else:
            self.phone_name = None
            self.phone_reachable = False
            self.player_name = None
            self.volume_percent = None
            self._clear_media_state()

        return self.media_snapshot()

    async def _get_mpris_position(self, svc: str) -> Optional[int]:
        rc, out, _ = await self._gdbus_call(
            svc, MPRIS_PATH, f"{PROPS_IFACE}.Get", [MPRIS_PLAYER_IFACE, "Position"], timeout=2.0
        )
        if rc != 0:
            return None
        return parse_gdbus_int64(out)

    async def _get_mpris_metadata(self, svc: str) -> Tuple[str, Optional[int]]:
        rc, out, _ = await self._gdbus_call(
            svc, MPRIS_PATH, f"{PROPS_IFACE}.Get", [MPRIS_PLAYER_IFACE, "Metadata"], timeout=2.0
        )
        if rc != 0:
            return MPRIS_PATH, None
        return parse_gdbus_metadata_trackid(out), parse_gdbus_metadata_length(out)

    async def _get_mpris_volume(self, svc: str) -> Optional[int]:
        rc, out, _ = await self._gdbus_call(
            svc, MPRIS_PATH, f"{PROPS_IFACE}.Get", [MPRIS_PLAYER_IFACE, "Volume"], timeout=2.0
        )
        if rc != 0:
            return None
        val = parse_gdbus_double(out)
        if val is None or val < 0:
            return None
        return max(0, min(100, round(val * 100)))

    async def _set_mpris_volume(self, svc: str, percent: int) -> Tuple[int, str]:
        clamped = max(0, min(100, int(percent)))
        rc, _, err = await self._gdbus_call(
            svc,
            MPRIS_PATH,
            f"{PROPS_IFACE}.Set",
            [MPRIS_PLAYER_IFACE, "Volume", f"<double {clamped / 100.0:.2f}>"],
            timeout=2.5,
        )
        return rc, err

    async def _get_play_status(self, svc: str) -> Optional[str]:
        rc, out, _ = await self._gdbus_call(
            svc,
            MPRIS_PATH,
            f"{PROPS_IFACE}.Get",
            [MPRIS_PLAYER_IFACE, "PlaybackStatus"],
            timeout=2.0,
        )
        return parse_gdbus_string(out) if rc == 0 else None

    def _expected_position(self, svc: str) -> Optional[int]:
        """Where our last jump should be by now, if it was recent."""
        jump = self._last_jump
        if jump is None or jump.svc != svc:
            return None
        now = time.monotonic()
        if now - jump.jumped_at > STALE_REPORT_S:
            self._last_jump = None
            return None
        return jump.target_us + (int((now - jump.at) * 1_000_000) if jump.playing else 0)

    def _correct_position(self, svc: str, reported_us: int, status: Optional[str]) -> int:
        """The reported position, or our own if the report is from before our last jump."""
        expected = self._expected_position(svc)
        if expected is None or self._last_jump is None:
            return reported_us
        if time.monotonic() - self._last_jump.jumped_at <= JUMP_TRUST_S:
            return expected
        if (status == "Playing") != self._last_jump.playing:
            self._last_jump = None  # Paused or resumed on the phone, which updates its report.
            return reported_us
        error = reported_us - expected
        if abs(error) <= STALE_MATCH_US:
            return reported_us
        if any(abs(error - old) <= STALE_MATCH_US for old in self._last_jump.old_offsets):
            return expected
        self._last_jump = None  # Moved on the phone.
        return reported_us

    async def _start_position(self, svc: str) -> Tuple[Optional[int], Optional[int], str]:
        """Position to skip from (None if not known), track length and track id."""
        track_id, length_us = await self._get_mpris_metadata(svc)
        position = await self._get_mpris_position(svc)
        if position is not None and self._expected_position(svc) is not None:
            corrected = self._correct_position(
                svc, position, await self._get_play_status(svc)
            )
            if self._last_jump is not None:
                return corrected, length_us, track_id
        polls = 0
        while (
            position is not None
            and position < NEAR_START_US
            and (not length_us or self._seen_past_start == (svc, length_us))
            and polls < START_RECHECK_POLLS
        ):
            await self._sleep_fn(START_RECHECK_POLL_S)
            polls += 1
            track_id, length_us = await self._get_mpris_metadata(svc)
            position = await self._get_mpris_position(svc)
        if position is None or (position < NEAR_START_US and not length_us):
            return None, length_us, track_id
        self._seen_past_start = (svc, length_us) if position >= NEAR_START_US else None
        return position, length_us, track_id

    async def _call_player(self, svc: str, method: str, args: Optional[List[str]] = None) -> Tuple[int, str]:
        rc, _, err = await self._gdbus_call(
            svc, MPRIS_PATH, f"{MPRIS_PLAYER_IFACE}.{method}", args, timeout=3.0
        )
        return rc, err

    async def play_pause(self, desired: Optional[str] = None) -> ActionResult:
        """Send an explicit Play or Pause and check that the phone reports it."""
        svc, phone, player, failure = await self._find_player()
        if failure or not svc:
            if failure:
                failure.desired_status = desired
            return failure or self._failed(-1, "No phone MPRIS player")
        status = await self._get_play_status(svc)
        if status is None:
            return ActionResult(
                ok=False,
                transport=self.name,
                message="Could not read the play state",
                should_fallback=True,
                desired_status=desired,
            )
        target = desired or ("Paused" if status == "Playing" else "Playing")
        method = "Pause" if target == "Paused" else "Play"
        if status != target:
            rc, err = await self._call_player(svc, method)
            if rc != 0:
                res = self._failed(rc, err)
                # An explicit Play/Pause is safe to repeat by another method.
                res.should_fallback = True
                res.desired_status = target
                return res
            polls = 0
            while await self._get_play_status(svc) != target:
                if polls * STATUS_POLL_S >= STATUS_CONFIRM_S:
                    return ActionResult(
                        ok=False,
                        transport=self.name,
                        message=f"{phone} did not confirm {method}",
                        should_fallback=True,
                        uncertain=True,
                        desired_status=target,
                    )
                await self._sleep_fn(STATUS_POLL_S)
                polls += 1
                if polls % STATUS_RESEND_POLLS == 0:
                    await self._call_player(svc, method)
        self.playback_status = target
        expected = self._expected_position(svc)
        if expected is not None and self._last_jump is not None:
            self._last_jump = replace(
                self._last_jump, target_us=expected, at=time.monotonic(), playing=target == "Playing"
            )
        await self._log("info", f"KDE Connect {method} ({phone} / {player})")
        return ActionResult(ok=True, transport=self.name, message=f"KDE Connect {method}")

    async def _set_position(
        self,
        svc: str,
        target_us: int,
        length_us: Optional[int],
        track_id: str,
        start_us: Optional[int] = None,
    ) -> ActionResult:
        """Jump to an exact position.

        KDE Connect shows the requested position at once, without waiting for the phone, so
        reading it back proves nothing; an app that ignores the jump can't be detected here.
        """
        target_us = max(0, target_us)
        if length_us:
            target_us = min(target_us, length_us)
        rc, err = await self._call_player(svc, "SetPosition", [track_id, str(target_us)])
        if rc != 0:
            return self._failed(rc, err)
        self.position_seconds = target_us / 1_000_000.0
        playing = await self._get_play_status(svc) == "Playing"
        now = time.monotonic()
        before = self._expected_position(svc)
        old = [before + o for o in self._last_jump.old_offsets] if before is not None and self._last_jump else []
        old += [pos for pos in (before, start_us) if pos is not None]
        self._last_jump = _Jump(
            svc, target_us, now, playing, now, tuple(pos - target_us for pos in old[-12:])
        )
        return ActionResult(
            ok=True, transport=self.name, position_seconds=self.position_seconds
        )

    async def _can_seek(self, svc: str) -> bool:
        rc, out, _ = await self._gdbus_call(
            svc, MPRIS_PATH, f"{PROPS_IFACE}.Get", [MPRIS_PLAYER_IFACE, "CanSeek"], timeout=2.0
        )
        return not (rc == 0 and parse_gdbus_bool(out) is False)

    async def skip(self, direction: int, skip_seconds: int) -> ActionResult:
        """Jump relative to the current position.

        Uses SetPosition only: VLC and YouTube on Android ignore the relative Seek.
        """
        svc, phone, player, failure = await self._find_player()
        if failure or not svc:
            return failure or self._failed(-1, "No phone MPRIS player")
        can_seek = await self._can_seek(svc)
        position, length_us, track_id = (
            await self._start_position(svc) if can_seek else (None, None, "")
        )
        if position is None:
            return ActionResult(
                ok=False,
                transport=self.name,
                message=f"{player}'s position isn't known" if can_seek else f"{player} can't seek",
                should_fallback=True,
                unsupported=not can_seek,
            )
        offset_s = (1 if direction > 0 else -1) * int(skip_seconds)
        res = await self._set_position(svc, position + offset_s * 1_000_000, length_us, track_id, position)
        if res.ok:
            res.message = f"KDE Connect skip {offset_s:+d}s"
            await self._log("info", f"{res.message} ({phone} / {player})")
        return res

    async def seek_to(self, seconds: float) -> ActionResult:
        svc, phone, player, failure = await self._find_player()
        if failure or not svc:
            return failure or self._failed(-1, "No phone MPRIS player")
        track_id, length_us = await self._get_mpris_metadata(svc)
        start_us = await self._get_mpris_position(svc)
        res = await self._set_position(
            svc, int(float(seconds) * 1_000_000), length_us, track_id, start_us
        )
        if res.ok:
            mins, secs = divmod(int(self.position_seconds), 60)
            await self._log("info", f"KDE Connect seek to {mins}:{secs:02d} ({phone} / {player})")
        return res

    async def _change_volume(self, pick: Callable[[int], Tuple[int, str]]) -> ActionResult:
        svc, phone, _, failure = await self._find_player()
        if failure or not svc:
            return failure or self._failed(-1, "No phone MPRIS player")
        cur = await self._get_mpris_volume(svc)
        if cur is None:
            return ActionResult(
                ok=False, transport=self.name, message="Volume unavailable", should_fallback=True
            )
        target, label = pick(cur)
        rc, err = await self._set_mpris_volume(svc, target)
        if rc != 0:
            return self._failed(rc, err)
        self.volume_percent = target
        await self._log("info", f"KDE Connect {label} ({phone})")
        return ActionResult(ok=True, transport=self.name, volume_percent=target)

    async def adjust_volume(self, delta_pct: int) -> ActionResult:
        def pick(cur: int) -> Tuple[int, str]:
            target = max(0, min(100, cur + delta_pct))
            return target, f"volume {cur}% → {target}%"

        return await self._change_volume(pick)

    async def toggle_mute(self) -> ActionResult:
        def pick(cur: int) -> Tuple[int, str]:
            if cur > 0:
                self.mute_memory.percent = cur
                return 0, "Muted"
            target = self.mute_memory.restore_percent()
            return target, f"Unmuted → {target}%"

        return await self._change_volume(pick)

    async def _simple_call(self, method: str) -> ActionResult:
        svc, phone, player, failure = await self._find_player()
        if failure or not svc:
            return failure or self._failed(-1, "No phone MPRIS player")
        rc, err = await self._call_player(svc, method)
        if rc != 0:
            return self._failed(rc, err)
        self.forget_position()
        await self._log("info", f"KDE Connect {method} ({phone} / {player})")
        return ActionResult(ok=True, transport=self.name, message=f"KDE Connect {method}")

    def forget_position(self) -> None:
        """Another video was opened: nothing known about the old one applies."""
        self._last_jump = None
        self._seen_past_start = None

    async def next_track(self) -> ActionResult:
        return await self._simple_call("Next")

    async def prev_track(self) -> ActionResult:
        return await self._simple_call("Previous")
