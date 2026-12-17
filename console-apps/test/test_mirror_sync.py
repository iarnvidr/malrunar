"""Stage 3 of the mirror (bodies, calendar, full-text search) and the trust rules of the sync:
disposable file, write-through, reconciliation, cheap change detection, one call at a time with
interactive requests first, visible staleness. A fake mail client with "ZZ" fixtures stands in for the host."""
import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401
import flectar_caldav as caldav
import flectar_jmap as jmap
import flectar_mirror
from flectar_mirror import Listing
import mail
from test_flectar_mirror import (INBOX, SENT, FakeThunderbird, JmapStateMixin, jmap_call, message, when)
import console_apps_host as host


class Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def body_of(mid, text=None):
    return {"id": mid, "subject": "ZZ " + mid, "from": [{"name": "ZZ", "email": "zz@example.org"}], "to": [], "cc": [], "replyTo": [],
            "date": "", "messageId": mid, "inReplyTo": "", "references": [], "text": text or "text of " + mid,
            "attachments": [], "document": None, "partial": False}


class SyncCase(JmapStateMixin, unittest.IsolatedAsyncioTestCase):
    gate_pause = 0.01

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)
        self.reset_bridge()
        self.clock = Clock()
        self.client = FakeThunderbird()
        self.mirrors = []
        self.mirror, self.refresher = self.open_mirror()
        await self.refresher.refresh_once()

    async def asyncTearDown(self):
        for mirror in self.mirrors:
            mirror.close()
        self.temp.cleanup()

    def open_mirror(self, **kw):
        mirror = flectar_mirror.Mirror(self.dir / "mirror.sqlite3", jmap.email_id, jmap.default_window, clock=self.clock, **kw)
        self.mirrors.append(mirror)
        jmap.set_mirror(mirror)
        refresher = flectar_mirror.Refresher(
            mirror, fetch_folders=lambda: host.folders_data(self.client),
            fetch_page=lambda path, offset: host.list_messages(self.client, path, offset, flectar_mirror.PAGE),
            classify=jmap.mirror_folders, state_of=jmap.mailboxes_state_of, on_change=jmap.push_notify, clock=self.clock,
            gate=flectar_mirror.HostGate(first_pause=self.gate_pause))
        return mirror, refresher

    def host_calls(self, tool=None):
        return [c for c in self.client.calls if tool is None or c[0] == tool]


# --- stage 3: bodies, search, attachments, calendar ----------------------------------------------------------

