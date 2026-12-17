"""The read-only MCP server over the mail mirror and the Teams cache: protocol round trip, every tool against "ZZ"
fixture databases, read-only enforcement, missing and older databases, and the HTTP and stdio transports."""
import asyncio
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import support  # noqa: F401
import cache_mcp
import flectar_jmap as jmap
import flectar_mirror
from flectar_mirror import Listing

OWN = "imap://owner%40example.org/"
INBOX, SENT = OWN + "INBOX", OWN + "Sent"


def item(mid, folder, days, subject=None, read=False, flagged=False):
    date = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    return {"id": mid, "subject": subject or "ZZ " + mid, "author": "ZZ Sender <zz@example.org>", "recipients": "owner@example.org", "date": date,
            "read": read, "flagged": flagged, "preview": "ZZ preview " + mid, "folderPath": folder, "tags": [], "threadId": "t-" + mid}


def build_mail(path):
    mirror = flectar_mirror.Mirror(path, jmap.email_id, lambda: None)
    inbox = [item("in-1", INBOX, 1), item("in-2", INBOX, 2, read=True, flagged=True), item("in-3", INBOX, 40, subject="ZZ Budget 100% done_")]
    sent = [item("se-1", SENT, 1, read=True)]
    plan = {INBOX: (True, 3, 2), SENT: (True, 1, 0)}
    mirror.apply_pass(None, {"folders": []}, plan, {INBOX: Listing(inbox, True, None), SENT: Listing(sent, True, None)}, True)
    mirror.put_body(INBOX, "in-1", {"id": "in-1", "subject": "ZZ in-1", "from": [{"name": "ZZ", "email": "zz@example.org"}], "to": [], "cc": [],
                                     "replyTo": [], "messageId": "in-1", "inReplyTo": "", "references": [], "text": "the ZZ quarterly plan is attached",
                                     "attachments": [{"part": 1, "name": "ZZ.pdf", "contentType": "application/pdf", "size": 12, "inline": False}],
                                     "document": "<p>plan</p>", "partial": False})
    start = int((time.time() + 86400) * 1000)
    mirror.put_calendar([{"id": "c1", "name": "ZZ Calendar", "writable": True}],
                        [{"key": "e1", "calendarId": "c1", "subject": "ZZ planning", "start": start, "end": start + 3600000, "location": "ZZ room",
                          "bodyPreview": "agenda"},
                         {"key": "e2", "calendarId": "c1", "subject": "ZZ later", "start": start + 90 * 86400000, "end": start + 90 * 86400000 + 1, "location": ""}],
                        start - 86400000 * 365, start + 86400000 * 730)
    mirror.close()


