#!/usr/bin/env python3
"""Small private API for persistent call-session capture and desktop helpers in a call guest (VM or container).

Every setting is a MALRUNAR_CALL_GUEST_TOOLS_* environment variable (see README.md). An invalid value ends the process with status 78
and a message that names the setting.
"""
import csv
import datetime as dt
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from array import array
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ENV_PREFIX = "MALRUNAR_CALL_GUEST_TOOLS_"


def configuration_error(name, problem):
    print(f"capture-api: configuration error: {ENV_PREFIX}{name}: {problem}", file=sys.stderr, flush=True)
    raise SystemExit(78)


def setting(name, default):
    """The value of MALRUNAR_CALL_GUEST_TOOLS_<name>; unset and empty both mean the default."""
    value = os.environ.get(ENV_PREFIX + name)
    return default if value is None or value == "" else value


def integer_setting(name, default, minimum=0, maximum=None):
    raw = setting(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        configuration_error(name, f"{raw!r} is not a whole number")
    if value < minimum or (maximum is not None and value > maximum):
        configuration_error(name, f"{value} is outside {minimum}..{maximum if maximum is not None else 'unbounded'}")
    return value


def home_path(name, *relative):
    raw = setting(name, "")
    return Path(raw) if raw else Path.home().joinpath(*relative)


ROOT = Path(setting("RECORDINGS", "/var/lib/call-recordings"))
# The one address (besides loopback, where a path allows it) that may use the API; the default admits loopback only.
ALLOWED = setting("CAPTURE_ALLOWED_ADDRESS", "127.0.0.1")
PORT = integer_setting("CAPTURE_PORT", 8091, 1, 65535)
MIN_FREE = integer_setting("MIN_FREE_BYTES", 8 * 1024**3)
SEGMENT_SECONDS = integer_setting("SEGMENT_SECONDS", 600, 1)
DISPLAY = setting("DISPLAY", ":0")
BIND = setting("CAPTURE_BIND", "127.0.0.1")
STATE_FILE = Path(setting("STATE_FILE", "/run/malrunar-call-guest-tools/state.json"))
ID_RE = re.compile(r"^[0-9a-f]{32}$")
TRACKS = ("mix", "remote", "local_program")
ACTIVE_STATES = {"starting", "recording", "recovering", "stopping"}
PLAYBACK_DIR = "playback"
REMUX_TIMEOUT = integer_setting("REMUX_TIMEOUT_SECONDS", 300, 1)
COPY_CHUNK = 1024 * 1024
lock = threading.RLock()
active = None
remux_locks = {}
remux_locks_guard = threading.Lock()
rtc_reports = {}
rtc_lock = threading.Lock()
# Virtual camera preview. The device is opened ONLY for the instant of one grab (open, one frame, close) and is
# never held while idle: a long-lived reader made a call app in the work browser fail with "device busy" (EBUSY) during
# a live call. Many viewers share one cached frame; a busy or silent device is left alone for CAMERA_BACKOFF_SECONDS.
CAMERA_CACHE_SECONDS = 1.0     # a grabbed frame is served to every viewer for at least this long
CAMERA_MIN_INTERVAL = 1.0      # never open the device more often than this
CAMERA_BACKOFF_SECONDS = 5.0   # after a failed grab (device busy, no frames) do not touch the device again for this long
CAMERA_GRAB_TIMEOUT = 4.0      # seconds ffmpeg may take to open the device and deliver one frame
camera_lock = threading.Lock()  # one grab at a time; everyone else waits and then reads the fresh cache
camera_preview = {"frame": None, "received": 0.0, "sequence": 0, "next_grab": 0.0}


def camera_device():
    device = setting("VIDEO_DEVICE", "/dev/video10")
    return device if re.fullmatch(r"/dev/video[0-9]+", device) else None


def grab_camera_frame(device):
    """Open the device, read exactly one frame, close it again. Returns the JPEG bytes, or None on any failure."""
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
               "-f", "video4linux2", "-i", device, "-frames:v", "1", "-vf", "scale=480:270",
               "-threads", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "6", "pipe:1"]
    try:
        # subprocess.run kills and reaps ffmpeg on timeout, so the device is always closed when this returns.
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=CAMERA_GRAB_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    frame = result.stdout
    if result.returncode != 0 or not frame.startswith(b"\xff\xd8") or not frame.endswith(b"\xff\xd9"):
        return None
    return frame


def virtual_camera_frame():
    """(jpeg, sequence) from a shared, briefly cached grab, or None when the camera is unavailable or busy."""
    with camera_lock:
        now = time.monotonic()
        if camera_preview["frame"] is not None and now - camera_preview["received"] < CAMERA_CACHE_SECONDS:
            return camera_preview["frame"], camera_preview["sequence"]
        if now < camera_preview["next_grab"]:
            return None  # rate limit, or backing off from a busy/silent device: never touch it yet
        device = camera_device()
        frame = grab_camera_frame(device) if device else None
        now = time.monotonic()
        if frame is None:
            camera_preview.update(frame=None, received=0.0, next_grab=now + CAMERA_BACKOFF_SECONDS)
            return None
        camera_preview.update(frame=frame, received=now, sequence=camera_preview["sequence"] + 1,
                              next_grab=now + CAMERA_MIN_INTERVAL)
        return frame, camera_preview["sequence"]


RTC_FIELDS = ("rtt_ms", "audio_buffer_ms", "video_buffer_ms", "video_encode_ms")


def update_call_stats(body):
    page = body.get("page")
    if not isinstance(page, str) or not re.fullmatch(r"[a-zA-Z0-9-]{8,80}", page):
        raise ValueError("invalid_page_id")
    count = body.get("connections")
    if not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= 64:
        raise ValueError("invalid_connection_count")
    report = {"connections": count, "received": time.monotonic()}
    for field in RTC_FIELDS:
        value = body.get(field)
        report[field] = (round(value, 2) if isinstance(value, (int, float))
                         and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= 10000 else None)
    with rtc_lock:
        if len(rtc_reports) >= 32 and page not in rtc_reports:
            rtc_reports.pop(min(rtc_reports, key=lambda key: rtc_reports[key]["received"]))
        rtc_reports[page] = report
    return {"ok": True}


def call_stats():
    # Expired pages and closed calls cannot leave a plausible-looking old RTT.
    with rtc_lock:
        current = time.monotonic()
        for page in list(rtc_reports):
            if current - rtc_reports[page]["received"] > 15:
                del rtc_reports[page]
        reports = [r for r in rtc_reports.values() if r["connections"] > 0]
        result = {"connections": sum(r["connections"] for r in reports),
                  "report_age_seconds": round(max(current - r["received"] for r in reports), 1) if reports else None}
        for field in RTC_FIELDS:
            values = [r[field] for r in reports if r[field] is not None]
            result[field] = max(values) if values else None
        return result


