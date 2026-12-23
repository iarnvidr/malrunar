import asyncio
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import stat
import struct
import tempfile
import unittest
from unittest import mock

from aiohttp.test_utils import AioHTTPTestCase

ROOT = Path(__file__).resolve().parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


server = load("teams_call_server", "server.py")
native = load("teams_call_native", "native-host.py")
CHAT = "19:fixture_a_fixture_b@unq.gbl.spaces"


def snapshot(state="incoming", **values):
    return {"state": state, "sessionId": "fixture:1", "revision": 1, "observedAt": 100,
            "context": {"chatId": CHAT, "url": "https://teams.cloud.microsoft/v2/", "title": "Fixture chat"},
            "title": "Fixture meeting", "caller": "Fixture caller", "muted": True, "cameraOn": False,
            "capabilities": {action: True for action in server.ACTIONS},
            "capture": {"allowed": True, "activeTeamsTab": True, "windowTitleToken": "TEAMSCALL_" + "a" * 32},
            **values}


def exchange(snapshots=None, results=None, instance="fixture-browser"):
    return {"type": "exchange", "instanceId": instance, "requestId": 1,
            "snapshots": snapshots or [], "results": results or []}


class BrokerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 100
        self.broker = server.Bridge(clock=lambda: self.now, monotonic=lambda: self.now, action_timeout=0.15)

    def action(self, action="answer-audio", **extra):
        state = self.broker.current()
        return {"action": action, "sessionId": state["sessionId"], "revision": state["revision"], **extra}

    async def test_default_unavailable_and_empty_browser_allows_only_open(self):
        state = self.broker.current()
        self.assertFalse(state["available"])
        self.assertFalse(any(state["capabilities"].values()))
        self.broker.exchange(exchange())
        state = self.broker.current()
        self.assertTrue(state["available"])
        self.assertTrue(state["capabilities"]["open-meeting"])
        self.assertFalse(state["capabilities"]["join"])

    async def test_incoming_and_capture_expire_on_missing_browser(self):
        self.broker.exchange(exchange([snapshot()]))
        state = self.broker.current()
        self.assertEqual(state["state"], "incoming")
        self.assertTrue(state["capture"]["allowed"])
        self.assertFalse(state["capabilities"]["open-meeting"])
        self.now += 6
        self.assertFalse(self.broker.current()["available"])
        self.assertFalse(self.broker.current()["capture"]["allowed"])

    async def test_heartbeat_does_not_refresh_old_page_observation(self):
        self.broker.exchange(exchange([snapshot()]))
        self.now += 4
        self.broker.exchange(exchange([snapshot()]))
        self.assertTrue(self.broker.current()["available"])
        self.assertEqual(self.broker.current()["state"], "unavailable")
        self.assertFalse(self.broker.current()["capture"]["allowed"])

    async def test_unapproved_urls_future_time_and_malformed_ids_are_discarded(self):
        for value in [snapshot(observedAt=102), snapshot(sessionId="x" * 161), snapshot(revision=True),
                      snapshot(context={"url": "https://evil.invalid/", "chatId": CHAT})]:
            self.broker.exchange(exchange([value]))
            self.assertEqual(self.broker.current()["sessions"], [])

    async def test_capture_requires_valid_marker_and_live_allowed_tab(self):
        for value in [snapshot(state="idle"), snapshot(capture={"allowed": True, "activeTeamsTab": True, "windowTitleToken": ".*"}),
                      snapshot(capture={"allowed": True, "activeTeamsTab": False, "windowTitleToken": "TEAMSCALL_" + "a" * 32})]:
            self.broker.exchange(exchange([value]))
            self.assertFalse(self.broker.current()["capture"]["allowed"])

    async def test_multiple_live_tabs_fail_closed_not_first_wins(self):
        self.broker.exchange(exchange([snapshot(), snapshot(sessionId="another:1", caller="Another caller")]))
        state = self.broker.current()
        self.assertTrue(state["ambiguous"])
        self.assertFalse(any(state["capabilities"].values()))
        self.assertFalse(state["capture"]["allowed"])

    async def test_outgoing_stale_revision_wrong_chat_and_extra_fields_rejected(self):
        self.broker.exchange(exchange([snapshot(state="idle")]))
        for body, code in [(self.action("call-audio", chatId="19:other@thread.v2"), "wrong-chat"),
                           (self.action("call-audio", chatId="somebody@example.invalid"), "invalid-target"),
                           (self.action("call-audio", chatId=CHAT) | {"revision": 0}, "stale-session"),
                           (self.action("call-audio", chatId=CHAT, arbitrary=True), "invalid-action")]:
            with self.assertRaises(server.ActionError) as caught:
                await self.broker.action(body)
            self.assertEqual(caught.exception.code, code)

    async def test_success_requires_matching_browser_ack_not_queueing(self):
        self.broker.exchange(exchange([snapshot()]))
        task = asyncio.create_task(self.broker.action(self.action()))
        await asyncio.sleep(0)
        reply = self.broker.exchange(exchange([snapshot()]))
        self.assertFalse(task.done())
        command = reply["commands"][0]
        self.assertEqual(command["sessionId"], "fixture:1")
        self.assertEqual(command["action"], "answer-audio")
        self.assertEqual(self.broker.exchange(exchange([snapshot()]))["commands"], [])
        self.broker.exchange(exchange([snapshot()], [{"id": command["id"], "ok": True, "status": "executed"}]))
        result = await task
        self.assertEqual(result["status"], "executed")
        self.assertEqual(result["state"]["state"], "incoming")  # clicking is not proof of connection
        with self.assertRaises(server.ActionError) as caught:
            await self.broker.action(self.action())
        self.assertEqual(caught.exception.code, "snapshot-consumed")

    async def test_reopening_meeting_after_returning_to_same_idle_revision(self):
        url = "https://teams.microsoft.com/meet/123456"
        for now in (100, 105):
            self.now = now
            idle = snapshot(state="idle", observedAt=now)
            self.broker.exchange(exchange([idle]))
            task = asyncio.create_task(self.broker.action(self.action("open-meeting", url=url)))
            await asyncio.sleep(0)
            command = self.broker.exchange(exchange([idle]))["commands"][0]
            self.broker.exchange(exchange([idle], [{"id": command["id"], "ok": True, "status": "opened"}]))
            self.assertEqual((await task)["status"], "opened")
            with self.assertRaises(server.ActionError) as caught:
                await self.broker.action(self.action("open-meeting", url=url))
            self.assertEqual(caught.exception.code, "action-in-progress")

    async def test_failed_browser_click_is_not_success(self):
        self.broker.exchange(exchange([snapshot()]))
        task = asyncio.create_task(self.broker.action(self.action()))
        await asyncio.sleep(0)
        command = self.broker.exchange(exchange([snapshot()]))["commands"][0]
        self.broker.exchange(exchange([snapshot()], [{"id": command["id"], "ok": False, "error": "stale-session"}]))
        with self.assertRaises(server.ActionError) as caught:
            await task
        self.assertEqual(caught.exception.code, "stale-session")

    async def test_timeout_removes_command_and_late_result_does_not_replay(self):
        self.broker.exchange(exchange([snapshot()]))
        with self.assertRaises(server.ActionError) as caught:
            await self.broker.action(self.action())
        self.assertEqual(caught.exception.code, "action-timeout")
        self.assertEqual(self.broker.pending, {})
        self.assertEqual(self.broker.exchange(exchange([snapshot()]))["commands"], [])
        with self.assertRaises(server.ActionError) as caught:
            await self.broker.action(self.action())
        self.assertEqual(caught.exception.code, "snapshot-consumed")

    async def test_new_observation_allows_new_control_after_consumed_snapshot(self):
        self.broker.exchange(exchange([snapshot()]))
        self.broker.consumed[("fixture:1", 1)] = 100
        self.broker.exchange(exchange([snapshot(state="connected", revision=2)]))
        task = asyncio.create_task(self.broker.action(self.action("hang-up")))
        await asyncio.sleep(0)
        command = self.broker.exchange(exchange([snapshot(state="connected", revision=2)]))["commands"][0]
        self.broker.exchange(exchange([snapshot(state="connected", revision=2)], [{"id": command["id"], "ok": True, "status": "executed"}]))
        self.assertTrue((await task)["ok"])

    async def test_focus_does_not_consume_state_and_browser_restart_clears_guard(self):
        self.broker.exchange(exchange([snapshot()]))
        for _ in range(2):
            task = asyncio.create_task(self.broker.action(self.action("focus")))
            await asyncio.sleep(0)
            command = self.broker.exchange(exchange([snapshot()]))["commands"][0]
            self.broker.exchange(exchange([snapshot()], [{"id": command["id"], "ok": True, "status": "executed"}]))
            self.assertTrue((await task)["ok"])
        self.assertEqual(self.broker.consumed, {})
        self.broker.consumed[("fixture:1", 1)] = 100
        self.broker.exchange(exchange([snapshot()], instance="new-browser"))
        self.assertEqual(self.broker.consumed, {})

    async def test_restart_invalidates_pending_command(self):
        self.broker.exchange(exchange([snapshot()]))
        task = asyncio.create_task(self.broker.action(self.action()))
        await asyncio.sleep(0)
        self.broker.exchange(exchange([snapshot()], instance="different-browser"))
        with self.assertRaises(server.ActionError) as caught:
            await task
        self.assertEqual(caught.exception.code, "browser-restarted")

    async def test_concurrent_mutations_are_not_both_executed(self):
        self.broker.exchange(exchange([snapshot()]))
        task = asyncio.create_task(self.broker.action(self.action()))
        await asyncio.sleep(0)
        with self.assertRaises(server.ActionError) as caught:
            await self.broker.action(self.action("decline"))
        self.assertEqual(caught.exception.code, "action-in-progress")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_safe_url_examples_and_host_confusion(self):
        for value in ["https://teams.microsoft.com/l/meetup-join/19%3ameeting_fixture/0?context=fixture", "https://teams.cloud.microsoft/meet/123?p=fixture"]:
            self.assertTrue(server.safe_url(value, meeting=True))
        for value in ["https://teams.microsoft.com.evil.invalid/meet/123", "https://user:@teams.microsoft.com/meet/123",
                      "https://teams.microsoft.com:444/meet/123", "https://teams.microsoft.com/meet/123\n", "file:///meet/123"]:
            self.assertFalse(server.safe_url(value, meeting=True))


