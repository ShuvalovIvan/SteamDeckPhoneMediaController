import asyncio
import logging
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kdeconnect_session as ks  # noqa: E402


class FakeProc:
    def __init__(self, pid: int, rc=None):
        self.pid = pid
        self.returncode = rc
        self.stderr = None
        self._exit_event = asyncio.Event()
        if rc is not None:
            self._exit_event.set()

    def terminate(self):
        self.returncode = -15
        self._exit_event.set()

    def kill(self):
        self.returncode = -9
        self._exit_event.set()

    async def wait(self):
        await self._exit_event.wait()
        return self.returncode


def test_helpers():
    raw = b"DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/dbus-abc\x00XDG_RUNTIME_DIR=/run/user/1000/nested-desktop.X\x00"
    env = ks.parse_proc_environ(raw)
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/tmp/dbus-abc"
    assert ks.classify_session_source(
        "/run/user/1000/nested-desktop.X", "unix:path=/tmp/dbus-abc", "unix:path=/run/user/1000/bus"
    ) == "nested-desktop"
    assert ks.classify_session_source(
        "/run/user/1000", "unix:path=/run/user/1000/bus", "unix:path=/run/user/1000/bus"
    ) == "user-bus"
    assert ks.classify_session_source(
        "/run/user/1000", "unix:path=/tmp/other", "unix:path=/run/user/1000/bus"
    ) == "external"
    print("TEST_HELPERS_PASSED")


