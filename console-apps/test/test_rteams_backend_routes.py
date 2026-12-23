"""The backend routes the Rusty Teams proxy added: snapshot, call state, call video, the backend-down answers
and the call guard."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401  (puts the component and the stand-in host on sys.path)
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import app as console
import console_apps_host as host
import rteams
import teams_call

OWNER = {"Remote-User": "zzowner"}
TOKEN = "bridge-secret-for-tests"
BODY = b"\x1b\x00\x10ZZ-compressed-snapshot-bytes" * 10
ETAG = '"snap-1"'
JPEG = b"\xff\xd8\xff\xe0ZZ-frame\xff\xd9"


class Backend:
    def __init__(self):
        self.seen = []
        self.snapshot_status = 200
        self.health_status = 200
        self.video_status = 200
        self.video_type = "image/jpeg"
        self.body = BODY

    def note(self, request):
        self.seen.append((request.method, request.raw_path, dict(request.headers)))

    async def meta(self, request):
        self.note(request)
        return web.json_response({"bytes": len(BODY), "from": "backend"})

    async def snapshot(self, request):
        self.note(request)
        if self.snapshot_status != 200:
            return web.Response(status=self.snapshot_status, text="boom")
        if request.headers.get("If-None-Match") == ETAG:
            return web.Response(status=304, headers={"ETag": ETAG})
        return web.Response(body=self.body, headers={"ETag": ETAG, "Content-Encoding": "br", "Content-Type": "application/vnd.sqlite3",
                                                "Cache-Control": "no-cache", "Set-Cookie": "leak=1", "X-Internal": "x"})

    async def health(self, request):
        self.note(request)
        if self.health_status != 200:
            return web.Response(status=self.health_status, text="boom")
        return web.json_response({"ok": True, "protocol": 1, "session": "up", "signedIn": True, "calls": True, "mirrorSyncedAt": None})

    async def call_state(self, request):
        self.note(request)
        return web.json_response({"state": "idle", "streams": []})

    async def video(self, request):
        self.note(request)
        if self.video_status == 204:
            return web.Response(status=204)
        if self.video_status == 304 or request.headers.get("If-None-Match") == '"f1"':
            return web.Response(status=304, headers={"ETag": '"f1"'})
        if self.video_status != 200:
            return web.Response(status=self.video_status, text="x")
        return web.Response(body=JPEG, headers={"Content-Type": self.video_type, "ETag": '"f1"', "Cache-Control": "no-store"})

    def app(self):
        app = web.Application()
        app.router.add_get("/bridge/health", self.health)
        app.router.add_get("/bridge/snapshot/meta", self.meta)
        app.router.add_get("/bridge/snapshot", self.snapshot)
        app.router.add_get("/bridge/call/state", self.call_state)
        app.router.add_get("/bridge/call/video/{stream:.+}", self.video)
        return app


class FakeCallClient:
    def __init__(self, state):
        self.current = state

    async def state(self, owner):
        return self.current


class RoutesCase(unittest.IsolatedAsyncioTestCase):
    backend_up = True
    call_client = None

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.snapshot = self.root / "state" / "rteams-backend" / "data" / "snapshot"
        env = {"ZZHOST_STATE_DIR": str(self.root / "state"), "MALRUNAR_CONSOLE_APPS_RTEAMS": "1",
               "MALRUNAR_CONSOLE_APPS_PWA_ORIGIN": "https://console.example"}
        self.env = patch.dict(os.environ, env)
        self.env.start()
        self.fake = Backend()
        self.backend = TestServer(self.fake.app())
        await self.backend.start_server()
        url = str(self.backend.make_url("")).rstrip("/") if self.backend_up else "http://127.0.0.1:1"
        self.patches = [patch.object(rteams, "BACKEND_URL", url), patch.object(rteams, "_TOKEN", TOKEN)]
        for item in self.patches:
            item.start()
        app = console.create_app()
        if self.call_client is not None:
            app[teams_call.CLIENT] = self.call_client
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.backend.close()
        for item in self.patches:
            item.stop()
        self.env.stop()
        self.temp.cleanup()

    def write_snapshot(self, body=BODY, meta=None):
        self.snapshot.mkdir(parents=True, exist_ok=True)
        (self.snapshot / "home.sqlite3.br").write_bytes(body)
        meta = {"bytes": len(body), "syncedAt": "2026-01-02T03:04:05Z"} if meta is None else meta
        (self.snapshot / "meta.json").write_text(json.dumps(meta))

    async def get(self, path, **kwargs):
        return await self.client.get("/rteams/bridge/" + path, headers={**OWNER, **kwargs.pop("headers", {})}, auto_decompress=False, **kwargs)


class SnapshotTests(RoutesCase):
    async def test_the_snapshot_passes_through_as_it_is(self):
        response = await self.get("snapshot")
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), BODY)
        self.assertEqual((response.headers["Content-Encoding"], response.headers["ETag"], response.headers["Content-Type"]),
                         ("br", ETAG, "application/vnd.sqlite3"))
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertNotIn("Set-Cookie", response.headers)
        self.assertNotIn("X-Internal", response.headers)
        method, path, headers = self.fake.seen[-1]
        self.assertEqual((method, path, headers["X-Bridge-Token"]), ("GET", "/bridge/snapshot", TOKEN))

    async def test_a_snapshot_of_several_megabytes_arrives_whole(self):
        self.fake.body = os.urandom(3 * 1024 * 1024 + 17)
        response = await self.get("snapshot")
        self.assertEqual(await response.read(), self.fake.body)

    async def test_a_conditional_request_gets_a_304_from_the_backend(self):
        response = await self.get("snapshot", headers={"If-None-Match": ETAG})
        self.assertEqual((response.status, response.headers["ETag"], await response.read()), (304, ETAG, b""))
        self.assertEqual(self.fake.seen[-1][2]["If-None-Match"], ETAG)

    async def test_the_query_is_not_forwarded_to_the_binary_routes(self):
        await self.get("snapshot?x=1")
        self.assertEqual(self.fake.seen[-1][1], "/bridge/snapshot")

    async def test_meta_and_call_state_are_json_passes(self):
        self.assertEqual(await (await self.get("snapshot/meta")).json(), {"bytes": len(BODY), "from": "backend"})
        self.assertEqual(await (await self.get("call/state")).json(), {"state": "idle", "streams": []})

    async def test_only_get_is_allowed(self):
        for path in ("snapshot", "snapshot/meta", "call/state", "call/video/x"):
            response = await self.client.post("/rteams/bridge/" + path, json={}, headers=OWNER)
            self.assertEqual(response.status, 404, path)

    async def test_a_backend_error_falls_back_to_the_files_on_disk(self):
        self.write_snapshot()
        self.fake.snapshot_status = 502
        response = await self.get("snapshot")
        self.assertEqual((response.status, await response.read()), (200, BODY))
        self.assertEqual((response.headers["Content-Encoding"], response.headers["X-Snapshot-Source"]), ("br", "disk"))
        self.assertTrue(response.headers["ETag"])

    async def test_a_4xx_is_the_backends_answer_and_not_a_reason_for_the_disk_copy(self):
        self.write_snapshot()
        self.fake.snapshot_status = 403
        response = await self.get("snapshot")
        self.assertEqual(response.status, 403)
        self.assertNotIn("X-Snapshot-Source", response.headers)


class BackendDownTests(RoutesCase):
    backend_up = False

    async def test_health_says_the_backend_is_down_with_a_200(self):
        response = await self.get("health")
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"ok": False, "protocol": 1, "session": "backend down", "signedIn": False,
                                                 "calls": False, "mirrorSyncedAt": None})
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_health_carries_the_time_of_the_saved_copy(self):
        self.write_snapshot()
        body = await (await self.get("health")).json()
        self.assertEqual(body["mirrorSyncedAt"], "2026-01-02T03:04:05Z")
        self.assertEqual(list(body), ["ok", "protocol", "session", "signedIn", "calls", "mirrorSyncedAt"])
        self.write_snapshot(meta={"bytes": 1, "syncedAt": {"not": "a time"}})
        self.assertIsNone((await (await self.get("health")).json())["mirrorSyncedAt"])
        (self.snapshot / "meta.json").write_text("not json")
        self.assertIsNone((await (await self.get("health")).json())["mirrorSyncedAt"])

    async def test_meta_and_snapshot_come_from_disk(self):
        self.write_snapshot()
        response = await self.get("snapshot/meta")
        self.assertEqual((response.status, await response.json()), (200, {"bytes": len(BODY), "syncedAt": "2026-01-02T03:04:05Z"}))
        response = await self.get("snapshot")
        self.assertEqual((response.status, await response.read()), (200, BODY))
        self.assertEqual((response.headers["Content-Encoding"], response.headers["X-Snapshot-Source"]), ("br", "disk"))
        etag = response.headers["ETag"]
        again = await self.get("snapshot", headers={"If-None-Match": etag})
        self.assertEqual((again.status, again.headers["ETag"]), (304, etag))
        other = await self.get("snapshot", headers={"If-None-Match": '"something-else"'})
        self.assertEqual(other.status, 200)

    async def test_the_etag_of_meta_json_is_used_when_it_has_one(self):
        self.write_snapshot(meta={"bytes": len(BODY), "etag": '"from-meta"'})
        self.assertEqual((await self.get("snapshot")).headers["ETag"], '"from-meta"')

    async def test_a_bare_etag_in_meta_json_is_sent_in_quotes_as_the_backend_sends_it(self):
        self.write_snapshot(meta={"bytes": len(BODY), "etag": "v3-0123abcd"})
        self.assertEqual((await self.get("snapshot")).headers["ETag"], '"v3-0123abcd"')

    async def test_a_snapshot_that_is_not_the_size_meta_says_is_not_served(self):
        self.write_snapshot(meta={"bytes": len(BODY) + 1})
        response = await self.get("snapshot")
        self.assertEqual(response.status, 503)
        self.assertEqual(list(await response.json()), ["error"])
        self.write_snapshot(meta={"bytes": "10"})
        self.assertEqual((await self.get("snapshot")).status, 503)

    async def test_nothing_on_disk_is_a_503_and_never_a_path_error(self):
        for path in ("snapshot", "snapshot/meta"):
            response = await self.get(path)
            self.assertEqual(response.status, 503, path)
            self.assertNotIn(str(self.root), await response.text())
        self.snapshot.mkdir(parents=True)
        (self.snapshot / "meta.json").write_text(json.dumps({"bytes": 3}))
        self.assertEqual((await self.get("snapshot")).status, 503)    # meta without the body file

    async def test_other_routes_stay_503(self):
        for path in ("call/state", "call/video/x"):
            self.assertEqual((await self.get(path)).status, 503, path)

    async def test_a_folder_named_by_the_setting_is_used(self):
        other = self.root / "elsewhere"
        other.mkdir()
        (other / "home.sqlite3.br").write_bytes(b"abc")
        (other / "meta.json").write_text(json.dumps({"bytes": 3}))
        with patch.dict(os.environ, {"MALRUNAR_CONSOLE_APPS_RTEAMS_SNAPSHOT_DIR": str(other)}):
            response = await self.get("snapshot")
            self.assertEqual((response.status, await response.read()), (200, b"abc"))


class BackendErrorHealthTests(RoutesCase):
    async def test_a_5xx_health_answer_is_the_same_down_answer(self):
        self.fake.health_status = 500
        response = await self.get("health")
        self.assertEqual((response.status, (await response.json())["session"]), (200, "backend down"))

    async def test_a_healthy_backend_is_passed_on(self):
        self.assertEqual((await (await self.get("health")).json())["session"], "up")


class VideoTests(RoutesCase):
    async def test_a_frame_with_its_validators(self):
        response = await self.get("call/video/stream1")
        self.assertEqual((response.status, await response.read(), response.headers["Content-Type"]), (200, JPEG, "image/jpeg"))
        self.assertEqual((response.headers["ETag"], response.headers["Cache-Control"]), ('"f1"', "no-store"))
        again = await self.get("call/video/stream1", headers={"If-None-Match": '"f1"'})
        self.assertEqual((again.status, again.headers["ETag"]), (304, '"f1"'))
        self.assertEqual(self.fake.seen[-1][2]["If-None-Match"], '"f1"')

    async def test_the_statuses_204_and_404_and_the_errors(self):
        self.fake.video_status = 204
        self.assertEqual((await self.get("call/video/s")).status, 204)
        self.fake.video_status = 404
        self.assertEqual((await self.get("call/video/s")).status, 404)
        self.fake.video_status = 500
        self.assertEqual((await self.get("call/video/s")).status, 503)
        self.fake.video_status = 401
        self.assertEqual((await self.get("call/video/s")).status, 502)
        self.fake.video_status = 200
        self.fake.video_type = "text/html"
        self.assertEqual((await self.get("call/video/s")).status, 502)

    async def test_ids_with_slash_and_colon_reach_the_backend_as_one_encoded_segment(self):
        for sent in ("call/video/room%2Fa%3Ab", "call/video/room/a:b"):
            self.fake.seen.clear()
            response = await self.get(sent)
            self.assertEqual(response.status, 200, sent)
            self.assertEqual(self.fake.seen[-1][1], "/bridge/call/video/room%2Fa%3Ab", sent)

    async def test_nothing_that_is_not_a_plain_id_reaches_the_backend(self):
        bad = ["..", "%2e%2e", "a//b", "/a", "a/", "a%252Fb", "a%2f..%2fb", "a%00b", "a b", "a\\b",
               "a%5Cb", "a%3Fb", "a%23b", "x" * 201, "%2E%2E%2Fsecret"]
        for stream in bad:
            self.fake.seen.clear()
            response = await self.get("call/video/" + stream)
            self.assertEqual(response.status, 404, stream)
            self.assertEqual(self.fake.seen, [], stream)
        self.assertEqual((await self.get("call/video/")).status, 404)

    async def test_video_has_no_query_and_no_accept_encoding_upstream(self):
        await self.get("call/video/s?cache=1", headers={"Accept-Encoding": "br"})
        method, path, headers = self.fake.seen[-1]
        self.assertEqual(path, "/bridge/call/video/s")
        self.assertNotEqual(headers.get("Accept-Encoding"), "br")

    async def test_dot_segments_sent_raw_do_not_get_through_either(self):
        # a client library tidies "a/../b" before it sends it; a raw socket does not
        import asyncio
        for stream in ("a/../b", "a/./b", "../x", "./x"):
            reader, writer = await asyncio.open_connection(self.client.server.host, self.client.server.port)
            writer.write(("GET /rteams/bridge/call/video/%s HTTP/1.1\r\nHost: 127.0.0.1\r\nRemote-User: zzowner\r\nConnection: close\r\n\r\n" % stream).encode())
            await writer.drain()
            head = (await reader.read(200)).split(b"\r\n")[0]
            writer.close()
            self.assertIn(b" 404 ", head, stream)
            self.assertEqual(self.fake.seen, [], stream)

    def test_the_stream_id_check_on_its_own(self):
        for bad in ("a/../b", "a/./b", "../x", ".hidden", "a/.b", "a/..b"):
            self.assertIsNone(rteams.video_stream("call/video/" + bad), bad)
        self.assertEqual(rteams.video_stream("call/video/a%2Fb%3Ac"), "a/b:c")
        self.assertIsNone(rteams.video_stream("call/video/a%252Fb"))


class SecretTests(RoutesCase):
    async def test_the_token_never_comes_back(self):
        for path in ("snapshot", "snapshot/meta", "call/state", "call/video/s", "health"):
            response = await self.get(path)
            text = json.dumps(dict(response.headers)) + (await response.read()).decode("latin-1")
            self.assertNotIn(TOKEN, text, path)


class CallGuardTests(RoutesCase):
    call_client = FakeCallClient({"available": True, "state": "idle"})

    async def guard(self, **headers):
        return await self.client.get("/api/rteams/call-guard", headers={**OWNER, **headers})

    async def test_idle_and_busy(self):
        response = await self.guard()
        self.assertEqual((response.status, await response.json()), (200, {"busy": False, "reason": "no call"}))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        for state in sorted(host.BUSY_STATES):
            self.call_client.current = {"available": True, "state": state}
            body = await (await self.guard()).json()
            self.assertTrue(body["busy"], state)
        self.call_client.current = {"available": False, "state": "unavailable"}
        self.assertFalse((await (await self.guard()).json())["busy"])
        self.call_client.current = {"available": True, "state": "idle"}

    async def test_a_forwarded_request_is_refused(self):
        for extra in ({"X-Forwarded-For": "203.0.113.9"}, {"X-Forwarded-Proto": "https"}, {"Forwarded": "for=203.0.113.9"},
                      {"X-Real-IP": "203.0.113.9"}, {"X-Forwarded-Host": "console.example"}, {"Host": "console.example"}):
            response = await self.guard(**extra)
            self.assertEqual(response.status, 403, extra)
            self.assertNotIn("busy", await response.json())

    async def test_the_owner_header_is_not_what_lets_the_backend_in(self):
        # the guard does not look at who the user is: the host's own authentication middleware does (and wants a user)
        response = await self.client.get("/api/rteams/call-guard", headers={"Remote-User": "zzguest"})
        self.assertEqual(response.status, 200)

    async def test_it_is_a_get_and_nothing_else(self):
        response = await self.client.post("/api/rteams/call-guard", json={}, headers={**OWNER, "X-Requested-With": rteams.CSRF_VALUE})
        self.assertEqual(response.status, 405)

    async def test_a_host_that_cannot_tell_says_not_busy_and_why(self):
        self.call_client.state = None  # a client that fails
        try:
            body = await (await self.guard()).json()
        finally:
            del self.call_client.state
        self.assertEqual(body["busy"], False)
        self.assertIn("could not be read", body["reason"])


class NoCallSupportTests(RoutesCase):
    async def test_a_host_without_call_support_is_never_busy(self):
        body = await (await self.client.get("/api/rteams/call-guard", headers=OWNER)).json()
        self.assertEqual(body, {"busy": False, "reason": "the host has no call support"})


if __name__ == "__main__":
    unittest.main()