class ActiveSessionError(RuntimeError):
    pass


class InsufficientSpaceError(RuntimeError):
    pass


class RemuxError(RuntimeError):
    pass


class RangeNotSatisfiable(ValueError):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def atomic_json(path, data):
    path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(temp, path)


def storage_ready():
    return ROOT.is_dir() and os.path.ismount(ROOT) and os.access(ROOT, os.W_OK)


def free_bytes():
    return shutil.disk_usage(ROOT).free if storage_ready() else 0


def session_dir(session_id):
    if not ID_RE.fullmatch(session_id):
        raise ValueError("invalid recording id")
    return ROOT / session_id


def segment_entries(directory):
    """Map each finalized segment filename to its duration in seconds (or None).

    Only segments listed by FFmpeg's segment CSV are finalized; the part that is
    still being written is never listed.
    """
    completed = {}
    for listing in sorted(directory.glob("segments*.csv")):
        try:
            with listing.open(newline="") as source:
                for row in csv.reader(source):
                    if not row or not row[0].endswith(".mkv"):
                        continue
                    candidate = Path(row[0])
                    if candidate.is_absolute():
                        if candidate.parent.resolve() != directory.resolve():
                            continue
                        filename = candidate.name
                    elif candidate.name == row[0]:
                        filename = row[0]
                    else:
                        continue
                    path = directory / filename
                    if not path.is_file():
                        continue
                    duration = None
                    if len(row) >= 3:
                        try:
                            duration = round(max(0.0, float(row[2]) - float(row[1])), 3)
                        except ValueError:
                            duration = None
                    completed[filename] = duration
        except OSError:
            continue
    return completed


def segment_files(directory):
    return sorted(segment_entries(directory))


def read_metadata(directory):
    try:
        return json.loads((directory / "recording.json").read_text())
    except (OSError, ValueError):
        return None


def write_active_state():
    with lock:
        current = None
        if active:
            current = public_metadata(active["metadata"])
            current["files"] = segment_files(active["directory"])
        atomic_json(STATE_FILE, {"active": current})


def public_metadata(recording):
    return {key: value for key, value in recording.items() if key != "directory"}


def update_recording(recording, state=None, error=None):
    if state:
        recording["state"] = state
    if error:
        recording["lastError"] = error[-1000:]
    recording["updatedAt"] = now()
    recording["files"] = segment_files(recording["directory"])
    atomic_json(recording["directory"] / "recording.json", public_metadata(recording))
    write_active_state()


def ffmpeg_command(recording):
    directory = recording["directory"]
    video = recording["video"]
    geometry = f"{video['width']}x{video['height']}"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S") + f"-{time.time_ns()}"
    output = str(directory / f"part-{stamp}-%03d.mkv")
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-y",
        "-thread_queue_size", "512", "-f", "x11grab", "-draw_mouse", "1",
        "-framerate", "25", "-video_size", geometry, "-i", DISPLAY,
        "-thread_queue_size", "512", "-f", "pulse", "-i", "obs_virtual_mic",
        "-thread_queue_size", "512", "-f", "pulse", "-i", "call_out.monitor",
        "-filter_complex",
        "[1:a]aresample=async=1:first_pts=0,asplit=2[local_track][local_mix];"
        "[2:a]aresample=async=1:first_pts=0,asplit=2[remote_track][remote_mix];"
        "[local_mix][remote_mix]amix=inputs=2:duration=longest:dropout_transition=2[mix]",
        "-map", "0:v:0", "-map", "[mix]", "-map", "[remote_track]", "-map", "[local_track]",
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
        "-pix_fmt", "yuv420p", "-r", "25", "-g", "250",
        "-c:a", "aac", "-b:a", "128k",
        "-metadata:s:a:0", "title=mix", "-disposition:a:0", "default",
        "-metadata:s:a:1", "title=remote", "-disposition:a:1", "0",
        "-metadata:s:a:2", "title=local_program", "-disposition:a:2", "0",
        "-f", "segment", "-segment_time", str(SEGMENT_SECONDS),
        "-reset_timestamps", "1", "-segment_format", "matroska",
        "-segment_list", str(directory / f"segments-{stamp}.csv"),
        "-segment_list_type", "csv",
        output,
    ]