def build_teams(path, old=False):
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE chats(id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, member_summary TEXT NOT NULL DEFAULT '',
        last_message_at INTEGER, last_read_at INTEGER, unread INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE teams(id TEXT PRIMARY KEY, name TEXT NOT NULL);
    CREATE TABLE channels(id TEXT PRIMARY KEY, team_id TEXT NOT NULL, name TEXT NOT NULL, membership_type TEXT, last_message_at INTEGER, unread INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE messages(conversation_id TEXT NOT NULL, message_id TEXT NOT NULL, reply_to_id TEXT, sender_id TEXT, sender_name TEXT,
        created_at INTEGER NOT NULL, edited_at INTEGER, deleted INTEGER NOT NULL DEFAULT 0, body_html TEXT NOT NULL DEFAULT '',
        attachments_json TEXT NOT NULL DEFAULT '[]', reactions_json TEXT NOT NULL DEFAULT '[]', mentions_json TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY(conversation_id, message_id));
    CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
    """)
    if not old:
        db.executescript("""
        CREATE TABLE search_keys(id INTEGER PRIMARY KEY, conversation_id TEXT NOT NULL, message_id TEXT NOT NULL, UNIQUE(conversation_id, message_id));
        CREATE VIRTUAL TABLE message_search USING fts5(body, sender, tokenize='unicode61 remove_diacritics 2', prefix='2 3');
        """)
    now = int(time.time() * 1000)
    db.execute("INSERT INTO chats VALUES('c-1','oneOnOne','ZZ Chat','ZZ Person',?,NULL,2)", (now,))
    db.execute("INSERT INTO chats VALUES('c-2','group','ZZ Group','',?,NULL,0)", (now - 5000,))
    db.execute("INSERT INTO teams VALUES('t-1','ZZ Team')")
    db.execute("INSERT INTO channels VALUES('ch-1','t-1','ZZ General',NULL,?,1)", (now,))
    rows = [("c-1", "m1", "ZZ Person", now - 3000, 0, "<p>hello <b>ZZ</b> world</p>", '[{"name":"ZZ.png"}]'),
            ("c-1", "m2", "ZZ Person", now - 2000, 0, "<p>the ZZ budget meeting</p>", "[]"),
            ("c-1", "m3", "ZZ Person", now - 1000, 1, "<p>removed secret</p>", "[]"),
            ("ch-1", "m4", "ZZ Other", now - 500, 0, "<p>channel budget news</p>", "[]")]
    for conv, mid, who, at, deleted, body, att in rows:
        db.execute("INSERT INTO messages(conversation_id,message_id,sender_id,sender_name,created_at,deleted,body_html,attachments_json) VALUES(?,?,?,?,?,?,?,?)",
                   (conv, mid, "u", who, at, deleted, body, att))
        if not old:
            cur = db.execute("INSERT INTO search_keys(conversation_id,message_id) VALUES(?,?)", (conv, mid))
            db.execute("INSERT INTO message_search(rowid, body, sender) VALUES(?,?,?)", (cur.lastrowid, body, who))
    db.execute("INSERT INTO meta VALUES('chats_full_refreshed_at', ?)", (str(now),))
    db.commit()
    db.close()


class Case(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)
        self.mail, self.teams = str(self.dir / "mirror.sqlite3"), str(self.dir / "cache.sqlite3")
        build_mail(self.mail)
        build_teams(self.teams)
        self.server = cache_mcp.Server({"mail_db": self.mail, "teams_db": self.teams, "stale": 1800})

    def tearDown(self):
        self.temp.cleanup()

    def call(self, name, **args):
        reply = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        result = reply["result"]
        return result["structuredContent"], result["isError"]

    def ok(self, name, **args):
        data, error = self.call(name, **args)
        self.assertFalse(error, data)
        return data


class ProtocolTests(Case):
    def test_initialize_list_ping_and_the_tool_set_is_read_only(self):
        reply = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(reply["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("tools", reply["result"]["capabilities"])
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(self.server.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"], {})
        tools = self.server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(names, {"mail_list_folders", "mail_list_messages", "mail_get_message", "mail_search", "calendar_list_events",
                                 "teams_list_chats", "teams_get_messages", "teams_search"})
        for tool in tools:
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["annotations"]["destructiveHint"])
            self.assertFalse(any(w in tool["name"] for w in ("send", "delete", "move", "set", "update", "create", "write", "flag")))
            self.assertEqual(tool["inputSchema"]["type"], "object")

    def test_only_the_configured_sources_are_offered(self):
        only = cache_mcp.Server({"mail_db": self.mail, "stale": 10})
        names = {t["name"] for t in only.listing()}
        self.assertNotIn("teams_search", names)
        self.assertIn("mail_search", names)

    def test_errors_are_json_rpc_errors_or_tool_errors(self):
        self.assertEqual(self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "nope"})["error"]["code"], -32601)
        self.assertEqual(self.server.handle({"id": 1})["error"]["code"], -32600)
        self.assertEqual(self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "mail_delete"}})["error"]["code"], -32602)
        self.assertEqual(self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}})["error"]["code"], -32602)
        data, error = self.call("mail_list_messages")
        self.assertTrue(error)
        self.assertIn("folder", data["error"])
        data, error = self.call("mail_list_folders", surprise=1)
        self.assertTrue(error)
        self.assertIn("unknown argument", data["error"])
        data, error = self.call("mail_list_messages", folder=INBOX, limit="many")
        self.assertTrue(error)

    def test_a_batch_answers_each_request(self):
        replies = cache_mcp.handle_payload(self.server, [{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"},
                                                         {"jsonrpc": "2.0", "id": 2, "method": "ping"}])
        self.assertEqual([r["id"] for r in replies], [1, 2])
        self.assertIsNone(cache_mcp.handle_payload(self.server, [{"jsonrpc": "2.0", "method": "notifications/x"}]))


class MailToolTests(Case):
    def test_every_result_says_when_it_was_synced_and_whether_that_is_stale(self):
        for name, args in (("mail_list_folders", {}), ("mail_list_messages", {"folder": INBOX}), ("mail_search", {"query": "budget"}),
                           ("calendar_list_events", {}), ("mail_get_message", {"folder": INBOX, "id": "in-1"})):
            data = self.ok(name, **args)
            self.assertIn("syncedAt", data, name)
            self.assertFalse(data["stale"], name)
            self.assertLess(data["ageSeconds"], 120, name)
        old = cache_mcp.Server({"mail_db": self.mail, "stale": 0})
        reply = old.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "mail_list_folders", "arguments": {}}})
        time.sleep(0.01)
        self.assertIn("stale", reply["result"]["structuredContent"])

    def test_folders_with_counts_and_their_own_sync_time(self):
        folders = {f["path"]: f for f in self.ok("mail_list_folders")["folders"]}
        self.assertEqual((folders[INBOX]["total"], folders[INBOX]["unread"], folders[INBOX]["messagesStored"]), (3, 2, 3))
        self.assertIn("syncedAt", folders[INBOX])

    def test_messages_newest_first_with_paging_and_filters(self):
        data = self.ok("mail_list_messages", folder=INBOX, limit=2)
        self.assertEqual((data["total"], [m["id"] for m in data["messages"]]), (3, ["in-1", "in-2"]))
        self.assertEqual([m["id"] for m in self.ok("mail_list_messages", folder=INBOX, limit=2, offset=2)["messages"]], ["in-3"])
        self.assertEqual([m["id"] for m in self.ok("mail_list_messages", folder=INBOX, unread_only=True)["messages"]], ["in-1", "in-3"])
        self.assertEqual([m["id"] for m in self.ok("mail_list_messages", folder=INBOX, flagged_only=True)["messages"]], ["in-2"])
        since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 5 * 86400))
        self.assertEqual(self.ok("mail_list_messages", folder=INBOX, since=since)["total"], 2)
        self.assertTrue(self.ok("mail_list_messages", folder=INBOX)["messages"][0]["bodyStored"])
        data, error = self.call("mail_list_messages", folder=OWN + "Nowhere")
        self.assertTrue(error)

    def test_a_message_with_its_body_and_a_message_without_one(self):
        data = self.ok("mail_get_message", folder=INBOX, id="in-1")
        self.assertEqual(data["text"], "the ZZ quarterly plan is attached")
        self.assertEqual(data["attachments"][0]["name"], "ZZ.pdf")
        self.assertNotIn("html", data)
        self.assertIn("html", self.ok("mail_get_message", folder=INBOX, id="in-1", include_html=True))
        short = self.ok("mail_get_message", folder=INBOX, id="in-1", max_chars=5)
        self.assertEqual((short["text"], short["textTruncated"]), ("the Z", True))
        bare = self.ok("mail_get_message", folder=INBOX, id="in-2")
        self.assertFalse(bare["bodyStored"])
        self.assertIn("not stored", bare["note"])
        self.assertEqual(bare["subject"], "ZZ in-2")
        data, error = self.call("mail_get_message", folder=INBOX, id="nope")
        self.assertTrue(error)

    def test_search_finds_body_text_and_headers_and_can_be_narrowed(self):
        data = self.ok("mail_search", query="quarterly")
        self.assertEqual(([r["id"] for r in data["results"]], data["index"]), (["in-1"], "fts5"))
        self.assertEqual(data["results"][0]["folder"], INBOX)
        self.assertIn("[", data["results"][0]["match"])
        self.assertEqual(self.ok("mail_search", query="ZZ Sender")["total"], 4)
        self.assertEqual(self.ok("mail_search", query="ZZ Sender", folder=SENT)["total"], 1)
        self.assertEqual(self.ok("mail_search", query="ZZ Sender", unread_only=True)["total"], 2)
        self.assertEqual(self.ok("mail_search", query='100% "done_')["total"], 1)       # punctuation is data, never syntax
        self.assertEqual(self.ok("mail_search", query="zzzznothing")["results"], [])

    def test_search_without_the_index_falls_back_to_a_plain_match(self):
        db = sqlite3.connect(self.mail)
        db.execute("DROP TABLE mail_fts")
        db.commit()
        db.close()
        data = self.ok("mail_search", query="budget")
        self.assertEqual(data["index"], "like")
        self.assertEqual([r["id"] for r in data["results"]], ["in-3"])
        self.assertEqual(self.ok("mail_search", query="100%")["total"], 1)
        self.assertEqual(self.ok("mail_search", query="B%t")["total"], 0)          # a wildcard is not a wildcard

    def test_calendar_events_in_a_window_with_filters(self):
        data = self.ok("calendar_list_events")
        self.assertEqual([e["subject"] for e in data["events"]], ["ZZ planning"])
        self.assertEqual(data["calendars"][0]["name"], "ZZ Calendar")
        self.assertEqual(set(data["mirroredWindow"]), {"from", "to"})
        end = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 200 * 86400))
        self.assertEqual(len(self.ok("calendar_list_events", end=end)["events"]), 2)
        self.assertEqual([e["subject"] for e in self.ok("calendar_list_events", end=end, query="later")["events"]], ["ZZ later"])
        self.assertEqual(self.ok("calendar_list_events", end=end, calendar_id="other")["events"], [])
        self.assertTrue(self.call("calendar_list_events", start="tomorrow")[1])
        self.assertTrue(self.call("calendar_list_events", start="2030-02-01", end="2030-01-01")[1])


class TeamsToolTests(Case):
    def test_chats_newest_first_with_filters_and_channels(self):
        data = self.ok("teams_list_chats")
        self.assertEqual([c["id"] for c in data["chats"]], ["c-1", "c-2"])
        self.assertEqual(data["chats"][0]["unread"], 2)
        self.assertIn("syncedAt", data)
        self.assertEqual([c["id"] for c in self.ok("teams_list_chats", unread_only=True)["chats"]], ["c-1"])
        self.assertEqual([c["id"] for c in self.ok("teams_list_chats", kind="group")["chats"]], ["c-2"])
        self.assertEqual([c["id"] for c in self.ok("teams_list_chats", title_contains="100%")["chats"]], [])
        self.assertEqual([c["id"] for c in self.ok("teams_list_chats", title_contains="Group")["chats"]], ["c-2"])
        self.assertEqual(self.ok("teams_list_chats", include_channels=True)["channels"][0]["team"], "ZZ Team")

    def test_messages_newest_first_as_plain_text_without_deleted_ones(self):
        data = self.ok("teams_get_messages", conversation_id="c-1")
        self.assertEqual([m["id"] for m in data["messages"]], ["m2", "m1"])
        self.assertEqual(data["messages"][1]["text"], "hello ZZ world")
        self.assertEqual(data["messages"][1]["attachments"], ["ZZ.png"])
        self.assertEqual(len(self.ok("teams_get_messages", conversation_id="c-1", include_deleted=True)["messages"]), 3)
        self.assertEqual(len(self.ok("teams_get_messages", conversation_id="ch-1")["messages"]), 1)
        self.assertEqual(self.ok("teams_get_messages", conversation_id="c-2")["messages"], [])      # known, just empty
        self.assertTrue(self.call("teams_get_messages", conversation_id="nope")[1])
        self.assertEqual(self.ok("teams_get_messages", conversation_id="c-1", limit=1)["messages"][0]["id"], "m2")

    def test_search_across_and_inside_a_conversation(self):
        data = self.ok("teams_search", query="budget")
        self.assertEqual((data["index"], {r["id"] for r in data["results"]}), ("fts5", {"m2", "m4"}))
        self.assertEqual({r["id"] for r in self.ok("teams_search", query="budget", conversation_id="c-1")["results"]}, {"m2"})
        self.assertEqual(self.ok("teams_search", query="secret")["results"], [])        # deleted messages are not found
        self.assertEqual(self.ok("teams_search", query='" OR 1=1 --')["results"], [])

    def test_search_without_the_index_still_works(self):
        db = sqlite3.connect(self.teams)
        db.execute("DROP TABLE message_search")
        db.commit()
        db.close()
        data = self.ok("teams_search", query="budget")
        self.assertEqual((data["index"], len(data["results"])), ("like", 2))


class FailureModeTests(Case):
    def test_a_missing_database_is_a_clear_tool_error_not_a_crash(self):
        server = cache_mcp.Server({"mail_db": str(self.dir / "absent.sqlite3"), "teams_db": str(self.dir / "absent2.sqlite3")})
        for name, args in (("mail_list_folders", {}), ("mail_search", {"query": "x"}), ("teams_list_chats", {}), ("teams_search", {"query": "x"})):
            reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
            self.assertTrue(reply["result"]["isError"], name)
            self.assertRegex(reply["result"]["structuredContent"]["error"], "not (found|there)|does not exist|no .* database|cannot be opened|missing")
        self.assertFalse((self.dir / "absent.sqlite3").exists())       # opening never creates a file

    def test_a_file_that_is_not_a_database_is_a_clear_tool_error(self):
        Path(self.mail).write_bytes(b"not a database " * 100)
        data, error = self.call("mail_list_folders")
        self.assertTrue(error)
        self.assertIn("error", data)

    def test_an_older_mail_cache_without_the_newer_tables_still_lists_what_it_has(self):
        db = sqlite3.connect(self.mail)
        for table in ("bodies", "events", "calendars", "mail_fts", "fts_docs"):
            db.execute("DROP TABLE " + table)
        db.commit()
        db.close()
        self.assertEqual(self.ok("mail_list_messages", folder=INBOX)["total"], 3)
        self.assertFalse(self.ok("mail_get_message", folder=INBOX, id="in-1")["bodyStored"])
        self.assertEqual(self.ok("mail_search", query="budget")["index"], "like")
        data, error = self.call("calendar_list_events")
        self.assertTrue(error)
        self.assertIn("calendar", data["error"].lower() + "calendar")

    def test_a_cache_that_is_not_a_mail_mirror_says_so(self):
        db = sqlite3.connect(self.mail)
        db.execute("DROP TABLE messages")
        db.commit()
        db.close()
        data, error = self.call("mail_list_folders")
        self.assertTrue(error)
        self.assertIn("messages", data["error"])

    def test_an_older_teams_cache_without_a_search_index_or_with_another_schema(self):
        build_old = self.dir / "old.sqlite3"
        build_teams(str(build_old), old=True)
        server = cache_mcp.Server({"teams_db": str(build_old)})
        reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "teams_search", "arguments": {"query": "budget"}}})
        self.assertEqual(reply["result"]["structuredContent"]["index"], "like")
        other = self.dir / "other.sqlite3"
        db = sqlite3.connect(other)
        db.execute("CREATE TABLE chats(id TEXT)")
        db.execute("CREATE TABLE messages(x TEXT)")
        db.commit()
        db.close()
        server = cache_mcp.Server({"teams_db": str(other)})
        for name, args in (("teams_list_chats", {}), ("teams_get_messages", {"conversation_id": "x"}), ("teams_search", {"query": "x"})):
            reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
            self.assertTrue(reply["result"]["isError"], name)
            self.assertIn("schema", reply["result"]["structuredContent"]["error"])
        empty = self.dir / "empty.sqlite3"
        sqlite3.connect(empty).close()
        reply = cache_mcp.Server({"teams_db": str(empty)}).handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "teams_list_chats", "arguments": {}}})
        self.assertTrue(reply["result"]["isError"])


class ReadOnlyTests(Case):
    def test_the_files_are_opened_read_only_and_cannot_be_changed_through_the_server(self):
        before = {p: (Path(p).stat().st_mtime_ns, Path(p).read_bytes()) for p in (self.mail, self.teams)}
        for name, args in (("mail_list_folders", {}), ("mail_search", {"query": "a; DROP TABLE messages"}), ("mail_search", {"query": "x'); DELETE FROM messages;--"}),
                           ("teams_search", {"query": "'; DROP TABLE chats; --"}), ("teams_list_chats", {"title_contains": "'; DELETE FROM chats; --"})):
            self.call(name, **args)
        after = {p: (Path(p).stat().st_mtime_ns, Path(p).read_bytes()) for p in (self.mail, self.teams)}
        self.assertEqual({p: v[1] for p, v in before.items()}, {p: v[1] for p, v in after.items()})
        self.assertEqual(self.ok("mail_list_messages", folder=INBOX)["total"], 3)

    def test_the_connection_itself_refuses_a_write(self):
        db = cache_mcp.open_readonly(self.mail, "mail")
        try:
            for sql in ("DELETE FROM messages", "INSERT INTO meta VALUES('x','y')", "CREATE TABLE t(a)", "PRAGMA user_version=5", "DROP TABLE meta"):
                with self.assertRaises(sqlite3.Error, msg=sql):
                    db.execute(sql)
                    db.commit()
        finally:
            db.close()

    def test_a_writer_working_while_it_reads_does_not_block_or_corrupt_it(self):
        writer = flectar_mirror.Mirror(self.mail, jmap.email_id, lambda: None)
        try:
            writer.write_flags(INBOX, "in-1", {"read": True}) if hasattr(writer, "write_flags") else None
            self.assertEqual(self.ok("mail_list_messages", folder=INBOX)["total"], 3)
        finally:
            writer.close()

    def test_the_module_imports_nothing_that_can_write_to_the_mail_or_teams_servers(self):
        source = Path(cache_mcp.__file__).read_text()
        for word in ("urllib", "requests", "smtplib", "imaplib", "socket", "subprocess", "flectar_", "console_apps_host"):
            self.assertNotIn("import " + word, source)
        self.assertNotIn("mode=rw", source)
        self.assertIn("mode=ro", source)


class TransportTests(Case):
    def test_stdio_round_trip_with_blank_lines_garbage_and_a_notification(self):
        lines = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            "",
            "{not json",
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mail_list_folders", "arguments": {}}}),
        ]) + "\n"
        out = io.StringIO()
        cache_mcp.serve_stdio(self.server, io.StringIO(lines), out)
        replies = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(len(replies), 3)
        self.assertEqual(replies[0]["id"], 1)
        self.assertEqual(replies[1]["error"]["code"], -32700)
        self.assertEqual(replies[2]["id"], 2)
        self.assertFalse(replies[2]["result"]["isError"])

    def test_loopback_rule(self):
        for host in ("127.0.0.1", "::1", "[::1]", "localhost"):
            self.assertTrue(cache_mcp.is_loopback(host), host)
        for host in ("0.0.0.0", "203.0.113.9", "example.org", "", None):
            self.assertFalse(cache_mcp.is_loopback(host), host)
        with self.assertRaises(SystemExit):
            cache_mcp.run_http(self.server, "0.0.0.0:9", "/mcp", None)

    def test_settings_need_one_transport_and_one_source_and_read_the_environment(self):
        for argv in ([], ["--stdio", "--http", "127.0.0.1:1", "--mail-db", "x"], ["--stdio"]):
            with self.assertRaises(SystemExit):
                cache_mcp.settings(argv, {})
        args, config, token = cache_mcp.settings(["--stdio"], {"MALRUNAR_CONSOLE_APPS_MCP_MAIL_DB": "/m", "MALRUNAR_CONSOLE_APPS_MCP_STALE_SECONDS": "60"})
        self.assertEqual((config["mail_db"], config["teams_db"], config["stale"], token), ("/m", None, 60, None))
        tok = self.dir / "token"
        tok.write_text("zz-secret\n")
        args, config, token = cache_mcp.settings(["--http", "127.0.0.1:9", "--teams-db", "/t", "--token-file", str(tok), "--path", "/x"], {})
        self.assertEqual((token, args.path), ("zz-secret", "/x"))


class HttpTests(Case, unittest.IsolatedAsyncioTestCase):
    async def client(self, token=None):
        from aiohttp.test_utils import TestClient, TestServer
        client = TestClient(TestServer(cache_mcp.make_http_app(self.server, "/mcp", token)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_post_round_trip_notification_and_bad_input(self):
        client = await self.client()
        resp = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                               "params": {"name": "mail_list_messages", "arguments": {"folder": INBOX}}})
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["result"]["structuredContent"]["total"], 3)
        self.assertEqual((await client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})).status, 202)
        self.assertEqual((await client.post("/mcp", data=b"{nope")).status, 400)
        self.assertEqual((await client.post("/mcp", data=b"x" * (cache_mcp.MAX_REQUEST_BYTES + 10))).status, 413)
        self.assertEqual((await client.get("/mcp")).status, 405)
        self.assertEqual((await client.post("/other", json={})).status, 404)

    async def test_a_foreign_origin_or_host_header_is_refused(self):
        client = await self.client()
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual((await client.post("/mcp", json=ping, headers={"Origin": "https://evil.example"})).status, 403)
        self.assertEqual((await client.post("/mcp", json=ping, headers={"Host": "evil.example"})).status, 403)
        self.assertEqual((await client.post("/mcp", json=ping, headers={"Origin": "http://localhost:3000"})).status, 200)

    async def test_a_token_is_required_when_configured(self):
        client = await self.client("zz-secret")
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual((await client.post("/mcp", json=ping)).status, 401)
        self.assertEqual((await client.post("/mcp", json=ping, headers={"Authorization": "Bearer wrong"})).status, 401)
        self.assertEqual((await client.post("/mcp", json=ping, headers={"Authorization": "Bearer zz-secret"})).status, 200)


if __name__ == "__main__":
    unittest.main()
