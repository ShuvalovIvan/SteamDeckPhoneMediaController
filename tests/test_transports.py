import asyncio
import itertools
import json
import logging
import os
import sys
import tempfile
import types
from dataclasses import replace
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

decky = types.ModuleType("decky")
_tmp_settings = tempfile.mkdtemp(prefix="pmc_transports_test_")
decky.DECKY_PLUGIN_SETTINGS_DIR = _tmp_settings
decky.DECKY_USER_HOME = "/home/deck"
decky.logger = logging.getLogger("pmc_transports_test")


async def _fake_emit(ev, *args):
    pass


decky.emit = _fake_emit
sys.modules["decky"] = decky

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import adb_transport as adb_mod  # noqa: E402
import bluetooth_transport as bt_mod  # noqa: E402
import main as m  # noqa: E402
from transport_base import ALL_MEDIA_ACTIONS, ActionResult, MediaSnapshot  # noqa: E402


MANAGED_OBJECTS_TEMPLATE = """(
  {{
    objectpath '/org/bluez/hci0/dev_{phone_mac}': {{
      'org.bluez.Device1': {{
        'Address': <'{phone_colon}'>,
        'Name': <'Phantom Pixel'>,
        'Alias': <'Phantom Pixel'>,
        'Icon': <'phone'>,
        'Class': <uint32 5915148>,
        'Paired': <true>,
        'Connected': <{phone_connected}>
      }}
    }},
    objectpath '/org/bluez/hci0/dev_11_22_33_44_55_66': {{
      'org.bluez.Device1': {{
        'Address': <'11:22:33:44:55:66'>,
        'Name': <'Sony WH-1000XM5'>,
        'Alias': <'Headphones'>,
        'Icon': <'audio-headphones'>,
        'Class': <uint32 2360324>,
        'Paired': <true>,
        'Connected': <true>
      }}
    }},
    objectpath '/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF': {{
      'org.bluez.Device1': {{
        'Address': <'AA:BB:CC:DD:EE:FF'>,
        'Name': <'DESKTOP-1GKDO13'>,
        'Alias': <'DESKTOP-1GKDO13'>,
        'Icon': <'computer'>,
        'Class': <uint32 0x000104>,
        'Paired': <true>,
        'Connected': <true>
      }}
    }},
    objectpath '/org/bluez/hci0/dev_{phone_mac}/player{player_idx}': {{
      'org.bluez.MediaPlayer1': {{
        'Device': <objectpath '/org/bluez/hci0/dev_{phone_mac}'>,
        'Name': <'YouTube'>,
        'Status': <'playing'>,
        'Position': <uint32 45000>,
        'Track': <{{
          'Title': <"Ivan's Test Video">,
          'Artist': <'Test Channel'>,
          'Duration': <uint32 180000>
        }}>
      }}
    }},
    objectpath '/org/bluez/hci0/dev_{phone_mac}/player{player_idx}/NowPlaying': {{
      'org.bluez.MediaPlayer1': {{
        'Name': <'IgnoredNowPlaying'>,
        'Status': <'playing'>
      }}
    }},
    objectpath '/org/bluez/hci0/dev_{phone_mac}/player{player_idx}/Filesystem': {{
      'org.bluez.MediaPlayer1': {{
        'Name': <'IgnoredFS'>,
        'Status': <'playing'>
      }}
    }},
    objectpath '/org/bluez/hci0/dev_{phone_mac}/sep{sep_idx}/fd{fd_idx}': {{
      'org.bluez.MediaTransport1': {{
        'Device': <objectpath '/org/bluez/hci0/dev_{phone_mac}'>,
        'State': <'active'>,
        'Volume': <uint16 64>
      }}
    }}
  }},
)"""