def display_capability():
    try:
        result = subprocess.run(
            ["xdpyinfo", "-display", DISPLAY], capture_output=True, text=True,
            timeout=3, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": False, "resolution": None, "error": str(exc)}
    match = re.search(r"dimensions:\s+(\d+x\d+) pixels", result.stdout)
    resolution = match.group(1) if match else None
    width, height = map(int, resolution.split("x")) if resolution else (0, 0)
    # H.264 with yuv420p needs even dimensions. Capture the actual desktop,
    # then keep that geometry in the session metadata for segment recovery.
    available = result.returncode == 0 and width > 0 and height > 0 and width % 2 == 0 and height % 2 == 0
    return {
        "available": available,
        "resolution": resolution,
        "width": width if resolution else None,
        "height": height if resolution else None,
        "error": None if available else "display_unavailable_or_unsupported_geometry",
    }


def pulse_capabilities():
    try:
        result = subprocess.run(
            ["pactl", "list", "short", "sources"], capture_output=True,
            text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"programMicrophone": False, "callOutputMonitor": False, "error": str(exc)}
    sources = set()
    if result.returncode == 0:
        for line in result.stdout.splitlines():
            columns = line.split("\t", 2)
            if len(columns) > 1:
                sources.add(columns[1])
    mic = "obs_virtual_mic" in sources
    monitor = "call_out.monitor" in sources
    errors = []
    if not mic:
        errors.append("missing_obs_virtual_mic")
    if not monitor:
        errors.append("missing_call_out.monitor")
    return {
        "programMicrophone": mic,
        "callOutputMonitor": monitor,
        "error": ",".join(errors) if errors else None,
    }


def ffmpeg_capabilities():
    executable = shutil.which("ffmpeg")
    if not executable:
        return {"available": False, "x11Capture": False, "h264Encoder": False,
                "error": "ffmpeg_not_found"}
    try:
        devices = subprocess.run(
            [executable, "-hide_banner", "-devices"], capture_output=True,
            text=True, timeout=5, check=False,
        )
        encoders = subprocess.run(
            [executable, "-hide_banner", "-encoders"], capture_output=True,
            text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": True, "x11Capture": False, "h264Encoder": False,
                "error": str(exc)}
    device_output = devices.stdout + devices.stderr
    encoder_output = encoders.stdout + encoders.stderr
    x11 = devices.returncode == 0 and bool(re.search(r"\bx11grab\b", device_output))
    h264 = encoders.returncode == 0 and bool(re.search(r"\blibx264\b", encoder_output))
    errors = []
    if not x11:
        errors.append("ffmpeg_x11grab_unavailable")
    if not h264:
        errors.append("ffmpeg_libx264_unavailable")
    return {"available": True, "x11Capture": x11, "h264Encoder": h264,
            "error": ",".join(errors) if errors else None}


def capture_capabilities():
    storage = storage_ready()
    desktop = display_capability()
    audio = pulse_capabilities()
    ffmpeg = ffmpeg_capabilities()
    errors = []
    if not storage:
        errors.append("recording_storage_unavailable")
    if not desktop["available"]:
        errors.append("desktop_unavailable")
    if not audio["programMicrophone"]:
        errors.append("missing_obs_virtual_mic")
    if not audio["callOutputMonitor"]:
        errors.append("missing_call_out.monitor")
    if not ffmpeg["available"]:
        errors.append("ffmpeg_unavailable")
    elif not ffmpeg["x11Capture"]:
        errors.append("ffmpeg_x11grab_unavailable")
    if ffmpeg["available"] and not ffmpeg["h264Encoder"]:
        errors.append("ffmpeg_libx264_unavailable")
    return {
        "ready": not errors,
        "errors": errors,
        "desktop": desktop,
        "audio": audio,
        "ffmpeg": ffmpeg,
    }


def capture_loop(recording, stop_event):
    proc = None
    terminal_state = None
    try:
        while not stop_event.is_set():
            if not storage_ready():
                terminal_state = "error"
                update_recording(recording, terminal_state, "recording volume is not mounted or writable")
                break
            if free_bytes() <= MIN_FREE:
                terminal_state = "stopped_storage_floor"
                recording["stopReason"] = "storage_floor_reached"
                update_recording(recording, terminal_state, "recording stopped at configured free-space floor")
                break
            log_path = recording["directory"] / "ffmpeg.log"
            with log_path.open("ab") as log:
                proc = subprocess.Popen(
                    ffmpeg_command(recording), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=log, start_new_session=True,
                    env=os.environ.copy(),
                )
                with lock:
                    if active and active["metadata"]["id"] == recording["id"]:
                        active["process"] = proc
                        active["metadata"]["pid"] = proc.pid
                if stop_event.is_set() and proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                time.sleep(1)
                if proc.poll() is not None:
                    message = f"capture process exited during startup ({proc.returncode}); restarting"
                    recording.pop("pid", None)
                    recording["lastError"] = message
                    update_recording(recording, "recovering", message)
                    proc = None
                    if stop_event.is_set():
                        terminal_state = "error"
                        break
                    stop_event.wait(2)
                    continue
                update_recording(recording, "recording")
                while proc.poll() is None and not stop_event.wait(2):
                    if free_bytes() <= MIN_FREE:
                        recording["stopReason"] = "storage_floor_reached"
                        terminal_state = "stopped_storage_floor"
                        stop_event.set()
                        proc.send_signal(signal.SIGINT)
                        break
                code = proc.wait(timeout=30)
            proc = None
            recording.pop("pid", None)
            if stop_event.is_set():
                break
            message = f"capture process exited ({code}); restarting"
            recording["lastError"] = message
            update_recording(recording, "recovering", message)
            stop_event.wait(2)
        if terminal_state is None:
            files = segment_files(recording["directory"])
            if recording.get("stopReason") == "storage_floor_reached":
                terminal_state = "stopped_storage_floor"
            elif not files:
                terminal_state = "error"
                recording["lastError"] = recording.get(
                    "lastError", "capture stopped before any complete MKV segment was produced"
                )
            else:
                terminal_state = "complete"
        update_recording(recording, terminal_state)
    except Exception as exc:  # Keep the API up and make capture failure visible.
        if proc and proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
        terminal_state = "error"
        update_recording(recording, terminal_state, str(exc))
    finally:
        recording.pop("pid", None)
        with lock:
            if active and active["metadata"]["id"] == recording["id"]:
                active["thread"] = None
                active["process"] = None
                active["metadata"] = recording
        try:
            update_recording(recording)
        except OSError:
            write_active_state()


def start_session(name=""):
    global active
    with lock:
        if active and active["thread"] and active["thread"].is_alive():
            raise RuntimeError("a call session is already recording")
        if not storage_ready():
            raise RuntimeError("recording volume is unavailable")
        if free_bytes() <= MIN_FREE:
            raise RuntimeError("recording volume is at its free-space floor")
        capability = capture_capabilities()
        if not capability["ready"]:
            raise RuntimeError("capture unavailable: " + ", ".join(capability["errors"]))
        sid = uuid.uuid4().hex
        directory = session_dir(sid)
        directory.mkdir(mode=0o750)
        recording = {
            "id": sid, "kind": "session", "name": name[:120], "state": "starting",
            "startedAt": now(), "updatedAt": now(), "directory": directory,
            "files": [], "video": {"width": capability["desktop"]["width"],
                                     "height": capability["desktop"]["height"], "fps": 25},
            "audioTracks": ["mix", "remote", "local_program"],
            "segmentSeconds": SEGMENT_SECONDS,
        }
        atomic_json(directory / "recording.json", public_metadata(recording))
        stop_event = threading.Event()
        thread = threading.Thread(target=capture_loop, args=(recording, stop_event), daemon=True)
        active = {"metadata": recording, "directory": directory, "event": stop_event,
                  "thread": thread, "process": None}
        thread.start()
        write_active_state()
        return recording


def stop_session():
    with lock:
        current = active
        if not current or not current["thread"] or not current["thread"].is_alive():
            return None
        current["metadata"]["state"] = "stopping"
        current["event"].set()
        proc = current.get("process")
        if proc and proc.poll() is None:
            proc.send_signal(signal.SIGINT)
        thread = current["thread"]
    thread.join(timeout=35)
    if thread.is_alive():
        raise RuntimeError("capture process did not finalize within 35 seconds")
    return current["metadata"]


def active_session_id():
    with lock:
        if active and active.get("thread") and active["thread"].is_alive():
            return active["metadata"]["id"]
    return None


def recording_tracks(metadata):
    tracks = (metadata or {}).get("audioTracks")
    if not isinstance(tracks, list) or not tracks:
        tracks = list(TRACKS)
    return [track for track in tracks if track in TRACKS]


def directory_bytes(directory):
    total = 0
    for path in directory.rglob("*"):
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def recording_parts(directory, tracks):
    parts = []
    for name, duration in sorted(segment_entries(directory).items()):
        try:
            size = (directory / name).stat().st_size
        except OSError:
            continue
        parts.append({
            "file": name,
            "index": len(parts),
            "sizeBytes": size,
            "durationSeconds": duration,
            "download": f"/api/recordings/{directory.name}/download?file={name}",
            "play": {
                track: f"/api/recordings/{directory.name}/play?file={name}&track={track}"
                for track in tracks
            },
        })
    return parts


def list_recordings():
    output = []
    if not storage_ready():
        return output
    current = active_session_id()
    for directory in ROOT.iterdir():
        if not directory.is_dir() or not ID_RE.fullmatch(directory.name):
            continue
        metadata = read_metadata(directory)
        if not metadata:
            continue
        tracks = recording_tracks(metadata)
        parts = recording_parts(directory, tracks)
        metadata["files"] = [part["file"] for part in parts]
        metadata["download"] = [part["download"] for part in parts]
        # Additive fields for the console's playback view; older consoles ignore them.
        metadata["parts"] = parts
        metadata["playbackTracks"] = tracks
        metadata["totalBytes"] = sum(part["sizeBytes"] for part in parts)
        durations = [part["durationSeconds"] for part in parts]
        metadata["durationSeconds"] = (
            round(sum(durations), 3) if parts and None not in durations else None
        )
        playback = directory / PLAYBACK_DIR
        metadata["playbackCacheBytes"] = directory_bytes(playback) if playback.is_dir() else 0
        metadata["active"] = directory.name == current or metadata.get("state") in ACTIVE_STATES
        output.append(metadata)
    output.sort(key=lambda item: str(item.get("startedAt") or ""), reverse=True)
    return output


def finalized_part(session_id, filename):
    """Resolve a finalized segment of a session; reject anything else."""
    directory = session_dir(session_id)
    if (not isinstance(filename, str) or not filename or Path(filename).name != filename
            or filename.startswith(".") or not filename.endswith(".mkv")):
        raise ValueError("invalid_file")
    if not directory.is_dir() or filename not in segment_entries(directory):
        raise FileNotFoundError("recording_file_not_found")
    return directory, directory / filename


def remux_command(source, audio_index, output):
    # Stream copy only: no re-encode. +faststart puts the index first so
    # browsers can start playing and seeking before the whole file arrives.
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-i", str(source),
        "-map", "0:v:0", "-map", f"0:a:{audio_index}",
        "-c", "copy", "-sn", "-dn",
        "-disposition:a:0", "default",
        "-movflags", "+faststart",
        "-f", "mp4", str(output),
    ]


