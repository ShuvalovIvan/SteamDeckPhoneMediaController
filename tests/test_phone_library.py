import asyncio
import os
import shlex
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import phone_library as pl  # noqa: E402

ROWS = """Row: 0 _id=12, duration=NULL, mime_type=video/mp4, _data=/storage/emulated/0/Movies/A, _data=b 'x' $(id).mp4
Row: 1 _id=11, duration=22291, mime_type=video/webm, _data=/storage/emulated/0/Download/clip.webm
Row: 2 _id=10, duration=61000, mime_type=NULL, _data=/storage/emulated/0/Movies/old.mkv
Row: 3 _id=9, duration=5, mime_type=video/mp4, _data=/storage/1A2B-3C4D/Movies/card.mp4
garbage
"""


def test_parsing():
    videos = pl.parse_media_rows(ROWS)
    assert [v["id"] for v in videos] == [12, 11, 10, 9]
    assert videos[0]["name"] == "A, _data=b 'x' $(id).mp4" and videos[0]["durationSeconds"] is None
    assert videos[1]["durationSeconds"] == 22 and videos[2]["mimeType"] == "video/*"
    folders = pl.group_by_folder(videos)
    assert [(f["name"], len(f["videos"])) for f in folders] == [
        ("Movies", 2), ("Download", 1), ("SD card/Movies", 1)
    ]
    assert pl.folder_label("/storage/emulated/0") == "Internal storage"
    assert pl.folder_label("/storage/1A2B-3C4D") == "SD card"

    parts = shlex.split(pl.build_play_cmd(videos[0], vlc=True))
    assert parts[:4] == ["am", "start", "-a", "android.intent.action.VIEW"]
    assert parts[5].startswith("file:///storage/") and " " not in parts[5] and "$" not in parts[5]
    assert "--activity-clear-task" in parts and parts[-2:] == ["-p", "org.videolan.vlc"]
    other = shlex.split(pl.build_play_cmd(videos[0], vlc=False))
    assert other[5] == "content://media/external/video/media/12" and "-p" not in other


async def test_list_and_play():
    phone = {"serial": "S", "vlc": True, "locked": False, "exists": True, "rows": (0, ROWS), "start": (0, "Starting")}
    cmds, logs = [], []

    async def device():
        return phone["serial"]

    async def log(level, msg):
        logs.append((level, msg))

    async def run(args, timeout=4.0, use_user_env=True):
        cmd = args[-1]
        cmds.append(cmd)
        if cmd.startswith("content"):
            return phone["rows"][0], phone["rows"][1], ""
        if cmd.startswith("input"):
            return (0, "FOUND", "") if phone["exists"] else (1, "", "No such file")
        if cmd.startswith("dumpsys"):
            return 0, f"isKeyguardShowing={str(phone['locked']).lower()}", ""
        if "-p org.videolan.vlc" in cmd and not phone["vlc"]:
            return 1, "", "Error: Activity not started, unable to resolve Intent"
        return phone["start"][0], phone["start"][1], ""

    lib = pl.PhoneLibrary(find_adb=lambda: "adb", get_adb_device=device, run_cmd=run, log=log)
    assert not (await lib.play(12))["ok"] and cmds == []  # Only videos from the list.
    res = await lib.list_folders()
    assert res["ok"] and "path" not in res["folders"][0]["videos"][0]
    assert await lib.play(12) == {"ok": True, "message": None}
    assert sum("am start" in c for c in cmds) == 1

    # Without VLC: the phone's own choice of player.
    phone["vlc"] = False
    cmds.clear()
    assert (await lib.play(12))["ok"] and "content://" in [c for c in cmds if "am start" in c][-1]
    phone["vlc"] = True

    phone["locked"] = True
    res = await lib.play(12)
    assert res["ok"] and "Unlock" in res["message"]

    phone["start"] = (0, "Error: something")
    assert not (await lib.play(12))["ok"]
    phone["exists"] = False
    cmds.clear()
    res = await lib.play(12)
    assert not res["ok"] and "no longer" in res["message"] and not any("am start" in c for c in cmds)

    phone["rows"] = (0, "No result found.")
    assert await lib.list_folders() == {"ok": True, "message": None, "folders": []}
    phone["rows"] = (0, "Error while accessing provider")
    assert not (await lib.list_folders())["ok"]
    phone["serial"] = None
    res = await lib.list_folders()
    assert not res["ok"] and "ADB" in res["message"]


if __name__ == "__main__":
    test_parsing()
    asyncio.run(test_list_and_play())
    print("ALL_PHONE_LIBRARY_TESTS_PASSED")
