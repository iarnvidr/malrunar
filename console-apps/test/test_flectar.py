import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from aiohttp.test_utils import TestClient, TestServer

import support  # noqa: F401  (puts the component and the stand-in host on sys.path)
import app as console
import flectar
import flectar_caldav
import flectar_jmap
import mail

OWNER = {"Remote-User": "zzowner"}
WRITE = {"Remote-User": "zzowner", flectar.CSRF_HEADER: flectar.CSRF_VALUE}
ORIGIN = "https://console.example"


class FlectarCase(unittest.IsolatedAsyncioTestCase):
    enable = True

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        env = {"ZZHOST_STATE_DIR": str(self.root / "state"), "MALRUNAR_CONSOLE_APPS_FLECTAR_DIR": str(self.bundle), "MALRUNAR_CONSOLE_APPS_PWA_ORIGIN": ORIGIN,
               "MALRUNAR_CONSOLE_APPS_FLECTAR_MIRROR": "0"}     # the mirror has its own tests (test_flectar_mirror.py)
        if self.enable:
            env["MALRUNAR_CONSOLE_APPS_FLECTAR"] = "1"
        self.env = patch.dict(os.environ, env)
        self.env.start()
        if not self.enable:
            os.environ.pop("MALRUNAR_CONSOLE_APPS_FLECTAR", None)
        self.mail = patch.object(mail, "ENABLED", True)
        self.mail.start()
        self.configure = patch.object(flectar, "_ensure_configured", MagicMock())
        self.configure.start()
        self.client = TestClient(TestServer(console.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.configure.stop()
        self.mail.stop()
        self.env.stop()
        self.temp.cleanup()


class DisabledTests(FlectarCase):
    enable = False

    async def test_routes_are_absent_without_the_flag(self):
        for path in ("/flectar/", "/flectar", "/jmap/session", "/.well-known/jmap", "/api/flectar/settings"):
            response = await self.client.get(path, headers=OWNER, allow_redirects=False)
            self.assertEqual(response.status, 404, path)

    async def test_page_config_has_no_flectar_key(self):
        index = self.root / "index.html"
        index.write_text('<script id="call-config" type="application/json">__CONFIG__</script>__TITLE__')
        with patch.object(console, "INDEX", index), patch.object(console, "PUSH_URL_FILE", str(self.root / "missing")):
            text = await (await self.client.get("/", headers=OWNER)).text()
        self.assertNotIn("flectar", text)


class SettingsTests(FlectarCase):
    async def test_defaults(self):
        response = await self.client.get("/api/flectar/settings", headers=OWNER)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(await response.json(), {"mail": "console", "calendar": "console", "available": False})

    async def test_put_round_trip_and_availability(self):
        (self.bundle / "index.html").write_text("<p>flectar</p>")
        response = await self.client.put("/api/flectar/settings", json={"mail": "flectar"}, headers=WRITE)
        self.assertEqual(await response.json(), {"mail": "flectar", "calendar": "console", "available": True})
        response = await self.client.put("/api/flectar/settings", json={"calendar": "both"}, headers=WRITE)
        self.assertEqual(await response.json(), {"mail": "flectar", "calendar": "both", "available": True})
        self.assertEqual(await (await self.client.get("/api/flectar/settings", headers=OWNER)).json(),
                         {"mail": "flectar", "calendar": "both", "available": True})
        saved = json.loads((self.root / "state" / "flectar-ui.json").read_text())
        self.assertEqual(saved, {"mail": "flectar", "calendar": "both"})
        self.assertEqual(list((self.root / "state").glob("*.tmp")), [])

    async def test_bad_values_are_rejected(self):
        for body in ({"mail": "outlook"}, {"calendar": 3}, {}, {"other": "flectar"}, [1]):
            response = await self.client.put("/api/flectar/settings", json=body, headers=WRITE)
            self.assertEqual(response.status, 400, body)
        self.assertFalse((self.root / "state" / "flectar-ui.json").exists())

    async def test_invalid_file_falls_back_to_defaults(self):
        (self.root / "state").mkdir()
        (self.root / "state" / "flectar-ui.json").write_text('{"mail": "nope", "calendar": "flectar"}')
        body = await (await self.client.get("/api/flectar/settings", headers=OWNER)).json()
        self.assertEqual((body["mail"], body["calendar"]), ("console", "flectar"))
        (self.root / "state" / "flectar-ui.json").write_text("not json")
        body = await (await self.client.get("/api/flectar/settings", headers=OWNER)).json()
        self.assertEqual((body["mail"], body["calendar"]), ("console", "console"))

    async def test_write_needs_the_header_and_the_owner(self):
        response = await self.client.put("/api/flectar/settings", json={"mail": "flectar"}, headers=OWNER)
        self.assertEqual(response.status, 403)
        other = {"Remote-User": "mallory", flectar.CSRF_HEADER: flectar.CSRF_VALUE}
        self.assertEqual((await self.client.put("/api/flectar/settings", json={"mail": "flectar"}, headers=other)).status, 403)
        self.assertEqual((await self.client.get("/api/flectar/settings", headers={"Remote-User": "mallory"})).status, 403)
        self.assertEqual((await self.client.get("/api/flectar/settings")).status, 401)
        self.assertFalse((self.root / "state" / "flectar-ui.json").exists())

    async def test_page_config_carries_the_setting(self):
        (self.bundle / "index.html").write_text("x")
        await self.client.put("/api/flectar/settings", json={"mail": "both"}, headers=WRITE)
        index = self.root / "index.html"
        index.write_text('<script id="call-config" type="application/json">__CONFIG__</script>__TITLE__')
        with patch.object(console, "INDEX", index), patch.object(console, "PUSH_URL_FILE", str(self.root / "missing")):
            text = await (await self.client.get("/", headers=OWNER)).text()
        config = json.loads(text.split('type="application/json">')[1].split("</script>")[0])
        self.assertEqual(config["flectar"], {"available": True, "mail": "both", "calendar": "console",
                                             "bundle": {"version": config["flectar"]["bundle"]["version"]},
                                             "status": {"readOnly": False, "reason": None}})
        self.assertRegex(config["flectar"]["bundle"]["version"], "^[0-9a-f]{12}$")


class BundleTests(FlectarCase):
    async def test_serves_index_and_assets_without_caching(self):
        (self.bundle / "index.html").write_text("<p>flectar</p>")
        (self.bundle / "flectar_browser_bg.wasm").write_bytes(b"\0asm\1\0\0\0")
        (self.bundle / "flectar_browser.js").write_text("export {}")
        (self.bundle / "source.tar.gz").write_bytes(b"\x1f\x8b")
        (self.bundle / "secret.txt").write_text("no")
        response = await self.client.get("/flectar/", headers=OWNER)
        self.assertEqual((response.status, await response.text()), (200, "<p>flectar</p>"))
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertTrue(response.headers["Content-Type"].startswith("text/html"))
        response = await self.client.get("/flectar/flectar_browser_bg.wasm", headers=OWNER)
        self.assertEqual(response.headers["Content-Type"], "application/wasm")
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        response = await self.client.get("/flectar/flectar_browser.js", headers=OWNER)
        self.assertEqual(response.headers["Content-Type"], "text/javascript")
        response = await self.client.get("/flectar/source.tar.gz", headers=OWNER)
        self.assertEqual(response.status, 200)
        self.assertNotIn("Content-Encoding", response.headers)
        self.assertEqual((await self.client.get("/flectar/secret.txt", headers=OWNER)).status, 404)
        self.assertEqual((await self.client.get("/flectar/..%2Fsecret.txt", headers=OWNER)).status, 404)

    async def test_conditional_requests_work(self):
        (self.bundle / "index.html").write_text("<p>flectar</p>")
        first = await self.client.get("/flectar/", headers=OWNER)
        again = await self.client.get("/flectar/", headers={**OWNER, "If-Modified-Since": first.headers["Last-Modified"]})
        self.assertEqual(again.status, 304)

    async def test_missing_bundle_is_404_and_bare_path_redirects(self):
        self.assertEqual((await self.client.get("/flectar/", headers=OWNER)).status, 404)
        self.assertEqual((await self.client.get("/flectar/flectar_browser.js", headers=OWNER)).status, 404)
        response = await self.client.get("/flectar", headers=OWNER, allow_redirects=False)
        self.assertEqual((response.status, response.headers["Location"]), (302, "/flectar/"))

    async def test_owner_only(self):
        (self.bundle / "index.html").write_text("x")
        self.assertEqual((await self.client.get("/flectar/", headers={"Remote-User": "mallory"})).status, 403)


class JmapRouteTests(FlectarCase):
    API = {"methodCalls": [["Mailbox/get", {}, "c1"]]}

    async def test_post_is_same_origin_only(self):
        stub = MagicMock(return_value={"methodResponses": [], "sessionState": "s1"})
        with patch.object(flectar_jmap, "handle", stub):
            for extra in ({"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}, {"Sec-Fetch-Site": "none"},
                          {"Origin": "https://evil.example"}, {"Origin": "null"}):
                response = await self.client.post("/jmap/api", json=self.API, headers={**OWNER, **extra})
                self.assertEqual(response.status, 403, extra)
            stub.assert_not_called()
            response = await self.client.post("/jmap/api", json=self.API, headers={**OWNER, "Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"})
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), {"methodResponses": [], "sessionState": "s1"})
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            # a client that sends neither header (curl, a native client) passes the owner check only
            self.assertEqual((await self.client.post("/jmap/api", json=self.API, headers=OWNER)).status, 200)
            stub.assert_called_with(self.API)
            other = await self.client.post("/jmap/api", json=self.API, headers={"Remote-User": "mallory"})
            self.assertEqual(other.status, 403)

    async def test_session_urls_use_the_origin(self):
        with patch.object(flectar_jmap, "folders", return_value={"identities": [{"email": "a@b.c"}], "folders": []}):
            for path in ("/.well-known/jmap", "/jmap", "/jmap/", "/jmap/session"):
                body = await (await self.client.get(path, headers=OWNER)).json()
                self.assertEqual(body["apiUrl"], ORIGIN + "/jmap/api", path)
                self.assertTrue(body["eventSourceUrl"].startswith(ORIGIN + "/jmap/events"))
                self.assertTrue(body["downloadUrl"].startswith(ORIGIN + "/jmap/download/"))
                self.assertTrue(body["uploadUrl"].startswith(ORIGIN + "/jmap/upload/"))
                self.assertNotIn("127.0.0.1", json.dumps(body))

    async def test_upload_download_and_unknown_paths(self):
        response = await self.client.post("/jmap/upload/" + flectar_jmap.ACCOUNT, data=b"hello", headers={**OWNER, "Content-Type": "message/rfc822"})
        record = await response.json()
        self.assertEqual((response.status, record["size"], record["type"]), (201, 5, "message/rfc822"))
        response = await self.client.get("/jmap/download/%s/%s/x.eml" % (flectar_jmap.ACCOUNT, record["blobId"]), headers=OWNER)
        self.assertEqual((response.status, await response.read(), response.headers["Content-Type"]), (200, b"hello", "message/rfc822"))
        self.assertEqual((await self.client.get("/jmap/nothing", headers=OWNER)).status, 404)
        self.assertEqual((await self.client.post("/jmap/caldav/", data=b"", headers=OWNER)).status, 404)

    async def test_caldav_goes_to_the_bridge_with_the_raw_path(self):
        stub = MagicMock(return_value=(207, b"<x/>", "application/xml; charset=utf-8", {"DAV": "1"}))
        with patch.object(flectar_caldav, "handle", stub):
            response = await self.client.request("PROPFIND", "/jmap/caldav/home/a%20b/", data=b"<q/>", headers={**OWNER, "Depth": "1"})
        self.assertEqual((response.status, await response.read()), (207, b"<x/>"))
        self.assertEqual(response.headers["Content-Type"], "application/xml; charset=utf-8")
        self.assertEqual(response.headers["DAV"], "1")
        method, path, headers, body = stub.call_args.args
        self.assertEqual((method, path, headers.get("Depth"), body), ("PROPFIND", "/jmap/caldav/home/a%20b/", "1", b"<q/>"))

    async def test_events_send_a_state_change_and_unregister(self):
        calls = []
        with patch.object(flectar_jmap, "wait_for_change", side_effect=[False, True]), \
                patch.object(flectar_jmap, "state_change", return_value={"@type": "StateChange"}), \
                patch.object(flectar_jmap, "add_listener", side_effect=lambda: calls.append("add")), \
                patch.object(flectar_jmap, "remove_listener", side_effect=lambda: calls.append("remove")):
            response = await self.client.get("/jmap/events?types=*", headers=OWNER)
            body = await response.text()
        self.assertEqual(response.headers["Content-Type"], "text/event-stream")
        self.assertEqual(body, 'event: ping\ndata: {}\n\nevent: state\ndata: {"@type": "StateChange"}\n\n')
        self.assertEqual(calls, ["add", "remove"])

    async def test_bridge_is_configured_lazily_with_the_owner_headers(self):
        self.configure.stop()
        try:
            self.assertFalse(self.client.app[flectar.CONFIG].get("configured"))
            with patch.object(flectar_jmap, "configure") as configure, patch.object(flectar_jmap, "handle", return_value={}):
                await self.client.post("/jmap/api", json=self.API, headers=OWNER)
                await self.client.post("/jmap/api", json=self.API, headers=OWNER)
            configure.assert_called_once_with("http://127.0.0.1:8080", self.root / "state" / "flectar", {"Remote-User": "zzowner"})
        finally:
            self.configure.start()


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.saved = (dict(flectar_jmap.SNAP), list(flectar_jmap.JOURNAL))
        flectar_jmap.SNAP.update(epoch="abc", n=2, after=None, items={})
        flectar_jmap.JOURNAL[:] = []
        self.refresh = patch.object(flectar_jmap, "refresh_snapshot", lambda: None)
        self.refresh.start()

    def tearDown(self):
        self.refresh.stop()
        flectar_jmap.SNAP.clear()
        flectar_jmap.SNAP.update(self.saved[0])
        flectar_jmap.JOURNAL[:] = self.saved[1]

    def test_changes_net_out_across_two_steps(self):
        flectar_jmap.JOURNAL[:] = [
            (1, {"new", "gone-again", "d"}, {"touched", "removed-later"}, set()),
            (2, set(), {"new"}, {"gone-again", "removed-later", "old"}),
        ]
        flectar_jmap.SNAP["n"] = 2
        out = flectar_jmap.m_email_changes({"sinceState": "eabc.0"})
        self.assertEqual(out["created"], ["d", "new"])
        self.assertEqual(out["updated"], ["touched"])
        self.assertEqual(out["destroyed"], ["old", "removed-later"])
        self.assertEqual((out["oldState"], out["newState"], out["hasMoreChanges"]), ("eabc.0", "eabc.2", False))

    def test_destroyed_then_created_is_an_update(self):
        flectar_jmap.JOURNAL[:] = [(1, set(), set(), {"x"}), (2, {"x"}, set(), set())]
        flectar_jmap.SNAP["n"] = 2
        out = flectar_jmap.m_email_changes({"sinceState": "eabc.0"})
        self.assertEqual((out["created"], out["updated"], out["destroyed"]), ([], ["x"], []))

    def test_partial_catch_up_reports_more_changes(self):
        flectar_jmap.JOURNAL[:] = [(1, {"a"}, set(), set()), (2, {"b"}, set(), set())]
        flectar_jmap.SNAP["n"] = 2
        out = flectar_jmap.m_email_changes({"sinceState": "eabc.0", "maxChanges": 1})
        self.assertEqual((out["created"], out["newState"], out["hasMoreChanges"]), (["a"], "eabc.1", True))
        out = flectar_jmap.m_email_changes({"sinceState": "eabc.2"})
        self.assertEqual((out["created"], out["newState"], out["hasMoreChanges"]), ([], "eabc.2", False))

    def test_foreign_or_unreachable_state_cannot_be_calculated(self):
        flectar_jmap.SNAP["n"] = 2
        for state in ("eother.1", "garbage", "eabc.x", "eabc.5", ""):
            with self.assertRaises(flectar_jmap.Err) as caught:
                flectar_jmap.m_email_changes({"sinceState": state})
            self.assertEqual(caught.exception.kind, "cannotCalculateChanges", state)
        flectar_jmap.JOURNAL[:] = [(2, {"a"}, set(), set())]     # step 1 has fallen out of the journal
        with self.assertRaises(flectar_jmap.Err):
            flectar_jmap.m_email_changes({"sinceState": "eabc.0"})


class ConfigureTests(unittest.TestCase):
    def setUp(self):
        names = ("BACKEND", "HEADERS", "STATE_DIR", "DRAFT_FILE", "PREVIEW_FILE", "SNAP_FILE", "REAL_FILE")
        saved = {name: getattr(flectar_jmap, name) for name in names}
        self.addCleanup(lambda: [setattr(flectar_jmap, k, v) for k, v in saved.items()])
        self.addCleanup(flectar_jmap.PREVIEWS.clear)

    def test_import_touches_nothing_and_configure_sets_the_state_files(self):
        self.assertEqual(flectar_jmap.BACKEND, "")
        with tempfile.TemporaryDirectory() as temp, patch.object(flectar_jmap.threading, "Thread") as thread, \
                patch.dict(flectar_jmap.CONFIGURED, {"done": True}):
            flectar_jmap.configure("http://127.0.0.1:1/", Path(temp) / "x", {"Remote-User": "zzowner"})
            self.assertTrue((Path(temp) / "x").is_dir())
            self.assertEqual(flectar_jmap.PREVIEW_FILE, str(Path(temp) / "x" / "previews.json"))
            self.assertEqual(flectar_jmap.HEADERS, {"Remote-User": "zzowner"})
            thread.assert_not_called()    # the draft worker starts only once


if __name__ == "__main__":
    unittest.main()
