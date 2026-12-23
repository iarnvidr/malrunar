"""Tests for the guest capture API playback, range and delete endpoints.

Run: python3 -m unittest discover -s call-guest-tools/test -p 'test*.py'
FFmpeg is not required: the remux subprocess is replaced by a fake that
records the command and writes a stand-in MP4.
"""
import importlib.util
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import uuid
from array import array
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

CODE = Path(os.environ.get("MALRUNAR_CALL_GUEST_TOOLS_CODE") or Path(__file__).resolve().parent.parent)
SPEC = importlib.util.spec_from_file_location("capture_api", CODE / "capture-api.py")
capture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(capture)

PART = "part-20261004T093822-1791106702052897362-000.mkv"
PART2 = "part-20261004T093822-1791106702052897362-001.mkv"


class VirtualCameraTests(unittest.TestCase):
    def test_snapshot_is_private_binary_and_unavailable_is_explicit(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), capture.Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request():
            conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            conn.request("GET", "/api/virtual-camera.jpg")
            response = conn.getresponse()
            result = response.status, dict(response.getheaders()), response.read()
            conn.close()
            return result

        jpeg = b"\xff\xd8test-output\xff\xd9"
        with patch.object(capture, "virtual_camera_frame", return_value=(jpeg, 17)) as frame:
            with patch.object(capture, "ALLOWED", "192.0.2.10"):
                self.assertEqual(request()[0], 403)
                frame.assert_not_called()
            with patch.object(capture, "ALLOWED", "127.0.0.1"):
                code, headers, body = request()
                self.assertEqual((code, body), (200, jpeg))
                self.assertEqual(headers["Content-Type"], "image/jpeg")
                self.assertEqual(headers["X-Frame-Sequence"], "17")
                self.assertEqual(headers["Cache-Control"], "no-store")
                frame.return_value = None
                self.assertEqual(request()[0], 503)


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def monotonic(self):
        return self.now

    def __getattr__(self, name):  # everything else (sleep, time, ...) is the real clock, for any thread still running
        return getattr(time, name)