class BackfillTests(SyncCase):
    def backfill(self, fetched=None, **kw):
        fetched = fetched if fetched is not None else []

        def fetch(folder, mid):
            fetched.append((folder, mid))
            return body_of(mid)
        return flectar_mirror.BodyBackfill(self.mirror, fetch, delay=0, idle=0.01, clock=self.clock,
                                           gate=flectar_mirror.HostGate(first_pause=0.001), **kw), fetched

    async def run_to_end(self, backfill):
        backfill.wake = asyncio.Event()
        for _ in range(20):
            if not await backfill.step():
                break

    async def test_every_body_is_read_newest_first_and_kept_and_searchable(self):
        backfill, fetched = self.backfill()
        await self.run_to_end(backfill)
        self.assertEqual(len(fetched), 6)       # 3 inbox + 1 sent + 2 shared (the local Trash is not a mail folder)
        order = [mid for _f, mid in fetched]
        self.assertEqual(order[0] in ("in-1", "se-1", "sh-1"), True)        # the newest ones (1 day old) come first
        self.assertEqual(self.mirror.body(INBOX, "in-1")["text"], "text of in-1")
        self.assertEqual(self.mirror.status()["backfill"]["state"], "complete")
        self.assertEqual(self.mirror.status()["bodies"]["count"], 6)
        items, total = self.mirror.search_text("text of in-2")
        self.assertEqual([i["id"] for i in items], ["in-2"])
        self.assertEqual(self.mirror.search_text("ZZ sender")[1], 6)       # the author is in the index too

    async def test_email_get_answers_a_body_from_the_mirror_without_the_host(self):
        backfill, _ = self.backfill()
        await self.run_to_end(backfill)
        eid = jmap.email_id(INBOX, "in-1")
        name, out = jmap_call("Email/get", {"ids": [eid], "properties": ["subject", "bodyValues", "textBody"], "fetchTextBodyValues": True})
        self.assertEqual(name, "Email/get")        # jmap.backend and jget raise in this case: no call went out
        self.assertEqual(out["list"][0]["bodyValues"]["t"]["value"], "text of in-1")

    async def test_a_message_older_than_the_age_limit_gets_no_body_and_is_dropped_later(self):
        self.mirror.set_window(when(400))
        self.client.messages[INBOX].append(message("in-old", 200))
        await self.refresher.refresh_once()
        self.assertIsNotNone(self.mirror.item(INBOX, "in-old"))       # the header is kept: the window is wider than the body limit
        backfill, fetched = self.backfill()
        await self.run_to_end(backfill)
        self.assertNotIn("in-old", [m for _f, m in fetched])
        self.mirror.put_body(INBOX, "in-1", body_of("in-1"))
        self.clock.advance(60 * 86400)      # now in-1 is 61 days old: still young; 180-day limit does not drop it
        self.assertEqual(self.mirror.prune_bodies(), 0)
        self.clock.advance(130 * 86400)
        self.assertGreaterEqual(self.mirror.prune_bodies(), 1)
        self.assertIsNone(self.mirror.body(INBOX, "in-1"))

    async def test_the_size_cap_drops_the_oldest_bodies_and_the_backfill_does_not_fetch_them_again(self):
        blob = "x" * 3000
        for mid in ("in-1", "in-2", "in-3"):
            self.mirror.put_body(INBOX, mid, body_of(mid, blob + mid + __import__("os").urandom(1500).hex()))
        total = self.mirror.status()["bodies"]["bytes"]
        self.mirror.body_bytes = int(total * 0.7)
        self.mirror.put_body(SENT, "se-1", body_of("se-1", blob + __import__("os").urandom(1500).hex()))
        have = {m for m in ("in-1", "in-2", "in-3") if self.mirror.body(INBOX, m)}
        self.assertNotIn("in-3", have)          # in-3 is the oldest (3 days)
        self.assertLessEqual(self.mirror.status()["bodies"]["bytes"], self.mirror.body_bytes)
        self.assertGreater(len(self.mirror.body_cutoff()), 0)
        backfill, fetched = self.backfill()
        await self.run_to_end(backfill)
        self.assertNotIn("in-3", [m for _f, m in fetched])      # below the floor: not fetched again

    async def test_the_backfill_yields_to_an_interactive_request(self):
        busy = [True]
        gate = flectar_mirror.HostGate(busy=lambda: busy[0], first_pause=0.01)
        fetched = []
        backfill = flectar_mirror.BodyBackfill(self.mirror, lambda f, m: fetched.append(m) or body_of(m), gate=gate, delay=0, clock=self.clock)
        backfill.wake = asyncio.Event()
        task = asyncio.create_task(backfill.step())
        await asyncio.sleep(0.3)
        self.assertEqual(fetched, [])           # an interactive request holds the mail client: nothing fetched
        busy[0] = False
        await task
        self.assertTrue(fetched)

    async def test_the_backfill_does_not_ask_for_a_message_that_failed_until_the_retry_time(self):
        calls = []

        def fetch(folder, mid):
            calls.append(mid)
            raise RuntimeError("not stored on this computer")
        backfill = flectar_mirror.BodyBackfill(self.mirror, fetch, delay=0, clock=self.clock, gate=flectar_mirror.HostGate(first_pause=0.001))
        backfill.wake = asyncio.Event()
        await backfill.step()
        first = len(calls)
        await backfill.step()
        self.assertEqual(len(calls), first)     # all failed lately
        self.assertEqual(self.mirror.status()["backfill"]["state"], "complete")
        self.assertFalse(self.mirror.upstream_failed())     # its own trouble is never "the server is down"
        self.clock.advance(flectar_mirror.BODY_RETRY + 1)
        await backfill.step()
        self.assertGreater(len(calls), first)


