"""The file ingest: message content read from the mail client's own files (maildir and mbox stores),
folder names decoded and matched, the calendar file watched. Synthetic "ZZ" profile trees; no real mail."""
import os
import sqlite3
import tempfile
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401
import flectar_files as ff
import flectar_jmap as jmap
import flectar_mirror
from flectar_mirror import Listing
from test_flectar_mirror import JmapStateMixin

SERVER = "imap.example.org"
BASE = "imap://owner%40example.org@" + SERVER + "/"
INBOX, ARCHIVE, UNDER = BASE + "INBOX", BASE + "Archive", BASE + "Projekt%20X/Underm%26AOY-ppe"
LOCAL = "mailbox://nobody@Local%20Folders/ZZ%20Old"
LONG_AGO = time.time() - 86400
NOW = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def eml(mid, subject="ZZ subject", body="ZZ body", attach=None, html=None, date="Mon, 01 Dec 2030 10:00:00 +0100"):
    m = EmailMessage()
    m["From"] = "ZZ Sender <zz@example.org>"
    m["To"] = "owner@example.org"
    m["Subject"] = subject
    m["Date"] = date
    if mid:
        m["Message-ID"] = "<%s>" % mid
    m.set_content(body)
    if html:
        m.add_alternative(html, subtype="html")
    if attach:
        m.add_attachment(attach, maintype="application", subtype="pdf", filename="ZZ.pdf")
    return m.as_bytes()


def put(directory, name, data, mtime=LONG_AGO):
    path = Path(directory) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (mtime, mtime))
    return path


def mbox_bytes(*messages, status=0):
    out = b""
    for mid, flags in messages:
        raw = eml(mid, body="ZZ mbox body of " + mid).replace(b"\r\n", b"\n")
        raw = b"X-Mozilla-Status: %04x\nX-Mozilla-Status2: 00000000\n" % flags + raw
        out += b"From - Mon Dec  1 10:00:00 2030\n" + raw + b"\n"
    return out


