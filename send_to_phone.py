import asyncio
import mimetypes
import os
import pty
import re
import select
import shlex
import signal
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit

PHONE_MOVIES_DIR = "/sdcard/Movies"
FREE_SPACE_MARGIN_BYTES = 50 * 1024 * 1024  # 50 MiB safety margin
PROGRESS_EMIT_INTERVAL = 0.25

VIDEO_MIME_TYPES: Dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".wmv": "video/x-ms-wmv",
    ".flv": "video/x-flv",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
    ".3gp": "video/3gpp",
    ".ogv": "video/ogg",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
}

_PCT_RE = re.compile(r"\[\s*(\d{1,3})%\]")


def get_video_mime_type(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_MIME_TYPES:
        return VIDEO_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(path)
    if guessed and guessed.startswith("video/"):
        return guessed
    return "video/*"


def format_size(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}" if unit in ("MB", "GB", "TB") else f"{value:.0f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def validate_http_url(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """Accept only http/https URLs with a non-empty host and no control characters."""
    if not isinstance(raw, str):
        return None, "Clipboard does not contain a URL"
    url = raw.strip()
    if not url:
        return None, "Clipboard is empty"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return None, "URL contains invalid control characters"
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None, "Invalid URL"
    if parsed.scheme.lower() not in ("http", "https"):
        return None, "Only http:// and https:// links are allowed"
    if not parsed.netloc:
        return None, "URL is missing a host"
    return url, None


def build_remote_video_path(filename: str) -> str:
    safe_name = os.path.basename(filename)
    return f"{PHONE_MOVIES_DIR}/{safe_name}"


def build_file_uri(remote_path: str) -> str:
    return "file://" + quote(remote_path, safe="/")


def build_adb_view_video_cmd(remote_path: str, mime_type: str) -> str:
    uri = build_file_uri(remote_path)
    # Without clear-task, VLC keeps showing the video it already has open.
    return (
        "am start -a android.intent.action.VIEW "
        f"-d {shlex.quote(uri)} -t {shlex.quote(mime_type)} --activity-clear-task"
    )


def build_adb_open_url_cmd(url: str) -> str:
    return f"am start -a android.intent.action.VIEW -d {shlex.quote(url)}"


def build_adb_rm_cmd(remote_path: str) -> str:
    return f"rm -f {shlex.quote(remote_path)}"


def parse_df_available_bytes(df_output: str) -> Optional[int]:
    """Parse `df -k /sdcard/Movies` output and return available bytes."""
    lines = [line.strip() for line in df_output.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    # Handle wrapped filesystem names by taking the last numeric-bearing row.
    tokens: List[str] = []
    for line in lines[1:]:
        parts = line.split()
        if len(parts) >= 4:
            tokens = parts
    if len(tokens) < 4:
        return None
    # Standard columns: Filesystem 1K-blocks Used Available Use% Mounted-on
    try:
        avail_kb = int(tokens[3])
    except ValueError:
        return None
    return max(0, avail_kb * 1024)


def parse_adb_push_percent(chunk: str) -> Optional[int]:
    matches = _PCT_RE.findall(chunk)
    if not matches:
        return None
    return max(0, min(100, int(matches[-1])))


def list_video_files(folder: str, limit: int = 50) -> List[Dict[str, Any]]:
    expanded = os.path.expanduser(folder.strip()) if folder and folder.strip() else ""
    if not expanded or not os.path.isdir(expanded):
        return []

    found: List[Tuple[float, Dict[str, Any]]] = []
    for root, dirs, files in os.walk(expanded):
        # Skip hidden directories.
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in files:
            if fname.startswith("."):
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext not in VIDEO_MIME_TYPES:
                continue
            full_path = os.path.join(root, fname)
            try:
                st = os.stat(full_path)
            except OSError:
                continue
            if not os.path.isfile(full_path):
                continue
            rel_path = os.path.relpath(full_path, expanded)
            found.append(
                (
                    st.st_mtime,
                    {
                        "name": fname,
                        "relPath": rel_path,
                        "path": full_path,
                        "sizeBytes": st.st_size,
                        "sizeLabel": format_size(st.st_size),
                        "mtime": st.st_mtime,
                        "mimeType": get_video_mime_type(full_path),
                    },
                )
            )

    found.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in found[:limit]]


class SendToPhoneManager:
    def __init__(
        self,
        *,
        user_home: str,
        find_adb: Callable[[], Optional[str]],
        get_adb_device: Callable[[], Awaitable[Optional[str]]],
        list_paired_phones: Callable[[], Awaitable[List[Dict[str, Any]]]],
        is_kdeconnect_on_bus: Callable[[], Awaitable[bool]],
        run_cmd: Callable[..., Awaitable[Tuple[int, str, str]]],
        user_env: Callable[[], Dict[str, str]],
        log: Callable[[str, str], Awaitable[None]],
        emit_send_state: Callable[[Dict[str, Any]], Awaitable[None]],
        default_folder: Optional[str] = None,
    ) -> None:
        self.user_home = user_home
        self._find_adb = find_adb
        self._get_adb_device = get_adb_device
        self._list_paired_phones = list_paired_phones
        self._is_kdeconnect_on_bus = is_kdeconnect_on_bus
        self._run_cmd = run_cmd
        self._user_env = user_env
        self._log = log
        self._emit_send_state = emit_send_state

        self.videos_folder: str = default_folder or os.path.join(user_home, "Videos")
        self.play_after_send: bool = False

        self.status: str = "idle"  # idle | checking | sending | opening | done | cancelled | error
        self.active_file: Optional[str] = None
        self.progress_percent: Optional[int] = None
        self.transport: Optional[str] = None  # adb | kdeconnect
        self.message: Optional[str] = None

        self._transfer_task: Optional[asyncio.Task[None]] = None
        self._active_proc: Optional[asyncio.subprocess.Process] = None
        self._cancel_requested: bool = False
        self._starting_transfer: bool = False

    def snapshot(self) -> Dict[str, Any]:
        return {
            "videosFolder": self.videos_folder,
            "playAfterSend": self.play_after_send,
            "status": self.status,
            "activeFile": self.active_file,
            "progressPercent": self.progress_percent,
            "transport": self.transport,
            "message": self.message,
            "busy": self.status in ("checking", "sending"),
        }

    async def _emit(self) -> None:
        await self._emit_send_state(self.snapshot())

    def get_videos(self) -> List[Dict[str, Any]]:
        return list_video_files(self.videos_folder)

    def set_folder(self, folder: str) -> str:
        cleaned = folder.strip() if isinstance(folder, str) else ""
        self.videos_folder = os.path.expanduser(cleaned) if cleaned else os.path.join(
            self.user_home, "Videos"
        )
        return self.videos_folder

    def set_play_after_send(self, enabled: bool) -> bool:
        self.play_after_send = bool(enabled)
        return self.play_after_send

    async def read_clipboard_fallback(self) -> Optional[str]:
        """Read X11 clipboard in Game Mode via GTK on DISPLAY=:0 / :1."""
        script = (
            "import gi; gi.require_version('Gtk','3.0'); "
            "from gi.repository import Gtk, Gdk; "
            "t = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).wait_for_text(); "
            "print(t if t is not None else '', end='')"
        )
        base_env = self._user_env()
        for disp in (":0", ":1"):
            env = dict(base_env, DISPLAY=disp)
            try:
                proc = await asyncio.create_subprocess_exec(
                    "/usr/bin/python3",
                    "-c",
                    script,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=env,
                )
                out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=3.0)
                if proc.returncode == 0:
                    text = out_b.decode("utf-8", errors="replace")
                    if text.strip():
                        return text
            except Exception:
                continue
        return None

    async def _pick_kdeconnect_phone_id(self) -> Optional[str]:
        if not await self._is_kdeconnect_on_bus():
            return None
        phones = await self._list_paired_phones()
        for phone in phones:
            if phone.get("reachable"):
                return phone["id"]
        return None

    async def _delete_remote_partial(self, adb: str, serial: str, remote_path: str) -> None:
        rm_cmd = build_adb_rm_cmd(remote_path)
        rc, _, err = await self._run_cmd(
            [adb, "-s", serial, "shell", rm_cmd],
            timeout=5.0,
            use_user_env=True,
        )
        if rc != 0:
            await self._log("warn", f"Could not remove partial file on phone: {err or f'exit {rc}'}")

    async def _check_phone_free_space(
        self, adb: str, serial: str, file_size: int
    ) -> Tuple[bool, Optional[str]]:
        rc, out, err = await self._run_cmd(
            [adb, "-s", serial, "shell", f"df -k {shlex.quote(PHONE_MOVIES_DIR)}"],
            timeout=4.0,
            use_user_env=True,
        )
        if rc != 0:
            return False, f"Could not check phone free space ({err or f'exit {rc}'})"
        avail = parse_df_available_bytes(out)
        if avail is None:
            return False, "Could not parse phone free space"
        needed = file_size + FREE_SPACE_MARGIN_BYTES
        if avail < needed:
            return (
                False,
                f"Not enough free space on phone ({format_size(avail)} free, need {format_size(needed)})",
            )
        return True, None

    async def _push_via_adb_with_progress(
        self, adb: str, serial: str, local_path: str, remote_path: str
    ) -> Tuple[int, str]:
        master_fd, slave_fd = pty.openpty()
        output_tail = ""
        last_emit = 0.0
        proc: Optional[asyncio.subprocess.Process] = None
        try:
            proc = await asyncio.create_subprocess_exec(
                adb,
                "-s",
                serial,
                "push",
                local_path,
                remote_path,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=slave_fd,
                stderr=slave_fd,
                env=self._user_env(),
                start_new_session=True,
            )
            os.close(slave_fd)
            slave_fd = -1
            self._active_proc = proc

            loop = asyncio.get_running_loop()

            def _read_available() -> Tuple[bytes, bool]:
                try:
                    ready, _, _ = select.select([master_fd], [], [], 0.15)
                except (OSError, ValueError):
                    return b"", True
                if not ready:
                    return b"", False
                try:
                    data = os.read(master_fd, 4096)
                    return data, (data == b"")
                except OSError:
                    return b"", True

            while True:
                data, eof = await loop.run_in_executor(None, _read_available)
                if data:
                    text = data.decode("utf-8", errors="replace")
                    output_tail = (output_tail + text)[-1000:]
                    pct = parse_adb_push_percent(text)
                    now = time.monotonic()
                    if pct is not None and (
                        pct != self.progress_percent and (now - last_emit >= PROGRESS_EMIT_INTERVAL or pct == 100)
                    ):
                        self.progress_percent = pct
                        last_emit = now
                        await self._emit()
                if eof or (proc.returncode is not None and not data):
                    break

            rc = await proc.wait()
            return (rc if rc is not None else -1), output_tail.strip()
        finally:
            self._active_proc = None
            if slave_fd >= 0:
                try:
                    os.close(slave_fd)
                except OSError:
                    pass
            try:
                os.close(master_fd)
            except OSError:
                pass

    async def _share_after_adb_failure(self, local_path: str) -> bool:
        """After a failed (not cancelled) ADB copy, share over KDE Connect if we can."""
        dev_id = await self._pick_kdeconnect_phone_id()
        if not dev_id or self._cancel_requested:
            return False
        await self._run_kdeconnect_transfer(dev_id, local_path, reason="ADB copy failed")
        return True

    async def _run_adb_transfer(
        self, adb: str, serial: str, local_path: str, file_size: int
    ) -> None:
        filename = os.path.basename(local_path)
        remote_path = build_remote_video_path(filename)
        tmp_remote_path = f"{PHONE_MOVIES_DIR}/.{os.path.basename(remote_path)}.pmc_part"
        self.transport = "adb"
        self.active_file = filename
        self.status = "checking"
        self.progress_percent = 0
        self.message = "Checking phone free space..."
        await self._emit()

        ok_space, space_err = await self._check_phone_free_space(adb, serial, file_size)
        if not ok_space:
            self.status = "error"
            self.message = space_err
            self.progress_percent = None
            await self._log("error", f"Send aborted: {space_err}")
            await self._emit()
            return

        if self._cancel_requested:
            self.status = "cancelled"
            self.message = "Cancelled"
            self.progress_percent = None
            await self._emit()
            return

        self.status = "sending"
        self.message = f"Sending {filename}..."
        await self._log("info", f"ADB push started: {filename} ({format_size(file_size)})")
        await self._emit()

        try:
            rc, tail = await self._push_via_adb_with_progress(
                adb, serial, local_path, tmp_remote_path
            )
        except Exception as exc:
            await self._delete_remote_partial(adb, serial, tmp_remote_path)
            await self._log("error", f"Transfer failed ({exc}); deleted partial file")
            if await self._share_after_adb_failure(local_path):
                return
            self.status = "error"
            self.message = f"Transfer failed: {exc}"
            self.progress_percent = None
            await self._emit()
            return

        if self._cancel_requested:
            await self._delete_remote_partial(adb, serial, tmp_remote_path)
            self.status = "cancelled"
            self.message = "Cancelled (partial file deleted)"
            self.progress_percent = None
            await self._log("warn", f"Transfer cancelled; deleted partial {filename}")
            await self._emit()
            return

        if rc != 0:
            await self._delete_remote_partial(adb, serial, tmp_remote_path)
            short = tail.splitlines()[-1][:140] if tail else f"exit {rc}"
            await self._log("error", f"ADB push failed ({short}); deleted partial {filename}")
            if await self._share_after_adb_failure(local_path):
                return
            self.status = "error"
            self.message = f"ADB push failed ({short})"
            self.progress_percent = None
            await self._emit()
            return

        mv_cmd = f"mv -f {shlex.quote(tmp_remote_path)} {shlex.quote(remote_path)}"
        mrc, _, merr = await self._run_cmd(
            [adb, "-s", serial, "shell", mv_cmd],
            timeout=5.0,
            use_user_env=True,
        )
        if mrc != 0:
            await self._delete_remote_partial(adb, serial, tmp_remote_path)
            short = merr or f"exit {mrc}"
            self.status = "error"
            self.message = f"Could not finalize file ({short})"
            self.progress_percent = None
            await self._log("error", f"ADB finalize failed ({short}); deleted partial {filename}")
            await self._emit()
            return

        self.progress_percent = 100
        if self.play_after_send:
            mime = get_video_mime_type(local_path)
            view_cmd = build_adb_view_video_cmd(remote_path, mime)
            vrc, _, verr = await self._run_cmd(
                [adb, "-s", serial, "shell", view_cmd],
                timeout=5.0,
                use_user_env=True,
            )
            if vrc == 0:
                self.status = "done"
                self.message = f"Sent & opened {filename}"
                await self._log("info", f"Sent and opened {filename} ({mime})")
            else:
                self.status = "done"
                self.message = f"Sent {filename} (auto-play failed)"
                await self._log(
                    "warn", f"Sent {filename}, but auto-play failed: {verr or f'exit {vrc}'}"
                )
        else:
            self.status = "done"
            self.message = f"Sent {filename}"
            await self._log("info", f"Sent {filename} to {PHONE_MOVIES_DIR}/")

        await self._emit()

    async def _run_kdeconnect_transfer(
        self, dev_id: str, local_path: str, reason: str = "ADB not connected"
    ) -> None:
        filename = os.path.basename(local_path)
        self.transport = "kdeconnect"
        self.active_file = filename
        self.status = "sending"
        self.progress_percent = None
        self.message = f"Sending {filename} via KDE Connect..."
        await self._log("info", f"{reason}; sharing {filename} via KDE Connect")
        await self._emit()

        try:
            proc = await asyncio.create_subprocess_exec(
                "kdeconnect-cli",
                "--device",
                dev_id,
                "--share",
                local_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._user_env(),
                start_new_session=True,
            )
            self._active_proc = proc
            _, err_b = await proc.communicate()
            rc = proc.returncode if proc.returncode is not None else -1
        except Exception as exc:
            self._active_proc = None
            self.status = "error"
            self.message = f"KDE Connect share failed: {exc}"
            await self._log("error", self.message)
            await self._emit()
            return
        finally:
            self._active_proc = None

        if self._cancel_requested:
            self.status = "cancelled"
            self.message = "Cancelled"
            await self._log("warn", f"KDE Connect share cancelled: {filename}")
            await self._emit()
            return

        if rc != 0:
            err = err_b.decode("utf-8", errors="replace").strip()
            self.status = "error"
            self.message = f"KDE Connect share failed ({err or f'exit {rc}'})"
            await self._log("error", self.message)
            await self._emit()
            return

        self.status = "done"
        self.message = f"Shared {filename} via KDE Connect (no auto-play)"
        await self._log("info", self.message)
        await self._emit()

    async def start_send_video(self, path: str) -> Dict[str, Any]:
        if self._starting_transfer or (self._transfer_task and not self._transfer_task.done()):
            return self.snapshot()

        if not isinstance(path, str) or not path:
            self.status = "error"
            self.message = "Invalid file path"
            await self._emit()
            return self.snapshot()

        expanded_root = os.path.realpath(os.path.expanduser(self.videos_folder))
        real_path = os.path.realpath(path)
        if not real_path.startswith(expanded_root + os.sep) and real_path != expanded_root:
            self.status = "error"
            self.message = "File is outside the configured folder"
            await self._log("warn", f"Rejected file outside videos folder: {path}")
            await self._emit()
            return self.snapshot()

        if not os.path.isfile(real_path):
            self.status = "error"
            self.message = "File not found"
            await self._emit()
            return self.snapshot()

        ext = os.path.splitext(real_path)[1].lower()
        if ext not in VIDEO_MIME_TYPES:
            self.status = "error"
            self.message = f"Unsupported video format: {ext or 'unknown'}"
            await self._emit()
            return self.snapshot()

        try:
            file_size = os.path.getsize(real_path)
        except OSError as exc:
            self.status = "error"
            self.message = f"Could not read file size: {exc}"
            await self._emit()
            return self.snapshot()

        self._starting_transfer = True
        try:
            self._cancel_requested = False
            adb = self._find_adb()
            serial = await self._get_adb_device() if adb else None
            loop = asyncio.get_running_loop()

            if adb and serial:
                self._transfer_task = loop.create_task(
                    self._run_adb_transfer(adb, serial, real_path, file_size)
                )
                return self.snapshot()

            dev_id = await self._pick_kdeconnect_phone_id()
            if dev_id:
                self._transfer_task = loop.create_task(
                    self._run_kdeconnect_transfer(dev_id, real_path)
                )
                return self.snapshot()

            self.status = "error"
            self.message = "Neither ADB nor KDE Connect phone is connected"
            self.progress_percent = None
            await self._log("warn", "Send failed: no ADB device or reachable KDE Connect phone")
            await self._emit()
            return self.snapshot()
        finally:
            self._starting_transfer = False

    async def cancel_transfer(self) -> Dict[str, Any]:
        if not self._transfer_task or self._transfer_task.done():
            return self.snapshot()
        self._cancel_requested = True
        proc = self._active_proc
        if proc and proc.returncode is None:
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
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except asyncio.TimeoutError:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
        try:
            await asyncio.wait_for(asyncio.shield(self._transfer_task), timeout=5.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        return self.snapshot()

    async def _finish_open_link(
        self, busy: bool, status: str, message: str, transport: Optional[str] = None, level: str = "info", log_msg: Optional[str] = None
    ) -> Dict[str, Any]:
        if not busy:
            self.status = status
            self.message = message
            if transport is not None:
                self.transport = transport
        await self._log(level, log_msg or message)
        await self._emit()
        return self.snapshot()

    async def open_link(self, raw_url: Optional[str] = None) -> Dict[str, Any]:
        busy = bool(self._transfer_task and not self._transfer_task.done())
        candidate = raw_url
        if not candidate or not candidate.strip():
            candidate = await self.read_clipboard_fallback()

        url, err = validate_http_url(candidate or "")
        if err or not url:
            msg = err or "Clipboard does not contain an http/https link"
            return await self._finish_open_link(busy, "error", msg, level="warn", log_msg=f"Open link rejected: {msg}")

        adb = self._find_adb()
        serial = await self._get_adb_device() if adb else None
        if adb and serial:
            cmd = build_adb_open_url_cmd(url)
            rc, _, call_err = await self._run_cmd(
                [adb, "-s", serial, "shell", cmd],
                timeout=4.0,
                use_user_env=True,
            )
            if rc == 0:
                return await self._finish_open_link(
                    busy, "done", "Opened link on phone", transport="adb", log_msg=f"Opened link on phone via ADB: {url[:100]}"
                )
            await self._log("warn", f"ADB open link failed ({call_err or f'exit {rc}'}), trying KDE Connect")

        dev_id = await self._pick_kdeconnect_phone_id()
        if dev_id:
            rc, _, call_err = await self._run_cmd(
                ["kdeconnect-cli", "--device", dev_id, "--share", url],
                timeout=5.0,
                use_user_env=True,
            )
            if rc == 0:
                return await self._finish_open_link(
                    busy, "done", "Opened link via KDE Connect", transport="kdeconnect", log_msg=f"Shared link via KDE Connect: {url[:100]}"
                )
            msg = f"Failed to open link ({call_err or f'exit {rc}'})"
            return await self._finish_open_link(busy, "error", msg, level="error")

        return await self._finish_open_link(
            busy,
            "error",
            "Neither ADB nor KDE Connect phone is connected",
            level="warn",
            log_msg="Open link failed: no ADB device or reachable KDE Connect phone",
        )

    async def shutdown(self) -> None:
        if self._transfer_task and not self._transfer_task.done():
            await self.cancel_transfer()