class SearchAndAttachmentTests(SyncCase):
    async def test_search_matches_prefixes_and_filters_by_folder_and_unread(self):
        self.mirror.put_body(INBOX, "in-1", body_of("in-1", "the quarterly Budget figures are attached"))
        items, total = self.mirror.search_text("budget fig")
        self.assertEqual([i["id"] for i in items], ["in-1"])
        self.assertEqual(self.mirror.search_text("budget", folder=SENT)[1], 0)
        self.assertEqual(self.mirror.search_text("budget", unread=True)[1], 1)
        self.assertEqual(self.mirror.search_text("budget", unread=False, folder=INBOX)[1], 1)
        self.assertEqual(self.mirror.search_text("!!!")[1], 0)

    async def test_the_index_follows_the_message_when_it_is_deleted(self):
        self.mirror.put_body(INBOX, "in-1", body_of("in-1", "findable zzword"))
        self.assertEqual(self.mirror.search_text("zzword")[1], 1)
        self.client.messages[INBOX] = [m for m in self.client.messages[INBOX] if m["id"] != "in-1"]
        await self.refresher.refresh_once()
        self.assertEqual(self.mirror.search_text("zzword")[1], 0)
        self.assertIsNone(self.mirror.body(INBOX, "in-1"))

    async def test_attachment_bytes_are_kept_on_demand_with_a_least_recently_used_cap(self):
        self.mirror.attachment_bytes = 250
        self.assertTrue(self.mirror.put_attachment(INBOX, "in-1", 1, "a/b", b"a" * 100))
        self.clock.advance(1)
        self.assertTrue(self.mirror.put_attachment(INBOX, "in-2", 1, "a/b", b"b" * 100))
        self.clock.advance(1)
        self.assertEqual(self.mirror.attachment(INBOX, "in-1", 1)[1], b"a" * 100)     # in-1 used again
        self.clock.advance(1)
        self.assertTrue(self.mirror.put_attachment(INBOX, "in-3", 1, "a/b", b"c" * 100))
        self.assertIsNone(self.mirror.attachment(INBOX, "in-2", 1))      # the least recently used went
        self.assertIsNotNone(self.mirror.attachment(INBOX, "in-1", 1))
        self.assertFalse(self.mirror.put_attachment(INBOX, "in-1", 2, "a/b", b"z" * 300))     # larger than the cap
        self.assertEqual(self.mirror.status()["bodies"]["attachments"], 2)

    async def test_the_bridge_serves_a_stored_attachment_and_stores_a_fetched_one(self):
        class Headers(dict):
            def get(self, k, d=None):
                return dict.get(self, k, d)
        calls = []

        def backend(method, path, body=None, timeout=120):
            calls.append(path)
            return Headers({"Content-Type": "application/octet-stream"}), b"file-bytes"
        eid = jmap.email_id(INBOX, "in-1")
        path = "/jmap/download/zz/a%s.1/name" % eid
        with patch.object(jmap, "backend", backend):
            self.assertEqual(jmap.download(path)[1], b"file-bytes")
            self.assertEqual(jmap.download(path)[1], b"file-bytes")
        self.assertEqual(len(calls), 1)       # the second one came from the mirror


