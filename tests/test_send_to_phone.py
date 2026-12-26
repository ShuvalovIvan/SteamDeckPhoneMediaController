import asyncio
import os
import shlex
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import send_to_phone as stp  # noqa: E402


def test_mime_types():
    assert stp.get_video_mime_type("movie.mp4") == "video/mp4"
    assert stp.get_video_mime_type("clip.MKV") == "video/x-matroska"
    assert stp.get_video_mime_type("vid.webm") == "video/webm"
    assert stp.get_video_mime_type("a.mov") == "video/quicktime"
    assert stp.get_video_mime_type("b.m4v") == "video/x-m4v"
    assert stp.get_video_mime_type("c.avi") == "video/x-msvideo"
    assert stp.get_video_mime_type("d.ts") == "video/mp2t"
    assert stp.get_video_mime_type("e.3gp") == "video/3gpp"
    assert stp.get_video_mime_type("f.unknownext") == "video/*"
    print("TEST_MIME_TYPES_PASSED")


def test_url_validation():
    ok, err = stp.validate_http_url("https://example.com/watch?v=abc&t=10#frag")
    assert ok == "https://example.com/watch?v=abc&t=10#frag" and err is None
    ok, err = stp.validate_http_url("http://example.org/a'b\"c")
    assert ok == "http://example.org/a'b\"c" and err is None

    for bad in [
        "",
        "   ",
        "not a url",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "content://media/external/video/1",
        "intent://example.com#Intent;end",
        "data:text/html,hi",
        "https://",
        "https://example.com/\nrm -rf /",
    ]:
        val, err = stp.validate_http_url(bad)
        assert val is None and err is not None, f"should reject {bad!r}"
    print("TEST_URL_VALIDATION_PASSED")


def test_shell_safety():
    tricky = "My 'Crazy' \"Video\" $(whoami) `id`! [abc]; rm -rf /.mkv"
    remote = stp.build_remote_video_path(tricky)
    assert remote.startswith("/sdcard/Movies/") and "\n" not in remote
    # Verify filename with directory prefix is stripped to basename
    assert stp.build_remote_video_path("../../evil.mp4") == "/sdcard/Movies/evil.mp4"

    view_cmd = stp.build_adb_view_video_cmd(remote, "video/x-matroska")
    parts = shlex.split(view_cmd)
    assert parts[0:4] == ["am", "start", "-a", "android.intent.action.VIEW"]
    assert parts[4] == "-d" and parts[5].startswith("file:///sdcard/Movies/")
    assert parts[6:9] == ["-t", "video/x-matroska", "--activity-clear-task"]
    assert " " not in parts[5] and "'" not in parts[5] and '"' not in parts[5]

    rm_cmd = stp.build_adb_rm_cmd(remote)
    assert shlex.split(rm_cmd) == ["rm", "-f", remote]

    tricky_url = "https://example.com/q?x=1&y='$(id)'"
    url_cmd = stp.build_adb_open_url_cmd(tricky_url)
    assert shlex.split(url_cmd) == ["am", "start", "-a", "android.intent.action.VIEW", "-d", tricky_url]
    print("TEST_SHELL_SAFETY_PASSED")


def test_df_and_progress_parsers():
    real_df = (
        "Filesystem     1K-blocks      Used Available Use% Mounted on\n"
        "/dev/fuse      114786388 109763592   4891724  96% /storage/emulated\n"
    )
    assert stp.parse_df_available_bytes(real_df) == 4891724 * 1024
    assert stp.parse_df_available_bytes("bad output") is None

    assert stp.parse_adb_push_percent("[  0%] /sdcard/Movies/a.mp4") == 0
    assert stp.parse_adb_push_percent("[ 42%] /sdcard/Movies/a.mp4\r[ 58%] /sdcard/Movies/a.mp4") == 58
    assert stp.parse_adb_push_percent("[100%] /sdcard/Movies/a.mp4") == 100
    assert stp.parse_adb_push_percent("no percent here") is None
    print("TEST_DF_AND_PROGRESS_PASSED")