class VirtualCameraGrabTests(unittest.TestCase):
    """The preview opens the device for one grab at a time and never holds it (a held device broke Teams with EBUSY)."""

    JPEG = b"\xff\xd8frame\xff\xd9"

    def setUp(self):
        self.clock = FakeClock()
        self.state = dict(frame=None, received=0.0, sequence=0, next_grab=0.0)
        for name, value in (("camera_preview", self.state), ("time", self.clock)):
            patcher = patch.object(capture, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = patch.dict(capture.os.environ, {"MALRUNAR_CALL_GUEST_TOOLS_VIDEO_DEVICE": "/dev/video10"})
        env.start()
        self.addCleanup(env.stop)

    @staticmethod
    def completed(returncode=0, stdout=b""):
        return capture.subprocess.CompletedProcess([], returncode, stdout=stdout)

    def test_one_frame_grab_leaves_no_process_and_asks_ffmpeg_for_exactly_one_frame(self):
        with patch.object(capture.subprocess, "run", return_value=self.completed(0, self.JPEG)) as run, \
                patch.object(capture.subprocess, "Popen") as popen:
            self.assertEqual(capture.virtual_camera_frame(), (self.JPEG, 1))
        command = run.call_args.args[0]
        self.assertIn("/dev/video10", command)
        self.assertEqual(command[command.index("-frames:v") + 1], "1")
        self.assertEqual(run.call_args.kwargs["timeout"], capture.CAMERA_GRAB_TIMEOUT)
        # subprocess.run waits for ffmpeg; nothing long-lived is ever started.
        popen.assert_not_called()

    def test_real_subprocess_is_gone_after_a_grab(self):
        fake = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, fake)
        (fake / "ffmpeg").write_text(f"#!/bin/sh\necho $$ > {fake}/pid\nprintf '\\377\\330frame\\377\\331'\n")
        (fake / "ffmpeg").chmod(0o755)
        with patch.dict(capture.os.environ, {"PATH": f"{fake}:{capture.os.environ['PATH']}"}):
            self.assertEqual(capture.virtual_camera_frame()[0], self.JPEG)
        pid = int((fake / "pid").read_text())
        with self.assertRaises(ProcessLookupError):
            capture.os.kill(pid, 0)  # reaped: no process is left holding the device

    def test_hung_device_is_killed_at_the_timeout_and_nothing_stays_running(self):
        fake = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, fake)
        (fake / "ffmpeg").write_text(f"#!/bin/sh\necho $$ > {fake}/pid\nexec sleep 30\n")
        (fake / "ffmpeg").chmod(0o755)
        with patch.dict(capture.os.environ, {"PATH": f"{fake}:{capture.os.environ['PATH']}"}), \
                patch.object(capture, "CAMERA_GRAB_TIMEOUT", 0.5):
            self.assertIsNone(capture.virtual_camera_frame())
        pid = int((fake / "pid").read_text())
        with self.assertRaises(ProcessLookupError):
            capture.os.kill(pid, 0)

    def test_viewers_share_one_grab_for_at_least_one_second(self):
        with patch.object(capture.subprocess, "run", return_value=self.completed(0, self.JPEG)) as run:
            first = capture.virtual_camera_frame()
            self.clock.now += 0.2
            second = capture.virtual_camera_frame()
            self.clock.now += 0.7
            third = capture.virtual_camera_frame()
            self.assertEqual((first, second, third), ((self.JPEG, 1),) * 3)
            self.assertEqual(run.call_count, 1)
            self.clock.now += 0.2  # the cache has now expired: the next viewer triggers exactly one more grab
            self.assertEqual(capture.virtual_camera_frame(), (self.JPEG, 2))
            self.assertEqual(run.call_count, 2)

    def test_concurrent_viewers_cause_a_single_grab(self):
        release = threading.Event()
        calls = []

        def slow_grab(*args, **kwargs):
            calls.append(args)
            release.wait(5)
            return self.completed(0, self.JPEG)

        results = []
        with patch.object(capture.subprocess, "run", side_effect=slow_grab):
            threads = [threading.Thread(target=lambda: results.append(capture.virtual_camera_frame())) for _ in range(5)]
            for thread in threads:
                thread.start()
            release.set()
            for thread in threads:
                thread.join(5)
        self.assertEqual(len(calls), 1)
        self.assertEqual(results, [(self.JPEG, 1)] * 5)

    def test_busy_device_returns_none_and_backs_off_for_five_seconds(self):
        busy = self.completed(1, b"")  # ffmpeg: "Device or resource busy"
        with patch.object(capture.subprocess, "run", return_value=busy) as run:
            self.assertIsNone(capture.virtual_camera_frame())
            self.assertEqual(run.call_count, 1)
            for step in (0.5, 2.0, 2.4):  # 4.9 s after the failure: still hands off, never touches the device
                self.clock.now += step
                self.assertIsNone(capture.virtual_camera_frame())
            self.assertEqual(run.call_count, 1)
            self.clock.now += 0.2  # past 5 s: one retry, and a failing retry starts a new backoff
            self.assertIsNone(capture.virtual_camera_frame())
            self.assertEqual(run.call_count, 2)
            self.assertIsNone(capture.virtual_camera_frame())
            self.assertEqual(run.call_count, 2)
        self.assertGreaterEqual(capture.CAMERA_BACKOFF_SECONDS, 5)

    def test_timeout_and_missing_ffmpeg_count_as_busy(self):
        for failure in (capture.subprocess.TimeoutExpired("ffmpeg", 4), FileNotFoundError("ffmpeg")):
            self.state.update(frame=None, received=0.0, next_grab=0.0)
            with patch.object(capture.subprocess, "run", side_effect=failure) as run:
                self.assertIsNone(capture.virtual_camera_frame())
                self.assertIsNone(capture.virtual_camera_frame())
                self.assertEqual(run.call_count, 1)

    def test_output_that_is_not_a_jpeg_is_a_failure(self):
        with patch.object(capture.subprocess, "run", return_value=self.completed(0, b"garbage")):
            self.assertIsNone(capture.virtual_camera_frame())
        self.assertIsNone(self.state["frame"])

    def test_success_after_busy_recovers_and_old_frame_is_not_served_while_busy(self):
        with patch.object(capture.subprocess, "run", side_effect=[self.completed(0, self.JPEG), self.completed(1, b""),
                                                                   self.completed(0, self.JPEG)]) as run:
            self.assertEqual(capture.virtual_camera_frame(), (self.JPEG, 1))
            self.clock.now += 1.1
            self.assertIsNone(capture.virtual_camera_frame())  # busy: the stale frame is dropped, not shown as live
            self.clock.now += 5.1
            self.assertEqual(capture.virtual_camera_frame(), (self.JPEG, 2))
            self.assertEqual(run.call_count, 3)

    def test_wrong_device_never_runs_ffmpeg(self):
        with patch.dict(capture.os.environ, {"MALRUNAR_CALL_GUEST_TOOLS_VIDEO_DEVICE": "/etc/passwd"}), \
                patch.object(capture.subprocess, "run") as run:
            self.assertIsNone(capture.virtual_camera_frame())
            run.assert_not_called()


class CallStatsTests(unittest.TestCase):
    def test_only_local_extension_can_post_and_console_can_read(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), capture.Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def request(method, path, origin=None):
            connection = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            headers = {"Content-Type": "application/json"}
            if origin:
                headers["Origin"] = origin
            connection.request(method, path, body=json.dumps({"page": "test-page-id", "connections": 1}), headers=headers)
            response = connection.getresponse()
            response.read()
            connection.close()
            return response.status
        with patch.object(capture, "rtc_reports", {}), patch.object(capture, "ALLOWED", "192.0.2.11"):
            self.assertEqual(request("POST", "/api/call-stats", "moz-extension://test"), 200)
            self.assertEqual(request("POST", "/api/call-stats", "https://meeting.example"), 403)
            self.assertEqual(request("POST", "/api/audio-processing", "moz-extension://test"), 403)
            self.assertEqual(request("GET", "/api/call-stats"), 403)
            with patch.object(capture, "ALLOWED", "127.0.0.1"):
                self.assertEqual(request("GET", "/api/call-stats"), 200)

    def test_bounded_sanitized_fresh_measurements_and_closed_calls(self):
        with patch.object(capture, "rtc_reports", {}), patch.object(capture.time, "monotonic", return_value=100) as clock:
            capture.update_call_stats({"page": "test-page-one", "connections": 1, "rtt_ms": 34,
                                       "audio_buffer_ms": float("nan"), "url": "private"})
            capture.update_call_stats({"page": "test-page-two", "connections": 2, "rtt_ms": 56})
            result = capture.call_stats()
            self.assertEqual(result["rtt_ms"], 56)
            self.assertEqual(result["connections"], 3)
            self.assertIsNone(result["audio_buffer_ms"])
            self.assertNotIn("private", json.dumps(capture.rtc_reports))
            capture.update_call_stats({"page": "test-page-two", "connections": 0, "rtt_ms": 56})
            self.assertEqual(capture.call_stats()["rtt_ms"], 34)
            clock.return_value = 116
            self.assertIsNone(capture.call_stats()["rtt_ms"])
            self.assertEqual(capture.call_stats()["connections"], 0)
            for i in range(50):
                capture.update_call_stats({"page": f"test-page-{i:04}", "connections": 1})
            self.assertEqual(len(capture.rtc_reports), 32)
            for body in [{"page": "x", "connections": 1}, {"page": "test-page-id", "connections": True}]:
                with self.assertRaises(ValueError):
                    capture.update_call_stats(body)