class HTTPTests(AioHTTPTestCase):
    async def get_application(self):
        self.bridge = server.Bridge(clock=lambda: 100, monotonic=lambda: 100, action_timeout=0.05)
        return server.create_app(self.bridge)

    async def test_health_and_state_do_not_imply_browser_connected(self):
        response = await self.client.get("/health")
        self.assertEqual(await response.json(), {"ok": True, "browserConnected": False})
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_native_exchange_and_owner_action_schema(self):
        response = await self.client.post("/extension/exchange", json=exchange([snapshot()]))
        self.assertEqual(response.status, 200)
        response = await self.client.get("/state")
        self.assertEqual((await response.json())["state"], "incoming")
        response = await self.client.post("/actions", json={"action": "answer-audio", "sessionId": "old", "revision": 1})
        self.assertEqual(response.status, 409)
        self.assertEqual((await response.json())["code"], "stale-session")

    async def test_direct_web_origin_requests_and_bad_json_are_rejected(self):
        response = await self.client.get("/state", headers={"Origin": "https://example.invalid"})
        self.assertEqual(response.status, 403)
        response = await self.client.post("/actions", data="{", headers={"Content-Type": "application/json"})
        self.assertEqual(response.status, 400)


class NativeTests(unittest.TestCase):
    def test_video_is_written_as_a_single_private_session_bound_frame(self):
        import base64
        import hashlib
        jpeg = b"\xff\xd8fixture\xff\xd9"
        packet = {"type": "video-frame", "sessionId": "call:1", "jpeg": base64.b64encode(jpeg).decode("ascii")}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "private"
            native.write_video_frame(packet, root)
            self.assertEqual((root / "latest").read_bytes(), hashlib.sha256(b"call:1").digest() + jpeg)
            self.assertEqual((root / "latest").stat().st_mode & 0o777, 0o600)
            with self.assertRaises(ValueError):
                native.write_video_frame({**packet, "jpeg": "not a JPEG"}, root)

    def test_native_protocol_roundtrip_and_size_cap(self):
        value = {"type": "exchange", "requestId": 1, "snapshots": []}
        output = io.BytesIO()
        native.write_message(output, value)
        self.assertEqual(native.read_message(io.BytesIO(output.getvalue())), value)
        for data in [struct.pack("=I", native.MAX_MESSAGE + 1), b"\x01", struct.pack("=I", 5) + b"{}", struct.pack("=I", 2) + b"[]"]:
            with self.assertRaises((ValueError, json.JSONDecodeError)):
                native.read_message(io.BytesIO(data))

    def test_wrong_extension_and_recovery_profile_cannot_start_host(self):
        with mock.patch.dict(os.environ, {"MALRUNAR_TEAMS_CALL_BROWSER_BRIDGE": "1"}):
            self.assertEqual(native.main(["host", "manifest", "other-extension"], io.BytesIO(), io.BytesIO()), 1)
        with mock.patch.dict(os.environ, {"MALRUNAR_TEAMS_CALL_BROWSER_BRIDGE": "0"}):
            self.assertEqual(native.main(["host", "manifest", native.EXTENSION_ID], io.BytesIO(), io.BytesIO()), 1)

    def test_native_host_has_fixed_route_and_no_command_execution(self):
        fake = mock.Mock()
        fake.getresponse.return_value.status = 200
        fake.getresponse.return_value.read.return_value = b'{"ok":true}'
        with mock.patch.object(native, "UnixHTTP", return_value=fake):
            self.assertEqual(native.exchange({"type": "exchange"}, "/fixture.sock"), {"ok": True})
        args = fake.request.call_args.args
        self.assertEqual(args[:2], ("POST", "/extension/exchange"))

    def test_socket_path_refuses_existing_file_symlink_and_public_parent(self):
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp)
            target = parent / "bridge.sock"
            target.touch(mode=0o600)
            with self.assertRaises(RuntimeError):
                server.prepare_socket(target)
            target.unlink()
            target.symlink_to(parent / "missing")
            with self.assertRaises(RuntimeError):
                server.prepare_socket(target)
            target.unlink()
            parent.chmod(0o755)
            with self.assertRaises(RuntimeError):
                server.prepare_socket(target)

    def test_real_unix_socket_mode_and_live_instance_protection(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "bridge.sock"
            try:
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            except PermissionError:
                if os.environ.get("MALRUNAR_TEAMS_CALL_REQUIRE_UNIX_SOCKET_TESTS") == "1":
                    raise
                self.skipTest("AF_UNIX prohibited by this runner; required on Linux CI")
            with listener:
                old = os.umask(0o177)
                try:
                    listener.bind(str(target))
                    listener.listen(1)
                finally:
                    os.umask(old)
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
                with self.assertRaisesRegex(RuntimeError, "already running"):
                    server.prepare_socket(target)


if __name__ == "__main__":
    unittest.main()