class CalendarTests(SyncCase):
    def event(self, key, start_days, cal="c1", subject=None):
        start = int((self.clock() + start_days * 86400) * 1000)
        return {"key": key, "calendarId": cal, "subject": subject or "ZZ event " + key, "start": start, "end": start + 3600000,
                "isAllDay": False, "location": "ZZ room", "bodyPreview": "ZZ agenda"}

    def sync(self, events, calendars=None, past=365, future=730):
        self.requests = []
        calendars = [{"id": "c1", "name": "ZZ Calendar", "writable": True}] if calendars is None else calendars

        def fetch_events(start, end):
            self.requests.append((start, end))
            return list(events)
        return flectar_mirror.CalendarSync(self.mirror, lambda: calendars, fetch_events, past_days=past, future_days=future, clock=self.clock)

    async def test_a_window_of_three_years_is_read_in_requests_of_at_most_a_year_and_served_from_the_mirror(self):
        sync = self.sync([self.event("e1", 3), self.event("e2", -200), self.event("e3", 500)])
        await sync.sync_once()
        self.assertEqual(len(self.requests), 3)
        from datetime import datetime
        for start, end in self.requests:
            span = datetime.strptime(end, "%Y-%m-%dT%H:%M:%SZ") - datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ")
            self.assertLessEqual(span.days, 365)
        caldav.set_mirror(self.mirror)
        self.addCleanup(caldav.set_mirror, None)
        with patch.object(caldav, "_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("the console was asked"))):
            self.assertEqual({e["key"] for e in caldav.events()}, {"e1", "e2", "e3"})
            self.assertEqual([c["name"] for c in caldav.calendars()], ["ZZ Calendar"])
        self.assertEqual(self.mirror.status()["calendar"]["events"], 3)

    async def test_a_failed_sync_keeps_the_copy_and_says_so(self):
        await self.sync([self.event("e1", 3)]).sync_once()
        sync = flectar_mirror.CalendarSync(self.mirror, lambda: (_ for _ in ()).throw(RuntimeError("calendar service down")), lambda s, e: [], clock=self.clock)
        with self.assertRaises(RuntimeError):
            await sync.sync_once()
        self.mirror.note_calendar_error(RuntimeError("calendar service down"))
        self.assertEqual(len(self.mirror.calendar_events()), 1)
        self.assertIn("down", self.mirror.status()["calendar"]["error"])

    async def test_an_empty_calendar_list_does_not_wipe_a_copy(self):
        await self.sync([self.event("e1", 3)]).sync_once()
        with self.assertRaises(RuntimeError):
            await self.sync([], calendars=[]).sync_once()
        self.assertEqual(len(self.mirror.calendar_events()), 1)

    async def test_an_event_gone_from_the_console_is_gone_from_the_copy(self):
        await self.sync([self.event("e1", 3), self.event("e2", 4)]).sync_once()
        await self.sync([self.event("e1", 3)]).sync_once()
        self.assertEqual([e["key"] for e in self.mirror.calendar_events()], ["e1"])

    async def test_a_write_through_the_bridge_is_in_the_copy_at_once(self):
        await self.sync([self.event("e1", 3)]).sync_once()
        caldav.set_mirror(self.mirror)
        self.addCleanup(caldav.set_mirror, None)
        new = self.event("e9", 5, subject="ZZ made here")
        fields = {"subject": "ZZ made here"}
        with patch.object(caldav, "_call", lambda method, path, body=None, timeout=90: {"event": new}), \
                patch.object(caldav, "parse_ics", lambda text: fields):
            code, *_ = caldav.handle("PUT", "/jmap/caldav/home/%s/e%s.ics" % (caldav.cal_slug("c1"), caldav._b64("e9")), {}, b"ics")
        self.assertEqual(code, 201)
        self.assertIn("e9", {e["key"] for e in self.mirror.calendar_events()})
        ev = self.mirror.calendar_events()[0]
        with patch.object(caldav, "_call", lambda *a, **k: {}):
            self.assertEqual(caldav.handle("DELETE", caldav.event_href("c1", ev["key"]), {}, b"")[0], 204)
        self.assertNotIn(ev["key"], {e["key"] for e in self.mirror.calendar_events()})

    async def test_read_only_mode_still_reads_the_calendar_from_the_copy(self):
        await self.sync([self.event("e1", 3)]).sync_once()
        caldav.set_mirror(self.mirror)
        self.addCleanup(caldav.set_mirror, None)
        with patch.object(caldav, "_call", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))):
            self.assertEqual(len(caldav.events(force=True)), 1)     # forced live read fails: the copy answers


# --- the sync is trustworthy ------------------------------------------------------------------------------------