def playback_file(session_id, filename, track):
    """Return a cached single-audio-track MP4 remux of a finalized segment.

    The remux runs lazily on the first request for a (segment, track) pair and
    is kept under <session>/playback/ until the session is deleted.
    """
    if track not in TRACKS:
        raise ValueError("invalid_track")
    directory, source = finalized_part(session_id, filename)
    tracks = (read_metadata(directory) or {}).get("audioTracks") or list(TRACKS)
    if track not in tracks:
        raise ValueError("invalid_track")
    target = directory / PLAYBACK_DIR / f"{source.stem}.{track}.mp4"
    with remux_locks_guard:
        part_lock = remux_locks.setdefault(str(target), threading.Lock())
    with part_lock:
        source_stat = source.stat()
        try:
            if target.stat().st_mtime >= source_stat.st_mtime:
                return target
        except FileNotFoundError:
            pass
        if free_bytes() - source_stat.st_size <= MIN_FREE:
            raise InsufficientSpaceError("not enough free space to prepare playback")
        target.parent.mkdir(mode=0o750, exist_ok=True)
        temp = target.with_name(f".{target.stem}.{os.getpid()}.{threading.get_ident()}.tmp.mp4")
        try:
            result = subprocess.run(
                remux_command(source, tracks.index(track), temp), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=REMUX_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            temp.unlink(missing_ok=True)
            raise RemuxError("remux timed out") from exc
        except OSError as exc:
            temp.unlink(missing_ok=True)
            raise RemuxError(f"remux unavailable: {exc}") from exc
        if result.returncode != 0 or not temp.is_file() or temp.stat().st_size == 0:
            temp.unlink(missing_ok=True)
            detail = (result.stderr or b"").decode(errors="replace").strip()[-300:]
            raise RemuxError(f"remux failed ({result.returncode}): {detail}")
        os.replace(temp, target)
        return target


def delete_recording(session_id):
    """Delete a whole session directory; never the active session."""
    global active
    directory = session_dir(session_id)
    with lock:
        if active_session_id() == session_id:
            raise ActiveSessionError("cannot delete the active call session")
        if not directory.is_dir():
            raise FileNotFoundError("recording_not_found")
        metadata = read_metadata(directory) or {}
        if metadata.get("state") in ACTIVE_STATES:
            raise ActiveSessionError("cannot delete a session that is still recording")
        size = directory_bytes(directory)
        # Hide it from listings atomically, then remove outside the state lock.
        doomed = ROOT / f".deleting-{session_id}-{time.time_ns()}"
        os.rename(directory, doomed)
        if active and active["metadata"].get("id") == session_id:
            active = None
            write_active_state()
    shutil.rmtree(doomed, ignore_errors=True)
    return {"deleted": session_id, "freedBytes": size}


def parse_range(header, size):
    """Parse a single HTTP byte range. None means: send the whole file."""
    if not header:
        return None
    match = re.fullmatch(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*", header)
    if not match or (not match.group(1) and not match.group(2)):
        return None  # Malformed or multi-range: RFC 9110 allows ignoring Range.
    first, last = match.groups()
    if first:
        start = int(first)
        if last and int(last) < start:
            return None
        if start >= size:
            raise RangeNotSatisfiable()
        end = int(last) if last else size - 1
        return start, min(end, size - 1)
    suffix = int(last)
    if suffix == 0 or size == 0:
        raise RangeNotSatisfiable()
    return max(0, size - suffix), size - 1


def status():
    capability = capture_capabilities()
    current = None
    with lock:
        if active:
            current = dict(active["metadata"])
            current.pop("directory", None)
            current["files"] = segment_files(active["directory"])
    return {
        "recorder": {
            "state": current["state"] if current else "idle",
            "session": current,
            "ready": capability["ready"],
            "errors": capability["errors"],
            "capabilities": {key: value for key, value in capability.items() if key != "ready"},
        },
        "transcription": {"state": "unavailable", "reason": "integration_not_installed"},
        "assistant": {"state": "unavailable", "reason": "integration_not_installed"},
        "storage": {
            "mounted": storage_ready(),
            "freeBytes": free_bytes(),
            "minimumFreeBytes": MIN_FREE,
        },
    }


LEVEL_SOURCES = {"vm_microphone": "obs_virtual_mic", "call_output": "call_out.monitor"}
LEVEL_IDLE_SECONDS = 10
LEVEL_WINDOW = 5  # 100 ms chunks
levels_lock = threading.Lock()
level_samples = {}
level_threads = {}
level_last_request = 0.0


def chunk_peak_db(chunk):
    samples = array("h", chunk[: len(chunk) // 2 * 2])
    peak = max((abs(value) for value in samples), default=0)
    return round(20 * math.log10(peak / 32768), 1) if peak else -100.0


def level_loop(key, source):
    """Meter one PipeWire source while the console is polling; exits when nobody asks."""
    proc = None
    try:
        proc = subprocess.Popen(
            ["parec", "-d", source, "--format=s16le", "--rate=8000", "--channels=1", "--latency-msec=100"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        while time.monotonic() - level_last_request < LEVEL_IDLE_SECONDS:
            chunk = proc.stdout.read(1600)
            if not chunk:
                break
            with levels_lock:
                window = level_samples.setdefault(key, [])
                window.append((time.monotonic(), chunk_peak_db(chunk)))
                del window[:-LEVEL_WINDOW]
    except OSError:
        pass
    finally:
        if proc:
            proc.kill()
            proc.wait()
        with levels_lock:
            level_threads.pop(key, None)
            level_samples.pop(key, None)


def current_levels():
    global level_last_request
    now = time.monotonic()
    level_last_request = now
    result = {}
    with levels_lock:
        for key, source in LEVEL_SOURCES.items():
            if key not in level_threads:
                thread = threading.Thread(target=level_loop, args=(key, source), daemon=True)
                level_threads[key] = thread
                thread.start()
            fresh = [db for at, db in level_samples.get(key, []) if now - at <= 1.0]
            result[key] = {"peak_db": max(fresh)} if fresh else None
    return result


MONITOR_ARGS = ("source=obs_virtual_mic", "sink=xrdp-sink")
monitor_lock = threading.Lock()


def monitor_modules():
    result = subprocess.run(["pactl", "list", "short", "modules"], capture_output=True, text=True,
                            timeout=5, check=False)
    modules = []
    for line in result.stdout.splitlines():
        columns = line.split("\t")
        if len(columns) > 2 and columns[1] == "module-loopback" and all(arg in columns[2].split() for arg in MONITOR_ARGS):
            modules.append(columns[0])
    return modules


def set_monitor(enabled):
    """Play the outgoing program to the RDP speaker only. The console enables this for clips;
    the live microphone must never be played back (echo/feedback). Bypasses call_out so the
    monitor never lands in the recording's remote track."""
    with monitor_lock:
        modules = monitor_modules()
        if enabled and not modules:
            result = subprocess.run(
                ["pactl", "load-module", "module-loopback", *MONITOR_ARGS, "latency_msec=60",
                 "source_dont_move=true", "sink_dont_move=true"],
                capture_output=True, text=True, timeout=5, check=False)
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or "Could not start the desktop monitor")
        elif not enabled:
            for module in modules:
                subprocess.run(["pactl", "unload-module", module], capture_output=True, timeout=5, check=False)
        return {"enabled": bool(monitor_modules())}


# Call-app microphone processing for the in-guest Firefox extension (audio-passthrough@malrunar-call-guest-tools.invalid).
# The controlling console pushes the effective value; unknown (e.g. after a restart) means "app" = no change.
audio_processing = {"effective": "app", "updated": None}


AUDIO_STREAM_SOURCES = {"me": "obs_virtual_mic", "them": "call_out.monitor"}


BROWSER_STATE = home_path("BROWSER_STATE", ".config", "malrunar-call-guest-tools")
BROWSER_PROFILE = re.compile(r"[a-z0-9]{1,32}")
# Whose Firefox profile runs while nobody has switched it (the login of the desktop's owner).
DEFAULT_PROFILE = setting("DEFAULT_PROFILE", "owner")
if not BROWSER_PROFILE.fullmatch(DEFAULT_PROFILE):
    configuration_error("DEFAULT_PROFILE", "must be 1-32 lowercase letters or digits")

def browser_profile():
    """Whose Firefox profile the desktop runs (the desktop's browser launcher loop reads the same file)."""
    try:
        who = (BROWSER_STATE / "browser-profile").read_text().strip() or DEFAULT_PROFILE
    except OSError:
        who = DEFAULT_PROFILE
    try:
        pid = int((BROWSER_STATE / "firefox.pid").read_text().strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        pid = None
    return {"profile": who, "running": pid is not None, "pid": pid}


def set_browser_profile(who):
    """Switch Firefox to another user's profile: record it, then stop Firefox; the launcher restarts it."""
    if not isinstance(who, str) or not BROWSER_PROFILE.fullmatch(who):
        raise ValueError("profile must be 1-32 lowercase letters or digits")
    if active_session_id():
        raise ActiveSessionError("Stop the call session before switching browser profile")
    current = browser_profile()
    if current["profile"] == who:
        return {**current, "changed": False}
    # One person never sees the other's practice kit: empty it before the new user's Firefox starts.
    clear_practice()
    with rtc_lock:
        rtc_reports.clear()
    BROWSER_STATE.mkdir(parents=True, exist_ok=True)
    (BROWSER_STATE / "open-url").unlink(missing_ok=True)
    (BROWSER_STATE / ".opening-url").unlink(missing_ok=True)
    atomic_json(BROWSER_STATE / "browser-profile.json", {"profile": who, "updated": now()})
    (BROWSER_STATE / "browser-profile").write_text(who + "\n")
    if current["pid"]:
        try:
            os.kill(current["pid"], signal.SIGTERM)
        except OSError:
            pass
    return {"profile": who, "running": False, "pid": None, "changed": True}


# Practice folder: files the guest's user can upload from Firefox (e.g. a ChatGPT interviewer kit).
PRACTICE_DIR = home_path("PRACTICE_DIR", "Practice")
PRACTICE_OWNER = ".owner"
PRACTICE_NAME = re.compile(r"[A-Za-z0-9._-]{1,80}")
PRACTICE_MAX_FILES = 8
PRACTICE_MAX_BYTES = 4 * 1024 * 1024
# JSON escaping can grow text up to 6x (\u00XX); the decoded total is what PRACTICE_MAX_BYTES limits.
PRACTICE_MAX_REQUEST = 6 * PRACTICE_MAX_BYTES + 64 * 1024
GTK_BOOKMARKS = home_path("GTK_BOOKMARKS", ".config", "gtk-3.0", "bookmarks")
practice_lock = threading.Lock()
DESKTOP_FILES_DIR = home_path("FILES_DIR", "Call files")
DESKTOP_FILE_MAX_BYTES = 64 * 1024 * 1024


def desktop_files_folder(user):
    if not isinstance(user, str) or not BROWSER_PROFILE.fullmatch(user):
        raise ValueError("invalid_user")
    if user != browser_profile()["profile"]:
        raise RuntimeError("Switch the desktop to you first")
    folder = DESKTOP_FILES_DIR / user
    if DESKTOP_FILES_DIR.is_symlink() or folder.is_symlink():
        raise ValueError("invalid_files_folder")
    folder.mkdir(parents=True, exist_ok=True)
    line = f"{folder.as_uri()} Call files"
    try:
        old = GTK_BOOKMARKS.read_text().splitlines()
    except FileNotFoundError:
        old = []
    updated = [value for value in old if not value.endswith(" Call files")] + [line]
    if updated != old:
        GTK_BOOKMARKS.parent.mkdir(parents=True, exist_ok=True)
        GTK_BOOKMARKS.write_text("\n".join(updated) + "\n")
    return folder


def desktop_files(user):
    folder = desktop_files_folder(user)
    return {"user": user, "folder": str(folder), "files": sorted(
        [{"name": entry.name, "bytes": entry.stat(follow_symlinks=False).st_size}
         for entry in os.scandir(folder) if not entry.name.startswith(".")
         and entry.is_file(follow_symlinks=False)], key=lambda item: item["name"].casefold())}


def upload_desktop_file(user, name, stream, size):
    if (not isinstance(name, str) or not name or name.startswith(".")
            or len(name.encode("utf-8")) > 180 or any(c in name for c in '/\\')
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise ValueError("Choose a plain file name without slashes or leading dots")
    if not 0 <= size <= DESKTOP_FILE_MAX_BYTES:
        raise PracticeTooLarge("Files must be 64 MB or smaller")
    folder = desktop_files_folder(user)
    target, temp = folder / name, folder / f".upload-{uuid.uuid4().hex}"
    try:
        with temp.open("xb") as handle:
            remaining = size
            while remaining:
                data = stream.read(min(COPY_CHUNK, remaining))
                if not data:
                    raise ValueError("File transfer was interrupted; select the file and retry")
                handle.write(data)
                remaining -= len(data)
        os.link(temp, target)  # Publish atomically, refusing an existing file or symlink.
    except FileExistsError as exc:
        raise RuntimeError("A file with this name already exists; rename your file first") from exc
    finally:
        temp.unlink(missing_ok=True)
    return {"ok": True, "name": name, "bytes": size, "folder": str(folder)}


class PracticeTooLarge(ValueError):
    pass


def clear_practice():
    """Remove the files (and symlinks) directly in the Practice folder; never recurse."""
    with practice_lock:
        _clear_practice()


def _clear_practice():
    try:
        entries = list(os.scandir(PRACTICE_DIR))
    except FileNotFoundError:
        return
    for entry in entries:
        if entry.is_symlink() or entry.is_file(follow_symlinks=False):
            Path(entry.path).unlink(missing_ok=True)


def validate_practice(user, files):
    if not isinstance(user, str) or not BROWSER_PROFILE.fullmatch(user):
        raise ValueError("user must be 1-32 lowercase letters or digits")
    if not isinstance(files, list):
        raise ValueError("files must be a list")
    if len(files) > PRACTICE_MAX_FILES:
        raise ValueError(f"at most {PRACTICE_MAX_FILES} files")
    prepared, total = [], 0
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("each file must be an object with name and content")
        name, content = item.get("name"), item.get("content")
        if (not isinstance(name, str) or not PRACTICE_NAME.fullmatch(name) or name.startswith(".")):
            raise ValueError("file name must be 1-80 of A-Z a-z 0-9 . _ - and not start with a dot")
        if any(name == other for other, _ in prepared):
            raise ValueError(f"duplicate file name: {name}")
        if not isinstance(content, str) or "\x00" in content:
            raise ValueError(f"content of {name} must be text")
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"content of {name} is not valid UTF-8 text") from exc
        total += len(data)
        if total > PRACTICE_MAX_BYTES:
            raise PracticeTooLarge(f"practice files exceed {PRACTICE_MAX_BYTES} bytes in total")
        prepared.append((name, data))
    return prepared


def _write_practice_file(name, data):
    target = PRACTICE_DIR / name
    temp = PRACTICE_DIR / f".{name}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temp, 0o644)  # The service umask is 0077; Firefox's file picker runs as the same user anyway.
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def ensure_practice_bookmark():
    """Show Practice in the GTK file picker sidebar; keep every other bookmark line."""
    line = f"{PRACTICE_DIR.as_uri()} Practice"
    try:
        existing = GTK_BOOKMARKS.read_text()
    except FileNotFoundError:
        existing = ""
    if line in existing.splitlines():
        return False
    GTK_BOOKMARKS.parent.mkdir(parents=True, exist_ok=True)
    prefix = existing if not existing or existing.endswith("\n") else existing + "\n"
    temp = GTK_BOOKMARKS.with_name(f".{GTK_BOOKMARKS.name}.{os.getpid()}.tmp")
    temp.write_text(prefix + line + "\n")
    os.replace(temp, GTK_BOOKMARKS)
    return True


def write_practice(user, files):
    """Replace the Practice folder's contents with these files and record whose they are."""
    prepared = validate_practice(user, files)
    with practice_lock:
        if not PRACTICE_DIR.is_dir():
            raise RuntimeError(f"{PRACTICE_DIR} does not exist")
        _clear_practice()
        for name, data in prepared:
            _write_practice_file(name, data)
        _write_practice_file(PRACTICE_OWNER, (user + "\n").encode())
    try:
        ensure_practice_bookmark()
    except OSError:
        pass  # Cosmetic; the folder is still reachable through the home directory.
    return {"ok": True, "dir": str(PRACTICE_DIR), "files": [name for name, _ in prepared], "user": user}


def practice_files():
    try:
        owner = (PRACTICE_DIR / PRACTICE_OWNER).read_text().strip()
    except OSError:
        owner = ""
    files = []
    try:
        entries = sorted(os.scandir(PRACTICE_DIR), key=lambda entry: entry.name)
    except FileNotFoundError:
        entries = []
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_file(follow_symlinks=False):
            continue
        files.append({"name": entry.name, "bytes": entry.stat(follow_symlinks=False).st_size})
    return {"dir": str(PRACTICE_DIR), "user": owner if BROWSER_PROFILE.fullmatch(owner) else None, "files": files}


def practice_file(name):
    """Body and content type of one regular, non-dot file directly in the Practice folder.

    Read by the practice-loader Firefox extension. Anything else (bad name, dot file, symlink,
    subfolder, missing) is FileNotFoundError, so the handler answers 404 alike.
    """
    if not isinstance(name, str) or not PRACTICE_NAME.fullmatch(name) or name.startswith("."):
        raise FileNotFoundError(name)
    try:
        fd = os.open(PRACTICE_DIR / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise FileNotFoundError(name) from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise FileNotFoundError(name)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(PRACTICE_MAX_BYTES + 1)
    kind = "text/markdown" if name.lower().endswith(".md") else "text/plain"
    return data, f"{kind}; charset=utf-8"


# Opening a page in the desktop's Firefox. The capture API has no session bus, so it queues the
# URL in a file; the browser launcher inside the desktop session opens it.
OPEN_URL_MAX = 2048


def validate_open_url(url):
    if not isinstance(url, str) or not url or len(url) > OPEN_URL_MAX:
        raise ValueError("url must be a non-empty string")
    if any(not 0x21 <= ord(char) <= 0x7E for char in url) or "\\" in url:
        raise ValueError("url must be printable ASCII without spaces or backslashes")
    parts = urlparse(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("url must be an http:// or https:// web address")
    if parts.username is not None or parts.password is not None:
        raise ValueError("url must not contain credentials")
    # Accessing port also rejects malformed or out-of-range ports.
    parts.port
    return parts._replace(path=parts.path or "/").geturl()


def queue_open_url(url):
    url = validate_open_url(url)
    BROWSER_STATE.mkdir(parents=True, exist_ok=True)
    temp = BROWSER_STATE / f".open-url.{os.getpid()}.{threading.get_ident()}.tmp"
    temp.write_text(url + "\n")
    os.replace(temp, BROWSER_STATE / "open-url")
    return {"ok": True, "queued": url}


def audio_stream_command(source):
    return ["parec", "-d", AUDIO_STREAM_SOURCES[source], "--format=s16le", "--rate=16000",
            "--channels=1", "--latency-msec=100"]


def reconcile_after_restart():
    if not storage_ready():
        return
    for directory in ROOT.iterdir():
        if not directory.is_dir() or not ID_RE.fullmatch(directory.name):
            continue
        metadata = read_metadata(directory)
        if metadata and metadata.get("state") in {"starting", "recording", "recovering", "stopping"}:
            metadata["state"] = "interrupted"
            metadata["lastError"] = "capture API restarted; this session is no longer active"
            metadata["updatedAt"] = now()
            metadata["files"] = segment_files(directory)
            metadata.pop("pid", None)
            atomic_json(directory / "recording.json", metadata)


class Handler(BaseHTTPRequestHandler):
    server_version = "call-guest-capture/1"

    def log_message(self, fmt, *args):
        print(f"{self.client_address[0]} {fmt % args}", flush=True)

    def send_json(self, code, data, extra_headers=None):
        body = json.dumps(data).encode()
        self.send_response(code)
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, content_type, extra_headers, head=False):
        """Send a file with single-range (HTTP 206) support for seeking."""
        try:
            stat = path.stat()
        except OSError:
            return self.send_json(404, {"error": "recording_file_not_found"})
        size = stat.st_size
        last_modified = formatdate(stat.st_mtime, usegmt=True)
        range_header = self.headers.get("Range")
        if_range = self.headers.get("If-Range")
        if if_range and if_range.strip() != last_modified:
            range_header = None  # Changed since the client's copy: send it whole.
        try:
            byte_range = parse_range(range_header, size)
        except RangeNotSatisfiable:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            return
        start, end = byte_range if byte_range else (0, size - 1)
        length = max(0, end - start + 1)
        self.send_response(206 if byte_range else 200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", last_modified)
        if byte_range:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        for key, value in extra_headers.items():
            self.send_header(key, value)
        self.end_headers()
        if head or not length:
            return
        try:
            with path.open("rb") as source:
                source.seek(start)
                remaining = length
                while remaining:
                    chunk = source.read(min(COPY_CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # Browsers abort range requests constantly while seeking.

    def media_query(self, query, require_track):
        params = parse_qs(query)
        files = params.get("file", [])
        if len(files) != 1:
            raise ValueError("provide_one_file_query_parameter")
        filename = unquote(files[0])
        if not require_track:
            return filename, None
        tracks = params.get("track", ["mix"])
        if len(tracks) != 1 or tracks[0] not in TRACKS:
            raise ValueError("invalid_track")
        return filename, tracks[0]

    def serve_media(self, parsed, head=False):
        match = re.fullmatch(r"/api/recordings/([^/]+)/(download|play)", parsed.path)
        if not match:
            return False
        session_id, kind = match.groups()
        try:
            if not ID_RE.fullmatch(session_id):
                raise ValueError("invalid recording id")
            filename, track = self.media_query(parsed.query, kind == "play")
            if kind == "download":
                _, path = finalized_part(session_id, filename)
                self.send_file(path, "video/x-matroska", {
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Cache-Control": "no-store",
                }, head)
            else:
                path = playback_file(session_id, filename, track)
                self.send_file(path, "video/mp4", {
                    "Content-Disposition": f'inline; filename="{Path(filename).stem}.{track}.mp4"',
                    "Cache-Control": "private, max-age=3600",
                }, head)
        except ValueError as exc:
            self.send_json(400, {"error": str(exc)})
        except FileNotFoundError:
            self.send_json(404, {"error": "recording_file_not_found"})
        except InsufficientSpaceError as exc:
            self.send_json(507, {"error": str(exc)})
        except RemuxError as exc:
            self.send_json(500, {"error": str(exc)})
        return True

    def do_HEAD(self):
        if self.client_address[0] != ALLOWED:
            return self.send_json(403, {"error": "source_not_allowed"})
        if not self.serve_media(urlparse(self.path), head=True):
            self.send_response(405)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):
        if urlparse(self.path).path == "/api/audio-processing" and self.client_address[0] in {ALLOWED, "127.0.0.1"}:
            # Read by the Firefox extension from any page origin; carries no secrets.
            body = json.dumps(audio_processing).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
            return
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/practice-files") and self.client_address[0] in {ALLOWED, "127.0.0.1"}:
            # Also readable from inside the VM, by the practice-loader Firefox extension.
            return self.serve_practice(parsed.path)
        if self.client_address[0] != ALLOWED:
            return self.send_json(403, {"error": "source_not_allowed"})
        if parsed.path == "/health":
            ready = capture_capabilities()["ready"]
            return self.send_json(200 if ready else 503, {"ready": ready})
        if parsed.path == "/api/status":
            return self.send_json(200, status())
        if parsed.path == "/api/recordings":
            return self.send_json(200, {"recordings": list_recordings()})
        if parsed.path == "/api/levels":
            return self.send_json(200, current_levels())
        if parsed.path == "/api/virtual-camera.jpg":
            result = virtual_camera_frame()
            if result is None:
                return self.send_json(503, {"error": "virtual_camera_unavailable"})
            frame, sequence = result
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(frame)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Sequence", str(sequence))
            self.end_headers()
            self.wfile.write(frame)
            return
        if parsed.path == "/api/call-stats":
            return self.send_json(200, call_stats())
        if parsed.path == "/api/browser-profile":
            return self.send_json(200, browser_profile())
        if parsed.path == "/api/desktop-files":
            try:
                return self.send_json(200, desktop_files(parse_qs(parsed.query).get("user", [None])[0]))
            except (ValueError, RuntimeError) as exc:
                return self.send_json(409, {"error": str(exc)})
        if parsed.path == "/api/audio-stream":
            return self.stream_audio(parse_qs(parsed.query).get("source", [""])[0])
        if self.serve_media(parsed):
            return
        return self.send_json(404, {"error": "not_found"})

    def practice_cors(self):
        """Only Firefox add-ons (the practice loader) may read the kit cross-origin, never a web page."""
        origin = self.headers.get("Origin") or ""
        return {"Access-Control-Allow-Origin": origin, "Vary": "Origin"} if origin.startswith("moz-extension://") else {"Vary": "Origin"}

    def serve_practice(self, path):
        """GET /api/practice-files (listing) or /api/practice-files/<name> (file body)."""
        cors = self.practice_cors()
        if path == "/api/practice-files":
            return self.send_json(200, practice_files(), cors)
        match = re.fullmatch(r"/api/practice-files/([^/]+)", path)
        try:
            if not match:
                raise FileNotFoundError(path)
            body, content_type = practice_file(unquote(match.group(1)))
        except FileNotFoundError:
            return self.send_json(404, {"error": "practice_file_not_found"}, cors)
        self.send_response(200)
        for name, value in cors.items():
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def stream_audio(self, source):
        """Raw 16 kHz mono s16le of one side, for the console's live transcription."""
        if source not in AUDIO_STREAM_SOURCES:
            return self.send_json(400, {"error": "source_must_be_me_or_them"})
        try:
            proc = subprocess.Popen(audio_stream_command(source), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            return self.send_json(503, {"error": str(exc)})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "audio/L16;rate=16000;channels=1")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                chunk = proc.stdout.read(3200)  # 100 ms
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.kill()
            proc.wait()
        self.close_connection = True

    def do_DELETE(self):
        if self.client_address[0] != ALLOWED:
            return self.send_json(403, {"error": "source_not_allowed"})
        parsed = urlparse(self.path)
        match = re.fullmatch(r"/api/recordings/([^/]*)", parsed.path)
        if not match:
            return self.send_json(404, {"error": "not_found"})
        try:
            return self.send_json(200, delete_recording(match.group(1)))
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})
        except FileNotFoundError:
            return self.send_json(404, {"error": "recording_not_found"})
        except ActiveSessionError as exc:
            return self.send_json(409, {"error": str(exc)})
        except OSError as exc:
            return self.send_json(500, {"error": str(exc)})

    def do_POST(self):
        rtc = self.path == "/api/call-stats" and self.client_address[0] == "127.0.0.1"
        if rtc and self.headers.get("Origin", "") and not self.headers["Origin"].startswith("moz-extension://"):
            return self.send_json(403, {"error": "extension_required"})
        if self.client_address[0] != ALLOWED and not rtc:
            return self.send_json(403, {"error": "source_not_allowed"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            parsed = urlparse(self.path)
            if parsed.path == "/api/desktop-files":
                params = parse_qs(parsed.query)
                return self.send_json(201, upload_desktop_file(params.get("user", [None])[0],
                    params.get("name", [None])[0], self.rfile, size))
            if size > (PRACTICE_MAX_REQUEST if self.path == "/api/practice-files" else 4096):
                return self.send_json(413, {"error": "request_too_large"})
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                return self.send_json(400, {"error": "expected_json_object"})
            if self.path == "/api/call-stats":
                if not rtc:
                    return self.send_json(403, {"error": "local_extension_only"})
                return self.send_json(200, update_call_stats(body))
            if self.path == "/api/session/start":
                data = start_session(str(body.get("name", "")))
                data = dict(data)
                data.pop("directory", None)
                data["files"] = []
                return self.send_json(202, data)
            if self.path == "/api/audio-processing":
                if body.get("effective") not in {"app", "off"}:
                    return self.send_json(400, {"error": "effective_must_be_app_or_off"})
                audio_processing.update(effective=body["effective"], updated=now())
                return self.send_json(200, dict(audio_processing))
            if self.path == "/api/monitor":
                if not isinstance(body.get("enabled"), bool):
                    return self.send_json(400, {"error": "enabled_must_be_boolean"})
                return self.send_json(200, set_monitor(body["enabled"]))
            if self.path == "/api/browser-profile":
                return self.send_json(200, set_browser_profile(body.get("profile")))
            if self.path == "/api/practice-files":
                return self.send_json(200, write_practice(body.get("user"), body.get("files")))
            if self.path == "/api/open-url":
                return self.send_json(200, queue_open_url(body.get("url")))
            if self.path == "/api/desktop-files/open":
                folder = desktop_files_folder(body.get("user"))
                subprocess.Popen(["thunar", str(folder)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 env={**os.environ, "DISPLAY": DISPLAY})
                return self.send_json(200, {"ok": True, "folder": str(folder)})
            if self.path == "/api/session/stop":
                data = stop_session()
                if data is None:
                    return self.send_json(409, {"error": "no_active_session"})
                data = dict(data)
                data.pop("directory", None)
                data["files"] = segment_files(session_dir(data["id"]))
                return self.send_json(200, data)
            return self.send_json(404, {"error": "not_found"})
        except RuntimeError as exc:
            return self.send_json(409, {"error": str(exc)})
        except PracticeTooLarge as exc:
            return self.send_json(413, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError) as exc:
            return self.send_json(400, {"error": str(exc)})
        except Exception as exc:
            return self.send_json(500, {"error": str(exc)})


if __name__ == "__main__":
    STATE_FILE.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    reconcile_after_restart()
    try:
        ensure_practice_bookmark()
    except OSError as exc:
        print(f"practice bookmark not written: {exc}", flush=True)
    httpd = ThreadingHTTPServer((BIND, PORT), Handler)
    httpd.daemon_threads = True
    httpd.serve_forever()