class FakeTransport:
    def __init__(
        self,
        name: str,
        display_name: str,
        actions: FrozenSet[str],
        *,
        enabled: bool = False,
        connected: bool = True,
        audio_connected: bool = True,
        skip_result: Optional[ActionResult] = None,
        generic_ok: bool = True,
        call_log: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        self.name = name
        self.display_name = display_name
        self._actions = actions
        self.hang_message = None
        self.enabled = enabled
        self._connected = connected
        self.device_connected = connected
        self._audio_connected = audio_connected
        self.skip_result = skip_result or ActionResult(ok=True, transport=name)
        self.generic_ok = generic_ok
        self.call_log = call_log if call_log is not None else []
        self.skip_directions: List[int] = []
        self.duration_seconds = 120.0
        self.position_seconds = 30.0
        self.can_seek = name == "kdeconnect"
        self.running = True
        self.adb_available = True
        self.foreground_app = None
        self.is_file_manager = False
        self.paired_phone_path = "/fake/phone" if name == "bluetooth" else None

    def supported_actions(self) -> FrozenSet[str]:
        return self._actions

    def find_adb(self) -> Optional[str]:
        return "/usr/bin/adb" if self.name == "adb" else None

    def is_connected(self) -> bool:
        return self.enabled and self._connected

    def has_audio_connected(self) -> bool:
        return self.enabled and self._audio_connected

    def has_reachable_phone(self) -> bool:
        return self.enabled and self._connected

    def session_label(self) -> str:
        return "Test Session" if self.enabled else "Off"

    def status_summary(self) -> str:
        return "Connected" if self.is_connected() else "Off"

    def media_snapshot(self) -> MediaSnapshot:
        return MediaSnapshot(
            connected=self.is_connected(),
            phone_name="Phantom Pixel" if self.is_connected() else None,
            player_name="YouTube" if self.is_connected() else None,
            playback_status="Playing" if self.is_connected() else "Unknown",
            position_seconds=self.position_seconds,
            duration_seconds=self.duration_seconds,
            can_seek=self.can_seek,
            volume_percent=50 if self.is_connected() else None,
        )

    async def enable(self) -> None:
        self.enabled = True

    async def disable(self) -> None:
        self.enabled = False

    async def refresh(self) -> MediaSnapshot:
        self.call_log.append((self.name, "refresh"))
        return self.media_snapshot()

    async def refresh_device_status(self) -> None:
        return None

    async def play_pause(self) -> ActionResult:
        self.call_log.append((self.name, "playPause"))
        return ActionResult(
            ok=self.generic_ok,
            transport=self.name,
            should_fallback=not self.generic_ok,
        )

    async def skip(self, direction: int, _skip_seconds: int) -> ActionResult:
        self.call_log.append((self.name, f"skip:{direction}"))
        self.skip_directions.append(direction)
        return self.skip_result

    async def seek_to(self, seconds: float) -> ActionResult:
        self.call_log.append((self.name, f"seekTo:{seconds}"))
        return ActionResult(ok=self.generic_ok and self.name == "kdeconnect", transport=self.name)

    async def adjust_volume(self, delta_pct: int) -> ActionResult:
        self.call_log.append((self.name, f"vol:{delta_pct}"))
        return ActionResult(
            ok=self.generic_ok,
            transport=self.name,
            should_fallback=not self.generic_ok,
            volume_percent=55,
        )

    async def toggle_mute(self) -> ActionResult:
        self.call_log.append((self.name, "mute"))
        return ActionResult(
            ok=self.generic_ok,
            transport=self.name,
            should_fallback=not self.generic_ok,
            volume_percent=0,
        )

    async def next_track(self) -> ActionResult:
        self.call_log.append((self.name, "nextTrack"))
        return ActionResult(
            ok=self.generic_ok,
            transport=self.name,
            should_fallback=not self.generic_ok,
        )

    async def prev_track(self) -> ActionResult:
        self.call_log.append((self.name, "prevTrack"))
        return ActionResult(
            ok=self.generic_ok,
            transport=self.name,
            should_fallback=not self.generic_ok,
        )


def _wire_fakes(
    bt: FakeTransport, kc: FakeTransport, adb: FakeTransport
) -> m.Plugin:
    p = m.Plugin()
    p.bt = bt  # type: ignore[assignment]
    p.kc = kc  # type: ignore[assignment]
    p.adb = adb  # type: ignore[assignment]
    p.transports = {"bluetooth": bt, "kdeconnect": kc, "adb": adb}
    return p


async def test_all_eight_switch_combinations():
    bt_actions = bt_mod.BT_SUPPORTED_ACTIONS
    kc_actions = ALL_MEDIA_ACTIONS
    adb_actions = frozenset({"playPause", "back", "forward", "volumeUp", "volumeDown", "mute"})

    for bt_on, kc_on, adb_on in itertools.product((False, True), repeat=3):
        calls: List[Tuple[str, str]] = []
        bt = FakeTransport("bluetooth", "Bluetooth", bt_actions, enabled=bt_on, call_log=calls)
        kc = FakeTransport("kdeconnect", "KDE Connect", kc_actions, enabled=kc_on, call_log=calls)
        adb = FakeTransport("adb", "ADB", adb_actions, enabled=adb_on, call_log=calls)
        p = _wire_fakes(bt, kc, adb)

        await p.media_action("playPause")
        called_names = {c[0] for c in calls}
        if not bt_on:
            assert "bluetooth" not in called_names, (bt_on, kc_on, adb_on, calls)
        if not kc_on:
            assert "kdeconnect" not in called_names, (bt_on, kc_on, adb_on, calls)
        if not adb_on:
            assert "adb" not in called_names, (bt_on, kc_on, adb_on, calls)

        expected_owner = (
            "kdeconnect" if kc_on else "bluetooth" if bt_on else "adb" if adb_on else None
        )
        play_calls = [c[0] for c in calls if c[1] == "playPause"]
        if expected_owner is None:
            assert play_calls == [], (bt_on, kc_on, adb_on, play_calls)
        else:
            assert play_calls == [expected_owner], (bt_on, kc_on, adb_on, play_calls)

        # Verify seekBarMode and handlesSkipLength rules
        snap = p._snapshot()
        if kc_on:
            assert snap["seekBarMode"] == "draggable", (bt_on, kc_on, adb_on, snap["seekBarMode"])
        elif bt_on:
            assert snap["seekBarMode"] == "approx", (bt_on, kc_on, adb_on, snap["seekBarMode"])
        else:
            assert snap["seekBarMode"] == "none", (bt_on, kc_on, adb_on, snap["seekBarMode"])

        assert snap["handlesSkipLength"] is kc_on

        # Volume goes to Bluetooth first: it needs no media player.
        calls.clear()
        await p._run_fallback_action("volumeUp", "adjust_volume", 4)
        volume_owner = "bluetooth" if bt_on else "kdeconnect" if kc_on else "adb" if adb_on else None
        assert [c[0] for c in calls] == ([volume_owner] if volume_owner else []), calls

    print("TEST_ALL_8_COMBINATIONS_PASSED")


async def test_fallback_order_and_skip_unsupported():
    calls: List[Tuple[str, str]] = []
    bt = FakeTransport(
        "bluetooth",
        "Bluetooth",
        bt_mod.BT_SUPPORTED_ACTIONS,
        enabled=True,
        skip_result=ActionResult(ok=False, transport="bluetooth", should_fallback=True, unsupported=True),
        generic_ok=False,
        call_log=calls,
    )
    kc = FakeTransport(
        "kdeconnect",
        "KDE Connect",
        ALL_MEDIA_ACTIONS,
        enabled=True,
        skip_result=ActionResult(ok=False, transport="kdeconnect", should_fallback=True, unsupported=True),
        generic_ok=False,
        call_log=calls,
    )
    adb = FakeTransport(
        "adb",
        "ADB",
        frozenset({"playPause", "back", "forward", "volumeUp", "volumeDown", "mute"}),
        enabled=True,
        skip_result=ActionResult(ok=False, transport="adb", should_fallback=True, unsupported=True),
        generic_ok=False,
        call_log=calls,
    )
    p = _wire_fakes(bt, kc, adb)

    await p._execute_skip_step(1)
    assert [c[0] for c in calls] == ["kdeconnect", "bluetooth", "adb"], calls
    assert p.skip_unsupported_message == (
        "This app doesn't support skipping in the current configuration (KDE Connect / Bluetooth / ADB)."
    ), p.skip_unsupported_message

    # Bluetooth-only failure should point out Bluetooth and suggest other methods
    kc.enabled = False
    adb.enabled = False
    calls.clear()
    await p._execute_skip_step(1)
    assert p.skip_unsupported_message == (
        "This app doesn't support skipping over Bluetooth. Try turning on Use KDE Connect or Use ADB."
    ), p.skip_unsupported_message
    print("TEST_FALLBACK_ORDER_AND_UNSUPPORTED_MSG_PASSED")


async def test_bt_skip_outcomes_and_slow_update():
    # Direct unit tests for evaluate_bt_skip_outcome
    assert (
        bt_mod.evaluate_bt_skip_outcome(
            pos_before_ms=30000,
            pos_after_ms=40000,
            pos_changed=True,
            direction=1,
            duration_ms=180000,
            elapsed_ms=500,
            is_playing=True,
        )
        == "moved"
    )
    assert (
        bt_mod.evaluate_bt_skip_outcome(
            pos_before_ms=30000,
            pos_after_ms=30600,
            pos_changed=True,
            direction=1,
            duration_ms=180000,
            elapsed_ms=600,
            is_playing=True,
        )
        == "did_not_move"
    )
    assert (
        bt_mod.evaluate_bt_skip_outcome(
            pos_before_ms=30000,
            pos_after_ms=30000,
            pos_changed=False,
            direction=1,
            duration_ms=180000,
            elapsed_ms=1600,
            is_playing=True,
        )
        == "ambiguous"
    )

    # Full BT skip with slow/missing position update must NOT fall back (no double-skip!)
    bt_calls: List[List[str]] = []

    async def fake_bt_cmd(args, timeout=4.0, use_user_env=True):
        bt_calls.append(args)
        if "GetManagedObjects" in " ".join(args):
            return (
                0,
                MANAGED_OBJECTS_TEMPLATE.format(
                    phone_mac="DE_AD_BE_EF_12_34",
                    phone_colon="DE:AD:BE:EF:12:34",
                    phone_connected="true",
                    player_idx=0,
                    sep_idx=1,
                    fd_idx=2,
                ),
                "",
            )
        if "Properties.Get" in " ".join(args) and "Position" in args:
            return (0, "(<uint32 45000>,)", "")
        if "MediaPlayer1.Press" in " ".join(args):
            assert args[-1] == "73", args
            return (0, "()", "")
        return (0, "()", "")

    async def no_sleep(_s):
        return None

    logs: List[str] = []

    async def fake_log(_lvl, msg):
        logs.append(msg)

    async def noop():
        pass

    bt = bt_mod.BluetoothTransport(
        run_cmd=fake_bt_cmd, log=fake_log, on_change=noop, sleep_fn=no_sleep
    )
    bt.enabled = True
    await bt.refresh()
    res = await bt.skip(1, 10)
    assert res.ok is True, f"Slow update must not double-skip: {res}"
    assert res.should_fallback is False

    # Now simulate position clearly updating only by normal playback (did_not_move)
    pos_reads = iter([45000, 45500])

    async def fake_bt_cmd_nomove(args, timeout=4.0, use_user_env=True):
        if "Properties.Get" in " ".join(args) and "Position" in args:
            val = next(pos_reads, 45500)
            return (0, f"(<uint32 {val}>,)", "")
        if "MediaPlayer1.Press" in " ".join(args):
            return (0, "()", "")
        return (0, "()", "")

    bt._run_cmd = fake_bt_cmd_nomove
    res2 = await bt.skip(1, 10)
    assert res2.ok is False and res2.should_fallback is True, res2
    pos_reads = iter([45500, 46100])
    res3 = await bt.skip(1, 10)
    assert res3.ok is False and res3.should_fallback is True, res3

    # Ensure Bluetooth MAC addresses never appear in logs or status
    for line in logs + [bt.status_summary()]:
        assert "DE:AD:BE:EF:12:34" not in line
        assert "DE_AD_BE_EF_12_34" not in line

    print("TEST_BT_SKIP_OUTCOMES_PASSED")


async def test_bt_paths_change_and_disconnect_mid_use():
    current_state = {"connected": "true", "player_idx": 0, "sep_idx": 1, "fd_idx": 2}
    bt_cmds: List[List[str]] = []

    async def fake_cmd(args, timeout=4.0, use_user_env=True):
        bt_cmds.append(args)
        joined = " ".join(args)
        if "GetManagedObjects" in joined:
            return (
                0,
                MANAGED_OBJECTS_TEMPLATE.format(
                    phone_mac="DE_AD_BE_EF_12_34",
                    phone_colon="DE:AD:BE:EF:12:34",
                    phone_connected=current_state["connected"],
                    player_idx=current_state["player_idx"],
                    sep_idx=current_state["sep_idx"],
                    fd_idx=current_state["fd_idx"],
                ),
                "",
            )
        if "Disconnect" in joined:
            raise AssertionError("Must NEVER disconnect Bluetooth audio profile!")
        return (0, "()", "")

    async def noop_log(_l, _m):
        pass

    async def noop():
        pass

    bt = bt_mod.BluetoothTransport(run_cmd=fake_cmd, log=noop_log, on_change=noop)
    bt.enabled = True
    await bt.refresh()
    assert bt.player_path and bt.player_path.endswith("/player0"), bt.player_path
    assert bt.transport_path and bt.transport_path.endswith("/sep1/fd2"), bt.transport_path
    # Must ignore headphones & computer
    assert bt.paired_phone_name == "Phantom Pixel"
    # Must ignore NowPlaying / Filesystem
    assert not bt_mod.is_ignored_player_path(bt.player_path)
    assert bt_mod.is_ignored_player_path("/org/bluez/hci0/dev_x/player0/NowPlaying")
    assert bt_mod.is_ignored_player_path("/org/bluez/hci0/dev_x/player0/Filesystem")

    # Simulate Bluetooth reconnect with new object paths
    current_state["player_idx"] = 3
    current_state["sep_idx"] = 9
    current_state["fd_idx"] = 7
    await bt.refresh()
    assert bt.player_path and bt.player_path.endswith("/player3"), bt.player_path
    assert bt.transport_path and bt.transport_path.endswith("/sep9/fd7"), bt.transport_path

    # Simulate Bluetooth disconnecting mid-use while KDE Connect is enabled -> falls back cleanly
    current_state["connected"] = "false"
    await bt.refresh()
    assert bt.is_connected() is False
    assert bt.player_path is None

    kc = FakeTransport("kdeconnect", "KDE Connect", ALL_MEDIA_ACTIONS, enabled=True)
    adb = FakeTransport(
        "adb",
        "ADB",
        frozenset({"playPause", "back", "forward", "volumeUp", "volumeDown", "mute"}),
        enabled=False,
    )
    p = _wire_fakes(bt, kc, adb)
    await p.media_action("playPause")
    assert ("kdeconnect", "playPause") in kc.call_log

    # Disable must never call Disconnect on BlueZ
    await bt.disable()
    assert all("Disconnect" not in " ".join(c) for c in bt_cmds)
    print("TEST_BT_PATHS_AND_DISCONNECT_PASSED")


async def test_sequential_repeat_skips():
    bt = FakeTransport("bluetooth", "Bluetooth", bt_mod.BT_SUPPORTED_ACTIONS, enabled=True)
    kc = FakeTransport("kdeconnect", "KDE Connect", ALL_MEDIA_ACTIONS, enabled=False)
    adb = FakeTransport(
        "adb",
        "ADB",
        frozenset({"playPause", "back", "forward", "volumeUp", "volumeDown", "mute"}),
        enabled=False,
    )
    p = _wire_fakes(bt, kc, adb)
    p.loop = asyncio.get_running_loop()

    await p._queue_skip(1)
    await p._queue_skip(1)
    await p._queue_skip(-1)
    await asyncio.wait_for(p._skip_queue.join(), timeout=2.0)
    assert bt.skip_directions == [1], "presses waiting together are netted"

    # KDE Connect gets one jump for the lot; the others repeat their fixed step.
    for _ in range(4):
        await p._queue_skip(-1)
    await asyncio.wait_for(p._skip_queue.join(), timeout=2.0)
    assert bt.skip_directions == [1, -1, -1, -1, -1], bt.skip_directions
    jumps = []

    async def kde_skip(direction, seconds):
        jumps.append((direction > 0, seconds))
        return ActionResult(ok=True, transport="kdeconnect")

    kc.enabled = True
    kc.skip = kde_skip
    for _ in range(4):
        await p._queue_skip(1)
    await asyncio.wait_for(p._skip_queue.join(), timeout=2.0)
    assert jumps == [(True, 40)], jumps
    await p._shutdown_all()
    print("TEST_SEQUENTIAL_SKIPS_PASSED")


def test_legacy_settings_migration():
    settings_path = os.path.join(_tmp_settings, "settings.json")
    with open(settings_path, "w", encoding="utf-8") as f:
        json.dump({"enabled": True, "skip_seconds": 15}, f)
    p = m.Plugin()
    bt_en, kc_en, adb_en = p._load_settings()
    assert (bt_en, kc_en, adb_en) == (False, True, True), (bt_en, kc_en, adb_en)
    assert p.skip_seconds == 15
    print("TEST_SETTINGS_MIGRATION_PASSED")


async def test_phone_audio_toggle():
    called_methods: List[str] = []
    state = {"connected": "true"}

    async def fake_cmd(args, timeout=4.0, use_user_env=True):
        joined = " ".join(args)
        if "GetManagedObjects" in joined:
            return (
                0,
                MANAGED_OBJECTS_TEMPLATE.format(
                    phone_mac="DE_AD_BE_EF_12_34",
                    phone_colon="DE:AD:BE:EF:12:34",
                    phone_connected=state["connected"],
                    player_idx=0,
                    sep_idx=1,
                    fd_idx=2,
                ),
                "",
            )
        if "Device1.Disconnect" in joined:
            called_methods.append("Disconnect")
            state["connected"] = "false"
            return (0, "()", "")
        if "Device1.Connect" in joined:
            called_methods.append("Connect")
            state["connected"] = "true"
            return (0, "()", "")
        return (0, "()", "")

    async def noop_log(_l, _m):
        pass

    async def noop():
        pass

    p = m.Plugin()
    p.bt = bt_mod.BluetoothTransport(run_cmd=fake_cmd, log=noop_log, on_change=noop)
    p.transports["bluetooth"] = p.bt

    # Master Enabled OFF: must never touch BlueZ
    p.master_enabled = False
    await p.set_bluetooth_audio_connected(False)
    await p.set_bluetooth_audio_connected(True)
    assert called_methods == [], called_methods

    # Master Enabled ON while Use Bluetooth is OFF: Phone audio toggle STILL works!
    p.master_enabled = True
    p.bt.enabled = False
    await p.bt.refresh_device_status()
    snap1 = await p.set_bluetooth_audio_connected(False)
    assert called_methods == ["Disconnect"], called_methods
    assert snap1["transports"]["bluetooth"]["deviceConnected"] is False

    snap2 = await p.set_bluetooth_audio_connected(True)
    assert called_methods == ["Disconnect", "Connect"], called_methods
    assert snap2["transports"]["bluetooth"]["deviceConnected"] is True

    # Turning Use Bluetooth off must NOT call Disconnect
    called_methods.clear()
    await p.bt.disable()
    assert called_methods == [], called_methods
    print("TEST_PHONE_AUDIO_TOGGLE_PASSED")


async def test_master_enabled_remembers_method_prefs():
    bt = FakeTransport("bluetooth", "Bluetooth", bt_mod.BT_SUPPORTED_ACTIONS, enabled=False)
    kc = FakeTransport("kdeconnect", "KDE Connect", ALL_MEDIA_ACTIONS, enabled=False)
    adb = FakeTransport(
        "adb",
        "ADB",
        frozenset({"playPause", "back", "forward", "volumeUp", "volumeDown", "mute"}),
        enabled=False,
    )
    p = _wire_fakes(bt, kc, adb)
    p.master_enabled = True
    p.method_prefs = {"bluetooth": False, "kdeconnect": True, "adb": True}
    await kc.enable()
    await adb.enable()

    # Master off stops active transports but keeps saved prefs
    snap_off = await p.set_enabled(False)
    assert snap_off["masterEnabled"] is False
    assert snap_off["enabled"] is False
    assert not bt.enabled and not kc.enabled and not adb.enabled
    assert snap_off["transports"]["bluetooth"]["enabled"] is False
    assert snap_off["transports"]["kdeconnect"]["enabled"] is True
    assert snap_off["transports"]["adb"]["enabled"] is True

    # Master on restores ONLY the saved prefs (BT stays off!)
    snap_on = await p.set_enabled(True)
    assert snap_on["masterEnabled"] is True
    assert snap_on["enabled"] is True
    assert not bt.enabled and kc.enabled and adb.enabled
    print("TEST_MASTER_ENABLED_PREFS_PASSED")


async def test_bt_play_pause_reads_live_status():
    sent_pp: List[str] = []

    async def fake_pp_cmd(args, timeout=4.0, use_user_env=True):
        joined = " ".join(args)
        if "GetManagedObjects" in joined:
            return (
                0,
                MANAGED_OBJECTS_TEMPLATE.format(
                    phone_mac="DE_AD_BE_EF_12_34",
                    phone_colon="DE:AD:BE:EF:12:34",
                    phone_connected="true",
                    player_idx=0,
                    sep_idx=1,
                    fd_idx=2,
                ),
                "",
            )
        if "Properties.Get" in joined and "Status" in args:
            return (0, "(<'paused'>,)", "")
        if "MediaPlayer1.Play" in joined:
            sent_pp.append("Play")
            return (0, "()", "")
        if "MediaPlayer1.Pause" in joined:
            sent_pp.append("Pause")
            return (0, "()", "")
        return (0, "()", "")

    async def noop_log(_l, _m):
        pass

    async def noop():
        pass

    bt = bt_mod.BluetoothTransport(run_cmd=fake_pp_cmd, log=noop_log, on_change=noop)
    bt.enabled = True
    await bt.refresh()

    # Play/Pause must read live BlueZ Status instead of trusting a stale cached "playing" state
    bt._raw_status = "playing"
    res_pp = await bt.play_pause()
    assert res_pp.ok is True and sent_pp == ["Play"], (res_pp, sent_pp)
    print("TEST_BT_LIVE_STATUS_PASSED")


async def test_bt_adaptive_self_verifying_seek():
    presses: List[str] = []
    pos_ms = 0
    step_ms = 6000  # Simulates a 6s/press player!
    async def fake_cmd(args, timeout=4.0, use_user_env=True):
        nonlocal pos_ms
        joined = " ".join(args)
        if "GetManagedObjects" in joined:
            return (
                0,
                MANAGED_OBJECTS_TEMPLATE.format(
                    phone_mac="DE_AD_BE_EF_12_34",
                    phone_colon="DE:AD:BE:EF:12:34",
                    phone_connected="true",
                    player_idx=0,
                    sep_idx=1,
                    fd_idx=2,
                ),
                "",
            )
        if "Properties.Get" in joined and "Position" in args:
            return (0, f"(<uint32 {pos_ms}>,)", "")
        if "Properties.Get" in joined and "Status" in args:
            return (0, "(<'playing'>,)", "")
        if "MediaPlayer1.Press" in joined:
            key = args[-1]
            presses.append(key)
            pos_ms += step_ms if key == "73" else -step_ms
            return (0, "()", "")
        return (0, "()", "")

    async def no_sleep(_s):
        return None

    async def noop_log(_l, _m):
        pass

    async def noop():
        pass

    bt = bt_mod.BluetoothTransport(
        run_cmd=fake_cmd, log=noop_log, on_change=noop, sleep_fn=no_sleep
    )
    bt.enabled = True
    await bt.refresh()
    bt._duration_ms = 1440000  # 24 minutes

    # 1) Long jump (+180s = 3:00) on a 6s/press player: must converge all the way to 3:00 (not stop early!)
    res = await bt.seek_to(180.0)
    assert res.ok is True, res
    assert abs(pos_ms - 180000) <= 6000, f"Expected near 180s, got {pos_ms / 1000.0}s ({len(presses)} presses)"
    assert len(presses) == 30, len(presses)  # exact convergence at 6s/press!
    assert bt._measured_step_s == 6.0, bt._measured_step_s

    # Snapshot must expose measured ~s/step for the slider label
    p = m.Plugin()
    p.bt = bt
    p.transports["bluetooth"] = bt
    snap = p._snapshot()
    assert snap["btApproxStepSeconds"] == 6.0, snap["btApproxStepSeconds"]

    print("TEST_BT_ADAPTIVE_SEEK_PASSED")


class FakeAndroidPhone:
    """Mimics a Pixel 9 + VLC as measured over real Bluetooth.

    - A Pause never reaches BlueZ: Status stays "playing".
    - Position isn't reported while paused; it becomes right again after Play.
    - Presses sent while playing are counted as risky (rapid ones hang VLC).
    - A2DP goes idle when no audio plays.
    """

    def __init__(self, pos_ms=600000, step_ms=10000, duration_ms=1470000):
        self.pos = self.reported = pos_ms
        self.step = step_ms
        self.duration = duration_ms
        self.playing = True
        self.hung = False
        self.frozen = False
        self.calls: List[str] = []
        self.playing_presses = 0
        self.play_delay = 3
        self.fail: Dict[str, int] = {}  # method -> how many calls report failure
        self.status = "playing"
        self.routed_to_deck = True
        self.logs: List[str] = []
        self.on_sleep = None

    async def run(self, args, timeout=4.0, use_user_env=True):
        joined = " ".join(args)
        # A real gdbus call takes time, so others can interleave; Play can be the slowest.
        for _ in range(self.play_delay if joined.endswith("MediaPlayer1.Play") else 3):
            await asyncio.sleep(0)
        if "GetManagedObjects" in joined:
            out = MANAGED_OBJECTS_TEMPLATE.format(
                phone_mac="DE_AD_BE_EF_12_34",
                phone_colon="DE:AD:BE:EF:12:34",
                phone_connected="true",
                player_idx=0,
                sep_idx=1,
                fd_idx=2,
            )
            return 0, out, ""
        if "Properties.Get" in joined:
            if args[-1] == "Position":
                return 0, f"(<uint32 {self.reported}>,)", ""
            if args[-1] == "Status":
                return 0, f"(<'{self.status}'>,)", ""
            if args[-1] == "State":
                streaming = self.playing and not self.hung and self.routed_to_deck
                return 0, f"(<'{'active' if streaming else 'idle'}'>,)", ""
        if "MediaPlayer1." in joined:
            method = joined.split("MediaPlayer1.")[1]
            self.calls.append(method)
            if self.fail.get(method, 0) > 0:
                self.fail[method] -= 1
                if method == "Pause":
                    self.playing = False  # Timed out here, but reached the phone.
                return -1, "", "Timed out"
            if method.startswith("Press"):
                self.playing_presses += self.playing
                if not self.frozen:
                    sign = 1 if args[-1] == "73" else -1
                    self.pos = max(0, min(self.duration, self.pos + sign * self.step))
            elif method in ("Play", "Pause"):
                self.playing = method == "Play"
            if self.playing:
                self.reported = self.pos
        return 0, "()", ""

    async def log(self, _lvl, msg):
        self.logs.append(msg)

    async def sleep(self, _s):
        await asyncio.sleep(0)
        if self.on_sleep:
            self.on_sleep()

    async def transport(self):
        async def noop():
            pass

        bt = bt_mod.BluetoothTransport(
            run_cmd=self.run, log=self.log, on_change=noop, sleep_fn=self.sleep
        )
        bt.enabled = True
        await bt.refresh()
        bt._duration_ms = self.duration
        await bt._read_position_ms()
        return bt


async def _settle(bt):
    for task in (bt._skip_resume_task, bt._hang_check_task):
        if task:
            await task
    if bt._hang_check_task:
        await bt._hang_check_task


async def test_bt_seek_presses_only_while_paused():
    ph = FakeAndroidPhone()
    bt = await ph.transport()
    res = await bt.seek_to(1000.0)
    assert res.ok and ph.pos == 1000000, (res, ph.pos)
    assert ph.playing and ph.calls[-1] == "Play", ph.calls[-3:]

    # Backwards, with a wrong step size: corrected after resuming.
    ph.step = 5000
    res = await bt.seek_to(500.0)
    assert res.ok and abs(ph.pos - 500000) <= 6000, ph.pos
    # Never runs off the end of the video.
    ph.step = 10000
    bt._measured_step_s = 10.0
    res = await bt.seek_to(1470.0)
    assert res.ok and ph.pos < ph.duration, ph.pos

    # Already paused: seeks without ever starting playback.
    await bt.play_pause()
    before = len(ph.calls)
    bt._measured_step_s = 10.0
    start = ph.pos
    await bt.seek_to(start / 1000.0 - 300)
    assert ph.pos == start - 300000, ph.pos
    assert "Play" not in ph.calls[before:] and not ph.playing
    assert ph.playing_presses == 0, "a press while playing can hang the phone's player"
    await _settle(bt)
    print("TEST_BT_SEEK_PAUSED_BURST_PASSED")


async def test_bt_seek_frozen_and_cancelled_still_resume():
    ph = FakeAndroidPhone()
    bt = await ph.transport()
    bt._measured_step_s = 10.0
    ph.frozen = True
    await bt.seek_to(900.0)
    assert ph.calls.count("Press 73") == 30 and ph.playing, ph.calls
    assert any("did not move" in line for line in ph.logs), ph.logs

    # Cancelled mid-burst (e.g. track button): stops at once and playback resumes.
    ph.frozen = False
    ph.calls.clear()
    ph.on_sleep = lambda: ph.calls.count("Press 73") == 3 and bt.cancel_seek()
    res = await bt.seek_to(1200.0)
    assert res.message == "Cancelled" and ph.calls == ["Pause"] + ["Press 73"] * 3 + ["Play"]

    # A newer seek supersedes an older one and lands on its own target.
    ph.on_sleep = None
    first = asyncio.create_task(bt.seek_to(1400.0))
    for _ in range(12):
        await asyncio.sleep(0)
    await bt.seek_to(300.0)
    assert (await first).message == "Cancelled"
    assert abs(ph.pos - 300000) <= 6000 and ph.playing, ph.pos

    # Play/Pause during a burst means "pause": it must not be resumed.
    task = asyncio.create_task(bt.seek_to(1200.0))
    while ph.playing:
        await asyncio.sleep(0)
    bt.cancel_seek()
    await bt.play_pause()
    await task
    assert not ph.playing, ph.calls[-3:]
    await _settle(bt)
    print("TEST_BT_SEEK_CANCEL_RESUME_PASSED")


async def test_bt_stale_status_and_hang_detection():
    ph = FakeAndroidPhone()
    bt = await ph.transport()
    # BlueZ claims "playing" throughout; presses must still alternate.
    for _ in range(4):
        await bt.play_pause()
    assert ph.calls == ["Pause", "Play", "Pause", "Play"], ph.calls
    await bt._handle_signal_line(
        f"{bt.transport_path}: org.freedesktop.DBus.Properties.PropertiesChanged "
        "('org.bluez.MediaTransport1', {'State': <'active'>}, @as [])"
    )
    # Paused on the phone itself: only A2DP reveals it.
    ph.playing = False
    await bt.play_pause()
    assert ph.calls[-1] == "Play", ph.calls

    # Healthy resume after a seek: no warning.
    bt._measured_step_s = 10.0
    await bt.seek_to(700.0)
    await _settle(bt)
    assert bt.hang_message is None
    # Hung player: says so, never sends Stop, and clears when audio returns.
    ph.on_sleep = lambda: setattr(ph, "hung", True)
    await bt.seek_to(900.0)
    await _settle(bt)
    assert bt.hang_message == bt_mod.BT_HUNG_MSG
    assert "Stop" not in ph.calls
    ph.on_sleep = None
    ph.hung = False
    await bt._read_transport_state()
    assert bt.hang_message is None
    print("TEST_BT_STALE_STATUS_AND_HANG_PASSED")


async def test_bt_rapid_skips_pause_then_resume():
    ph = FakeAndroidPhone()
    bt = await ph.transport()
    for _ in range(6):
        assert (await bt.skip(1, 10)).ok
    assert ph.playing_presses == 0, ph.calls
    await _settle(bt)
    assert ph.playing and ph.pos == 660000, (ph.playing, ph.pos)
    # The first skip is verified on its own; the other five share one pause.
    assert ph.calls.count("Pause") == 2 and ph.calls.count("Play") == 2, ph.calls

    # Skips landing at every possible moment around the delayed resume, including while its
    # Play is in flight: never press a playing player, never leave it paused.
    ph.play_delay = 15
    for gap in range(40):
        await bt.skip(1 if gap % 2 else -1, 10)
        for _ in range(gap):
            await asyncio.sleep(0)
        await bt.skip(1 if gap % 2 else -1, 10)
        await bt._skip_resume_task
        assert ph.playing and ph.playing_presses == 0, gap
    assert ph.pos == 660000, ph.pos
    await _settle(bt)
    print("TEST_BT_RAPID_SKIPS_PASSED")


async def test_bt_seek_edge_cases():
    # A failing Play is retried; a timed-out Pause is undone.
    ph = FakeAndroidPhone()
    bt = await ph.transport()
    bt._measured_step_s = 10.0
    ph.fail = {"Play": 2}
    await bt.seek_to(700.0)
    assert ph.playing, ph.calls
    ph.fail = {"Pause": 1}
    res = await bt.seek_to(900.0)
    assert not res.ok and ph.playing and ph.playing_presses == 0

    # A failed refresh mid-burst must not forget that we owe a Play.
    await bt._pause_for_presses()
    real_run, bt._run_cmd = bt._run_cmd, None

    async def failing(args, timeout=4.0, use_user_env=True):
        return -1, "", "Timed out"

    bt._run_cmd = failing
    await bt.refresh()
    bt._run_cmd = real_run
    await bt._resume_if_pending()
    assert ph.playing
    await _settle(bt)

    # Phone audio not routed to the Deck looks paused: still never press while playing.
    ph = FakeAndroidPhone()
    ph.routed_to_deck = False
    bt = await ph.transport()
    await bt._read_transport_state()
    await bt.skip(1, 10)
    assert ph.playing_presses == 0, ph.calls

    # Paused on the Deck, resumed on the phone right away, then skipped.
    ph = FakeAndroidPhone()
    bt = await ph.transport()
    await bt.play_pause()
    ph.playing = True
    await bt.skip(1, 10)
    assert ph.playing_presses == 0, ph.calls

    # Consecutive seeks while paused don't compound, even if BlueZ knows it's paused.
    ph = FakeAndroidPhone()
    bt = await ph.transport()
    ph.playing = False
    ph.status = "paused"
    await bt.seek_to(900.0)
    await bt.seek_to(960.0)
    assert ph.pos == 960000, ph.pos

    # A first skip clamped at the start must not teach a wrong step size.
    ph = FakeAndroidPhone(pos_ms=5000)
    bt = await ph.transport()
    await bt.skip(-1, 10)
    assert bt._measured_step_s is None, bt._measured_step_s
    await _settle(bt)
    print("TEST_BT_SEEK_EDGE_CASES_PASSED")


async def test_bt_ignores_nearby_ble_devices():
    ph = FakeAndroidPhone()
    bt = await ph.transport()
    refreshes = []

    async def fake_refresh():
        refreshes.append(1)

    bt.refresh = fake_refresh
    await bt._handle_signal_line(
        "/: org.freedesktop.DBus.ObjectManager.InterfacesAdded (objectpath "
        "'/org/bluez/hci0/dev_11_22_33_44_55_66', {'org.bluez.Device1': {'Paired': <false>}})"
    )
    assert refreshes == []
    await bt._handle_signal_line(
        "/: org.freedesktop.DBus.ObjectManager.InterfacesRemoved (objectpath "
        "'/org/bluez/hci0/dev_DE_AD_BE_EF_12_34/player0', ['org.bluez.MediaPlayer1'])"
    )
    assert refreshes == [1]
    print("TEST_BT_IGNORES_BLE_PASSED")


class FakeKde:
    """KDE Connect as measured on a Pixel 9: jumps are accepted at once, play state is real."""

    def __init__(self, p, *, obeys=True, pings=True):
        self.obeys = obeys
        self.pings = pings
        self.drop = 0
        self.status = "Playing"
        self.pos = 100_000_000
        self.calls: List[Tuple[str, Any]] = []
        self.rc: Dict[str, Tuple[int, str, str]] = {}
        k = p.kc
        k.enabled = True
        k._cached_mpris_svc = "svc"
        k.can_seek = True
        k.duration_seconds = 1200.0
        k._phone_ids = {"Pixel": "id1"}
        k._sleep_fn = self.sleep
        k.find_phone_mpris = self.find
        k._gdbus_call = self.gdbus
        k._run_cmd = self.run
        self.k = k

    async def sleep(self, _s):
        await asyncio.sleep(0)

    async def find(self, _phones=None):
        return "svc", "Pixel", "VLC"

    async def run(self, args, timeout=4.0, use_user_env=True):
        assert args[0] == "ping", args
        self.calls.append(("ping", args[-1]))
        return (0 if self.pings else 1), "", ""

    async def gdbus(self, _dest, _obj, method, args=None, timeout=3.0, resolve_on_failure=True):
        name = method.rsplit(".", 1)[-1]
        if name == "Get":
            return 0, {
                "reachableAddresses": "(<['192.168.0.9']>,)",
                "CanSeek": "(<true>,)",
                "Position": f"(<int64 {self.pos}>,)",
                "Metadata": "(<{'mpris:length': <int64 1200000000>}>,)",
                "PlaybackStatus": f"(<'{self.status}'>,)",
                "Volume": "(<0.63>,)",
            }[args[-1]], ""
        self.calls.append((name, args[-1] if args else None))
        if name in self.rc:
            return self.rc[name]
        if self.drop and name in ("Play", "Pause"):
            self.drop -= 1
        elif self.obeys and name in ("Play", "Pause"):
            self.status = "Playing" if name == "Play" else "Paused"
        if name == "SetPosition":
            self.pos = int(args[-1])
        return 0, "()", ""

    def names(self):
        return [c[0] for c in self.calls if c[0] != "ping"]


async def _plugin_with_bt(ph):
    p = m.Plugin()
    p.master_enabled = True
    p.bt = await ph.transport()
    p.transports["bluetooth"] = p.bt
    return p


async def test_kde_recognises_an_old_position_report():
    async def run(reported, status="Playing", jumps=(1, 1)):
        p = await _plugin_with_bt(FakeAndroidPhone())
        kde = FakeKde(p)
        for d in jumps:  # 100s -> 120s
            assert (await p.kc.skip(d, 10)).ok
        # Ten seconds later.
        j = p.kc._last_jump
        p.kc._last_jump = replace(j, at=j.at - 10, jumped_at=j.jumped_at - 10)
        kde.pos, kde.status = reported * 1_000_000, status
        assert (await p.kc.skip(1, 10)).ok
        return round(kde.pos / 1_000_000)

    assert await run(130) == 140  # Up to date.
    assert await run(110) == 140  # VLC still reporting from before both jumps.
    assert await run(120) == 140  # ...or from before the second one.
    assert await run(300) == 310  # Moved on the phone.
    assert await run(120, "Paused") == 130  # Paused on the phone: its report is fresh.


async def test_kde_skip_does_not_trust_a_sudden_zero():
    async def run(positions, length="1200000000", seen=True):
        p = await _plugin_with_bt(FakeAndroidPhone())
        kde = FakeKde(p)
        real = kde.gdbus
        left = list(positions)

        async def gdbus(dest, obj, method, args=None, timeout=3.0, resolve_on_failure=True):
            if args and args[-1] == "Position":
                return 0, f"(<int64 {left.pop(0) if len(left) > 1 else left[0]}>,)", ""
            if args and args[-1] == "Metadata" and not length:
                return 0, "(<{'xesam:title': <'x'>}>,)", ""
            return await real(dest, obj, method, args, timeout, resolve_on_failure)

        p.kc._gdbus_call = gdbus
        if seen:
            p.kc._seen_past_start = ("svc", 1_200_000_000)
        res = await p.kc.skip(1, 10)
        return res, [int(a) for n, a in kde.calls if n == "SetPosition"], len(positions) - len(left)

    # A passing glitch: waits for the real position instead of jumping to 0:10.
    res, jumps, _ = await run([0, 0, 580_000_000])
    assert res.ok and jumps == [590_000_000], jumps
    # Really rewound to the start: believed after the re-check.
    res, jumps, _ = await run([0])
    assert res.ok and jumps == [10_000_000], jumps
    # A video that has only just started isn't delayed.
    res, jumps, reads = await run([500_000, 580_000_000], seen=False)
    assert res.ok and jumps == [10_500_000] and reads == 1, (jumps, reads)
    # Nothing known about the video yet: never jump, let another method try.
    res, jumps, _ = await run([0], length="")
    assert not res.ok and res.should_fallback and jumps == [], (res, jumps)


async def test_play_pause_never_toggles_twice():
    # Healthy: KDE Connect alone, confirmed by the phone.
    ph = FakeAndroidPhone()
    p = await _plugin_with_bt(ph)
    kde = FakeKde(p)
    for want in ("Pause", "Play"):
        assert (await p._run_fallback_action("playPause", "play_pause")).ok
        assert kde.names()[-1] == want and ph.calls == [], (kde.calls, ph.calls)

    # VLC drops the first Pause while busy with a jump: resent, without needing Bluetooth.
    kde.drop = 1
    kde.calls.clear()
    assert (await p._run_fallback_action("playPause", "play_pause")).ok
    assert kde.names() == ["Pause", "Pause"] and kde.status == "Paused" and ph.calls == []
    assert (await p._run_fallback_action("playPause", "play_pause")).ok

    # Not confirmed: Bluetooth is told to pause, so it can't undo a late Pause.
    kde.obeys = False
    assert (await p._run_fallback_action("playPause", "play_pause")).ok
    assert ph.calls == ["Pause"], ph.calls

    # Bluetooth times out too: ADB gets the explicit key, never the toggle.
    keys = []

    async def adb_run(args, timeout=4.0, use_user_env=True):
        keys.append(args[-1])
        return 0, "", ""

    async def serial():
        return "S"

    p.adb.enabled = True
    p.adb.find_adb = lambda: "adb"
    p.adb.get_device = serial
    p.adb._run_cmd = adb_run
    ph.playing = True
    p.bt._cmd_status = None
    ph.fail = {"Pause": 1}
    assert (await p._run_fallback_action("playPause", "play_pause")).ok
    assert keys == ["127"], keys

    # Unreadable play state: don't guess, let Bluetooth decide.
    p.adb.enabled = False
    ph.calls.clear()
    ph.playing = True
    p.bt._cmd_status = None
    kde.status = ""
    await p._run_fallback_action("playPause", "play_pause")
    assert ph.calls, "Bluetooth should have been tried"
    print("TEST_PLAY_PAUSE_NO_DOUBLE_TOGGLE_PASSED")


async def test_kde_asks_for_a_lost_player_list():
    p = m.Plugin()
    k = p.kc
    k.enabled = True
    k._sleep_fn = lambda _s: asyncio.sleep(0)
    asked = []
    phones = [{"id": "id1", "name": "Pixel", "reachable": True}]

    async def services():
        return ["org.mpris.MediaPlayer2.kdeconnect.mpris_x"] if asked and has_player else []

    async def gdbus(_dest, obj, method, args=None, timeout=3.0, resolve_on_failure=True):
        if method.endswith("requestPlayerList"):
            asked.append(obj)
            return 0, "()", ""
        return 0, "(<'VLC - Pixel'>,)", ""

    k.list_mpris_services = services
    k._gdbus_call = gdbus
    has_player = True
    assert (await k.find_phone_mpris(phones))[2] == "VLC"
    assert asked == ["/modules/kdeconnect/devices/id1/mprisremote"], asked
    # Really no player: asks once in a while, not on every press.
    has_player = False
    k._player_list_at = float("-inf")
    for _ in range(3):
        assert await k.find_phone_mpris(phones) == (None, None, None)
    assert len(asked) == 2, asked
    # Unreachable phone: nothing to ask.
    k._player_list_at = float("-inf")
    await k.find_phone_mpris([dict(phones[0], reachable=False)])
    assert len(asked) == 2, asked
    print("TEST_KDE_LOST_PLAYER_LIST_PASSED")


async def test_uncertain_commands_are_not_repeated():
    ph = FakeAndroidPhone()
    p = await _plugin_with_bt(ph)
    kde = FakeKde(p)
    kde.rc = {"Next": (-1, "", "Timed out after 3.0s"), "SetPosition": (-1, "", "Timed out")}
    res = await p._run_fallback_action("nextTrack", "next_track")
    assert not res.ok and ph.calls == [], ph.calls
    await p._execute_skip_step(1)
    assert ph.calls == [] and "may or may not" in p.skip_unsupported_message

    # A clear failure still falls back.
    kde.rc = {"Next": (1, "", "no such method")}
    assert (await p._run_fallback_action("nextTrack", "next_track")).ok
    assert ph.calls == ["Next"], ph.calls
    await _settle(p.bt)
    print("TEST_UNCERTAIN_NOT_REPEATED_PASSED")


async def test_kde_jumps_and_fallback():
    ph = FakeAndroidPhone()
    p = await _plugin_with_bt(ph)
    kde = FakeKde(p)
    assert (await p._execute_skip_step(1, 3)).ok
    assert kde.calls[-1] == ("SetPosition", "130000000") and kde.names() == ["SetPosition"]

    # VLC reports its old position for a moment after a jump: quick skips must still add up,
    # also across a pause.
    async def stale_position(_svc):
        return 130_000_000

    real_position = p.kc._get_mpris_position
    p.kc._get_mpris_position = stale_position
    for _ in range(3):
        await p._execute_skip_step(1)
    await p._run_fallback_action("playPause", "play_pause")
    await p._execute_skip_step(1)
    await p._run_fallback_action("playPause", "play_pause")
    await p._execute_skip_step(1)
    assert abs(kde.pos - 180_000_000) < 1_000_000, kde.pos
    # Later, the phone's own position counts again (e.g. moved on the phone).
    p.kc._last_jump = replace(p.kc._last_jump, jumped_at=float("-inf"))
    await p._execute_skip_step(1)
    assert kde.pos == 140_000_000, kde.pos
    p.kc._get_mpris_position = real_position

    # Wi-Fi gone: KDE Connect would accept the jump and lose it. Ping sends it to Bluetooth.
    kde.pings = False
    p.kc._ping_at = float("-inf")
    kde.calls.clear()
    assert (await p._execute_skip_step(1)).ok
    assert kde.names() == [] and "Press 73" in ph.calls, (kde.calls, ph.calls)
    await _settle(p.bt)
    pings = len(kde.calls)
    await p.bt.play_pause()
    await p._run_fallback_action("playPause", "play_pause")
    assert len(kde.calls) == pings, "a failed ping is remembered briefly"

    # Seek bar: KDE Connect fails -> Bluetooth finishes the job.
    ph = FakeAndroidPhone()
    p = await _plugin_with_bt(ph)
    p.bt._measured_step_s = 10.0
    kde = FakeKde(p)
    kde.rc = {"SetPosition": (1, "", "gone")}
    await p.seek_to_position(900)
    assert ph.pos == 900000 and p.skip_unsupported_message is None, ph.pos
    # The bar shows Bluetooth's times (KDE Connect doesn't know the length): Bluetooth seeks.
    p.kc.duration_seconds = 0.0
    kde.calls.clear()
    await p.seek_to_position(600)
    assert kde.names() == [] and ph.pos == 600000, (kde.calls, ph.pos)
    # Nothing left to try: say so.
    p.kc.duration_seconds = 1200.0
    p.bt.enabled = False
    await p.seek_to_position(300)
    assert p.skip_unsupported_message, "a failed drag must not be silent"
    await _settle(p.bt)
    print("TEST_KDE_JUMPS_AND_FALLBACK_PASSED")


async def test_bt_learns_that_app_ignores_skips():
    ph = FakeAndroidPhone()
    ph.frozen = True  # Like YouTube: accepts presses, never moves.
    bt = await ph.transport()

    def normal_playback():
        if ph.playing:
            ph.pos += 300
            ph.reported = ph.pos

    ph.on_sleep = normal_playback
    for _ in range(2):
        res = await bt.skip(1, 10)
        assert not res.ok and res.unsupported, res
    before = len(ph.calls)
    res = await bt.skip(1, 10)
    assert res.unsupported and res.should_fallback and len(ph.calls) == before
    await bt.play_pause()  # Also while paused, where it can't be checked.
    before = len(ph.calls)
    assert not (await bt.skip(1, 10)).ok and len(ph.calls) == before
    ph.status = "stopped"  # No media loaded: presses would vanish.
    bt._ignored_skips = 0
    bt._duration_ms = 0
    before = len(ph.calls)
    res = await bt.skip(1, 10)
    assert not res.ok and res.should_fallback and len(ph.calls) == before
    bt._ignored_skips = 2
    bt._title = "another video"
    await bt.refresh()
    assert bt._ignored_skips == 0
    await _settle(bt)
    print("TEST_BT_LEARNS_IGNORED_SKIPS_PASSED")


async def test_mute_memory_and_unknown_volume():
    ph = FakeAndroidPhone()
    p = await _plugin_with_bt(ph)
    p.bt.mute_memory = p.kc.mute_memory
    sets = []
    real_run = ph.run

    async def run(args, timeout=4.0, use_user_env=True):
        if args[-1] == "Volume":
            return 1, "", "no such property"
        if "Properties.Set" in " ".join(args):
            sets.append(args[-1])
            return 0, "()", ""
        return await real_run(args)

    p.bt._run_cmd = run
    p.bt.volume_raw = None
    res = await p.bt.toggle_mute()
    assert not res.ok and res.should_fallback and sets == [], "unknown volume must not become 40%"
    assert not (await p.bt.adjust_volume(4)).ok and sets == []

    p.bt.volume_raw = 80  # 63%
    await p.bt.toggle_mute()
    kde = FakeKde(p)

    async def muted(_svc):
        return 0

    p.kc._get_mpris_volume = muted
    await p.kc.toggle_mute()
    assert p.kc.volume_percent == 63, p.kc.volume_percent
    assert kde.names() == ["Set"]
    print("TEST_MUTE_MEMORY_PASSED")


def test_adb_screen_check():
    def ignores(focus):
        return adb_mod.adb_screen_ignores_skips(f"mCurrentFocus=Window{{1 u0 {focus}}}")

    assert ignores("com.google.android.apps.nexuslauncher/.NexusLauncherActivity")
    assert ignores("com.google.android.apps.nbu.files/.home.HomeActivity")
    # A video open inside the file manager, a player and an unknown app all still get skips.
    assert not ignores("com.google.android.apps.nbu.files/.filepreview.FilePreviewActivity")
    assert not ignores("org.videolan.vlc/.gui.video.VideoPlayerActivity")
    assert not ignores("com.some.unknown/.MainActivity")
    assert not adb_mod.adb_screen_ignores_skips("")
    print("TEST_ADB_SCREEN_CHECK_PASSED")


async def _failed_cmd():
    return 1, "", "unavailable"


async def test_not_connected_message_and_priority():
    p = m.Plugin()
    p.master_enabled = True
    p.bt.enabled = True
    await p._execute_skip_step(1)
    assert "isn't connected over Bluetooth" in p.skip_unsupported_message
    p.kc.enabled = True
    p.bt._ignored_skips = bt_mod.BT_IGNORED_SKIPS_LIMIT
    p.bt.player_path = "/player"
    p.kc._run_cmd = p.bt._run_cmd = lambda *a, **k: _failed_cmd()
    await p._execute_skip_step(1)
    assert "over Bluetooth" in p.skip_unsupported_message
    assert p.skip_unsupported_message.endswith("KDE Connect isn't connected.")
    p.bt.hang_message = bt_mod.BT_HUNG_MSG
    assert p._snapshot()["skipUnsupportedMessage"] == bt_mod.BT_HUNG_MSG
    print("TEST_NOT_CONNECTED_MESSAGE_PASSED")


async def test_quick_on_off_leaves_nothing_running():
    bt = FakeTransport("bluetooth", "Bluetooth", bt_mod.BT_SUPPORTED_ACTIONS)
    kc = FakeTransport("kdeconnect", "KDE Connect", ALL_MEDIA_ACTIONS)
    adb = FakeTransport("adb", "ADB", frozenset({"playPause"}))
    p = _wire_fakes(bt, kc, adb)
    p.master_enabled = False
    p.method_prefs = {"bluetooth": True, "kdeconnect": True, "adb": True}
    gate = asyncio.Event()

    async def slow_enable():
        await gate.wait()
        bt.enabled = True

    bt.enable = slow_enable
    on = asyncio.create_task(p.set_enabled(True))
    await asyncio.sleep(0)
    off = asyncio.create_task(p.set_enabled(False))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(on, off)
    assert not (bt.enabled or kc.enabled or adb.enabled), (bt.enabled, kc.enabled, adb.enabled)

    # On, off, on again: ends on, with everything started.
    tasks = [asyncio.create_task(p.set_enabled(v)) for v in (True, False, True)]
    await asyncio.gather(*tasks)
    assert p.master_enabled and bt.enabled and kc.enabled and adb.enabled

    # The panel's polling never stacks up behind a slow refresh.
    async with p._refresh_lock:
        await asyncio.wait_for(p.get_state(), timeout=1.0)
    print("TEST_QUICK_ON_OFF_PASSED")


async def main_async():
    await test_play_pause_never_toggles_twice()
    await test_kde_asks_for_a_lost_player_list()
    await test_uncertain_commands_are_not_repeated()
    await test_kde_jumps_and_fallback()
    await test_bt_learns_that_app_ignores_skips()
    await test_mute_memory_and_unknown_volume()
    await test_not_connected_message_and_priority()
    await test_quick_on_off_leaves_nothing_running()
    await test_all_eight_switch_combinations()
    await test_fallback_order_and_skip_unsupported()
    await test_bt_skip_outcomes_and_slow_update()
    await test_bt_play_pause_reads_live_status()
    await test_bt_adaptive_self_verifying_seek()
    await test_bt_seek_presses_only_while_paused()
    await test_bt_seek_frozen_and_cancelled_still_resume()
    await test_bt_stale_status_and_hang_detection()
    await test_kde_recognises_an_old_position_report()
    await test_kde_skip_does_not_trust_a_sudden_zero()
    await test_bt_rapid_skips_pause_then_resume()
    await test_bt_seek_edge_cases()
    await test_bt_ignores_nearby_ble_devices()
    await test_bt_paths_change_and_disconnect_mid_use()
    await test_phone_audio_toggle()
    await test_master_enabled_remembers_method_prefs()
    await test_sequential_repeat_skips()


if __name__ == "__main__":
    test_legacy_settings_migration()
    test_adb_screen_check()
    asyncio.run(main_async())
    print("ALL_TRANSPORT_TESTS_PASSED")