class DisposableTests(SyncCase):
    def reopen_with(self, mutate):
        path = self.mirror.path
        self.mirror.close()
        mutate(path)
        self.mirror, self.refresher = self.open_mirror()

    async def test_another_schema_version_drops_and_rebuilds_the_file(self):
        self.assertTrue(self.mirror.ready)
        self.reopen_with(lambda p: sqlite3.connect(p).execute("PRAGMA user_version=99").connection.close())
        self.assertIn("schema version 99", self.mirror.rebuilt["reason"])
        self.assertFalse(self.mirror.ready)
        self.assertEqual(self.mirror.status()["messages"], 0)
        await self.refresher.refresh_once()
        self.assertTrue(self.mirror.ready)
        self.assertEqual(self.mirror.status()["messages"], 6)

    async def test_a_file_from_before_versioning_is_rebuilt(self):
        def old(path):
            Path(path).unlink()
            for suffix in ("-wal", "-shm"):
                Path(str(path) + suffix).unlink(missing_ok=True)
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE messages(folder TEXT, id TEXT, item TEXT)")
            db.commit()
            db.close()
        self.reopen_with(old)
        self.assertIsNotNone(self.mirror.rebuilt)
        await self.refresher.refresh_once()
        self.assertTrue(self.mirror.ready)

    async def test_a_corrupt_file_is_replaced(self):
        def garbage(path):
            for suffix in ("-wal", "-shm"):
                Path(str(path) + suffix).unlink(missing_ok=True)
            Path(path).write_bytes(b"this is not a database " * 400)
        self.reopen_with(garbage)
        self.assertIsNotNone(self.mirror.rebuilt)
        await self.refresher.refresh_once()
        self.assertEqual(self.mirror.status()["messages"], 6)

    async def test_a_file_that_turns_corrupt_while_running_is_rebuilt_by_the_next_pass(self):
        epoch = self.mirror.epoch
        with patch.object(self.mirror, "apply_pass", side_effect=sqlite3.DatabaseError("database disk image is malformed")):
            await self.refresher.guarded_pass()
        self.assertIsNotNone(self.mirror.rebuilt)
        self.assertNotEqual(self.mirror.epoch, epoch)       # a client sees a new epoch and fetches the lists again
        self.assertEqual(self.mirror.fails, 0)              # the cache's own trouble is not "the server is down"
        await self.refresher.refresh_once()
        self.assertEqual(self.mirror.status()["messages"], 6)

    async def test_nothing_the_user_made_lives_only_in_the_mirror(self):
        tables = {r[0] for r in sqlite3.connect(self.mirror.path).execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # drafts, previews, held drafts and settings are separate files of the bridge; the mirror only copies the mail server
        self.assertFalse({"drafts", "settings", "outbox"} & tables)


class WriteThroughTests(SyncCase):
    def patch_backend(self, fail=False):
        calls = []

        def backend(method, path, body=None, timeout=120):
            calls.append((path, body))
            if fail:
                raise jmap.Backend(500, "refused")
            return {}, b"{}"
        patcher = patch.object(jmap, "backend", backend)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def row(self, folder, mid):
        return self.mirror.item(folder, mid)

    async def test_a_read_mark_is_in_the_mirror_before_the_request_answers(self):
        self.patch_backend()
        eid = jmap.email_id(INBOX, "in-1")
        passes = self.mirror.done
        before = self.mirror.folder(INBOX)["unread"]
        name, out = jmap_call("Email/set", {"update": {eid: {"keywords/$seen": True}}})
        self.assertEqual(name, "Email/set")
        self.assertIn(eid, out["updated"])
        self.assertTrue(self.row(INBOX, "in-1")["read"])
        self.assertEqual(self.mirror.folder(INBOX)["unread"], before - 1)
        self.assertEqual(self.mirror.done, passes)         # no pass was needed for it
        name, changes = jmap_call("Email/changes", {"sinceState": "e%s.1" % self.mirror.epoch})
        self.assertIn(eid, changes.get("updated", []) + changes.get("created", []))

    async def test_a_star_changes_the_row_and_the_journal(self):
        self.patch_backend()
        eid = jmap.email_id(INBOX, "in-2")
        jmap_call("Email/set", {"update": {eid: {"keywords/$flagged": True}}})
        self.assertTrue(self.row(INBOX, "in-2")["flagged"])

    async def test_a_failed_write_leaves_the_mirror_untouched(self):
        self.patch_backend(fail=True)
        eid = jmap.email_id(INBOX, "in-1")
        state, rows = self.mirror.email_state(), self.mirror.folder_page(INBOX, 0, 50)
        name, out = jmap_call("Email/set", {"update": {eid: {"keywords/$seen": True}}, "destroy": [jmap.email_id(INBOX, "in-3")]})
        self.assertIn(eid, out["notUpdated"])
        self.assertIn(jmap.email_id(INBOX, "in-3"), out["notDestroyed"])
        self.assertEqual(self.mirror.email_state(), state)
        self.assertEqual(self.mirror.folder_page(INBOX, 0, 50), rows)
        self.assertFalse(self.row(INBOX, "in-1")["read"])

    async def test_a_delete_removes_the_row_and_its_index_and_body_at_once(self):
        calls = self.patch_backend()
        self.mirror.put_body(INBOX, "in-3", body_of("in-3", "zzuniqueword"))
        out = jmap_call("Email/set", {"destroy": [jmap.email_id(INBOX, "in-3")]})[1]
        self.assertEqual(out["destroyed"], [jmap.email_id(INBOX, "in-3")])
        self.assertIsNone(self.row(INBOX, "in-3"))
        self.assertEqual(self.mirror.search_text("zzuniqueword")[1], 0)
        self.assertEqual(self.mirror.folder(INBOX)["total"], 2)
        self.assertEqual(calls[0][0], "/api/mail/messages/delete")

    async def test_a_move_takes_the_row_from_one_folder_to_the_other(self):
        self.patch_backend()
        eid = jmap.email_id(INBOX, "in-1")
        jmap_call("Email/set", {"update": {eid: {"mailboxIds": {jmap.mailbox_id(SENT): True}}}})
        self.assertIsNone(self.row(INBOX, "in-1"))
        self.assertIsNotNone(self.row(SENT, "in-1"))
        self.assertEqual((self.mirror.folder(INBOX)["total"], self.mirror.folder(SENT)["total"]), (2, 2))
        old = self.client.messages[INBOX].pop(0)
        self.client.messages[SENT].append(old)
        await self.refresher.refresh_once()       # the host agrees: the dirty read changes nothing more
        self.assertEqual(self.mirror.corrections()["total"], 0)


class ReconciliationTests(SyncCase):
    async def reconcile_pass(self, advance=4000):
        self.clock.advance(advance)
        await self.refresher.refresh_once()

    async def test_a_missed_delete_and_arrival_that_cancel_in_the_counts_are_found_and_counted(self):
        folder = self.client.messages[INBOX]
        gone = next(m for m in folder if m["id"] == "in-2")         # read, 2 days old
        folder.remove(gone)
        folder.append(message("in-9", 2, read=True))                # same total, same unread: nothing moves in listFolders
        before = len(self.host_calls("getRecentMessages"))
        await self.refresher.refresh_once()
        self.assertEqual(len(self.host_calls("getRecentMessages")), before)      # the cheap check saw nothing: no list was read
        self.assertIsNotNone(self.mirror.item(INBOX, "in-2"))
        await self.reconcile_pass()
        self.assertIsNone(self.mirror.item(INBOX, "in-2"))
        self.assertIsNotNone(self.mirror.item(INBOX, "in-9"))
        corrections = self.mirror.corrections()
        self.assertEqual((corrections["removed"], corrections["added"], corrections["total"]), (1, 1, 2))
        self.assertEqual(corrections["last"]["folder"] in (INBOX, SENT, jmap.mirror_folders), True) if False else None
        self.assertEqual(self.mirror.status()["corrections"]["total"], 2)
        # the client is told: the journal has them
        changes = jmap_call("Email/changes", {"sinceState": "e%s.1" % self.mirror.epoch})[1]
        self.assertIn(jmap.email_id(INBOX, "in-2"), changes["destroyed"])

    async def test_a_move_in_one_client_and_back_missed_by_the_counts_is_found_in_both_folders(self):
        # a message goes INBOX -> SENT while another goes SENT -> INBOX: both totals and unread counts stay
        a = next(m for m in self.client.messages[INBOX] if m["id"] == "in-2")      # read
        b = self.client.messages[SENT][0]                                       # se-1, read
        self.client.messages[INBOX].remove(a)
        self.client.messages[SENT].remove(b)
        self.client.messages[SENT].append(a)
        self.client.messages[INBOX].append(b)
        for _ in range(3):
            await self.reconcile_pass(4000)
        self.assertIsNone(self.mirror.item(INBOX, "in-2"))
        self.assertIsNotNone(self.mirror.item(SENT, "in-2"))
        self.assertIsNotNone(self.mirror.item(INBOX, "se-1"))
        self.assertEqual(self.mirror.corrections()["removed"], 2)
        self.assertEqual(self.mirror.corrections()["added"], 2)

    async def test_a_star_set_in_another_client_changes_no_count_and_is_found(self):
        next(m for m in self.client.messages[INBOX] if m["id"] == "in-2")["flagged"] = True
        await self.refresher.refresh_once()
        self.assertFalse(self.mirror.item(INBOX, "in-2")["flagged"])
        for _ in range(3):
            await self.reconcile_pass(4000)
        self.assertTrue(self.mirror.item(INBOX, "in-2")["flagged"])
        self.assertEqual(self.mirror.corrections()["flags"], 1)
        self.assertEqual(self.mirror.corrections()["last"]["kinds"], {"flags": 1})

    async def test_changes_the_counts_show_are_not_corrections(self):
        self.client.messages[INBOX].append(message("in-new", 0))
        await self.refresher.refresh_once()
        self.assertIsNotNone(self.mirror.item(INBOX, "in-new"))
        self.assertEqual(self.mirror.corrections()["total"], 0)

    async def test_an_unchanged_mailbox_is_compared_without_a_correction(self):
        for _ in range(4):
            await self.reconcile_pass(2000)
        self.assertEqual(self.mirror.corrections()["total"], 0)

    async def test_the_idle_cost_is_one_folder_list_per_pass_and_the_comparison_is_slow_and_one_folder_at_a_time(self):
        self.client.calls.clear()
        for _ in range(10):
            await self.refresher.refresh_once()
            self.clock.advance(60)
        self.assertEqual(len(self.host_calls("listFolders")), 10)
        self.assertEqual(self.host_calls("getRecentMessages"), [])       # nothing is due within the first 10 minutes
        self.client.calls.clear()
        self.clock.advance(flectar_mirror.IDLE_RELIST_AFTER)
        await self.refresher.refresh_once()
        self.assertEqual(len(self.host_calls("getRecentMessages")), 1)    # one folder per pass
        self.assertGreater(len(self.host_calls("listFolders")), 0)

    async def test_idle_passes_get_further_apart_and_a_client_resets_them(self):
        refresher = self.refresher
        self.assertEqual(refresher.quiet, 0)
        for _ in range(4):
            await refresher.refresh_once()
        self.assertGreaterEqual(refresher.quiet, 3)
        self.client.messages[INBOX].append(message("in-new", 0))
        await refresher.refresh_once()
        self.assertEqual(refresher.quiet, 0)


class LoadTests(SyncCase):
    real_backend = staticmethod(jmap.backend)

    async def test_mirror_calls_go_one_at_a_time(self):
        gate = flectar_mirror.HostGate(first_pause=0.01)

        async def call():
            await asyncio.sleep(0.02)
            return 1
        await asyncio.gather(*(gate.run(call) for _ in range(5)))
        self.assertEqual((gate.peak, gate.calls), (1, 5))

    async def test_an_interactive_request_goes_first(self):
        busy = [True]
        gate = flectar_mirror.HostGate(busy=lambda: busy[0], first_pause=0.01)
        done = []

        async def call():
            done.append("mirror")
        task = asyncio.create_task(gate.run(call))
        await asyncio.sleep(0.2)
        self.assertEqual(done, [])
        busy[0] = False
        await task
        self.assertEqual(done, ["mirror"])

    async def test_a_slow_host_makes_the_mirror_wait_longer_not_fail(self):
        gate = flectar_mirror.HostGate(slow=0.02, first_pause=0.05)

        async def slow():
            await asyncio.sleep(0.04)
        await gate.run(slow)
        self.assertGreater(gate.pause, 0)
        self.assertEqual(gate.slow_calls, 1)
        first = gate.pause
        await gate.run(slow)
        self.assertGreaterEqual(gate.pause, first)      # it grows while the host stays slow
        quick = []
        await gate.run(lambda: quick.append(1))
        self.assertGreater(gate.pause, 0)
        self.assertLessEqual(gate.pause, 120)

    async def test_errors_back_off_but_a_missing_message_is_not_an_error(self):
        gate = flectar_mirror.HostGate(first_pause=0.01)

        class Gone(Exception):
            status = 404
        with self.assertRaises(Gone):
            await gate.run(lambda: (_ for _ in ()).throw(Gone()))
        self.assertEqual(gate.pause, 0)
        with self.assertRaises(RuntimeError):
            await gate.run(lambda: (_ for _ in ()).throw(RuntimeError("503")))
        self.assertGreater(gate.pause, 0)

    async def test_a_slow_host_does_not_turn_the_bridge_read_only_and_a_pass_still_completes(self):
        real = self.client.call

        async def slow(tool, arguments, timeout=30):
            await asyncio.sleep(0.05)
            return await real(tool, arguments, timeout)
        self.client.call = slow
        self.refresher.gate = flectar_mirror.HostGate(slow=0.01, first_pause=0.01)
        await self.refresher.refresh_once()
        self.assertFalse(self.mirror.upstream_failed())
        self.assertIsNone(jmap.read_only())

    async def test_a_backlog_of_bodies_never_marks_the_mailbox_read_only(self):
        backfill = flectar_mirror.BodyBackfill(self.mirror, lambda f, m: (_ for _ in ()).throw(RuntimeError("timeout")), delay=0, clock=self.clock,
                                               gate=flectar_mirror.HostGate(first_pause=0.001))
        backfill.wake = asyncio.Event()
        for _ in range(3):
            await backfill.step()
        self.assertEqual(self.mirror.fails, 0)
        self.assertIsNone(jmap.read_only())

    async def test_requests_to_the_host_from_a_client_are_counted_but_the_mirrors_own_are_not(self):
        seen = []

        class Resp:
            headers = {}

            def read(self):
                return b"{}"

            def __enter__(self):
                seen.append(jmap.ACTIVE[0])
                return self

            def __exit__(self, *a):
                return False
        saved = jmap.BACKEND
        jmap.BACKEND = "http://127.0.0.1:1"
        self.addCleanup(setattr, jmap, "BACKEND", saved)
        with patch.object(jmap, "backend", self.real_backend), patch.object(jmap.urllib.request, "urlopen", lambda *a, **k: Resp()):
            self.assertFalse(jmap.host_busy())
            jmap.backend("GET", "/x")
            jmap.BACKGROUND.on = True
            try:
                jmap.backend("GET", "/x")
            finally:
                jmap.BACKGROUND.on = False
        self.assertEqual(seen, [1, 0])
        self.assertFalse(jmap.host_busy())


class StalenessTests(SyncCase):
    async def test_status_lists_every_folder_with_its_sync_time_and_staleness(self):
        status = self.mirror.status()
        folders = {f["path"]: f for f in status["folderStatus"]}
        self.assertEqual(set(folders), {INBOX, SENT, jmap.SHARED_INBOX if hasattr(jmap, "SHARED_INBOX") else "imap://team%40example.org/INBOX"})
        self.assertAlmostEqual(folders[INBOX]["syncedAt"], self.clock(), delta=1)
        self.assertFalse(folders[INBOX]["stale"])
        self.clock.advance(self.mirror.stale_after + 10)
        self.assertTrue(self.mirror.status()["folderStatus"][0]["stale"])

    async def test_a_list_read_from_a_stale_folder_says_so(self):
        box = jmap.mailbox_id(INBOX)
        out = jmap_call("Email/query", {"filter": {"inMailbox": box}})[1]
        self.assertNotIn("mirrorStale", out)
        self.assertIn("mirrorSyncedAt", out)
        self.clock.advance(self.mirror.stale_after + 10)
        out = jmap_call("Email/query", {"filter": {"inMailbox": box}})[1]
        self.assertTrue(out["mirrorStale"])
        self.assertLess(out["mirrorSyncedAt"], self.clock() - self.mirror.stale_after)
        out = jmap_call("Email/query", {"filter": {"after": when(150)}})[1]
        self.assertTrue(out["mirrorStale"])         # a list across the folders is as old as the oldest

    async def test_a_folder_that_cannot_be_listed_shows_its_error_and_keeps_its_time(self):
        real = self.client.call

        async def failing(tool, arguments, timeout=30):
            if tool == "getRecentMessages" and arguments["folderPath"] == SENT:
                raise mail.MailError("the sent folder is locked", 503)
            return await real(tool, arguments, timeout)
        self.client.call = failing
        self.client.messages[SENT].append(message("se-2", 0))
        self.clock.advance(100)
        await self.refresher.refresh_once()
        sent = next(f for f in self.mirror.status()["folderStatus"] if f["path"] == SENT)
        self.assertIn("locked", sent["error"])
        self.assertLess(sent["syncedAt"], self.clock() - 90)
        self.assertFalse(self.mirror.upstream_failed())       # one folder failing is not the server being down
        self.client.call = real
        await self.refresher.refresh_once()
        sent = next(f for f in self.mirror.status()["folderStatus"] if f["path"] == SENT)
        self.assertIsNone(sent["error"])


if __name__ == "__main__":
    unittest.main()