class FakeRemux:
    def __init__(self):
        self.commands = []

    def __call__(self, command, **_kwargs):
        self.commands.append(command)
        Path(command[-1]).write_bytes(b"MP4:" + command[command.index("-map") + 3].encode() + bytes(range(256)) * 4)
        return type("Result", (), {"returncode": 0, "stderr": b""})()


class CaptureApiTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        patches = [
            patch.object(capture, "ROOT", self.root),
            patch.object(capture, "STATE_FILE", self.root / "state" / "state.json"),
            patch.object(capture, "storage_ready", lambda: True),
            patch.object(capture, "free_bytes", lambda: 100 * 1024**3),
            patch.object(capture, "active", None),
            patch.object(capture, "remux_locks", {}),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.fake = FakeRemux()
        run = patch.object(capture.subprocess, "run", self.fake)
        run.start()
        self.addCleanup(run.stop)

    def make_session(self, state="complete", parts=((PART, 0.0, 17.741),), started="2026-10-04T09:38:22+00:00"):
        sid = uuid.uuid4().hex
        directory = self.root / sid
        directory.mkdir()
        rows = []
        for name, start, end in parts:
            (directory / name).write_bytes(b"MKV" + name.encode() + bytes(range(256)) * 8)
            rows.append(f"{name},{start:.6f},{end:.6f}")
        (directory / "segments-20261004T093822-1.csv").write_text("\n".join(rows) + "\n")
        (directory / "recording.json").write_text(json.dumps({
            "id": sid, "kind": "session", "name": "Call session", "state": state,
            "startedAt": started, "audioTracks": list(capture.TRACKS),
        }))
        return sid, directory

    def mark_active(self, sid, directory):
        alive = threading.Event()
        thread = threading.Thread(target=alive.wait, daemon=True)
        thread.start()
        self.addCleanup(alive.set)
        capture.active = {"metadata": {"id": sid, "state": "recording"}, "directory": directory,
                          "event": threading.Event(), "thread": thread, "process": None}


class UnitTests(CaptureApiTestCase):
    def test_capture_uses_actual_desktop_size_in_command_and_session_metadata(self):
        for width, height in [(1280, 720), (1920, 1080)]:
            with self.subTest(width=width, height=height):
                result = type('Result', (), {'returncode': 0, 'stdout': f'dimensions: {width}x{height} pixels'})()
                with patch.object(capture.subprocess, 'run', return_value=result):
                    desktop = capture.display_capability()
                self.assertTrue(desktop['available'])
                with patch.object(capture, 'capture_capabilities', return_value={'ready': True, 'desktop': desktop}), \
                     patch.object(capture.threading, 'Thread'):
                    recording = capture.start_session('Resolution check')
                self.assertEqual(recording['video'], {'width': width, 'height': height, 'fps': 25})
                command = capture.ffmpeg_command(recording)
                self.assertEqual(command[command.index('-video_size') + 1], f'{width}x{height}')
                capture.active = None

    def test_capture_rejects_missing_or_unencodable_display_geometry(self):
        for text in ['no display dimensions', 'dimensions: 0x720 pixels', 'dimensions: 1281x721 pixels']:
            with self.subTest(text=text):
                result = type('Result', (), {'returncode': 0, 'stdout': text})()
                with patch.object(capture.subprocess, 'run', return_value=result):
                    self.assertFalse(capture.display_capability()['available'])

    def test_parse_range_forms(self):
        self.assertIsNone(capture.parse_range(None, 100))
        self.assertEqual(capture.parse_range("bytes=0-1", 100), (0, 1))
        self.assertEqual(capture.parse_range("bytes=90-", 100), (90, 99))
        self.assertEqual(capture.parse_range("bytes=90-500", 100), (90, 99))
        self.assertEqual(capture.parse_range("bytes=-10", 100), (90, 99))
        self.assertEqual(capture.parse_range("bytes=-500", 100), (0, 99))
        self.assertIsNone(capture.parse_range("bytes=0-1,5-6", 100))
        self.assertIsNone(capture.parse_range("items=0-1", 100))
        self.assertIsNone(capture.parse_range("bytes=5-1", 100))
        with self.assertRaises(capture.RangeNotSatisfiable):
            capture.parse_range("bytes=100-", 100)
        with self.assertRaises(capture.RangeNotSatisfiable):
            capture.parse_range("bytes=-0", 100)

    def test_listing_adds_readable_fields_and_sorts_newest_first(self):
        old, _ = self.make_session(started="2026-10-03T22:23:28+00:00")
        new, _ = self.make_session(parts=((PART, 0, 600), (PART2, 0, 12.5)))
        listing = capture.list_recordings()
        self.assertEqual([item["id"] for item in listing], [new, old])
        item = listing[0]
        self.assertEqual(item["files"], [PART, PART2])
        self.assertEqual(item["durationSeconds"], 612.5)
        self.assertEqual([part["index"] for part in item["parts"]], [0, 1])
        self.assertEqual(item["totalBytes"], sum(part["sizeBytes"] for part in item["parts"]))
        self.assertEqual(item["parts"][1]["play"]["remote"],
                         f"/api/recordings/{new}/play?file={PART2}&track=remote")
        self.assertEqual(item["download"][0], f"/api/recordings/{new}/download?file={PART}")
        self.assertFalse(item["active"])

    def test_unfinalized_segment_is_not_listed_or_served(self):
        sid, directory = self.make_session()
        (directory / PART2).write_bytes(b"still being written")
        self.assertEqual(capture.list_recordings()[0]["files"], [PART])
        with self.assertRaises(FileNotFoundError):
            capture.playback_file(sid, PART2, "mix")

    def test_remux_is_stream_copy_per_track_and_cached(self):
        sid, directory = self.make_session()
        first = capture.playback_file(sid, PART, "remote")
        again = capture.playback_file(sid, PART, "remote")
        self.assertEqual(first, again)
        self.assertEqual(first, directory / "playback" / f"{Path(PART).stem}.remote.mp4")
        self.assertEqual(len(self.fake.commands), 1)
        command = self.fake.commands[0]
        self.assertEqual(command[command.index("-c") + 1], "copy")
        self.assertIn("0:a:1", command)
        self.assertIn("+faststart", command)
        self.assertNotIn("libx264", command)
        capture.playback_file(sid, PART, "local_program")
        self.assertIn("0:a:2", self.fake.commands[1])
        self.assertEqual(sorted(p.name for p in (directory / "playback").iterdir()),
                         sorted([f"{Path(PART).stem}.remote.mp4", f"{Path(PART).stem}.local_program.mp4"]))

    def test_failed_remux_leaves_no_cache(self):
        sid, directory = self.make_session()
        failing = lambda command, **_: type("Result", (), {"returncode": 1, "stderr": b"boom"})()
        with patch.object(capture.subprocess, "run", failing):
            with self.assertRaises(capture.RemuxError):
                capture.playback_file(sid, PART, "mix")
        self.assertEqual(list((directory / "playback").iterdir()), [])

    def test_remux_refused_at_free_space_floor(self):
        sid, _ = self.make_session()
        with patch.object(capture, "free_bytes", lambda: capture.MIN_FREE):
            with self.assertRaises(capture.InsufficientSpaceError):
                capture.playback_file(sid, PART, "mix")

    def test_delete_refuses_active_session_and_removes_others(self):
        active_id, active_dir = self.make_session(state="recording")
        self.mark_active(active_id, active_dir)
        with self.assertRaises(capture.ActiveSessionError):
            capture.delete_recording(active_id)
        self.assertTrue(active_dir.is_dir())
        done_id, done_dir = self.make_session()
        capture.playback_file(done_id, PART, "mix")
        result = capture.delete_recording(done_id)
        self.assertEqual(result["deleted"], done_id)
        self.assertGreater(result["freedBytes"], 0)
        self.assertFalse(done_dir.exists())
        self.assertEqual([item["id"] for item in capture.list_recordings()], [active_id])

    def test_delete_refuses_recording_state_without_thread(self):
        sid, directory = self.make_session(state="stopping")
        with self.assertRaises(capture.ActiveSessionError):
            capture.delete_recording(sid)
        self.assertTrue(directory.is_dir())

    def test_delete_of_last_completed_session_resets_recorder(self):
        sid, directory = self.make_session()
        capture.active = {"metadata": {"id": sid, "state": "complete"}, "directory": directory,
                          "event": threading.Event(), "thread": None, "process": None}
        capture.delete_recording(sid)
        self.assertIsNone(capture.active)


class HttpTests(CaptureApiTestCase):
    def setUp(self):
        super().setUp()
        allowed = patch.object(capture, "ALLOWED", "127.0.0.1")
        allowed.start()
        self.addCleanup(allowed.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), capture.Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        capture.Handler.log_message = lambda *args: None

    def request(self, method, path, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response, body

    def test_play_range_returns_206_with_exact_bytes(self):
        sid, _ = self.make_session()
        path = f"/api/recordings/{sid}/play?file={PART}&track=mix"
        full, body = self.request("GET", path)
        self.assertEqual(full.status, 200)
        self.assertEqual(full.getheader("Content-Type"), "video/mp4")
        self.assertEqual(full.getheader("Accept-Ranges"), "bytes")
        partial, chunk = self.request("GET", path, {"Range": "bytes=2-9"})
        self.assertEqual(partial.status, 206)
        self.assertEqual(partial.getheader("Content-Range"), f"bytes 2-9/{len(body)}")
        self.assertEqual(chunk, body[2:10])
        tail, chunk = self.request("GET", path, {"Range": "bytes=-4"})
        self.assertEqual((tail.status, chunk), (206, body[-4:]))
        bad, _ = self.request("GET", path, {"Range": f"bytes={len(body)}-"})
        self.assertEqual(bad.status, 416)
        self.assertEqual(bad.getheader("Content-Range"), f"bytes */{len(body)}")
        stale, chunk = self.request("GET", path, {"Range": "bytes=0-1", "If-Range": "Wed, 01 Jan 2020 00:00:00 GMT"})
        self.assertEqual((stale.status, chunk), (200, body))
        head, empty = self.request("HEAD", path)
        self.assertEqual((head.status, empty, head.getheader("Content-Length")), (200, b"", str(len(body))))
        self.assertEqual(len(self.fake.commands), 1)

    def test_download_supports_range_and_stays_attachment(self):
        sid, directory = self.make_session()
        original = (directory / PART).read_bytes()
        response, body = self.request("GET", f"/api/recordings/{sid}/download?file={PART}")
        self.assertEqual((response.status, body), (200, original))
        self.assertIn("attachment", response.getheader("Content-Disposition"))
        response, body = self.request("GET", f"/api/recordings/{sid}/download?file={PART}", {"Range": "bytes=0-2"})
        self.assertEqual((response.status, body), (206, b"MKV"))

    def test_invalid_ids_files_and_tracks_are_rejected(self):
        sid, directory = self.make_session()
        (self.root / "secret.mkv").write_bytes(b"outside")
        (directory / "notes.txt").write_text("not media")
        cases = [
            (f"/api/recordings/{sid.upper()}/play?file={PART}", 400),
            (f"/api/recordings/..%2F{sid}/play?file={PART}", 400),
            (f"/api/recordings/{sid}/play?file=../secret.mkv", 400),
            (f"/api/recordings/{sid}/play?file=..%2Fsecret.mkv", 400),
            (f"/api/recordings/{sid}/play?file=%2Fetc%2Fpasswd", 400),
            (f"/api/recordings/{sid}/download?file=notes.txt", 400),
            (f"/api/recordings/{sid}/play?file={PART}&track=video", 400),
            (f"/api/recordings/{sid}/play?file={PART}&track=mix&track=remote", 400),
            (f"/api/recordings/{sid}/play", 400),
            (f"/api/recordings/{sid}/play?file=part-unknown.mkv", 404),
            (f"/api/recordings/{uuid.uuid4().hex}/download?file={PART}", 404),
        ]
        for path, status in cases:
            with self.subTest(path=path):
                response, _ = self.request("GET", path)
                self.assertEqual(response.status, status)
        self.assertEqual(self.fake.commands, [])

    def test_delete_endpoint(self):
        active_id, active_dir = self.make_session(state="recording")
        self.mark_active(active_id, active_dir)
        response, body = self.request("DELETE", f"/api/recordings/{active_id}")
        self.assertEqual(response.status, 409)
        self.assertIn("active", json.loads(body)["error"])
        for path, status in ((f"/api/recordings/{active_id[:-1]}", 400), ("/api/recordings/..", 400),
                             (f"/api/recordings/{uuid.uuid4().hex}", 404), ("/api/status", 404)):
            with self.subTest(path=path):
                self.assertEqual(self.request("DELETE", path)[0].status, status)
        done_id, done_dir = self.make_session()
        response, body = self.request("DELETE", f"/api/recordings/{done_id}")
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(body)["deleted"], done_id)
        self.assertFalse(done_dir.exists())
        self.assertTrue(active_dir.exists())


class LevelMeterTests(unittest.TestCase):
    def test_chunk_peak_db(self):
        self.assertEqual(capture.chunk_peak_db(b""), -100.0)
        self.assertEqual(capture.chunk_peak_db(array("h", [0, 0]).tobytes()), -100.0)
        self.assertEqual(capture.chunk_peak_db(array("h", [0, -16384, 100]).tobytes()), -6.0)
        self.assertEqual(capture.chunk_peak_db(array("h", [32767]).tobytes() + b"\x01"), -0.0)


class MonitorTests(unittest.TestCase):
    def run_with(self, enabled, existing):
        calls = []
        modules = list(existing)

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            class R: returncode = 0; stderr = ""; stdout = ""
            if cmd[:4] == ["pactl", "list", "short", "modules"]:
                R.stdout = "".join(f"{m}\tmodule-loopback\tsource=obs_virtual_mic sink=xrdp-sink latency_msec=60\n" for m in modules)
                R.stdout += "7\tmodule-loopback\tsource=call_out.monitor sink=xrdp-sink latency_msec=80\n"
            elif cmd[1] == "load-module":
                modules.append("99")
            elif cmd[1] == "unload-module":
                modules.remove(cmd[2])
            return R()

        with patch.object(capture.subprocess, "run", side_effect=fake_run):
            result = capture.set_monitor(enabled)
        return result, calls

    def test_enable_loads_one_loopback_and_is_idempotent(self):
        result, calls = self.run_with(True, [])
        self.assertTrue(result["enabled"])
        self.assertEqual(sum(1 for c in calls if c[1] == "load-module"), 1)
        result, calls = self.run_with(True, ["42"])
        self.assertFalse(any(c[1] == "load-module" for c in calls))

    def test_disable_unloads_only_the_monitor_never_the_call_output_route(self):
        result, calls = self.run_with(False, ["42", "43"])
        self.assertFalse(result["enabled"])
        self.assertEqual([c[2] for c in calls if c[1] == "unload-module"], ["42", "43"])


class AudioStreamTests(unittest.TestCase):
    def test_sources_map_to_program_mic_and_call_output(self):
        self.assertIn("obs_virtual_mic", capture.audio_stream_command("me"))
        self.assertIn("call_out.monitor", capture.audio_stream_command("them"))
        with self.assertRaises(KeyError):
            capture.audio_stream_command("xrdp-sink.monitor")


class AudioProcessingHttpTests(HttpTests):
    def post(self, body):
        connection = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        data = json.dumps(body).encode()
        connection.request("POST", "/api/audio-processing", body=data,
                           headers={"Content-Type": "application/json", "Content-Length": str(len(data))})
        response = connection.getresponse()
        payload = json.loads(response.read() or b"{}")
        connection.close()
        return response.status, payload

    def test_set_and_read_with_cors_for_the_extension(self):
        self.addCleanup(capture.audio_processing.update, effective="app", updated=None)
        self.assertEqual(self.post({"effective": "off"})[0], 200)
        response, body = self.request("GET", "/api/audio-processing")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Access-Control-Allow-Origin"), "*")
        self.assertEqual(json.loads(body)["effective"], "off")

    def test_unknown_value_is_rejected(self):
        status, _ = self.post({"effective": "maybe"})
        self.assertEqual(status, 400)
        self.assertEqual(capture.audio_processing["effective"], "app")


class BrowserProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patch = patch.object(capture, "BROWSER_STATE", self.tmp)
        self.patch.start()
        self.practice = patch.object(capture, "PRACTICE_DIR", self.tmp / "Practice")
        self.practice.start()

    def tearDown(self):
        self.practice.stop()
        self.patch.stop()
        shutil.rmtree(self.tmp)

    def test_switch_records_profile_and_stops_the_running_firefox(self):
        self.assertEqual(capture.browser_profile()["profile"], "owner")
        (self.tmp / "firefox.pid").write_text("4242\n")
        killed = []
        with patch.object(capture.os, "kill", side_effect=lambda pid, sig: killed.append((pid, sig))), \
                patch.object(capture, "active_session_id", return_value=None):
            self.assertTrue(capture.browser_profile()["running"])
            result = capture.set_browser_profile("guest")
            self.assertEqual(capture.set_browser_profile("guest")["changed"], False)
        self.assertEqual((result["profile"], result["changed"]), ("guest", True))
        self.assertEqual((self.tmp / "browser-profile").read_text(), "guest\n")
        self.assertIn((4242, capture.signal.SIGTERM), killed)

    def test_switch_is_refused_during_a_call_session_and_for_bad_names(self):
        with patch.object(capture, "active_session_id", return_value="abc"):
            with self.assertRaises(capture.ActiveSessionError):
                capture.set_browser_profile("guest")
        for bad in ("", "Guest", "../x", "a" * 33, None):
            with self.assertRaises(ValueError):
                capture.set_browser_profile(bad)
        self.assertFalse((self.tmp / "browser-profile").exists())


class PracticeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dir = self.tmp / "Practice"
        self.dir.mkdir()
        self.bookmarks = self.tmp / "gtk-3.0" / "bookmarks"
        for item in (patch.object(capture, "PRACTICE_DIR", self.dir),
                     patch.object(capture, "GTK_BOOKMARKS", self.bookmarks),
                     patch.object(capture, "BROWSER_STATE", self.tmp / "state")):
            item.start()
            self.addCleanup(item.stop)


class PracticeFilesTests(PracticeTestCase):
    def test_write_replaces_contents_records_owner_and_lists(self):
        (self.dir / "old-kit.md").write_text("A guest's old kit")
        (self.dir / "sub").mkdir()
        (self.dir / "sub" / "keep.txt").write_text("not touched")
        (self.tmp / "outside.txt").write_text("outside")
        (self.dir / "link").symlink_to(self.tmp / "outside.txt")
        kit = "# Kit\nHej på dig\n"
        result = capture.write_practice("owner", [
            {"name": "conversation-kit.md", "content": kit},
            {"name": "SKILL.md", "content": ""},
        ])
        self.assertEqual(result, {"ok": True, "dir": str(self.dir), "files": ["conversation-kit.md", "SKILL.md"],
                                  "user": "owner"})
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()),
                         [".owner", "SKILL.md", "conversation-kit.md", "sub"])
        self.assertEqual((self.dir / "sub" / "keep.txt").read_text(), "not touched")
        self.assertEqual((self.tmp / "outside.txt").read_text(), "outside")
        self.assertEqual((self.dir / ".owner").read_text(), "owner\n")
        self.assertEqual((self.dir / "conversation-kit.md").read_text(encoding="utf-8"), kit)
        self.assertEqual((self.dir / "conversation-kit.md").stat().st_mode & 0o777, 0o644)
        listing = capture.practice_files()
        self.assertEqual(listing["user"], "owner")
        self.assertEqual(listing["files"], [{"name": "SKILL.md", "bytes": 0},
                                            {"name": "conversation-kit.md", "bytes": len(kit.encode())}])

    def test_empty_list_empties_the_folder(self):
        capture.write_practice("guest", [{"name": "a.md", "content": "x"}])
        capture.write_practice("owner", [])
        self.assertEqual(capture.practice_files()["files"], [])
        self.assertEqual(capture.practice_files()["user"], "owner")

    def test_owner_unknown_without_or_with_bad_owner_file(self):
        self.assertIsNone(capture.practice_files()["user"])
        (self.dir / ".owner").write_text("../root\n")
        self.assertIsNone(capture.practice_files()["user"])

    def test_bad_names_users_and_files_are_rejected_and_nothing_is_written(self):
        (self.dir / "existing.md").write_text("kept")
        bad_names = ["", ".hidden", ".owner", "..", "../escape.md", "a/b.md", "/etc/passwd", "a b.md",
                     "x" * 81, "kit.md\n", "ø.md", None, 7]
        for name in bad_names:
            with self.subTest(name=name), self.assertRaises(ValueError):
                capture.write_practice("owner", [{"name": name, "content": "x"}])
        for user in ("", "Owner", "../x", "a" * 33, None):
            with self.subTest(user=user), self.assertRaises(ValueError):
                capture.write_practice(user, [])
        for files in (None, "a.md", [{"name": "a.md"}], ["a.md"],
                      [{"name": "a.md", "content": "a"}, {"name": "a.md", "content": "b"}],
                      [{"name": "a.md", "content": "nul\x00"}],
                      [{"name": "a.md", "content": "\ud800"}],
                      [{"name": f"f{i}.md", "content": ""} for i in range(capture.PRACTICE_MAX_FILES + 1)]):
            with self.subTest(files=str(files)[:60]), self.assertRaises(ValueError):
                capture.write_practice("owner", files)
        self.assertFalse((self.tmp / "escape.md").exists())
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["existing.md"])

    def test_total_size_limit(self):
        half = "x" * (capture.PRACTICE_MAX_BYTES // 2)
        capture.write_practice("owner", [{"name": "a.md", "content": half}, {"name": "b.md", "content": half}])
        with self.assertRaises(capture.PracticeTooLarge):
            capture.write_practice("owner", [{"name": "a.md", "content": half},
                                             {"name": "b.md", "content": half + "ø"}])
        self.assertEqual(len(capture.practice_files()["files"]), 2)

    def test_bookmark_is_added_once_and_keeps_other_lines(self):
        self.bookmarks.parent.mkdir()
        self.bookmarks.write_text("file:///home/owner/Downloads Downloads")
        capture.write_practice("owner", [])
        capture.write_practice("owner", [])
        self.assertEqual(self.bookmarks.read_text().splitlines(),
                         ["file:///home/owner/Downloads Downloads", f"{self.dir.as_uri()} Practice"])

    def test_profile_switch_to_another_user_empties_practice(self):
        capture.write_practice("owner", [{"name": "kit.md", "content": "The owner's kit"}])
        with patch.object(capture, "active_session_id", return_value=None):
            self.assertFalse(capture.set_browser_profile("owner")["changed"])
            self.assertTrue((self.dir / "kit.md").exists())
            self.assertTrue(capture.set_browser_profile("guest")["changed"])
        self.assertEqual(list(self.dir.iterdir()), [])


class OpenUrlTests(PracticeTestCase):
    def test_web_urls_are_queued_atomically(self):
        self.assertEqual(capture.queue_open_url("https://chatgpt.com/"), {"ok": True, "queued": "https://chatgpt.com/"})
        self.assertEqual((self.tmp / "state" / "open-url").read_text(), "https://chatgpt.com/\n")
        self.assertEqual(capture.queue_open_url("https://chat.openai.com")["queued"], "https://chat.openai.com/")
        self.assertEqual(capture.queue_open_url("https://chatgpt.com/g/g-abc?model=gpt-5")["queued"],
                         "https://chatgpt.com/g/g-abc?model=gpt-5")
        self.assertEqual([p.name for p in (self.tmp / "state").iterdir()], ["open-url"])
        for url in ("https://meet.google.com/abc-defg-hij", "https://teams.microsoft.com/l/meetup-join/a?x=1&y=2",
                    "http://192.0.2.6:8090/", "https://example.org/a#b", "http://[::1]:8080/"):
            self.assertEqual(capture.queue_open_url(url)["queued"], url)
        self.assertEqual(capture.queue_open_url("https://EXAMPLE.org?test=1")["queued"], "https://EXAMPLE.org/?test=1")

    def test_other_urls_are_rejected(self):
        for url in ("https:///missing-host", "https://", "//example.org/", "https://user@example.invalid/",
                    "https://example.org:invalid/", "https://example.org:65536/", "https://[::1/",
                    "https://chatgpt.com\\@evil.com/", "https://chatgpt.com/ x",
                    "https://chatgpt.com/\n--new-instance", "javascript:alert(1)", "file:///etc/passwd",
                    "about:config", "data:text/html,test", "--new-instance", "https://example.org/\x00",
                    "https://chatgpt.com/" + "a" * 2048, "", None, ["https://chatgpt.com/"]):
            with self.subTest(url=url), self.assertRaises(ValueError):
                capture.queue_open_url(url)
        self.assertFalse((self.tmp / "state" / "open-url").exists())

    def test_profile_switch_discards_the_previous_users_pending_url(self):
        capture.queue_open_url("https://example.org/private-meeting")
        with patch.object(capture, "active_session_id", return_value=None):
            capture.set_browser_profile("guest")
        self.assertFalse((self.tmp / "state" / "open-url").exists())


class PracticeHttpTests(HttpTests):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "Practice").mkdir()
        for item in (patch.object(capture, "PRACTICE_DIR", self.tmp / "Practice"),
                     patch.object(capture, "GTK_BOOKMARKS", self.tmp / "bookmarks"),
                     patch.object(capture, "BROWSER_STATE", self.tmp / "state")):
            item.start()
            self.addCleanup(item.stop)

    def post(self, path, body):
        connection = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        connection.request("POST", path, body=data,
                           headers={"Content-Type": "application/json", "Content-Length": str(len(data))})
        response = connection.getresponse()
        payload = json.loads(response.read() or b"{}")
        connection.close()
        return response.status, payload

    def test_practice_round_trip_and_errors(self):
        kit = "# Kit\n" + "æøå " * 2000  # Larger than the 4 KiB limit of the other POST endpoints.
        status, body = self.post("/api/practice-files",
                                 {"user": "owner", "files": [{"name": "conversation-kit.md", "content": kit}]})
        self.assertEqual((status, body["files"], body["user"]), (200, ["conversation-kit.md"], "owner"))
        response, raw = self.request("GET", "/api/practice-files")
        self.assertEqual(json.loads(raw), {"dir": str(self.tmp / "Practice"), "user": "owner",
                                           "files": [{"name": "conversation-kit.md", "bytes": len(kit.encode())}]})
        bad = {"user": "owner", "files": [{"name": "../x", "content": ""}]}
        self.assertEqual(self.post("/api/practice-files", bad)[0], 400)
        big = {"user": "owner", "files": [{"name": "a.md", "content": "x" * (capture.PRACTICE_MAX_BYTES + 1)}]}
        self.assertEqual(self.post("/api/practice-files", big)[0], 413)
        self.assertEqual(self.post("/api/monitor", {"enabled": "x" * 5000})[0], 413)

    def test_practice_file_bodies_are_served(self):
        kit = "# Kit\nHej på dig\n"
        starter = "Use the attached kit.\n"
        self.post("/api/practice-files", {"user": "owner", "files": [
            {"name": "conversation-kit.md", "content": kit}, {"name": "starter-message.txt", "content": starter}]})
        response, body = self.request("GET", "/api/practice-files/conversation-kit.md")
        self.assertEqual((response.status, response.getheader("Content-Type")),
                         (200, "text/markdown; charset=utf-8"))
        self.assertEqual(body.decode("utf-8"), kit)
        response, body = self.request("GET", "/api/practice-files/starter-message.txt")
        self.assertEqual((response.status, response.getheader("Content-Type"), body.decode()),
                         (200, "text/plain; charset=utf-8", starter))

    def test_only_firefox_add_ons_may_read_the_kit_cross_origin(self):
        self.post("/api/practice-files", {"user": "owner", "files": [{"name": "conversation-kit.md", "content": "kit"}]})
        for path in ("/api/practice-files", "/api/practice-files/conversation-kit.md"):
            response, _ = self.request("GET", path, {"Origin": "moz-extension://abc-123"})
            self.assertEqual(response.getheader("Access-Control-Allow-Origin"), "moz-extension://abc-123")
            for origin in ("https://chatgpt.com", "https://evil.example", None):
                response, _ = self.request("GET", path, {"Origin": origin} if origin else {})
                self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))

    def test_practice_file_rejects_anything_but_a_plain_file_in_the_folder(self):
        practice = self.tmp / "Practice"
        (practice / ".owner").write_text("owner\n")
        (practice / "sub").mkdir()
        (practice / "sub" / "x.md").write_text("nested")
        (self.tmp / "secret.txt").write_text("outside")
        (practice / "link.md").symlink_to(self.tmp / "secret.txt")
        os.mkfifo(practice / "pipe.md")
        for path in ("/api/practice-files/.owner", "/api/practice-files/sub", "/api/practice-files/sub/x.md",
                     "/api/practice-files/link.md", "/api/practice-files/pipe.md", "/api/practice-files/missing.md",
                     "/api/practice-files/..%2Fsecret.txt", "/api/practice-files/%2E%2E", "/api/practice-files/",
                     "/api/practice-files/a%20b.md", "/api/practice-filesx"):
            with self.subTest(path=path):
                response, body = self.request("GET", path)
                self.assertEqual(response.status, 404)
                self.assertNotIn(b"outside", body)

    def test_practice_reads_are_open_to_the_vm_itself_but_writes_and_the_rest_are_not(self):
        # The test client is 127.0.0.1; make the allowed console some other address.
        with patch.object(capture, "ALLOWED", "192.0.2.10"):
            (self.tmp / "Practice" / "kit.md").write_text("kit")
            self.assertEqual(self.request("GET", "/api/practice-files")[0].status, 200)
            response, body = self.request("GET", "/api/practice-files/kit.md")
            self.assertEqual((response.status, body), (200, b"kit"))
            self.assertEqual(self.post("/api/practice-files", {"user": "owner", "files": []})[0], 403)
            self.assertEqual(self.post("/api/open-url", {"url": "https://chatgpt.com/"})[0], 403)
            self.assertEqual(self.request("GET", "/api/status")[0].status, 403)
            self.assertEqual(self.request("GET", "/api/browser-profile")[0].status, 403)
        self.assertTrue((self.tmp / "Practice" / "kit.md").exists())

    def test_open_url_endpoint(self):
        self.assertEqual(self.post("/api/open-url", {"url": "https://chatgpt.com/#call-console-practice"}),
                         (200, {"ok": True, "queued": "https://chatgpt.com/#call-console-practice"}))
        self.assertEqual((self.tmp / "state" / "open-url").read_text(), "https://chatgpt.com/#call-console-practice\n")
        self.assertEqual(self.post("/api/open-url", {"url": "https://chatgpt.com/"}),
                         (200, {"ok": True, "queued": "https://chatgpt.com/"}))
        self.assertEqual(self.post("/api/open-url", {"url": "https://meet.google.com/abc-defg-hij"}),
                         (200, {"ok": True, "queued": "https://meet.google.com/abc-defg-hij"}))
        status, body = self.post("/api/open-url", {"url": "file:///etc/passwd"})
        self.assertEqual(status, 400)
        self.assertIn("web address", body["error"])


if __name__ == "__main__":
    unittest.main()