async def test_picking_daemon():
    events = []
    started = []
    pids = [100, 200, 300]
    envs = {
        100: {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus", "XDG_RUNTIME_DIR": "/run/user/1000"},
        200: {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/dbus-nd-old", "XDG_RUNTIME_DIR": "/run/user/1000/nested-desktop.A"},
        300: {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/dbus-nd-new", "XDG_RUNTIME_DIR": "/run/user/1000/nested-desktop.B"},
    }
    probes = {
        "unix:path=/run/user/1000/bus": (True, 2),
        "unix:path=/tmp/dbus-nd-old": (True, 0),
        "unix:path=/tmp/dbus-nd-new": (True, 1),
    }

    async def log(lvl, msg):
        events.append((lvl, msg))

    changes = []

    async def on_change(old, new):
        changes.append((old.pid if old else None, new.pid if new else None))

    async def find_pids():
        return list(pids)

    async def probe(addr, _xdg):
        return probes.get(addr, (False, 0))

    async def start_own(_env):
        p = FakeProc(999)
        started.append(p)
        return p

    refreshed = []

    async def refresh(sess):
        refreshed.append(sess.dbus_address)

    async def no_sleep(_s):
        pass

    r = ks.KDEConnectSessionResolver(
        user_home="/home/deck",
        log=log,
        on_session_changed=on_change,
        find_pids=find_pids,
        read_environ=lambda pid: envs[pid],
        probe_session=probe,
        start_own_proc=start_own,
        refresh_cli=refresh,
        sleep_fn=no_sleep,
        uid=1000,
    )
    r._enabled = True

    # Must pick Nested Desktop with reachable device (PID 300), NOT user-bus (100) or empty nested (200)
    sess = await r.resolve()
    assert sess is not None and sess.pid == 300 and sess.source == "nested-desktop", sess
    assert started == [], "must NOT start own daemon when external exists"
    assert refreshed == ["unix:path=/tmp/dbus-nd-new"], refreshed

    # Skip unresponsive daemon: if 300 stops responding, pick 200 (still Nested Desktop over user-bus 100)
    probes["unix:path=/tmp/dbus-nd-new"] = (False, 0)
    sess2 = await r.resolve()
    assert sess2 is not None and sess2.pid == 200, sess2
    assert changes[-1] == (300, 200), changes
    print("TEST_PICKING_DAEMON_PASSED")


async def test_switch_from_own_to_external():
    orig_killpg = ks.os.killpg
    killed = []
    ks.os.killpg = lambda pid, sig: (killed.append((pid, sig)), own_proc.terminate())

    try:
        pids = []
        envs = {
            500: {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/dbus-nd", "XDG_RUNTIME_DIR": "/run/user/1000/nested-desktop.Z"},
        }
        probes = {
            "unix:path=/run/user/1000/bus": (True, 1),
            "unix:path=/tmp/dbus-nd": (True, 1),
        }
        own_proc = FakeProc(777)
        changes = []
        refreshed = []

        async def log(_l, _m):
            pass

        async def on_change(old, new):
            changes.append((old.source if old else None, new.source if new else None))

        async def find_pids():
            return list(pids)

        async def probe(addr, _xdg):
            return probes.get(addr, (False, 0))

        async def start_own(_env):
            return own_proc

        async def refresh(sess):
            refreshed.append(sess.dbus_address)

        async def no_sleep(_s):
            pass

        r = ks.KDEConnectSessionResolver(
            user_home="/home/deck",
            log=log,
            on_session_changed=on_change,
            find_pids=find_pids,
            read_environ=lambda pid: envs[pid],
            probe_session=probe,
            start_own_proc=start_own,
            refresh_cli=refresh,
            sleep_fn=no_sleep,
            uid=1000,
        )
        r._enabled = True

        # No external -> starts our own
        s1 = await r.resolve()
        assert s1 is not None and s1.is_owned and s1.pid == 777
        assert r.session_label() == "Plugin daemon"

        # Now Nested Desktop appears -> must stop ONLY ours, switch to it, and refresh
        pids.append(500)
        s2 = await r.resolve()
        assert s2 is not None and s2.pid == 500 and s2.source == "nested-desktop"
        assert not s2.is_owned
        assert killed and killed[0][0] == 777, f"only own pid 777 should be killed, got {killed}"
        assert refreshed == ["unix:path=/tmp/dbus-nd"], refreshed
        assert r.session_label() == "Nested Desktop"
        assert ("plugin", "nested-desktop") in changes, changes
        print("TEST_SWITCH_OWN_TO_EXTERNAL_PASSED")
    finally:
        ks.os.killpg = orig_killpg


async def test_daemon_exit_and_backoff():
    orig_killpg = ks.os.killpg
    ks.os.killpg = lambda pid, sig: None
    try:
        sleeps = []
        fail_start = True
        starts = 0
        changes = []

        async def log(_l, _m):
            pass

        async def on_change(old, new):
            changes.append((old.pid if old else None, new.pid if new else None))

        async def find_pids():
            return []

        async def probe(_addr, _xdg):
            return (True, 0)

        async def start_own(_env):
            nonlocal starts
            starts += 1
            if fail_start:
                raise RuntimeError("boom")
            return FakeProc(888)

        async def refresh(_sess):
            pass

        async def fake_sleep(s):
            sleeps.append(s)

        r = ks.KDEConnectSessionResolver(
            user_home="/home/deck",
            log=log,
            on_session_changed=on_change,
            find_pids=find_pids,
            read_environ=lambda _pid: {},
            probe_session=probe,
            start_own_proc=start_own,
            refresh_cli=refresh,
            sleep_fn=fake_sleep,
            uid=1000,
        )
        r._enabled = True

        # Failed starts trigger backoff and prevent immediate retry loops
        assert await r.resolve(respect_backoff=True) is None
        assert starts == 1
        assert await r.resolve(respect_backoff=True) is None
        assert starts == 1, "backoff must suppress immediate loop"

        # When start succeeds (bypassing backoff after wait), daemon exit re-resolves with backoff
        fail_start = False
        s1 = await r.resolve(respect_backoff=False)
        assert s1 is not None and s1.pid == 888
        own = r._own_proc
        # Simulate unexpected exit
        own.kill()
        await asyncio.sleep(0.05)
        assert r.active_session is not None and r.active_session.pid == 888
        assert sleeps and sleeps[0] >= 1.0, sleeps
        await r.disable()
        print("TEST_DAEMON_EXIT_BACKOFF_PASSED")
    finally:
        ks.os.killpg = orig_killpg


async def test_no_computer_control_and_no_pkill():
    # Ensure pkill is completely removed from main.py and kdeconnect_session.py
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for fn in ("main.py", "kdeconnect_session.py"):
        src = open(os.path.join(root, fn), encoding="utf-8").read()
        assert "pkill" not in src, f"pkill must not appear in {fn}"

    # Ensure _find_phone_mpris NEVER selects a computer/laptop when no phones exist
    decky = types.ModuleType("decky")
    decky.DECKY_PLUGIN_SETTINGS_DIR = "/tmp/pmc_test_settings"
    decky.DECKY_USER_HOME = "/home/deck"
    decky.logger = logging.getLogger("pmc_test")

    async def fake_emit(_ev, *_args):
        pass

    decky.emit = fake_emit
    sys.modules["decky"] = decky
    import main as m

    p = m.Plugin()
    p.loop = asyncio.get_running_loop()

    async def only_laptop_svcs():
        return ["org.mpris.MediaPlayer2.kdeconnect.mpris_pc"]

    async def pc_gdbus(_dest, _obj, method, args=None, timeout=3.0):
        if method.endswith(".Get") and args == ["org.mpris.MediaPlayer2", "Identity"]:
            return (0, "(<'Spotify - DESKTOP-1GKDO13'>,)", "")
        return (0, "()", "")

    p._list_mpris_services = only_laptop_svcs
    p._gdbus_call = pc_gdbus
    svc, phone, player = await p._find_phone_mpris([])
    assert (svc, phone, player) == (None, None, None), (svc, phone, player)
    print("TEST_PHONE_ONLY_AND_NO_PKILL_PASSED")


if __name__ == "__main__":
    test_helpers()
    asyncio.run(test_picking_daemon())
    asyncio.run(test_switch_from_own_to_external())
    asyncio.run(test_daemon_exit_and_backoff())
    asyncio.run(test_no_computer_control_and_no_pkill())
    print("ALL_RESOLVER_TESTS_PASSED")