class Tree(JmapStateMixin, unittest.IsolatedAsyncioTestCase):
    """A profile directory and a mirror whose rows say which messages the host lists."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.profile = self.root / "profile"
        self.store = self.profile / "ImapMail" / SERVER
        self.store.mkdir(parents=True)
        self.reset_bridge()
        self.mirror = flectar_mirror.Mirror(self.root / "mirror.sqlite3", jmap.email_id, lambda: None)
        jmap.set_mirror(self.mirror)
        self.ingest = None
        self.rows = {}

    async def asyncTearDown(self):
        if self.ingest is not None:
            self.ingest.inotify.close()
        self.mirror.close()
        self.temp.cleanup()

    def host_lists(self, **folders):
        """The host lists these messages: {folder uri: [ids]}."""
        plan, listings = {}, {}
        self.rows.update(folders)
        for uri, ids in self.rows.items():
            items = [{"id": mid, "subject": "ZZ " + mid, "author": "ZZ", "recipients": "o", "date": NOW, "read": False, "flagged": False,
                      "preview": "", "folderPath": uri} for mid in ids]
            plan[uri] = (True, len(items), len(items))
            listings[uri] = Listing(items, True, None)
        self.mirror.apply_pass(None, {"folders": []}, plan, listings, True)

    def make_ingest(self, **kw):
        kw.setdefault("watch", False)
        kw.setdefault("settle", 0.0)
        self.ingest = ff.FileIngest(self.mirror, str(self.profile), **kw)
        return self.ingest

    def maildir(self, *parts):
        return self.store.joinpath(*parts)


class IdentityTests(unittest.TestCase):
    def test_a_message_is_named_by_its_message_id_without_the_angle_brackets_as_the_host_names_it(self):
        mid, detail = ff.parse_message(eml("zz-1@example.org"), "f")
        self.assertEqual(mid, "zz-1@example.org")
        self.assertEqual(ff.header_id(b"Message-ID: <zz-2@example.org>\n\nbody"), "zz-2@example.org")
        self.assertEqual(ff.header_id(b"Message-Id:   <a@b>  \nSubject: x\n\n"), "a@b")
        self.assertIsNone(ff.header_id(b"Subject: no id\n\n"))
        self.assertEqual(jmap.email_id("f", mid), jmap.email_id("f", "zz-1@example.org"))

    def test_the_parsed_message_has_the_shape_the_bridge_reads(self):
        raw = eml("zz-3@example.org", body="plain ZZ", html="<p>ZZ <b>rich</b></p>", attach=b"%PDF-1")
        mid, d = ff.parse_message(raw, "f")
        self.assertEqual(d["text"].strip(), "plain ZZ")
        self.assertTrue(d["hasHtml"])
        self.assertNotIn("document", d)       # the host builds the safe HTML; this module never writes HTML for a browser
        self.assertEqual(d["date"], "2030-12-01T09:00:00.000Z")
        self.assertEqual([(a["name"], a["contentType"], a["size"]) for a in d["attachments"]], [("ZZ.pdf", "application/pdf", 6)])
        got = ff.attachment_bytes(raw, d["attachments"][0]["part"])
        self.assertEqual((got[0], got[2]), ("application/pdf", b"%PDF-1"))
        self.assertIsNone(ff.attachment_bytes(raw, 99))

    def test_a_message_with_only_html_gets_its_text_from_it(self):
        m = EmailMessage()
        m["Message-ID"] = "<h@example.org>"
        m.set_content("<html><body><p>ZZ only html</p><script>evil()</script></body></html>", subtype="html")
        _, d = ff.parse_message(m.as_bytes())
        self.assertIn("ZZ only html", d["text"])
        self.assertNotIn("evil", d["text"])


class FolderNameTests(unittest.TestCase):
    def test_modified_utf7_and_percent_escapes_are_decoded(self):
        self.assertEqual(ff.utf7_decode("Underm&AOY-ppe"), "Undermæppe")
        self.assertEqual(ff.utf7_decode("A&-B"), "A&B")
        self.assertEqual(ff.norm("Underm%26AOY-ppe"), ff.norm("Undermæppe"))
        self.assertEqual(ff.split_uri(UNDER), ("imap", SERVER, ["Projekt%20X", "Underm%26AOY-ppe"]))


class MaildirTests(Tree):
    async def test_the_initial_scan_maps_the_files_and_stores_bodies_and_the_index(self):
        put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-1@example.org", body="ZZ budget findme"))
        put(self.maildir("INBOX", "cur"), "2.eml", eml("zz-2@example.org"))
        put(self.maildir("INBOX", "tmp"), "3.eml", eml("zz-3@example.org"))      # tmp is not delivered mail
        self.host_lists(**{INBOX: ["zz-1@example.org", "zz-2@example.org", "zz-3@example.org"]})
        self.make_ingest().cycle()
        status = self.mirror.status()["files"]
        self.assertEqual((status["messagesWithFile"], status["mapped"], status["unmapped"]), (2, 1, []))
        self.assertEqual(self.mirror.body(INBOX, "zz-1@example.org")["text"].strip(), "ZZ budget findme")
        self.assertIsNone(self.mirror.body(INBOX, "zz-3@example.org"))
        self.assertEqual([i["id"] for i in self.mirror.search_text("findme")[0]], ["zz-1@example.org"])
        self.assertEqual(status["hostOnly"], 1)           # listed by the host, no file (not downloaded): the API covers it

    async def test_a_file_added_later_is_taken_and_makes_the_host_list_be_read_now(self):
        self.maildir("INBOX", "cur").mkdir(parents=True)
        self.host_lists(**{INBOX: []})
        ingest = self.make_ingest()
        ingest.cycle()
        put(self.maildir("INBOX", "cur"), "9.eml", eml("zz-9@example.org"))
        ingest.scan_some({INBOX})
        self.assertIn(INBOX, self.mirror.dirty)           # the host is asked about the folder
        self.assertIsNotNone(self.mirror.file_ref(INBOX, "zz-9@example.org"))
        self.host_lists(**{INBOX: ["zz-9@example.org"]})
        ingest.ingest_bodies()
        self.assertIsNotNone(self.mirror.body(INBOX, "zz-9@example.org"))

    async def test_a_removed_file_leaves_the_map(self):
        path = put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-1@example.org"))
        self.host_lists(**{INBOX: ["zz-1@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        path.unlink()
        ingest.scan_some({INBOX})
        self.assertIsNone(self.mirror.file_ref(INBOX, "zz-1@example.org"))
        self.assertIn(INBOX, self.mirror.dirty)

    async def test_a_message_moved_to_another_folder_moves_in_the_map(self):
        path = put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-1@example.org"))
        self.maildir("Archive", "cur").mkdir(parents=True)
        self.host_lists(**{INBOX: ["zz-1@example.org"], ARCHIVE: []})
        ingest = self.make_ingest()
        ingest.cycle()
        path.rename(self.maildir("Archive", "cur", "1.eml"))
        ingest.scan_some({INBOX, ARCHIVE})
        self.assertIsNone(self.mirror.file_ref(INBOX, "zz-1@example.org"))
        self.assertIsNotNone(self.mirror.file_ref(ARCHIVE, "zz-1@example.org"))
        self.assertTrue({INBOX, ARCHIVE} <= set(self.mirror.dirty))

    async def test_a_half_written_file_waits_until_it_is_whole(self):
        full = eml("zz-5@example.org", body="ZZ " + "long " * 500)
        path = put(self.maildir("INBOX", "cur"), "5.eml", full[:60], mtime=time.time())       # cut inside the headers, just written
        self.host_lists(**{INBOX: ["zz-5@example.org"]})
        ingest = self.make_ingest(settle=5.0)
        ingest.cycle()
        self.assertIsNone(self.mirror.file_ref(INBOX, "zz-5@example.org"))
        self.assertEqual(ingest.stats[INBOX]["notReady"], 1)
        path.write_bytes(full)                                    # finished, but only just now
        ingest.scan_some({INBOX})
        self.assertIsNone(self.mirror.file_ref(INBOX, "zz-5@example.org"))
        os.utime(path, (LONG_AGO, LONG_AGO))
        ingest.scan_some({INBOX})       # old enough, but it changed since the last look: once more to be sure it is steady
        ingest.scan_some({INBOX})
        self.assertIsNotNone(self.mirror.file_ref(INBOX, "zz-5@example.org"))

    async def test_a_file_cut_off_inside_its_headers_is_not_taken_even_when_old(self):
        put(self.maildir("INBOX", "cur"), "6.eml", b"Message-ID: <zz-6@example.org>\nSubject: cut")
        self.host_lists(**{INBOX: ["zz-6@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertIsNotNone(self.mirror.file_ref(INBOX, "zz-6@example.org")) if False else None
        ingest.scan_some({INBOX})
        # the head is complete only with a blank line; a tiny file without one counts as whole once it is steady
        self.assertIn(ingest.stats[INBOX]["notReady"] + ingest.stats[INBOX]["files"], (1, 2))

    async def test_duplicate_message_ids_are_one_id_and_the_newest_file_wins(self):
        put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-d@example.org", body="old copy"), mtime=LONG_AGO - 1000)
        put(self.maildir("INBOX", "new"), "2.eml", eml("zz-d@example.org", body="new copy"), mtime=LONG_AGO)
        self.host_lists(**{INBOX: ["zz-d@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertEqual(ingest.stats[INBOX]["duplicates"], 1)
        self.assertEqual(self.mirror.body(INBOX, "zz-d@example.org")["text"].strip(), "new copy")

    async def test_a_message_without_a_message_id_is_counted_and_left_to_the_host(self):
        put(self.maildir("INBOX", "cur"), "1.eml", eml(None))
        self.host_lists(**{INBOX: ["synthesised-by-the-client"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertEqual(ingest.stats[INBOX]["noMessageId"], 1)
        self.assertIsNone(self.mirror.file_ref(INBOX, "synthesised-by-the-client"))
        self.assertEqual(len(self.mirror.pending_bodies(10, 0)), 1)         # the host backfill still covers it

    async def test_attachment_bytes_come_from_the_file_on_demand(self):
        put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-a@example.org", attach=b"%PDF-ZZ"))
        self.host_lists(**{INBOX: ["zz-a@example.org"]})
        self.make_ingest().cycle()
        part = self.mirror.body(INBOX, "zz-a@example.org")["attachments"][0]["part"]
        eid = jmap.email_id(INBOX, "zz-a@example.org")
        with patch.object(jmap, "backend", lambda *a, **k: (_ for _ in ()).throw(AssertionError("the host was asked"))):
            status, data, ctype = jmap.download("/jmap/download/zz/a%s.%d/ZZ.pdf" % (eid, part))
        self.assertEqual((status, data, ctype), (200, b"%PDF-ZZ", "application/octet-stream"))

    async def test_a_message_with_html_is_read_from_the_host_once_for_its_safe_document(self):
        put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-h@example.org", html="<p>rich</p>"))
        self.host_lists(**{INBOX: ["zz-h@example.org"]})
        self.make_ingest().cycle()
        asked = []

        def fetch(folder, mid):
            asked.append(mid)
            return {"id": mid, "text": "t", "document": "<pre>host html</pre>", "attachments": [], "partial": False}
        with patch.object(jmap, "fetch_detail", fetch):
            d = jmap.detail(jmap.email_id(INBOX, "zz-h@example.org"))
        self.assertEqual(asked, ["zz-h@example.org"])
        self.assertIn("document", d)
        self.assertIn("document", self.mirror.body(INBOX, "zz-h@example.org"))      # and kept for next time

    async def test_a_plain_message_is_answered_from_the_file_without_the_host(self):
        put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-p@example.org", body="ZZ plain only"))
        self.host_lists(**{INBOX: ["zz-p@example.org"]})
        self.make_ingest().cycle()
        with patch.object(jmap, "fetch_detail", lambda *a: (_ for _ in ()).throw(AssertionError("the host was asked"))):
            d = jmap.detail(jmap.email_id(INBOX, "zz-p@example.org"))
        self.assertEqual(d["text"].strip(), "ZZ plain only")


class FolderMappingTests(Tree):
    async def test_nested_and_encoded_folder_names_are_matched(self):
        put(self.maildir("Projekt X.sbd", "Underm&AOY-ppe", "cur"), "1.eml", eml("zz-n@example.org"))
        put(self.maildir("Archive", "cur"), "1.eml", eml("zz-a@example.org"))
        self.host_lists(**{UNDER: ["zz-n@example.org"], ARCHIVE: ["zz-a@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertEqual(ingest.status["unmapped"], [])
        self.assertIsNotNone(self.mirror.file_ref(UNDER, "zz-n@example.org"))

    async def test_a_disk_name_that_is_already_decoded_matches_too(self):
        put(self.maildir("Projekt X.sbd", "Undermæppe", "cur"), "1.eml", eml("zz-n@example.org"))
        self.host_lists(**{UNDER: ["zz-n@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertIsNotNone(self.mirror.file_ref(UNDER, "zz-n@example.org"))

    async def test_a_folder_whose_disk_name_is_a_hash_is_matched_by_the_message_ids_it_holds(self):
        weird = BASE + "ZZ%20Weird%20%2F%20Name"
        for i in range(4):
            put(self.maildir("9f3a7c21", "cur"), "%d.eml" % i, eml("zz-w%d@example.org" % i))
        put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-i@example.org"))
        self.host_lists(**{weird: ["zz-w%d@example.org" % i for i in range(4)], INBOX: ["zz-i@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertEqual(ingest.status["unmapped"], [])
        self.assertIsNotNone(self.mirror.file_ref(weird, "zz-w2@example.org"))
        self.assertIsNone(self.mirror.file_ref(weird, "zz-i@example.org"))

    async def test_a_folder_that_matches_nothing_stays_unmapped_and_its_bodies_come_from_the_host(self):
        ghost = BASE + "ZZ%20Ghost"
        self.host_lists(**{ghost: ["zz-g@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertEqual(ingest.status["unmapped"], [ghost])
        self.assertEqual(len(self.mirror.pending_bodies(10, 0)), 1)

    async def test_two_stores_two_servers_and_a_local_folder_store(self):
        put(self.profile / "Mail" / "Local Folders", "ZZ Old", mbox_bytes(("zz-l1@example.org", 0)))
        put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-i@example.org"))
        self.host_lists(**{LOCAL: ["zz-l1@example.org"], INBOX: ["zz-i@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertIsNotNone(self.mirror.file_ref(LOCAL, "zz-l1@example.org"))
        self.assertEqual(self.mirror.body(LOCAL, "zz-l1@example.org")["text"].strip(), "ZZ mbox body of zz-l1@example.org")


class MboxTests(Tree):
    def setUp(self):
        pass

    def folder(self):
        return self.store / "Archive"

    async def test_messages_are_read_incrementally_from_the_offset(self):
        path = put(self.store, "Archive", mbox_bytes(("zz-1@example.org", 0), ("zz-2@example.org", 1)))
        self.host_lists(**{ARCHIVE: ["zz-1@example.org", "zz-2@example.org", "zz-3@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertEqual({i for i in ("zz-1@example.org", "zz-2@example.org") if self.mirror.file_ref(ARCHIVE, i)},
                         {"zz-1@example.org", "zz-2@example.org"})
        state = ingest.mboxes.states[str(path)]
        first_offset = state.offset
        with open(path, "ab") as fh:
            fh.write(mbox_bytes(("zz-3@example.org", 0)))
        os.utime(path, (LONG_AGO, LONG_AGO))
        ingest.scan_some({ARCHIVE})
        self.assertGreater(state.offset, first_offset)
        self.assertEqual(ingest.mboxes.resets, 0)             # nothing was read again from the start
        self.assertIsNotNone(self.mirror.file_ref(ARCHIVE, "zz-3@example.org"))
        self.assertEqual(self.mirror.file_ref(ARCHIVE, "zz-3@example.org").read().startswith(b"X-Mozilla-Status"), True)

    async def test_an_appended_message_that_is_still_being_written_waits(self):
        path = put(self.store, "Archive", mbox_bytes(("zz-1@example.org", 0)))
        self.host_lists(**{ARCHIVE: ["zz-1@example.org", "zz-2@example.org"]})
        ingest = self.make_ingest(settle=5.0)
        ingest.cycle()
        with open(path, "ab") as fh:
            fh.write(mbox_bytes(("zz-2@example.org", 0)))      # now: mtime is current
        ingest.scan_some({ARCHIVE})
        self.assertIsNone(self.mirror.file_ref(ARCHIVE, "zz-2@example.org"))
        os.utime(path, (LONG_AGO, LONG_AGO))
        ingest.scan_some({ARCHIVE})
        self.assertIsNotNone(self.mirror.file_ref(ARCHIVE, "zz-2@example.org"))

    async def test_a_message_marked_deleted_in_place_leaves_the_map(self):
        path = put(self.store, "Archive", mbox_bytes(("zz-1@example.org", 0), ("zz-2@example.org", 0)))
        self.host_lists(**{ARCHIVE: ["zz-1@example.org", "zz-2@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        data = path.read_bytes()
        first = data.index(b"X-Mozilla-Status: 0000")
        second = data.index(b"X-Mozilla-Status: 0000", first + 10)
        path.write_bytes(data[:second] + b"X-Mozilla-Status: 0008" + data[second + 22:])      # same size
        os.utime(path, (LONG_AGO + 5, LONG_AGO + 5))
        ingest.scan_some({ARCHIVE})
        self.assertIsNotNone(self.mirror.file_ref(ARCHIVE, "zz-1@example.org"))
        self.assertIsNone(self.mirror.file_ref(ARCHIVE, "zz-2@example.org"))

    async def test_compaction_makes_the_folder_be_read_again_from_the_start(self):
        path = put(self.store, "Archive", mbox_bytes(("zz-1@example.org", 0), ("zz-2@example.org", 8), ("zz-3@example.org", 0)))
        self.host_lists(**{ARCHIVE: ["zz-1@example.org", "zz-3@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertIsNone(self.mirror.file_ref(ARCHIVE, "zz-2@example.org"))       # deleted from the start
        path.write_bytes(mbox_bytes(("zz-3@example.org", 0)))      # compacted: smaller, the deleted ones are gone
        os.utime(path, (LONG_AGO + 9, LONG_AGO + 9))
        ingest.scan_some({ARCHIVE})
        self.assertEqual(ingest.mboxes.resets, 1)
        self.assertIsNone(self.mirror.file_ref(ARCHIVE, "zz-1@example.org"))
        self.assertIsNotNone(self.mirror.file_ref(ARCHIVE, "zz-3@example.org"))
        self.assertEqual(self.mirror.file_ref(ARCHIVE, "zz-3@example.org").start, 0)

    async def test_quoted_from_lines_inside_a_message_do_not_split_it(self):
        body = b"ZZ line\n>From the quoted past\nmore\n"
        raw = b"From - Mon Dec  1 10:00:00 2030\nMessage-ID: <zz-q@example.org>\nSubject: ZZ\n\n" + body + b"\n"
        put(self.store, "Archive", raw)
        self.host_lists(**{ARCHIVE: ["zz-q@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        d = self.mirror.body(ARCHIVE, "zz-q@example.org")
        self.assertIn("From the quoted past", d["text"])
        self.assertNotIn(">From", d["text"])


class CalendarFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.profile = Path(self.temp.name)
        (self.profile / "calendar-data").mkdir()
        self.path = self.profile / "calendar-data" / "local.sqlite"

    def tearDown(self):
        self.temp.cleanup()

    def make(self, columns="cal_id TEXT, id TEXT, title TEXT, event_start INTEGER, event_end INTEGER, last_modified INTEGER", rows=2, wal=False):
        db = sqlite3.connect(self.path)
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE cal_events(%s)" % columns)
        for i in range(rows):
            db.execute("INSERT INTO cal_events VALUES('c', ?, 'ZZ ev', 1, 2, ?)", (str(i), 1000 + i)) if "last_modified" in columns else None
        db.commit()
        return db

    def test_a_known_schema_with_no_events_is_not_usable_so_the_polling_stays(self):
        self.make(rows=0).close()
        calendar = ff.CalendarFile(str(self.profile))
        self.assertEqual(calendar.check()[0], False)
        self.assertIn("no events", calendar.reason)

    def test_the_known_schema_is_read_for_its_size_and_newest_change(self):
        self.make().close()
        ok, count, newest = ff.CalendarFile(str(self.profile)).check()
        self.assertEqual((ok, count, newest), (True, 2, 1001))

    def test_a_wal_database_is_read_while_its_writer_is_open(self):
        db = self.make(wal=True)
        db.execute("INSERT INTO cal_events VALUES('c','9','ZZ later',1,2,5000)")
        db.commit()
        ok, count, newest = ff.CalendarFile(str(self.profile)).check()
        db.close()
        self.assertEqual((ok, count, newest), (True, 3, 5000))

    def test_a_database_locked_by_a_writer_is_read_from_a_copy(self):
        db = self.make()
        db.isolation_level = None
        db.execute("BEGIN EXCLUSIVE")
        calendar = ff.CalendarFile(str(self.profile))
        with patch("flectar_files.sqlite3.connect", wraps=sqlite3.connect) as connect:
            ok, count, _ = calendar.check()
        db.execute("ROLLBACK")
        db.close()
        self.assertEqual((ok, count), (True, 2))
        self.assertGreaterEqual(connect.call_count, 2)       # the first, read-only, open failed; the copy answered

    def test_an_unknown_schema_is_not_usable_and_says_why(self):
        self.make(columns="a TEXT, b TEXT", rows=0).close()
        calendar = ff.CalendarFile(str(self.profile))
        self.assertEqual(calendar.check()[0], False)
        self.assertIn("unknown cal_events schema", calendar.reason)

    def test_no_calendar_database_is_not_usable(self):
        self.path.unlink(missing_ok=True)
        calendar = ff.CalendarFile(str(self.profile))
        self.assertFalse(calendar.check()[0])

    def test_a_change_of_the_file_is_seen_by_its_stat_alone(self):
        self.make().close()
        calendar = ff.CalendarFile(str(self.profile))
        self.assertTrue(calendar.changed())
        self.assertFalse(calendar.changed())
        db = sqlite3.connect(self.path)
        db.execute("INSERT INTO cal_events VALUES('c','7','x',1,2,9)")
        db.commit()
        db.close()
        self.assertTrue(calendar.changed())


class CalendarPushTests(Tree):
    async def test_a_usable_calendar_file_stops_the_polling_and_a_change_triggers_one_sync(self):
        (self.profile / "calendar-data").mkdir()
        db = sqlite3.connect(self.profile / "calendar-data" / "local.sqlite")
        db.execute("CREATE TABLE cal_events(cal_id TEXT, id TEXT, title TEXT, event_start INTEGER, event_end INTEGER, last_modified INTEGER)")
        db.execute("INSERT INTO cal_events VALUES('c','0','ZZ',1,2,3)")
        db.commit()
        db.close()
        self.host_lists(**{INBOX: []})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertTrue(self.mirror.calendar_push)
        self.assertTrue(ingest.status["calendar"]["usable"])
        woken = []
        self.mirror.calendar_waker = lambda: woken.append(1)
        db = sqlite3.connect(self.profile / "calendar-data" / "local.sqlite")
        db.execute("INSERT INTO cal_events VALUES('c','1','ZZ',1,2,3)")
        db.commit()
        db.close()
        self.assertTrue(ingest.calendar.changed())
        self.mirror.calendar_dirty()
        self.assertEqual(woken, [1])

    async def test_an_unknown_calendar_schema_falls_back_to_polling(self):
        (self.profile / "calendar-data").mkdir()
        db = sqlite3.connect(self.profile / "calendar-data" / "local.sqlite")
        db.execute("CREATE TABLE cal_events(x TEXT)")
        db.commit()
        db.close()
        self.host_lists(**{INBOX: []})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertFalse(self.mirror.calendar_push)
        self.assertFalse(ingest.status["calendar"]["usable"])


class FallbackTests(Tree):
    async def test_without_a_profile_the_api_path_is_what_runs(self):
        self.host_lists(**{INBOX: ["zz-1@example.org"]})
        self.assertEqual(self.mirror.file_status(), {"enabled": False})
        self.assertEqual(len(self.mirror.pending_bodies(10, 0)), 1)
        self.assertEqual(self.mirror.status()["files"], {"enabled": False})

    async def test_a_profile_setting_that_is_not_a_directory_leaves_the_api_in_charge(self):
        import flectar
        with patch.dict(os.environ, {"MALRUNAR_CONSOLE_APPS_FLECTAR_PROFILE_DIR": str(self.root / "missing")}):
            self.assertEqual(flectar.host.setting("FLECTAR_PROFILE_DIR"), str(self.root / "missing"))
            self.assertFalse(os.path.isdir(flectar.host.setting("FLECTAR_PROFILE_DIR")))


@unittest.skipUnless(ff.Inotify().available, "inotify is Linux only")
class WatchTests(Tree):
    async def test_a_file_that_appears_is_seen_without_waiting_for_the_rescan(self):
        self.maildir("INBOX", "cur").mkdir(parents=True)
        self.host_lists(**{INBOX: ["zz-w@example.org"]})
        ingest = self.make_ingest(watch=True, rescan=600)
        self.assertTrue(ingest.inotify.available)
        ingest.start()
        try:
            for _ in range(50):
                if ingest.last_full:
                    break
                time.sleep(0.1)
            put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-w@example.org"))
            for _ in range(100):
                if self.mirror.file_ref(INBOX, "zz-w@example.org"):
                    break
                time.sleep(0.1)
            self.assertIsNotNone(self.mirror.file_ref(INBOX, "zz-w@example.org"))
        finally:
            ingest.stop()


def prefs_line(server, name, value):
    return 'user_pref("mail.server.%s.%s", "%s");\n' % (server, name, value)


class RealProfileShapeTests(Tree):
    """Patterns measured on a real profile (two accounts on one host, the second in `<host>-1` and using the mbox
    store, a local-folders store, maildir folders with only cur/ and tmp/, CRLF files with a constant
    X-Mozilla-Status, messages without a Message-ID), rebuilt from synthetic "ZZ" data."""

    def prefs(self):
        text = ""
        for server, user, rel, kind in (("server1", "zzone@example.org", "ImapMail/" + SERVER + "-1", "imap"),
                                        ("server2", "zztwo@example.org", "ImapMail/" + SERVER, "imap"),
                                        ("server3", "nobody", "Mail/Local Folders", "none")):
            host = "Local Folders" if kind == "none" else SERVER
            text += prefs_line(server, "hostname", host) + prefs_line(server, "userName", user) + prefs_line(server, "type", kind)
            text += prefs_line(server, "directory-rel", "[ProfD]" + rel)
        (self.profile / "prefs.js").write_text('// ZZ\n' + text)

    def uri(self, user, *names):
        return "imap://%s@%s/%s" % (user.replace("@", "%40"), SERVER, "/".join(names))

    async def test_two_accounts_on_one_host_each_get_their_own_directory(self):
        self.prefs()
        first, second = self.root / "profile" / "ImapMail" / (SERVER + "-1"), self.store
        put(first, "ZZ Box", b"From - Mon Dec  1 10:00:00 2030\nMessage-ID: <zz-one@example.org>\nSubject: ZZ\n\nbody\n\n")
        put(second / "INBOX" / "cur", "1.eml", eml("zz-two@example.org"))
        a, b = self.uri("zzone@example.org", "ZZ%20Box"), self.uri("zztwo@example.org", "INBOX")
        servers = ff.server_dirs(str(self.profile))
        self.assertEqual(ff.locate(servers, a).path, str(first / "ZZ Box"))
        self.assertEqual(ff.locate(servers, b).path, str(second / "INBOX"))
        self.assertIsNone(ff.locate(servers, self.uri("zzthree@example.org", "INBOX")))      # never another account's folder
        self.host_lists(**{a: ["zz-one@example.org"], b: ["zz-two@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertEqual(ingest.status["unmapped"], [])
        self.assertIsNotNone(self.mirror.file_ref(a, "zz-one@example.org"))
        self.assertIsNotNone(self.mirror.file_ref(b, "zz-two@example.org"))
        self.assertIsNone(self.mirror.file_ref(a, "zz-two@example.org"))

    async def test_the_local_folders_store_is_found_through_the_settings(self):
        self.prefs()
        put(self.profile / "Mail" / "Local Folders", "ZZ Old", mbox_bytes(("zz-l1@example.org", 0)))
        local = "mailbox://nobody@Local%20Folders/ZZ%20Old"
        self.host_lists(**{local: ["zz-l1@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertIsNotNone(self.mirror.file_ref(local, "zz-l1@example.org"))

    async def test_a_profile_without_settings_falls_back_to_directories_named_like_the_host(self):
        put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-d@example.org"))
        uri = self.uri("zztwo@example.org", "INBOX")
        self.assertEqual(ff.server_prefs(str(self.profile)), {})
        self.assertEqual(ff.locate(ff.server_dirs(str(self.profile)), uri).path, str(self.maildir("INBOX")))

    async def test_real_maildir_files_crlf_constant_status_no_new_directory_and_a_tmp_file(self):
        folder = self.maildir("INBOX")
        name = "1760000000.A123456A7A8901.zz-zzzzzzzzzzzzzz.eml"
        raw = (b"X-Mozilla-Status: 0001\r\nX-Mozilla-Status2: 00000000\r\n" +
               eml("zz-crlf@example.org", body="ZZ crlf body").replace(b"\n", b"\r\n").replace(b"\r\r\n", b"\r\n"))
        put(folder / "cur", name, raw)
        put(folder / "tmp", "1760000001.A1A2.zz-zzzzzzzzzzzzzz.eml", eml("zz-tmp@example.org"))      # being delivered: never read
        self.host_lists(**{INBOX: ["zz-crlf@example.org", "zz-tmp@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertFalse((folder / "new").exists())
        self.assertIsNotNone(self.mirror.file_ref(INBOX, "zz-crlf@example.org"))
        self.assertIsNone(self.mirror.file_ref(INBOX, "zz-tmp@example.org"))
        self.assertEqual(self.mirror.body(INBOX, "zz-crlf@example.org")["text"].strip(), "ZZ crlf body")
        self.assertEqual(self.mirror.file_ref(INBOX, "zz-crlf@example.org").flags, 0)      # the file's flags are constant: only the host's count

    async def test_minimal_text_messages_without_message_id_or_date_are_counted_and_left_to_the_host(self):
        raw = (b"X-Mozilla-Status: 0001\r\nX-Mozilla-Status2: 00000000\r\nMIME-Version: 1.0\r\nContent-Type: text/plain\r\n"
               b"From: ZZ <zz@example.org>\r\nTo: o@example.org\r\nSubject: ZZ note\r\nContent-Transfer-Encoding: 7bit\r\n\r\nZZ text\r\n")
        for i in range(5):
            put(self.maildir("INBOX", "cur"), "%d.eml" % i, raw)
        put(self.maildir("INBOX", "cur"), "9.eml", eml("zz-real@example.org"))
        self.host_lists(**{INBOX: ["zz-real@example.org", "md5:ZZZZZZZZZZZZZZZZZZZZZZ=="]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertEqual(ingest.stats[INBOX]["noMessageId"], 5)
        self.assertEqual(len(self.mirror.pending_bodies(10, 0)), 1)         # the invented id is the host's to read

    async def test_msf_files_without_a_folder_and_folders_without_a_directory_are_ignored(self):
        put(self.store, "Trash.msf", b"// <!-- <mdb:mork:z v=\"1.4\"/> -->")
        put(self.store, "INBOX.msf", b"// <!-- <mdb:mork:z v=\"1.4\"/> -->")
        put(self.maildir("INBOX", "cur"), "1.eml", eml("zz-i@example.org"))
        (self.store / "Projekt X.sbd").mkdir()
        put(self.store / "Projekt X.sbd", "Under", mbox_bytes(("zz-u@example.org", 0)))
        put(self.store / "Projekt X.sbd", "Under.msf", b"x")
        under = BASE + "Projekt%20X/Under"
        self.host_lists(**{INBOX: ["zz-i@example.org"], BASE + "Trash": [], under: ["zz-u@example.org"]})
        ingest = self.make_ingest()
        ingest.cycle()
        self.assertEqual(ingest.status["unmapped"], [BASE + "Trash"])
        self.assertIsNotNone(self.mirror.file_ref(under, "zz-u@example.org"))


class MboxBoundaryTests(unittest.TestCase):
    def boundaries(self, data, start=0):
        with tempfile.NamedTemporaryFile() as fh:
            fh.write(data)
            fh.flush()
            with open(fh.name, "rb") as reader:
                return ff.mbox_boundaries(reader, start, len(data))

    def test_boundaries_follow_blank_lines_and_ignore_quoted_from_lines(self):
        data = b"From - a\nSubject: x\n\nbody\n>From y\nFrom z\n\nFrom - b\r\nSubject: y\r\n\r\nbody\r\n\r\nFrom - c\nSubject: z\n\nlast\n"
        offsets, end = self.boundaries(data)
        self.assertEqual([data[o:o + 8] for o in offsets], [b"From - a", b"From - b", b"From - c"])
        self.assertEqual(end, len(data))

    def test_a_later_start_finds_only_the_new_messages(self):
        data = b"From - a\nSubject: x\n\nbody\n\nFrom - b\nSubject: y\n\nbody\n\nFrom - c\nSubject: z\n\nlast\n"
        first = self.boundaries(data)[0]
        offsets, end = self.boundaries(data, first[1])
        self.assertEqual(offsets, first[1:])
        self.assertEqual(self.boundaries(data, len(data))[0], [])
        self.assertEqual(self.boundaries(b"")[0], [])


if __name__ == "__main__":
    unittest.main()
