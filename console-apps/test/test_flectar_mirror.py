"""The SQLite mirror behind the Flectar JMAP bridge: lists, queries and changes are answered
without a call to Thunderbird, and the state survives a restart. A fake Thunderbird client
with "ZZ" fixtures stands in for the mail back end; no real mail is involved."""
import asyncio
import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import support  # noqa: F401  (puts the component and the stand-in host on sys.path)
import flectar
import flectar_jmap as jmap
import console_apps_host as host
import flectar_mirror
import mail

OWN = "imap://owner%40example.org/"
SHARED = "imap://team%40example.org/"
INBOX, SENT, SHARED_INBOX = OWN + "INBOX", OWN + "Sent", SHARED + "INBOX"
OWNER = {"Remote-User": "zzowner"}
NOW = datetime.now(timezone.utc)


def when(days):
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def message(mid, days, subject=None, read=False, flagged=False):
    return {"id": mid, "subject": subject or "ZZ " + mid, "author": "ZZ Sender <zz@example.org>", "recipients": "owner@example.org",
            "date": when(days), "read": read, "flagged": flagged, "tags": [], "threadId": "th-" + mid, "size": 100,
            "preview": "", "hasAttachment": False}


class FakeThunderbird:
    """Answers listFolders, listAccounts and getRecentMessages from a dict, and counts the calls."""

    def __init__(self):
        self.accounts = None
        self.calls = []
        self.fail = None
        self.messages = {
            INBOX: [message("in-1", 1), message("in-2", 2, read=True), message("in-3", 3)],
            SENT: [message("se-1", 1, read=True)],
            SHARED_INBOX: [message("sh-1", 1), message("sh-2", 5, read=True)],
            "mailbox://nobody@Local%20Folders/Trash": [message("lo-1", 1)],
        }

    def folder_list(self):
        def entry(path, name, kind, account, depth=0):
            msgs = self.messages.get(path, [])
            return {"name": name, "path": path, "type": kind, "accountId": account, "totalMessages": len(msgs),
                    "unreadMessages": sum(1 for m in msgs if not m["read"]), "depth": depth}
        return [entry(INBOX, "ZZ Inbox", "inbox", "a1"), entry(SENT, "Sent", "sent", "a1"),
                entry(OWN + "Calendar", "Calendar", "folder", "a1"),
                entry("mailbox://nobody@Local%20Folders/Trash", "Trash", "trash", "a2"),
                entry(SHARED_INBOX, "ZZ Shared", "inbox", "a3")]

    async def call(self, tool, arguments, timeout=30):
        self.calls.append((tool, dict(arguments)))
        if self.fail:
            raise mail.MailError(self.fail, 503)
        if tool == "listFolders":
            return self.folder_list()
        if tool == "listAccounts":
            return [{"id": "a1", "name": "owner@example.org", "type": "imap", "identities": [{"id": "id1", "email": "owner@example.org"}]},
                    {"id": "a2", "name": "Local Folders", "type": "none", "identities": []},
                    {"id": "a3", "name": "team@example.org (Shared)", "type": "imap", "identities": [{"id": "id3", "email": "team@example.org"}]}]
        if tool == "getRecentMessages":
            items = sorted(self.messages.get(arguments["folderPath"], []), key=lambda m: m["date"], reverse=True)
            if arguments.get("unreadOnly"):
                items = [m for m in items if not m["read"]]
            if arguments.get("flaggedOnly"):
                items = [m for m in items if m["flagged"]]
            off, limit = arguments["offset"], arguments["maxResults"]
            page = [dict(m) for m in items[off:off + limit]]
            return {"messages": page, "totalMatches": len(items), "offset": off, "limit": limit, "hasMore": off + limit < len(items)}
        raise AssertionError("unexpected tool " + tool)

    def listed(self):
        return [a["folderPath"] for t, a in self.calls if t == "getRecentMessages"]


def make_refresher(mirror, client, exclude=lambda: ()):
    return flectar_mirror.Refresher(
        mirror, fetch_folders=lambda: host.folders_data(client),
        fetch_page=lambda path, offset: host.list_messages(client, path, offset, flectar_mirror.PAGE),
        classify=jmap.mirror_folders, state_of=jmap.mailboxes_state_of, exclude=exclude, on_change=jmap.push_notify,
        gate=flectar_mirror.HostGate(first_pause=0.01))


