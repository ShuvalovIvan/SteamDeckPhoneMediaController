"""Lists the videos already on the phone and plays one, over ADB."""

import re
import shlex
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from send_to_phone import build_file_uri

VLC_PACKAGE = "org.videolan.vlc"
MEDIA_URI = "content://media/external/video/media"
INTERNAL_STORAGE = "/storage/emulated/0/"
MAX_VIDEOS = 1000

# _data comes last because a path may itself contain ", ".
LIST_CMD = (
    f"content query --uri {MEDIA_URI} --projection _id:duration:mime_type:_data "
    "--sort 'date_added DESC'"
)
_ROW_RE = re.compile(r"^Row: \d+ _id=(\d+), duration=(\w+), mime_type=([^,]*), _data=(/.*)$")


def folder_label(folder: str) -> str:
    if folder + "/" == INTERNAL_STORAGE:
        return "Internal storage"
    if folder.startswith(INTERNAL_STORAGE):
        return folder[len(INTERNAL_STORAGE):]
    card = re.match(r"^/storage/[^/]+(?:/(.*))?$", folder)
    return f"SD card/{card.group(1)}" if card and card.group(1) else "SD card" if card else folder


def parse_media_rows(output: str) -> List[Dict[str, Any]]:
    videos = []
    for line in output.splitlines():
        row = _ROW_RE.match(line.strip())
        if not row:
            continue
        video_id, duration, mime, path = row.groups()
        videos.append(
            {
                "id": int(video_id),
                "path": path,
                "name": path.rsplit("/", 1)[1],
                # Android hasn't worked out the length of some files.
                "durationSeconds": int(duration) // 1000 if duration.isdigit() else None,
                "mimeType": mime if mime.startswith("video/") else "video/*",
            }
        )
    return videos[:MAX_VIDEOS]


def group_by_folder(videos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Folders in the order of their newest video, like VLC."""
    folders: Dict[str, List[Dict[str, Any]]] = {}
    for v in videos:
        folders.setdefault(v["path"].rsplit("/", 1)[0], []).append(
            {k: v[k] for k in ("id", "name", "durationSeconds")}
        )
    return [{"path": p, "name": folder_label(p), "videos": vs} for p, vs in folders.items()]


def build_play_cmd(video: Dict[str, Any], vlc: bool) -> str:
    # Other apps can't read file:// paths on current Android; VLC shows a proper title with one.
    uri = build_file_uri(video["path"]) if vlc else f"{MEDIA_URI}/{video['id']}"
    target = f"-p {VLC_PACKAGE}" if vlc else "--grant-read-uri-permission"
    # Without clear-task, VLC keeps showing the video it already has open.
    return (
        f"am start -a android.intent.action.VIEW -d {shlex.quote(uri)} "
        f"-t {shlex.quote(video['mimeType'])} --activity-clear-task {target}"
    )


class PhoneLibrary:
    def __init__(
        self,
        *,
        find_adb: Callable[[], Optional[str]],
        get_adb_device: Callable[[], Awaitable[Optional[str]]],
        run_cmd: Callable[..., Awaitable[Tuple[int, str, str]]],
        log: Callable[[str, str], Awaitable[None]],
    ) -> None:
        self._find_adb = find_adb
        self._get_adb_device = get_adb_device
        self._run_cmd = run_cmd
        self._log = log
        self._videos: Dict[int, Dict[str, Any]] = {}

    async def _shell(self, cmd: str, timeout: float) -> Tuple[int, str]:
        """Run a command on the phone; returns (-2, reason) when there's no phone."""
        adb = self._find_adb()
        serial = await self._get_adb_device() if adb else None
        if not adb or not serial:
            return -2, "No phone connected over ADB"
        rc, out, err = await self._run_cmd(
            [adb, "-s", serial, "shell", cmd], timeout=timeout, use_user_env=True
        )
        return rc, "\n".join(x for x in (out, err) if x)

    async def list_folders(self) -> Dict[str, Any]:
        rc, out = await self._shell(LIST_CMD, 10.0)
        videos = parse_media_rows(out) if rc == 0 else []
        if rc == 0 and not videos and "No result found" not in out:
            rc = -1
        if rc != 0:
            msg = out if rc == -2 else "Couldn't read the phone's video list"
            await self._log("warn", f"{msg}: {out[:140]}" if rc != -2 else msg)
            return {"ok": False, "message": msg, "folders": []}
        self._videos = {v["id"]: v for v in videos}
        return {"ok": True, "message": None, "folders": group_by_folder(videos)}

    async def play(self, video_id: int) -> Dict[str, Any]:
        video = self._videos.get(video_id)
        if not video:
            return {"ok": False, "message": "That video isn't in the list any more. Refresh it."}
        path = shlex.quote(video["path"])
        rc, out = await self._shell(f"input keyevent 224; ls {path} >/dev/null && echo FOUND", 5.0)
        if rc != -2 and "FOUND" not in out:
            rc, out = -1, "The video is no longer on the phone, or the phone didn't answer"
        else:
            app = "VLC"
            if rc != -2:
                rc, out = await self._shell(build_play_cmd(video, vlc=True), 5.0)
                if "unable to resolve" in out:
                    app = "your video player"
                    rc, out = await self._shell(build_play_cmd(video, vlc=False), 5.0)
                if rc == 0 and ("Error" in out or "Exception" in out):
                    rc = -1
        if rc != 0:
            msg = out if rc == -2 or out.startswith("The video") else "The phone couldn't open that video"
            await self._log("error", f"Play from phone: {msg}" + ("" if msg == out else f" ({out[-140:]})"))
            return {"ok": False, "message": msg}
        _, focus = await self._shell("dumpsys window | grep -m1 isKeyguardShowing", 4.0)
        locked = "isKeyguardShowing=true" in focus
        await self._log("info", f"Opened {video['name']} in {app}" + (" (phone is locked)" if locked else ""))
        return {
            "ok": True,
            "message": "Unlock your phone to watch the video." if locked else None,
        }