def test_list_video_files():
    with tempfile.TemporaryDirectory() as tmp:
        sub = os.path.join(tmp, "yt-dlp")
        hidden = os.path.join(tmp, ".hidden")
        os.makedirs(sub)
        os.makedirs(hidden)
        old_vid = os.path.join(tmp, "older.mp4")
        new_vid = os.path.join(sub, "New Video! [id].mkv")
        non_vid = os.path.join(tmp, "notes.txt")
        hidden_vid = os.path.join(hidden, "secret.mp4")
        for p in (old_vid, new_vid, non_vid, hidden_vid):
            with open(p, "wb") as f:
                f.write(b"1234")
        now = time.time()
        os.utime(old_vid, (now - 100, now - 100))
        os.utime(new_vid, (now, now))

        listed = stp.list_video_files(tmp)
        assert [v["name"] for v in listed] == ["New Video! [id].mkv", "older.mp4"], listed
        assert listed[0]["mimeType"] == "video/x-matroska"
        assert listed[1]["mimeType"] == "video/mp4"
    print("TEST_LIST_VIDEOS_PASSED")


async def test_manager_flows():
    with tempfile.TemporaryDirectory() as tmp:
        vid = os.path.join(tmp, "Test 'Clip'.webm")
        with open(vid, "wb") as f:
            f.write(b"0" * 1024)

        logs = []
        emitted = []
        cmds = []
        adb_dev = "SER1"
        df_avail_kb = 100  # too small with 50 MiB margin
        push_rc = 0
        kde_on = True

        async def log(level, msg):
            logs.append((level, msg))

        async def emit(state):
            emitted.append(state)

        async def get_adb():
            return adb_dev

        async def list_phones():
            return [{"id": "phone1", "name": "Pixel 9", "reachable": True}]

        async def is_kde():
            return kde_on

        async def run_cmd(args, timeout=4.0, use_user_env=True):
            cmds.append(args)
            if "df -k" in args[-1]:
                return (0, f"FS 1K Used Avail Use% Mnt\n/dev/fuse 999999 0 {df_avail_kb} 10% /storage/emulated", "")
            return (0, "", "")

        mgr = stp.SendToPhoneManager(
            user_home=tmp,
            find_adb=lambda: "/usr/bin/adb",
            get_adb_device=get_adb,
            list_paired_phones=list_phones,
            is_kdeconnect_on_bus=is_kde,
            run_cmd=run_cmd,
            user_env=lambda: dict(os.environ),
            log=log,
            emit_send_state=emit,
            default_folder=tmp,
        )

        # 1. Free space check aborts before pushing
        await mgr.start_send_video(vid)
        await mgr._transfer_task
        assert mgr.status == "error" and "free space" in mgr.message.lower(), mgr.message

        # 2. Failed ADB push deletes temp .pmc_part file (never touches existing original!)
        df_avail_kb = 500_000  # ~500 MB free
        push_rc = 1
        pushed_paths = []

        async def fake_push_fail(adb, serial, local_path, remote_path):
            pushed_paths.append(remote_path)
            return (push_rc, "error: connection lost")

        mgr._push_via_adb_with_progress = fake_push_fail
        real_kde = mgr._run_kdeconnect_transfer
        shared = []

        async def fake_share(dev_id, path, reason=""):
            shared.append((dev_id, reason))
            mgr.status = "done"

        # ...and is shared over KDE Connect instead, but not if the user cancelled.
        mgr._run_kdeconnect_transfer = fake_share
        await mgr.start_send_video(vid)
        await mgr._transfer_task
        assert shared == [("phone1", "ADB copy failed")] and mgr.status == "done", shared

        async def fake_push_cancel(adb, serial, local_path, remote_path):
            mgr._cancel_requested = True
            return (1, "killed")

        mgr._push_via_adb_with_progress = fake_push_cancel
        await mgr.start_send_video(vid)
        await mgr._transfer_task
        assert len(shared) == 1 and mgr.status == "cancelled"
        mgr._push_via_adb_with_progress = fake_push_fail
        mgr._run_kdeconnect_transfer = real_kde

        kde_on = False
        cmds.clear()
        await mgr.start_send_video(vid)
        await mgr._transfer_task
        kde_on = True
        assert mgr.status == "error"
        assert pushed_paths[-1].endswith(".pmc_part"), pushed_paths
        assert any("rm -f" in c[-1] and ".pmc_part" in c[-1] for c in cmds), cmds

        # 3. Successful ADB push moves .pmc_part -> final path + Play after sending uses correct MIME type (.webm)
        push_rc = 0
        mgr.set_play_after_send(True)
        cmds.clear()
        await mgr.start_send_video(vid)
        await mgr._transfer_task
        assert mgr.status == "done"
        assert any(c[-1].startswith("mv -f ") and ".pmc_part" in c[-1] for c in cmds), cmds
        view_cmds = [c[-1] for c in cmds if "android.intent.action.VIEW" in c[-1]]
        assert len(view_cmds) == 1 and "video/webm" in view_cmds[0], view_cmds

        # 3b. Open link during active transfer keeps transfer status/progress untouched
        gate = asyncio.Event()

        async def fake_push_hold(adb, serial, local_path, remote_path):
            mgr.progress_percent = 42
            await gate.wait()
            return (0, "")

        mgr._push_via_adb_with_progress = fake_push_hold
        mgr.set_play_after_send(False)
        await mgr.start_send_video(vid)
        await asyncio.sleep(0)
        assert mgr.status == "sending"
        await mgr.open_link("https://example.com/during")
        assert mgr.status == "sending" and mgr.progress_percent == 42, (mgr.status, mgr.progress_percent)
        gate.set()
        await mgr._transfer_task

        # 3c. Double-tap Send during async lookup starts only one transfer
        lookup_started = asyncio.Event()
        release_lookup = asyncio.Event()
        push_calls = 0

        async def slow_adb():
            lookup_started.set()
            await release_lookup.wait()
            return "SERIAL1"

        async def fake_push_count(adb, serial, local_path, remote_path):
            nonlocal push_calls
            push_calls += 1
            return (0, "")

        mgr._get_adb_device = slow_adb
        mgr._push_via_adb_with_progress = fake_push_count
        t1 = asyncio.create_task(mgr.start_send_video(vid))
        await lookup_started.wait()
        t2 = asyncio.create_task(mgr.start_send_video(vid))
        release_lookup.set()
        await asyncio.gather(t1, t2)
        await mgr._transfer_task
        assert push_calls == 1, push_calls
        mgr._get_adb_device = get_adb

        # 4. Path outside configured folder rejected
        outside = os.path.join(os.path.dirname(tmp), "outside.mp4")
        await mgr.start_send_video(outside)
        assert mgr.status == "error" and "outside" in mgr.message.lower()

        # 5. Open link rejects non-http URL
        await mgr.open_link("javascript:alert(1)")
        assert mgr.status == "error"

        # 6. Open link uses ADB VIEW intent safely
        cmds.clear()
        await mgr.open_link("https://example.com/v?a=1&b='2'")
        assert mgr.status == "done" and mgr.transport == "adb"
        assert shlex.split(cmds[-1][-1]) == [
            "am", "start", "-a", "android.intent.action.VIEW", "-d", "https://example.com/v?a=1&b='2'"
        ]

        # 7. ADB disconnected -> falls back to KDE Connect without auto-play
        adb_dev = None
        mgr.set_play_after_send(True)
        # Verify _run_kdeconnect_transfer is chosen when adb_dev is None
        called_kde = []

        async def fake_kde(dev_id, path):
            called_kde.append((dev_id, path))

        mgr._run_kdeconnect_transfer = fake_kde
        await mgr.start_send_video(vid)
        await mgr._transfer_task
        assert called_kde == [("phone1", os.path.realpath(vid))], called_kde

    print("TEST_MANAGER_FLOWS_PASSED")


if __name__ == "__main__":
    test_mime_types()
    test_url_validation()
    test_shell_safety()
    test_df_and_progress_parsers()
    test_list_video_files()
    asyncio.run(test_manager_flows())
    print("ALL_SEND_TO_PHONE_TESTS_PASSED")
