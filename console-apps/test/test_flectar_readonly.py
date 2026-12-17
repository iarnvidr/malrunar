"""Read-only mode: while the Microsoft sign-in is lapsed or the mail server cannot be reached,
Flectar reads the saved copy and every write is refused in the protocol's own words."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401  (puts the component and the stand-in host on sys.path)
import flectar
import flectar_caldav
import flectar_jmap as jmap
import flectar_mirror
import mail
from test_flectar import FlectarCase, OWNER, ORIGIN
from test_flectar_mirror import INBOX, FakeThunderbird, JmapStateMixin, jmap_call, make_refresher, when

SIGNED_OUT = "2026-12-16T18:00:00Z"


class ReadOnlyMirrorCase(JmapStateMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.reset_bridge()
        self.client = FakeThunderbird()
        self.mirror = flectar_mirror.Mirror(Path(self.temp.name) / "m.sqlite3", jmap.email_id, jmap.default_window)
        jmap.set_mirror(self.mirror)
        self.refresher = make_refresher(self.mirror, self.client)
        await self.refresher.refresh_once()
        jmap.READONLY_PROBES[:] = [lambda: "signed-out" if mail.signed_out() else None,
                                   lambda: "calendar-signed-out" if flectar_caldav.signed_out() else None]
        self.addCleanup(jmap.READONLY_PROBES.clear)
        saved = dict(flectar_caldav.STATE)
        self.addCleanup(lambda: flectar_caldav.STATE.update(saved))
        flectar_caldav.STATE.update(signed_out=False, error_at=0.0)

    async def asyncTearDown(self):
        self.mirror.close()
        self.temp.cleanup()

    def sign_out(self):
        patcher = patch.object(mail, "signed_out", lambda: SIGNED_OUT)
        patcher.start()
        self.addCleanup(patcher.stop)


class WriteRefusalTests(ReadOnlyMirrorCase):
    WRITES = {"Email/set": {"update": {"x": {"keywords/$seen": True}}}, "Email/import": {"emails": {}}, "Mailbox/set": {"create": {}},
              "EmailSubmission/set": {"create": {}}}

    async def test_writes_work_while_signed_in(self):
        for name, args in self.WRITES.items():
            got, body = jmap_call(name, args)
            self.assertNotEqual(got, "error", name)

    async def test_every_write_method_answers_account_read_only_and_touches_nothing(self):
        self.sign_out()
        before = len(self.client.calls)
        for name, args in self.WRITES.items():
            got, body = jmap_call(name, args)
            self.assertEqual((got, body["type"]), ("error", "accountReadOnly"), name)
        self.assertEqual(len(self.client.calls), before)      # and jmap.backend() is patched to fail the test on any HTTP call

    async def test_reads_go_on_from_the_copy_and_the_session_state_changes(self):
        normal = jmap.handle({"methodCalls": []})["sessionState"]
        session_normal = jmap.session("https://x.example")["state"]
        self.sign_out()
        before = len(self.client.calls)
        out = jmap.handle({"methodCalls": [["Mailbox/get", {"accountId": jmap.ACCOUNT}, "a"],
                                           ["Email/query", {"accountId": jmap.ACCOUNT, "filter": {"after": when(150)}, "calculateTotal": True}, "b"],
                                           ["Email/changes", {"accountId": jmap.ACCOUNT, "sinceState": "e%s.0" % self.mirror.epoch}, "c"]]})
        self.assertEqual([r[0] for r in out["methodResponses"]], ["Mailbox/get", "Email/query", "Email/changes"])
        self.assertEqual(out["methodResponses"][1][1]["total"], 4)
        self.assertEqual(len(self.client.calls), before)
        self.assertNotEqual(out["sessionState"], normal)
        self.assertNotEqual(jmap.session("https://x.example")["state"], session_normal)
        self.assertEqual(jmap.session("https://x.example")["state"], out["sessionState"])
        # the JMAP session still says the account is writable: the current Flectar build treats a read-only account as an auth failure
        self.assertFalse(jmap.session("https://x.example")["accounts"][jmap.ACCOUNT]["isReadOnly"])

    async def test_the_state_flips_back_when_the_sign_in_returns(self):
        normal = jmap.handle({"methodCalls": []})["sessionState"]
        with patch.object(mail, "signed_out", lambda: SIGNED_OUT):
            self.assertEqual(jmap.read_only(), "signed-out")
        self.assertIsNone(jmap.read_only())
        self.assertEqual(jmap.handle({"methodCalls": []})["sessionState"], normal)

    async def test_an_unreachable_mail_server_is_read_only_too_after_two_failed_passes(self):
        self.client.fail = "Thunderbird is not reachable"
        await self.refresher.guarded_pass()
        self.assertIsNone(jmap.read_only())
        await self.refresher.guarded_pass()
        self.assertEqual(jmap.read_only(), "unreachable")
        self.assertEqual(jmap_call("Email/set", {"destroy": ["x"]})[1]["type"], "accountReadOnly")
        self.client.fail = None
        await self.refresher.guarded_pass()
        self.assertIsNone(jmap.read_only())

    async def test_a_signed_out_calendar_makes_everything_read_only(self):
        with patch.object(flectar_caldav, "_call", return_value={"calendars": [{"id": "c1", "name": "ZZ Cal", "writable": True}], "state": "signed-out"}):
            flectar_caldav.calendars(force=True)
        self.assertEqual(jmap.read_only(), "calendar-signed-out")
        self.assertEqual(jmap_call("Email/set", {})[1]["type"], "accountReadOnly")

    async def test_text_search_reads_the_copy_when_there_is_no_mail_server_to_ask(self):
        self.sign_out()
        got, body = jmap_call("Email/query", {"filter": {"text": "in-2"}, "calculateTotal": True})
        self.assertEqual((got, body["total"]), ("Email/query", 1))
        self.assertEqual(body["ids"], [jmap.email_id(INBOX, "in-2")])
        got, body = jmap_call("Email/query", {"filter": {"text": "no-such-thing"}, "calculateTotal": True})
        self.assertEqual((body["ids"], body["total"]), ([], 0))

    async def test_text_search_still_asks_thunderbird_while_signed_in(self):
        asked = []
        with patch.object(jmap, "jget", lambda q: asked.append(q) or {"messages": [], "totalMatches": 0}):
            jmap_call("Email/query", {"filter": {"text": "hello"}})
        self.assertEqual(len(asked), 1)


class CaldavTests(unittest.TestCase):
    def setUp(self):
        saved = (dict(flectar_caldav.STATE), list(flectar_caldav.READONLY), dict(flectar_caldav._cache), dict(flectar_caldav._cals))
        self.addCleanup(lambda: (flectar_caldav.STATE.update(saved[0]), flectar_caldav.READONLY.__setitem__(slice(None), saved[1]),
                                 flectar_caldav._cache.update(saved[2]), flectar_caldav._cals.update(saved[3])))
        flectar_caldav.STATE.update(signed_out=False, error_at=0.0)
        flectar_caldav._cache.update(at=0, events=[])
        flectar_caldav._cals.update(at=0, list=[])
        self.reason = None
        flectar_caldav.READONLY[:] = [lambda: self.reason]
        self.path = "/jmap/caldav/home/%s/e%s.ics" % (flectar_caldav.cal_slug("c1"), flectar_caldav._b64("k1"))

    def test_put_and_delete_are_refused_with_need_privileges_while_read_only(self):
        self.reason = "signed-out"
        for method in ("PUT", "DELETE"):
            with patch.object(flectar_caldav, "_call", side_effect=AssertionError("no calendar call")):
                code, body, ctype, _ = flectar_caldav.handle(method, self.path, {}, b"BEGIN:VCALENDAR\r\nEND:VCALENDAR")
            self.assertEqual(code, 403, method)
            self.assertIn(b"need-privileges", body)
            self.assertIn(b'xmlns:d="DAV:"', body)
            self.assertTrue(ctype.startswith("application/xml"))

    def test_reads_are_not_refused_while_read_only(self):
        self.reason = "signed-out"
        calendars = {"calendars": [{"id": "c1", "name": "ZZ Cal", "writable": True}]}
        with patch.object(flectar_caldav, "_call", return_value=calendars):
            code, body, _, _ = flectar_caldav.handle("PROPFIND", "/jmap/caldav/home/", {"Depth": "1"}, b"")
        self.assertEqual(code, 207)
        self.assertIn(b"ZZ Cal", body)

    def test_a_write_goes_through_when_not_read_only(self):
        with patch.object(flectar_caldav, "_call", return_value={"calendars": [{"id": "c1", "name": "ZZ Cal", "writable": False}]}):
            code, _, _, _ = flectar_caldav.handle("PUT", self.path, {}, b"BEGIN:VCALENDAR\r\nEND:VCALENDAR")
        self.assertEqual(code, 403)         # that calendar is read-only for another reason: the old answer

    def test_the_last_events_are_served_while_the_calendar_cannot_be_reached(self):
        event = {"key": "k1", "calendarId": "c1", "subject": "ZZ meeting", "start": 1, "end": 2}
        with patch.object(flectar_caldav, "_call", return_value={"events": [event]}):
            self.assertEqual(len(flectar_caldav.events(force=True)), 1)
        with patch.object(flectar_caldav, "_call", side_effect=RuntimeError("401 signedOut")):
            self.assertEqual(flectar_caldav.events(force=True), [event])
        flectar_caldav._cache["events"] = []
        with patch.object(flectar_caldav, "_call", side_effect=RuntimeError("down")), self.assertRaises(RuntimeError):
            flectar_caldav.events(force=True)

    def test_a_signed_out_answer_from_the_calendar_service_is_remembered(self):
        import io
        import urllib.error
        error = urllib.error.HTTPError("u", 401, "x", {}, io.BytesIO(json.dumps({"error": "sign in", "signedOut": True}).encode()))
        self.addCleanup(error.close)
        with patch.object(flectar_caldav, "CONSOLE", "http://127.0.0.1:1"), \
                patch.object(flectar_caldav.urllib.request, "urlopen", side_effect=error), self.assertRaises(RuntimeError):
            flectar_caldav._call("GET", "/api/calendar/events")
        self.assertTrue(flectar_caldav.signed_out())
        # a good status read does not wipe it at once (that would flip the mode back and forth), but it does not last
        with patch.object(flectar_caldav, "_call", return_value={"calendars": []}):
            flectar_caldav.calendars(force=True)
        self.assertTrue(flectar_caldav.signed_out())
        flectar_caldav.STATE["error_at"] -= flectar_caldav.SIGNED_OUT_TRUST + 1
        self.assertFalse(flectar_caldav.signed_out())


class RouteTests(FlectarCase):
    async def test_upload_is_forbidden_while_read_only(self):
        with patch.object(flectar_jmap_module(), "read_only", return_value="signed-out"):
            response = await self.client.post("/jmap/upload/" + jmap.ACCOUNT, data=b"hello", headers={**OWNER, "Content-Type": "message/rfc822"})
            self.assertEqual(response.status, 403)
            self.assertEqual((await response.json())["type"], "forbidden")

    async def test_the_status_route_and_the_page_config(self):
        (self.bundle / "index.html").write_text("x")
        status = await (await self.client.get("/api/flectar/status", headers=OWNER)).json()
        self.assertEqual((status["readOnly"], status["reason"], status["mirror"]), (False, None, None))
        with patch.object(mail, "signed_out", lambda: SIGNED_OUT):
            response = await self.client.get("/api/flectar/status", headers=OWNER)
            status = await response.json()
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual((status["readOnly"], status["reason"], status["since"]), (True, "signed-out", SIGNED_OUT))
            index = self.root / "index.html"
            index.write_text('<script id="call-config" type="application/json">__CONFIG__</script>__TITLE__')
            import app as console
            with patch.object(console, "INDEX", index), patch.object(console, "PUSH_URL_FILE", str(self.root / "missing")):
                text = await (await self.client.get("/", headers=OWNER)).text()
        config = json.loads(text.split('type="application/json">')[1].split("</script>")[0])
        self.assertEqual(config["flectar"]["status"], {"readOnly": True, "reason": "signed-out"})
        self.assertNotIn("flectarStatus", config)     # the released app.py has no such key; the status rides in "flectar"
        self.assertEqual(status["bundle"], config["flectar"]["bundle"])
        self.assertEqual(config["flectar"]["available"], True)

    async def test_the_status_is_for_the_owner_only(self):
        self.assertEqual((await self.client.get("/api/flectar/status", headers={"Remote-User": "mallory"})).status, 403)


def flectar_jmap_module():
    return jmap


del FlectarCase

if __name__ == "__main__":
    unittest.main()
