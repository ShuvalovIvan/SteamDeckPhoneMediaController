import asyncio
from collections import deque
from dataclasses import dataclass
import os
import re
import signal
import time
from typing import Awaitable, Callable, Deque, Dict, List, Optional, Tuple

KDECONNECT_DEST = "org.kde.kdeconnect"
KDECONNECT_DAEMON_PATH = "/modules/kdeconnect"
KDECONNECT_DAEMON_IFACE = "org.kde.kdeconnect.daemon"

RESOLVE_BACKOFFS: Tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)
HEALTHY_UPTIME_SECONDS = 60.0
SESSION_CHECK_INTERVAL = 15.0


@dataclass(frozen=True)
class KDEConnectSession:
    pid: Optional[int]
    dbus_address: str
    xdg_runtime_dir: str
    source: str  # "nested-desktop" | "user-bus" | "external" | "plugin"
    is_owned: bool

    def label(self) -> str:
        if self.source == "nested-desktop":
            return "Nested Desktop"
        if self.source == "plugin":
            return "Plugin daemon"
        if self.source == "user-bus":
            return "User D-Bus"
        return "External session"


def parse_proc_environ(raw: bytes) -> Dict[str, str]:
    env: Dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if b"=" in entry:
            k, v = entry.split(b"=", 1)
            env[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    return env


def classify_session_source(xdg_runtime_dir: str, dbus_address: str, default_bus: str) -> str:
    if "nested-desktop" in (xdg_runtime_dir or "").lower():
        return "nested-desktop"
    if dbus_address == default_bus:
        return "user-bus"
    return "external"


def _parse_string_list(output: str) -> List[str]:
    items: List[str] = []
    for m in re.finditer(r"'((?:\\.|[^'\\])*)'|\"((?:\\.|[^\"\\])*)\"", output):
        val = m.group(1) if m.group(1) is not None else m.group(2)
        items.append(val.replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\"))
    return items


class KDEConnectSessionResolver:
    """Finds and shares an existing user kdeconnectd D-Bus session.

    Rules:
    - Prefer a daemon this plugin did not start, and prefer Nested Desktop's when several exist.
    - Start our own daemon only when no responding external daemon exists.
    - If an external daemon appears while ours is running, stop ours, switch to it, and refresh.
    - If the active daemon exits or disappears, re-resolve with backoff.
    - Only ever stop the process spawned by this plugin.
    """

    def __init__(
        self,
        *,
        user_home: str,
        log: Callable[[str, str], Awaitable[None]],
        on_session_changed: Callable[[Optional[KDEConnectSession], Optional[KDEConnectSession]], Awaitable[None]],
        find_pids: Optional[Callable[[], Awaitable[List[int]]]] = None,
        read_environ: Optional[Callable[[int], Dict[str, str]]] = None,
        probe_session: Optional[Callable[[str, str], Awaitable[Tuple[bool, int]]]] = None,
        start_own_proc: Optional[Callable[[Dict[str, str]], Awaitable[Optional[asyncio.subprocess.Process]]]] = None,
        refresh_cli: Optional[Callable[[KDEConnectSession], Awaitable[None]]] = None,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
        uid: Optional[int] = None,
    ) -> None:
        self.user_home = user_home
        self._uid = os.getuid() if uid is None else uid
        self.default_runtime_dir = f"/run/user/{self._uid}"
        self.default_dbus_address = f"unix:path={self.default_runtime_dir}/bus"

        self._log = log
        self._on_session_changed = on_session_changed
        self._find_pids_fn = find_pids or self._default_find_pids
        self._read_environ_fn = read_environ or self._default_read_environ
        self._probe_fn = probe_session or self._default_probe_session
        self._start_own_fn = start_own_proc or self._default_start_own_proc
        self._refresh_cli_fn = refresh_cli or self._default_refresh_cli
        self._sleep_fn = sleep_fn or asyncio.sleep

        self.active_session: Optional[KDEConnectSession] = None
        self._own_proc: Optional[asyncio.subprocess.Process] = None
        self._own_started_at: float = 0.0
        self._own_stderr: Deque[str] = deque(maxlen=20)
        self._monitor_task: Optional[asyncio.Task[None]] = None
        self._check_task: Optional[asyncio.Task[None]] = None
        self._resolve_lock = asyncio.Lock()
        self._backoff_attempt: int = 0
        self._enabled: bool = False
        self._next_retry_at: float = 0.0

    def session_label(self) -> str:
        if not self._enabled:
            return "Off"
        if self.active_session is None:
            return "Not connected"
        return self.active_session.label()

    def build_env(
        self,
        base_env: Optional[Dict[str, str]] = None,
        session: Optional[KDEConnectSession] = None,
    ) -> Dict[str, str]:
        env = dict(os.environ if base_env is None else base_env)
        target = session or self.active_session
        if target is not None:
            env["DBUS_SESSION_BUS_ADDRESS"] = target.dbus_address
            env["XDG_RUNTIME_DIR"] = target.xdg_runtime_dir or self.default_runtime_dir
        else:
            env["DBUS_SESSION_BUS_ADDRESS"] = self.default_dbus_address
            env["XDG_RUNTIME_DIR"] = self.default_runtime_dir
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["HOME"] = self.user_home or env.get("HOME", "/home/deck")
        return env

    def _own_pid(self) -> Optional[int]:
        if self._own_proc is not None and self._own_proc.returncode is None:
            return self._own_proc.pid
        return None

    async def _default_find_pids(self) -> List[int]:
        try:
            proc = await asyncio.create_subprocess_exec(
                "ps",
                "-u",
                str(self._uid),
                "-o",
                "pid,stat,comm",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
            if proc.returncode != 0:
                return []
        except Exception:
            return []

        pids: List[int] = []
        for line in out_b.decode("utf-8", errors="replace").splitlines()[1:]:
            parts = line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            pid_s, stat, comm = parts
            if comm != "kdeconnectd" or "Z" in stat:
                continue
            try:
                pids.append(int(pid_s))
            except ValueError:
                continue
        return pids

    def _default_read_environ(self, pid: int) -> Dict[str, str]:
        try:
            raw = open(f"/proc/{pid}/environ", "rb").read()
        except OSError:
            return {}
        return parse_proc_environ(raw)

    async def _default_probe_session(
        self, dbus_address: str, xdg_runtime_dir: str
    ) -> Tuple[bool, int]:
        """Return (responsive, reachable_device_count)."""
        env = dict(os.environ)
        env["DBUS_SESSION_BUS_ADDRESS"] = dbus_address
        env["XDG_RUNTIME_DIR"] = xdg_runtime_dir or self.default_runtime_dir
        env["HOME"] = self.user_home or env.get("HOME", "/home/deck")
        try:
            proc = await asyncio.create_subprocess_exec(
                "gdbus",
                "call",
                "--session",
                "--dest",
                KDECONNECT_DEST,
                "--object-path",
                KDECONNECT_DAEMON_PATH,
                "--method",
                f"{KDECONNECT_DAEMON_IFACE}.devices",
                "true",  # onlyReachable=true
                "true",  # onlyPaired=true
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
            if proc.returncode != 0:
                return False, 0
            ids = _parse_string_list(out_b.decode("utf-8", errors="replace"))
            return True, len(ids)
        except Exception:
            return False, 0

    async def _default_start_own_proc(
        self, env: Dict[str, str]
    ) -> Optional[asyncio.subprocess.Process]:
        return await asyncio.create_subprocess_exec(
            "/usr/bin/kdeconnectd",
            "--replace",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )

    async def _default_refresh_cli(self, session: KDEConnectSession) -> None:
        env = self.build_env(session=session)
        try:
            proc = await asyncio.create_subprocess_exec(
                "kdeconnect-cli",
                "--refresh",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            await asyncio.wait_for(proc.communicate(), timeout=4.0)
        except Exception:
            pass

    async def _set_active_session(self, new_session: Optional[KDEConnectSession]) -> bool:
        old = self.active_session
        changed = (
            (old is None) != (new_session is None)
            or (
                old is not None
                and new_session is not None
                and (old.dbus_address != new_session.dbus_address or old.pid != new_session.pid)
            )
        )
        self.active_session = new_session
        if changed:
            await self._on_session_changed(old, new_session)
        return changed

    async def _stop_own_proc(self) -> None:
        if self._monitor_task and not self._monitor_task.done():
            current = asyncio.current_task()
            if self._monitor_task is not current:
                self._monitor_task.cancel()
                try:
                    await self._monitor_task
                except asyncio.CancelledError:
                    pass
        self._monitor_task = None

        proc = self._own_proc
        self._own_proc = None
        if proc is None:
            return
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
            await self._log("info", f"Stopped plugin kdeconnectd (PID {proc.pid})")

    async def _monitor_own_proc(self, proc: asyncio.subprocess.Process) -> None:
        started_at = time.monotonic()
        try:
            if proc.stderr is not None:
                while True:
                    line = await proc.stderr.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", errors="replace").strip()
                    if text:
                        self._own_stderr.append(text[:200])
            rc = await proc.wait()
        except asyncio.CancelledError:
            return

        if not self._enabled or self._own_proc is not proc:
            return

        self._own_proc = None
        if time.monotonic() - started_at >= HEALTHY_UPTIME_SECONDS:
            self._backoff_attempt = 0

        delay = self._next_backoff()
        last_err = self._own_stderr[-1] if self._own_stderr else ""
        detail = f": {last_err}" if last_err else ""
        await self._log(
            "warn",
            f"Plugin kdeconnectd exited (code {rc}){detail}; re-resolving in {delay:.0f}s",
        )
        await self._set_active_session(None)
        try:
            await self._sleep_fn(delay)
        except asyncio.CancelledError:
            return
        if self._enabled:
            await self.resolve(allow_start=True, respect_backoff=False)

    def _next_backoff(self) -> float:
        idx = min(self._backoff_attempt, len(RESOLVE_BACKOFFS) - 1)
        delay = RESOLVE_BACKOFFS[idx]
        self._backoff_attempt += 1
        self._next_retry_at = time.monotonic() + delay
        return delay

    async def _find_external_candidates(self) -> List[Tuple[Tuple[int, int, int], KDEConnectSession]]:
        own_pid = self._own_pid()
        pids = await self._find_pids_fn()
        candidates: List[Tuple[Tuple[int, int, int], KDEConnectSession]] = []
        seen_addrs = set()
        for pid in pids:
            if own_pid is not None and pid == own_pid:
                continue
            env = self._read_environ_fn(pid)
            dbus_addr = env.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
            if not dbus_addr or dbus_addr in seen_addrs:
                continue
            xdg = env.get("XDG_RUNTIME_DIR", "").strip() or self.default_runtime_dir
            ok, reachable_count = await self._probe_fn(dbus_addr, xdg)
            if not ok:
                continue
            seen_addrs.add(dbus_addr)
            source = classify_session_source(xdg, dbus_addr, self.default_dbus_address)
            is_nested = 1 if source == "nested-desktop" else 0
            has_reachable = 1 if reachable_count > 0 else 0
            sess = KDEConnectSession(
                pid=pid,
                dbus_address=dbus_addr,
                xdg_runtime_dir=xdg,
                source=source,
                is_owned=False,
            )
            candidates.append(((is_nested, has_reachable, pid), sess))
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates

    async def _start_own_daemon(self) -> Optional[KDEConnectSession]:
        self._own_stderr.clear()
        env = self.build_env(
            session=KDEConnectSession(
                pid=None,
                dbus_address=self.default_dbus_address,
                xdg_runtime_dir=self.default_runtime_dir,
                source="plugin",
                is_owned=True,
            )
        )
        try:
            proc = await self._start_own_fn(env)
        except Exception as exc:
            await self._log("error", f"Failed to start kdeconnectd: {exc}")
            return None
        if proc is None:
            return None

        self._own_proc = proc
        self._own_started_at = time.monotonic()
        await self._log("info", f"Started plugin kdeconnectd (PID {proc.pid})")

        loop = asyncio.get_running_loop()
        self._monitor_task = loop.create_task(self._monitor_own_proc(proc))

        # Wait briefly for org.kde.kdeconnect to register on the user bus.
        for _ in range(8):
            ok, _ = await self._probe_fn(self.default_dbus_address, self.default_runtime_dir)
            if ok:
                break
            await self._sleep_fn(0.25)

        return KDEConnectSession(
            pid=proc.pid,
            dbus_address=self.default_dbus_address,
            xdg_runtime_dir=self.default_runtime_dir,
            source="plugin",
            is_owned=True,
        )

    async def resolve(
        self,
        *,
        allow_start: bool = True,
        force_refresh: bool = False,
        respect_backoff: bool = True,
    ) -> Optional[KDEConnectSession]:
        async with self._resolve_lock:
            if not self._enabled:
                return None

            # 1. Always prefer a responding external daemon (Nested Desktop first).
            externals = await self._find_external_candidates()
            if externals:
                best = externals[0][1]
                was_owned = self._own_proc is not None or (
                    self.active_session is not None and self.active_session.is_owned
                )
                prev = self.active_session
                if was_owned:
                    await self._log(
                        "info",
                        f"Switching from plugin daemon to {best.label()} (PID {best.pid})",
                    )
                    await self._stop_own_proc()
                changed = await self._set_active_session(best)
                self._backoff_attempt = 0
                self._next_retry_at = 0.0
                if changed or was_owned or force_refresh:
                    if not was_owned and changed and prev is not None:
                        await self._log(
                            "info",
                            f"Switched KDE Connect session to {best.label()} (PID {best.pid})",
                        )
                    elif prev is None:
                        await self._log(
                            "info",
                            f"Using existing KDE Connect session: {best.label()} (PID {best.pid})",
                        )
                    await self._refresh_cli_fn(best)
                return best

            # 2. If our own daemon is still running and responsive, keep using it.
            own_pid = self._own_pid()
            if own_pid is not None:
                ok, _ = await self._probe_fn(self.default_dbus_address, self.default_runtime_dir)
                if ok:
                    sess = KDEConnectSession(
                        pid=own_pid,
                        dbus_address=self.default_dbus_address,
                        xdg_runtime_dir=self.default_runtime_dir,
                        source="plugin",
                        is_owned=True,
                    )
                    await self._set_active_session(sess)
                    if force_refresh:
                        await self._refresh_cli_fn(sess)
                    return sess
                # Our own daemon is alive but stopped responding on D-Bus; stop and retry cleanly.
                await self._stop_own_proc()

            # 3. No responding external or own daemon exists.
            had_session = self.active_session is not None
            await self._set_active_session(None)
            if not allow_start:
                return None

            if respect_backoff and time.monotonic() < self._next_retry_at:
                return None

            if not self._enabled:
                return None
            started = await self._start_own_daemon()
            if started is None:
                delay = self._next_backoff()
                await self._log("warn", f"Will retry starting kdeconnectd in {delay:.0f}s")
                return None

            # Backoff is only reset once a daemon has stayed up (see _monitor_own_proc), so a
            # crash loop slows down instead of restarting every second.
            self._next_retry_at = 0.0
            await self._set_active_session(started)
            if had_session or force_refresh:
                await self._refresh_cli_fn(started)
            return started

    async def handle_command_failure(self) -> Optional[KDEConnectSession]:
        if not self._enabled:
            return None
        return await self.resolve(allow_start=True, respect_backoff=True)

    async def _periodic_check(self) -> None:
        try:
            while self._enabled:
                await self._sleep_fn(SESSION_CHECK_INTERVAL)
                if not self._enabled:
                    return
                await self.resolve(allow_start=True, respect_backoff=True)
        except asyncio.CancelledError:
            return

    async def enable(self) -> Optional[KDEConnectSession]:
        self._enabled = True
        self._backoff_attempt = 0
        self._next_retry_at = 0.0
        sess = await self.resolve(allow_start=True, force_refresh=False, respect_backoff=False)
        if self._check_task is None or self._check_task.done():
            loop = asyncio.get_running_loop()
            self._check_task = loop.create_task(self._periodic_check())
        return sess

    async def disable(self) -> None:
        self._enabled = False
        self._backoff_attempt = 0
        self._next_retry_at = 0.0
        if self._check_task and not self._check_task.done():
            self._check_task.cancel()
            try:
                await self._check_task
            except asyncio.CancelledError:
                pass
        self._check_task = None
        # Wait for a resolve() in progress: it may be about to start a daemon.
        async with self._resolve_lock:
            await self._stop_own_proc()
            await self._set_active_session(None)

    async def refresh_devices(self) -> None:
        """Ask the active daemon to look for phones that dropped off."""
        if self._enabled and self.active_session is not None:
            await self._refresh_cli_fn(self.active_session)