def jmap_call(name, args):
    out = jmap.handle({"methodCalls": [[name, dict(args, accountId=jmap.ACCOUNT), "c"]]})["methodResponses"][0]
    return out[0], out[1]


class JmapStateMixin:
    """Gives each test fresh module-level bridge state, and stops anything from reaching Thunderbird over HTTP."""

    def reset_bridge(self):
        saved_snap = (dict(jmap.SNAP), list(jmap.JOURNAL))
        self.addCleanup(lambda: (jmap.SNAP.clear(), jmap.SNAP.update(saved_snap[0]), jmap.JOURNAL.__setitem__(slice(None), saved_snap[1])))
        for name in ("LISTS", "DETAILS", "THREADS", "FAILED", "REAL", "PREVIEWS", "PRIMED", "DIRTY", "FOLDER_LISTS"):
            container = getattr(jmap, name)
            saved = dict(container)
            container.clear()
            self.addCleanup(lambda c=container, v=saved: (c.clear(), c.update(v)))
        saved_all = dict(jmap.ALL)
        self.addCleanup(lambda: (jmap.ALL.clear(), jmap.ALL.update(saved_all)))
        jmap.ALL.update(key=None, at=0.0, items=[])
        jmap.ALL.pop("mirror", None)
        jmap.FOLDERS.update(at=0, data=None)
        for target, replacement in (("fill_previews", lambda items: None),
                                    ("backend", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a call over HTTP: %r" % (a,)))),
                                    ("jget", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a call over HTTP: %r" % (a,))))):
            patcher = patch.object(jmap, target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(jmap.set_mirror, None)


class MirrorCase(JmapStateMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)
        self.reset_bridge()
        self.client = FakeThunderbird()
        self.mirrors = []
        self.mirror, self.refresher = self.open_mirror()
        await self.refresher.refresh_once()

    async def asyncTearDown(self):
        for mirror in self.mirrors:
            mirror.close()
        self.temp.cleanup()

    def open_mirror(self, legacy=None):
        mirror = flectar_mirror.Mirror(self.dir / "mirror.sqlite3", jmap.email_id, jmap.default_window, legacy)
        self.mirrors.append(mirror)
        jmap.set_mirror(mirror)
        return mirror, make_refresher(mirror, self.client)

    async def restart(self, legacy=None):
        """What a console restart does: the memory is gone, the file stays."""
        self.mirror.close()
        for name in ("LISTS", "DETAILS", "THREADS"):
            getattr(jmap, name).clear()
        jmap.ALL.update(key=None, at=0.0, items=[])
        jmap.ALL.pop("mirror", None)
        self.mirror, self.refresher = self.open_mirror(legacy)

    def calls_during(self, fn):
        before = len(self.client.calls)
        result = fn()
        return result, self.client.calls[before:]

    def query_all(self):
        return jmap_call("Email/query", {"filter": {"after": when(150)}, "limit": 50, "calculateTotal": True})


class FillTests(MirrorCase):
    async def test_the_first_pass_fills_every_mail_folder_and_skips_the_rest(self):
        self.assertTrue(self.mirror.ready)
        listed = self.client.listed()
        self.assertEqual(sorted(listed), sorted([INBOX, SENT, SHARED_INBOX]))   # not Calendar, not Local Folders
        rows = self.mirror.folder_rows()
        self.assertEqual({p: bool(r["is_primary"]) for p, r in rows.items()}, {INBOX: True, SENT: True, SHARED_INBOX: False})

    async def test_lists_queries_and_changes_make_no_call_to_thunderbird(self):
        def everything():
            out = []
            out.append(jmap_call("Mailbox/get", {}))
            name, query = self.query_all()
            out.append((name, query))
            out.append(jmap_call("Email/get", {"ids": query["ids"], "properties": ["subject", "from", "keywords", "mailboxIds"]}))
            out.append(jmap_call("Email/get", {"ids": []}))
            box = jmap.mailbox_id(INBOX)
            out.append(jmap_call("Email/query", {"filter": {"inMailbox": box}, "calculateTotal": True}))
            out.append(jmap_call("Email/query", {"filter": {"inMailbox": box, "notKeyword": "$seen"}, "calculateTotal": True}))
            out.append(jmap_call("Email/changes", {"sinceState": "e%s.0" % self.mirror.epoch}))
            out.append((None, jmap.session("https://x.example")))
            out.append((None, jmap.state_change()))
            return out
        out, calls = self.calls_during(everything)
        self.assertEqual(calls, [])
        names = [name for name, _ in out]
        self.assertNotIn("error", names)
        query = out[1][1]
        self.assertEqual(query["total"], 4)    # ZZ Inbox 3 + Sent 1; the shared mailbox is not in the main list
        listed = out[2][1]["list"]
        self.assertEqual({m["subject"] for m in listed}, {"ZZ in-1", "ZZ in-2", "ZZ in-3", "ZZ se-1"})
        inbox = out[4][1]
        self.assertEqual((len(inbox["ids"]), inbox["total"]), (3, 3))
        unread = out[5][1]
        self.assertEqual((len(unread["ids"]), unread["total"]), (2, 2))
        changes = out[6][1]
        self.assertEqual(len(changes["created"]), 4)
        self.assertEqual(changes["newState"], self.mirror.email_state())

    async def test_the_shared_mailbox_is_mirrored_and_answers_without_a_call(self):
        shared_inbox = jmap.mailbox_id(SHARED_INBOX)
        (name, out), calls = self.calls_during(lambda: jmap_call("Email/query", {"filter": {"inMailbox": shared_inbox}, "calculateTotal": True}))
        self.assertEqual((name, calls), ("Email/query", []))
        self.assertEqual(out["total"], 2)
        (name, got), calls = self.calls_during(lambda: jmap_call("Email/get", {"ids": out["ids"], "properties": ["subject", "mailboxIds"]}))
        self.assertEqual(calls, [])
        self.assertEqual({m["subject"] for m in got["list"]}, {"ZZ sh-1", "ZZ sh-2"})
        self.assertEqual({tuple(m["mailboxIds"]) for m in got["list"]}, {(shared_inbox,)})

    async def test_the_main_list_does_not_contain_the_shared_mailbox_or_other_accounts(self):
        _, query = self.query_all()
        ids = {jmap.split_email_id(i)[0] for i in query["ids"]}
        self.assertEqual(ids, {INBOX, SENT})

    async def test_files_are_private(self):
        path = self.dir / "mirror.sqlite3"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for suffix in ("-wal", "-shm"):
            if Path(str(path) + suffix).exists():
                self.assertEqual(stat.S_IMODE(Path(str(path) + suffix).stat().st_mode), 0o600)
        self.assertEqual(self.mirror.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    async def test_exclusions_leave_a_held_drafts_copy_out_of_the_lists(self):
        self.client.messages[OWN + "Drafts"] = []
        self.mirror.close()
        os.remove(self.dir / "mirror.sqlite3")
        mirror, refresher = self.open_mirror()
        refresher.exclude = lambda: {"in-2"}
        await refresher.refresh_once()
        ids = {i for i in jmap_call("Email/query", {"filter": {"after": when(150)}})[1]["ids"]}
        self.assertNotIn(jmap.email_id(INBOX, "in-2"), ids)


class RestartTests(MirrorCase):
    async def test_state_strings_and_the_journal_survive_a_restart(self):
        first = self.mirror.email_state()
        self.client.messages[INBOX].insert(0, message("in-4", 0))
        await self.refresher.refresh_once()
        second = self.mirror.email_state()
        self.assertNotEqual(first, second)
        epoch = self.mirror.epoch
        await self.restart()
        self.assertEqual((self.mirror.epoch, self.mirror.email_state()), (epoch, second))
        self.assertTrue(self.mirror.ready)
        # A client that holds the state from before the new message gets exactly that delta, with no call to Thunderbird.
        out, calls = self.calls_during(lambda: jmap_call("Email/changes", {"sinceState": first}))
        self.assertEqual(calls, [])
        name, body = out
        self.assertEqual(name, "Email/changes")
        self.assertEqual((body["created"], body["updated"], body["destroyed"]), ([jmap.email_id(INBOX, "in-4")], [], []))
        self.assertEqual((body["oldState"], body["newState"], body["hasMoreChanges"]), (first, second, False))

    async def test_a_restarted_mirror_answers_lists_at_once_and_the_ids_are_the_same(self):
        _, before = self.query_all()
        await self.restart()
        out, calls = self.calls_during(self.query_all)
        self.assertEqual(calls, [])
        self.assertEqual(out[1]["ids"], before["ids"])
        # Email/get of ids the client remembers, after the restart: not listed in this process, read from the mirror
        out, calls = self.calls_during(lambda: jmap_call("Email/get", {"ids": before["ids"][:2], "properties": ["subject", "keywords"]}))
        self.assertEqual(calls, [])
        self.assertEqual(len(out[1]["list"]), 2)
        self.assertTrue(all(m["subject"].startswith("ZZ ") for m in out[1]["list"]))
        # Thread/get works too: the lists were remembered when read
        thread = "t" + "th-in-1"
        self.assertEqual(jmap_call("Thread/get", {"ids": [thread]})[1]["list"][0]["emailIds"], [jmap.email_id(INBOX, "in-1")])

    async def test_the_first_pass_after_a_restart_reads_nothing_when_nothing_changed(self):
        await self.restart()
        before = len(self.client.calls)
        state = self.mirror.email_state()
        await self.refresher.refresh_once()
        self.assertEqual([t for t, _ in self.client.calls[before:]], ["listFolders"])
        self.assertEqual(self.mirror.email_state(), state)

    async def test_a_state_from_the_old_snapshot_gets_a_delta_after_the_first_fill(self):
        self.mirror.close()
        os.remove(self.dir / "mirror.sqlite3")
        old_items = {jmap.email_id(INBOX, "in-1"): "00", jmap.email_id(INBOX, "in-2"): "10", jmap.email_id(INBOX, "gone"): "00"}
        legacy = {"epoch": "abc", "n": 3, "after": None, "items": old_items}
        mirror, refresher = self.open_mirror(legacy)
        self.assertEqual(mirror.email_state(), "eabc.3")     # the client's old state is still understood while filling
        await refresher.refresh_once()
        self.assertEqual(mirror.email_state(), "eabc.4")
        _, body = jmap_call("Email/changes", {"sinceState": "eabc.3"})
        self.assertEqual(set(body["created"]), {jmap.email_id(INBOX, "in-3"), jmap.email_id(SENT, "se-1")})
        self.assertEqual(body["destroyed"], [jmap.email_id(INBOX, "gone")])

    async def test_a_state_from_another_epoch_cannot_be_calculated(self):
        name, body = jmap_call("Email/changes", {"sinceState": "eother.1"})
        self.assertEqual((name, body["type"]), ("error", "cannotCalculateChanges"))


class ChangeTests(MirrorCase):
    async def test_a_changed_count_reads_only_that_folder(self):
        self.client.messages[INBOX].insert(0, message("in-4", 0))
        before = len(self.client.calls)
        await self.refresher.refresh_once()
        calls = self.client.calls[before:]
        self.assertEqual([t for t, _ in calls], ["listFolders", "getRecentMessages"])
        self.assertEqual(calls[1][1]["folderPath"], INBOX)
        _, body = jmap_call("Email/changes", {"sinceState": "e%s.1" % self.mirror.epoch})
        self.assertEqual(body["created"], [jmap.email_id(INBOX, "in-4")])

    async def test_a_new_message_in_the_shared_mailbox_reads_only_that_folder_and_is_not_in_the_main_journal(self):
        before = len(self.client.calls)
        self.client.messages[SHARED_INBOX].insert(0, message("sh-3", 0))
        await self.refresher.refresh_once()
        self.assertEqual([a["folderPath"] for t, a in self.client.calls[before:] if t == "getRecentMessages"], [SHARED_INBOX])
        _, body = jmap_call("Email/changes", {"sinceState": "e%s.1" % self.mirror.epoch})
        self.assertEqual((body["created"], body["updated"], body["destroyed"]), ([], [], []))
        _, query = jmap_call("Email/query", {"filter": {"inMailbox": jmap.mailbox_id(SHARED_INBOX)}, "calculateTotal": True})
        self.assertEqual(query["total"], 3)
        self.assertEqual(len(query["ids"]), 3)

    async def test_the_push_stream_is_woken_by_a_change_and_not_by_a_quiet_pass(self):
        seq = jmap.PUSH["seq"]
        await self.refresher.refresh_once()
        self.assertEqual(jmap.PUSH["seq"], seq)
        self.client.messages[SENT].insert(0, message("se-2", 0))
        await self.refresher.refresh_once()
        self.assertEqual(jmap.PUSH["seq"], seq + 1)
        self.assertTrue(jmap.wait_for_change(0.01) is False)    # nobody started a watcher thread for a mirror
        self.assertFalse(jmap.PUSH["running"])

    async def test_a_flag_that_moves_no_count_is_seen_when_the_bridge_marks_the_folder(self):
        self.client.messages[INBOX][0]["flagged"] = True
        before = len(self.client.calls)
        await self.refresher.refresh_once()
        self.assertEqual(len(self.client.calls) - before, 1)     # only listFolders: no count moved
        jmap.mark_dirty(INBOX)
        before = len(self.client.calls)
        await self.refresher.refresh_once()
        self.assertEqual([a["folderPath"] for t, a in self.client.calls[before:] if t == "getRecentMessages"], [INBOX])
        _, body = jmap_call("Email/changes", {"sinceState": "e%s.1" % self.mirror.epoch})
        self.assertEqual(body["updated"], [jmap.email_id(INBOX, "in-1")])

    async def test_a_read_message_changes_the_unread_count_and_so_is_read_again(self):
        self.client.messages[INBOX][0]["read"] = True
        await self.refresher.refresh_once()
        _, body = jmap_call("Email/changes", {"sinceState": "e%s.1" % self.mirror.epoch})
        self.assertEqual(body["updated"], [jmap.email_id(INBOX, "in-1")])
        _, query = jmap_call("Email/query", {"filter": {"inMailbox": jmap.mailbox_id(INBOX), "notKeyword": "$seen"}, "calculateTotal": True})
        self.assertEqual(query["total"], 1)

    async def test_email_get_after_a_pass_shows_the_new_flags_of_an_id_that_was_listed_before(self):
        _, query = self.query_all()
        eid = jmap.email_id(INBOX, "in-1")
        self.assertIn(eid, query["ids"])
        self.assertNotIn("$seen", jmap_call("Email/get", {"ids": [eid], "properties": ["keywords"]})[1]["list"][0]["keywords"])
        self.client.messages[INBOX][0]["read"] = True
        self.client.messages[INBOX][1]["flagged"] = True
        jmap.mark_dirty(INBOX)
        await self.refresher.refresh_once()
        _, body = jmap_call("Email/changes", {"sinceState": "e%s.1" % self.mirror.epoch})
        self.assertEqual(set(body["updated"]), {eid, jmap.email_id(INBOX, "in-2")})
        got = {m["id"]: m["keywords"] for m in jmap_call("Email/get", {"ids": body["updated"], "properties": ["keywords"]})[1]["list"]}
        self.assertTrue(got[eid]["$seen"])
        self.assertTrue(got[jmap.email_id(INBOX, "in-2")]["$flagged"])

    async def test_a_move_is_a_destroy_and_a_create(self):
        moved = self.client.messages[INBOX].pop(0)
        self.client.messages[SENT].insert(0, moved)
        await self.refresher.refresh_once()
        _, body = jmap_call("Email/changes", {"sinceState": "e%s.1" % self.mirror.epoch})
        self.assertEqual(body["destroyed"], [jmap.email_id(INBOX, "in-1")])
        self.assertEqual(body["created"], [jmap.email_id(SENT, "in-1")])

    async def test_a_write_through_the_bridge_waits_for_the_pass_that_sees_it(self):
        refresher = self.refresher
        refresher.start()
        try:
            self.client.messages[INBOX].insert(0, message("in-9", 0))
            jmap.mark_dirty(INBOX)
            out, _ = await asyncio.to_thread(lambda: (jmap_call("Email/changes", {"sinceState": "e%s.1" % self.mirror.epoch}), None))
            self.assertEqual(out[1]["created"], [jmap.email_id(INBOX, "in-9")])
        finally:
            await refresher.stop()

    async def test_a_later_window_drops_older_rows_and_reports_them_destroyed(self):
        _, first = self.query_all()
        self.mirror.set_window(when(2.5))
        jmap_call("Email/query", {"filter": {"after": when(2.5)}})
        await self.refresher.refresh_once()
        _, body = jmap_call("Email/changes", {"sinceState": "e%s.1" % self.mirror.epoch})
        self.assertEqual(body["destroyed"], [jmap.email_id(INBOX, "in-3")])
        self.assertEqual(self.mirror.folder_page(INBOX, 0, 50, partial_ok=True)[1], 2)

    async def test_an_earlier_window_reads_the_folders_again(self):
        self.mirror.set_window(when(100))
        await self.refresher.refresh_once()
        before = len(self.client.calls)
        self.assertEqual(self.client.listed().count(INBOX), 1)     # a window inside the one read needs no new read
        self.client.messages[INBOX].append(message("in-old", 190))
        self.mirror.set_window(when(200))
        await self.refresher.refresh_once()
        self.assertEqual(sorted(a["folderPath"] for t, a in self.client.calls[before:] if t == "getRecentMessages"),
                         sorted([INBOX, SENT, SHARED_INBOX]))


class StaleReadTests(MirrorCase):
    async def test_an_idle_console_puts_no_steady_load_on_thunderbird(self):
        import time
        self.refresher.clock = lambda: time.time() + flectar_mirror.RELIST_AFTER + 60
        before = len(self.client.calls)
        await self.refresher.refresh_once()
        self.assertEqual([t for t, _ in self.client.calls[before:]], ["listFolders"])

    async def test_while_a_client_listens_one_stale_folder_is_read_per_pass_oldest_first(self):
        import time
        self.refresher.clock = lambda: time.time() + flectar_mirror.RELIST_AFTER + 60
        self.refresher.listeners = lambda: 1
        seen = []
        for _ in range(3):
            before = len(self.client.calls)
            await self.refresher.refresh_once()
            seen.append([a["folderPath"] for t, a in self.client.calls[before:] if t == "getRecentMessages"])
        self.assertEqual([len(x) for x in seen], [1, 1, 1])
        self.assertEqual(len({x[0] for x in seen}), 3)      # three different folders
        self.refresher.clock = time.time      # all just read: nothing is stale any more
        before = len(self.client.calls)
        await self.refresher.refresh_once()
        self.assertEqual([t for t, _ in self.client.calls[before:]], ["listFolders"])


class BodyMemoryTests(MirrorCase):
    async def test_an_evicted_body_is_served_again_from_the_mirror(self):
        eids = [jmap.email_id(INBOX, mid) for mid in ("in-1", "in-2")]
        for mid in ("in-1", "in-2"):
            self.assertTrue(self.mirror.put_body(INBOX, mid, {"text": mid * 1000}))
        first = jmap.detail(eids[0])
        with patch.object(jmap.DETAILS, "limit", jmap.DETAILS.size + 100):     # room for one of the two
            jmap.detail(eids[1])
            self.assertEqual(list(jmap.DETAILS), [eids[1]])
            self.assertEqual(jmap.detail(eids[0]), first)     # reset_bridge(): a call to the mail client would fail


class PagingTests(MirrorCase):
    def http_page(self, calls):
        def jget(path):
            query = dict(part.split("=", 1) for part in path.split("?", 1)[1].split("&"))
            from urllib.parse import unquote
            folder, offset, limit = unquote(query["folder"]), int(query["offset"]), int(query["limit"])
            calls.append((folder, offset))
            items = sorted(self.client.messages[folder], key=lambda m: m["date"], reverse=True)
            return {"messages": items[offset:offset + limit], "totalMatches": len(items), "hasMore": offset + limit < len(items)}
        return jget

    async def test_a_page_past_the_window_goes_to_thunderbird_and_inside_it_does_not(self):
        self.client.messages[INBOX].append(message("in-ancient", 400))      # older than the window the mirror keeps
        await self.refresher.refresh_once()
        folder = self.mirror.folder(INBOX)
        self.assertEqual((folder["complete"], folder["rows"], folder["total"]), (0, 3, 4))
        box = jmap.mailbox_id(INBOX)
        (name, inside), calls = self.calls_during(lambda: jmap_call("Email/query", {"filter": {"inMailbox": box}, "limit": 2}))
        self.assertEqual((len(inside["ids"]), calls), (2, []))
        asked = []
        with patch.object(jmap, "jget", self.http_page(asked)):
            name, past = jmap_call("Email/query", {"filter": {"inMailbox": box}, "position": 2, "limit": 5, "calculateTotal": True})
        self.assertEqual(asked, [(INBOX, 2)])
        self.assertEqual((len(past["ids"]), past["total"]), (2, 4))
        # no mail server: the mirror answers with what it has, and reads-only
        with patch.object(jmap, "jget", side_effect=RuntimeError("unreachable")):
            name, past = jmap_call("Email/query", {"filter": {"inMailbox": box}, "position": 2, "limit": 5})
        self.assertEqual(len(past["ids"]), 1)

    async def test_a_filtered_page_of_a_folder_with_older_mail_goes_to_thunderbird(self):
        self.client.messages[INBOX].append(message("in-ancient", 400, read=False))
        await self.refresher.refresh_once()
        asked = []
        with patch.object(jmap, "jget", self.http_page(asked)):
            jmap_call("Email/query", {"filter": {"inMailbox": jmap.mailbox_id(INBOX), "hasKeyword": "$flagged"}})
        self.assertEqual(len(asked), 1)

    async def test_a_folder_that_is_wholly_mirrored_answers_any_filter(self):
        self.client.messages[INBOX][1]["flagged"] = True
        jmap.mark_dirty(INBOX)
        await self.refresher.refresh_once()
        (name, flagged), calls = self.calls_during(lambda: jmap_call(
            "Email/query", {"filter": {"inMailbox": jmap.mailbox_id(INBOX), "hasKeyword": "$flagged"}, "calculateTotal": True}))
        self.assertEqual((calls, flagged["total"]), ([], 1))


class FailureTests(MirrorCase):
    async def test_a_failing_mail_server_leaves_the_copy_in_place_and_is_counted(self):
        self.client.fail = "Thunderbird is not reachable"
        await self.refresher.guarded_pass()
        self.assertFalse(self.mirror.upstream_failed())      # one failed pass is a hiccup
        await self.refresher.guarded_pass()
        self.assertTrue(self.mirror.upstream_failed())
        self.assertIn("Thunderbird", self.mirror.status()["error"])
        out = self.query_all()
        self.assertEqual(out[1]["total"], 4)
        self.client.fail = None
        await self.refresher.refresh_once()
        self.assertFalse(self.mirror.upstream_failed())
        self.assertIsNone(self.mirror.status()["error"])

    async def test_a_folder_that_cannot_be_listed_is_tried_again_and_the_rest_goes_on(self):
        self.client.messages[INBOX].insert(0, message("in-4", 0))
        self.client.messages[SENT].insert(0, message("se-2", 0))
        original = self.client.call

        async def flaky(tool, arguments, timeout=30):
            if tool == "getRecentMessages" and arguments["folderPath"] == INBOX:
                raise mail.MailError("boom", 502)
            return await original(tool, arguments, timeout)
        self.client.call = flaky
        await self.refresher.refresh_once()
        _, query = self.query_all()
        self.assertEqual(query["total"], 5)      # Sent was updated, ZZ Inbox keeps its old copy
        self.client.call = original
        await self.refresher.refresh_once()
        self.assertEqual(self.query_all()[1]["total"], 6)


class FirstFillTests(JmapStateMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)
        self.reset_bridge()
        self.client = FakeThunderbird()

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_a_request_during_the_first_fill_waits_for_it_and_then_reads_the_copy(self):
        mirror = flectar_mirror.Mirror(self.dir / "m.sqlite3", jmap.email_id, jmap.default_window)
        self.addCleanup(mirror.close)
        jmap.set_mirror(mirror)
        refresher = make_refresher(mirror, self.client)
        self.assertFalse(mirror.ready)
        waiting = asyncio.create_task(asyncio.to_thread(jmap_call, "Email/query", {"filter": {"after": when(150)}, "calculateTotal": True}))
        await asyncio.sleep(0.05)
        self.assertFalse(waiting.done())
        await refresher.refresh_once()
        name, body = await waiting
        self.assertEqual((name, body["total"]), ("Email/query", 4))

    async def test_the_folder_list_and_the_session_do_not_wait_for_the_first_fill(self):
        mirror = flectar_mirror.Mirror(self.dir / "m.sqlite3", jmap.email_id, jmap.default_window)
        self.addCleanup(mirror.close)
        jmap.set_mirror(mirror)
        asked = []
        live = {"folders": [], "identities": [{"email": "owner@example.org"}]}
        with patch.object(jmap, "MIRROR_WAIT", 30), patch.object(jmap, "jget", lambda q: asked.append(q) or live):
            session = jmap.session("https://x.example")
        self.assertEqual(asked, ["/api/mail/folders"])
        self.assertEqual(session["username"], "owner@example.org")

    async def test_a_request_that_waits_too_long_gets_a_method_error_not_a_second_load_on_thunderbird(self):
        mirror = flectar_mirror.Mirror(self.dir / "m.sqlite3", jmap.email_id, jmap.default_window)
        self.addCleanup(mirror.close)
        jmap.set_mirror(mirror)
        with patch.object(jmap, "MIRROR_WAIT", 0.05):
            name, body = jmap_call("Email/query", {"filter": {}})
        self.assertEqual((name, body["type"]), ("error", "serverFail"))
        self.assertEqual(self.client.calls, [])

    async def test_a_first_fill_that_is_interrupted_resumes_where_it_stopped(self):
        mirror = flectar_mirror.Mirror(self.dir / "m.sqlite3", jmap.email_id, jmap.default_window)
        refresher = make_refresher(mirror, self.client)
        original = self.client.call
        listed = []

        async def dies_on_the_second_folder(tool, arguments, timeout=30):
            if tool == "getRecentMessages":
                listed.append(arguments["folderPath"])
                if len(listed) == 2:
                    raise asyncio.CancelledError
            return await original(tool, arguments, timeout)
        self.client.call = dies_on_the_second_folder
        with self.assertRaises(asyncio.CancelledError):
            await refresher.refresh_once()
        self.assertFalse(mirror.ready)
        mirror.close()
        mirror = flectar_mirror.Mirror(self.dir / "m.sqlite3", jmap.email_id, jmap.default_window)
        self.addCleanup(mirror.close)
        self.client.call = original
        self.client.calls.clear()
        await make_refresher(mirror, self.client).refresh_once()
        self.assertTrue(mirror.ready)
        self.assertEqual(len(self.client.listed()), 2)      # the third folder is not read again, only the two that were left
        self.assertEqual(mirror.email_state(), "e%s.1" % mirror.epoch)


class AppTests(JmapStateMixin, unittest.IsolatedAsyncioTestCase):
    async def test_the_app_starts_the_refresher_by_itself_and_stops_it(self):
        self.reset_bridge()
        with tempfile.TemporaryDirectory() as temp:
            client = FakeThunderbird()
            app = web.Application()
            mail.register(app, client=client)
            with patch.dict(os.environ, {"MALRUNAR_CONSOLE_APPS_PWA_ORIGIN": "https://console.example"}), patch.object(flectar, "_ensure_configured"):
                flectar.register(app, Path(temp), 8080)
                server = TestClient(TestServer(app))
                await server.start_server()
                try:
                    mirror, refresher, _helpers = app[flectar.MIRROR]
                    self.assertTrue(await asyncio.to_thread(mirror.wait_ready, 10))     # before any /jmap request
                    self.assertIs(jmap.MIRROR, mirror)
                    self.assertEqual(client.listed().count(INBOX), 1)
                    before = len(client.calls)
                    response = await server.post("/jmap/api", json={"methodCalls": [["Email/query", {"accountId": jmap.ACCOUNT, "filter": {"after": when(150)}, "calculateTotal": True}, "c"]]},
                                                 headers=OWNER)
                    body = await response.json()
                    self.assertEqual(body["methodResponses"][0][1]["total"], 4)
                    self.assertEqual(len(client.calls), before)
                    self.assertEqual(body["sessionState"], "s1")
                finally:
                    await server.close()
            self.assertIsNone(jmap.MIRROR)
            self.assertIsNone(refresher.task)

    async def test_the_switch_turns_the_mirror_off(self):
        self.reset_bridge()
        with tempfile.TemporaryDirectory() as temp:
            app = web.Application()
            mail.register(app, client=FakeThunderbird())
            with patch.dict(os.environ, {"MALRUNAR_CONSOLE_APPS_PWA_ORIGIN": "https://console.example", "MALRUNAR_CONSOLE_APPS_FLECTAR_MIRROR": "0"}):
                flectar.register(app, Path(temp), 8080)
                server = TestClient(TestServer(app))
                await server.start_server()
                try:
                    self.assertNotIn(flectar.MIRROR, app)
                    self.assertIsNone(jmap.MIRROR)
                finally:
                    await server.close()


if __name__ == "__main__":
    unittest.main()
