import asyncio
import logging
import os
import sys
import types

# Minimal mock for decky module
decky = types.ModuleType("decky")
decky.DECKY_PLUGIN_SETTINGS_DIR = "/tmp/pmc_test_settings"
decky.DECKY_USER_HOME = "/home/deck"
decky.logger = logging.getLogger("pmc_test")


async def _fake_emit(ev, *args):
    pass


decky.emit = _fake_emit
sys.modules["decky"] = decky

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main as m  # noqa: E402


def test_gdbus_parsers():
    # Single-quoted
    assert m._parse_gdbus_string("(<'Pixel 9'>,)") == "Pixel 9"
    assert m._parse_gdbus_string("(<'It\\'s playing'>,)") == "It's playing"
    # Double-quoted (e.g. GVariant output when string contains apostrophe)
    assert m._parse_gdbus_string('(<"Ivan\'s Pixel">,)') == "Ivan's Pixel"
    assert m._parse_gdbus_string('(<"A \\"quoted\\" phone">,)') == 'A "quoted" phone'
    assert m._parse_gdbus_string("(<'back\\\\slash'>,)") == "back\\slash"
    assert m._parse_gdbus_string("()") is None

    # Lists: single, double, mixed, escaped, empty
    assert m._parse_gdbus_string_list("(['a', 'b', 'c'],)") == ["a", "b", "c"]
    assert m._parse_gdbus_string_list('(["Ivan\'s Pixel", \'Normal\'],)') == [
        "Ivan's Pixel",
        "Normal",
    ]
    assert m._parse_gdbus_string_list('([\'one\', "two\'s", "three \\"q\\""],)') == [
        "one",
        "two's",
        'three "q"',
    ]
    assert m._parse_gdbus_string_list("(@as [],)") == []

    # Metadata helpers
    meta = (
        "({'Metadata': <{'xesam:title': <\"Ivan's Video\">, "
        "'xesam:artist': <[\"Bob's Band\", 'Guest']>}>},)"
    )
    assert m._parse_gdbus_meta_string(meta, "xesam:title") == "Ivan's Video"
    assert m._parse_gdbus_meta_artist(meta) == "Bob's Band, Guest"

    # ADB foreground app / file-manager detection
    app, is_fm = m._parse_adb_foreground_app(
        "mCurrentFocus=Window{600d171 u0 com.google.android.apps.nbu.files/com.google.android.apps.nbu.files.documentbrowser.filepreview.FilePreviewActivity}"
    )
    assert (app, is_fm) == ("Google Files", True), (app, is_fm)
    app2, is_fm2 = m._parse_adb_foreground_app(
        "mFocusedApp=ActivityRecord{123 u0 org.videolan.vlc/.gui.video.VideoPlayerActivity t1}"
    )
    assert (app2, is_fm2) == ("VLC", False), (app2, is_fm2)
    print("TEST_2_GDBUS_PARSERS_PASSED")


async def test_prefer_playing_and_no_adb_when_disabled():
    p = m.Plugin()
    p.loop = asyncio.get_running_loop()

    # Item (7): Never call adb while disabled
    p.enabled = False
    adb_calls = []

    async def fake_adb_device():
        adb_calls.append("called")
        return "FAKE"

    p._get_adb_device = fake_adb_device
    p._find_adb = lambda: "/usr/bin/adb"

    async def fake_is_on_bus():
        return False

    p._is_kdeconnect_on_bus = fake_is_on_bus
    await p._refresh_status()
    assert adb_calls == [], f"adb must not be called while disabled: {adb_calls}"
    assert p.adb_device is None
    print("TEST_7_NO_ADB_WHEN_DISABLED_PASSED")

    # Item (6): Prefer Playing MPRIS player over Paused player
    p.enabled = True
    phones = [{"id": "dev1", "name": "Ivan's Pixel", "reachable": True}]

    async def fake_list_svcs():
        return [
            "org.mpris.MediaPlayer2.kdeconnect.mpris_paused",
            "org.mpris.MediaPlayer2.kdeconnect.mpris_playing",
        ]

    async def fake_gdbus(dest, obj, method, args=None, timeout=3.0):
        if method.endswith(".Get") and args == ["org.mpris.MediaPlayer2", "Identity"]:
            if dest.endswith("paused"):
                return (0, '(<"Spotify - Ivan\'s Pixel">,)', "")
            return (0, '(<"YouTube - Ivan\'s Pixel">,)', "")
        if method.endswith(".Get") and args == ["org.mpris.MediaPlayer2.Player", "PlaybackStatus"]:
            if dest.endswith("paused"):
                return (0, "(<'Paused'>,)", "")
            return (0, "(<'Playing'>,)", "")
        return (0, "()", "")

    p._list_mpris_services = fake_list_svcs
    p._gdbus_call = fake_gdbus
    svc, phone, player = await p._find_phone_mpris(phones)
    assert svc == "org.mpris.MediaPlayer2.kdeconnect.mpris_playing", svc
    assert phone == "Ivan's Pixel"
    assert player == "YouTube"
    print("TEST_6_PREFER_PLAYING_PASSED")

    # PlayPause falls back to ADB keyevent 85 when no MPRIS player is present
    assert m.ADB_KEY_PLAY_PAUSE == "85"
    ran_cmds = []

    async def no_mpris(phones=None):
        return (None, None, None)

    async def online_adb():
        return "SER1"

    async def fake_run(args, timeout=4.0, use_user_env=True):
        ran_cmds.append(args)
        return (0, "", "")

    p._find_phone_mpris = no_mpris
    p._get_adb_device = online_adb
    p._run_cmd = fake_run
    await p._execute_simple_mpris("PlayPause", "PlayPause")
    assert ran_cmds == [["/usr/bin/adb", "-s", "SER1", "shell", "input", "keyevent", "85"]], ran_cmds
    print("TEST_PLAY_PAUSE_ADB_FALLBACK_PASSED")


if __name__ == "__main__":
    test_gdbus_parsers()
    asyncio.run(test_prefer_playing_and_no_adb_when_disabled())
    print("ALL_BACKEND_TESTS_PASSED")
