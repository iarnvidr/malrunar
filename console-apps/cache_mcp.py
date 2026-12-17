#!/usr/bin/env python3
"""A read-only MCP server over the console's server-side caches.

Two caches, each a SQLite file that another process keeps current:

  mail      the Flectar mirror (flectar_mirror.py): folders, message list rows, stored bodies,
            full-text index, calendars and events
  Teams     the Rusty Teams backend's mirror database (chats, channels, messages, search index)

The server opens both read-only (SQLite URI mode=ro and PRAGMA query_only), one connection per
call, so it never blocks the writers and can never change what it reads. It has no tool that
writes, sends or marks anything, and it never calls the host or a backend: it answers from the
files, whatever their age. Every answer carries `syncedAt` (when the cache was last filled from
the source, ISO 8601 UTC), `ageSeconds` and `stale`, so a caller knows how fresh it is.

Each cache file belongs to one owner (the mirror keeps one file per user); the server serves
exactly the files it is given and mixes nothing. There are no default paths.

The protocol is the small part of MCP that tools need, spoken here directly (JSON-RPC 2.0):
`initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call`. Transports: stdio
(newline-delimited JSON) and streamable HTTP (one POST per message, JSON answers) on a loopback
address only.

  python3 cache_mcp.py --stdio --mail-db FILE [--teams-db FILE]
  python3 cache_mcp.py --http 127.0.0.1:PORT --mail-db FILE [--teams-db FILE] [--token-file FILE]

Settings may also come from the environment: MALRUNAR_CONSOLE_APPS_MCP_MAIL_DB,
_TEAMS_DB, _HTTP, _TOKEN_FILE, _PATH (the URL path, default /mcp), _STALE_SECONDS (default 1800).
Standard library only, plus aiohttp for the HTTP transport.
"""
import argparse
import hmac
import html.parser
import ipaddress
import json
import os
import re
import sqlite3
import sys
import time
import zlib
from datetime import datetime, timezone
from urllib.parse import quote

VERSION = "0.1.0"
SERVER_NAME = "console-apps-cache"
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
PREFIX = "MALRUNAR_CONSOLE_APPS_MCP_"
MAX_REQUEST_BYTES = 1 << 20
DEFAULT_STALE = 1800
MAX_LIMIT = 200
TEAMS_META_KEYS = ("chats_full_refreshed_at", "teams_refreshed_at", "teams_new_channel_refreshed_at", "team_layout_refreshed_at")


class ToolError(Exception):
    """A failure the caller should read (shown as an isError tool result)."""


# --- small helpers ------------------------------------------------------------------

def iso(epoch):
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _limit(value, default=50):
    try:
        number = int(value if value is not None else default)
    except (TypeError, ValueError):
        raise ToolError("limit must be a number")
    return max(1, min(number, MAX_LIMIT))


def _offset(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        raise ToolError("offset must be a number")


def _text_arg(args, name, required=False, maximum=500):
    value = args.get(name)
    if value is None or value == "":
        if required:
            raise ToolError("%s is required" % name)
        return None
    if not isinstance(value, str) or len(value) > maximum:
        raise ToolError("%s must be a string of at most %d characters" % (name, maximum))
    return value


def _flag(args, name):
    return args.get(name) is True


def fts_query(text):
    """FTS5 MATCH text for free input: every word, as a quoted token, the last one as a prefix."""
    words = [w for w in "".join(ch if ch.isalnum() else " " for ch in text).split() if w]
    if not words:
        raise ToolError("query has no searchable words")
    return " ".join('"%s"' % w for w in words[:-1]) + (" " if len(words) > 1 else "") + '"%s"*' % words[-1]


def like_pattern(text):
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class _Stripper(html.parser.HTMLParser):
    BREAKS = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self.BREAKS:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(self.skip - 1, 0)
        elif tag in self.BREAKS:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_text(value):
    if not value:
        return ""
    stripper = _Stripper()
    try:
        stripper.feed(value)
        stripper.close()
    except Exception:
        return re.sub(r"<[^>]*>", " ", value)
    return re.sub(r"\n\s*\n+", "\n\n", "".join(stripper.out)).strip()


def open_readonly(path, what):
    """A read-only connection; a clear ToolError when the file is not there or not a database."""
    if not path:
        raise ToolError("the %s cache is not configured on this server" % what)
    if not os.path.isfile(path):
        raise ToolError("the %s cache does not exist yet (its writer has not created it); nothing to read" % what)
    try:
        db = sqlite3.connect("file:%s?mode=ro" % quote(path), uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=1")
        db.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return db
    except sqlite3.Error as exc:
        raise ToolError("the %s cache cannot be opened (%s)" % (what, str(exc)[:100]))


def tables_of(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}


def need(db, what, *names):
    have = tables_of(db)
    missing = [n for n in names if n not in have]
    if missing:
        raise ToolError("the %s cache has no %s: it is empty or from another version of its writer" % (what, ", ".join(missing)))


def freshness(epoch, stale_after, now=None):
    now = time.time() if now is None else now
    if epoch is None:
        return {"syncedAt": None, "ageSeconds": None, "stale": True}
    age = max(0, int(now - float(epoch)))
    return {"syncedAt": iso(epoch), "ageSeconds": age, "stale": age > stale_after}


# --- the mail tools (Flectar mirror) --------------------------------------------------

def _meta(db, key):
    try:
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def _float(value):
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def _mail_row(item, folder, has_body):
    return {"folder": folder, "id": item.get("id"), "subject": item.get("subject"), "from": item.get("author"),
            "to": item.get("recipients"), "date": item.get("date"), "read": bool(item.get("read")),
            "flagged": bool(item.get("flagged")), "preview": item.get("preview"), "bodyStored": has_body}


class MailTools:
    def __init__(self, path, stale_after):
        self.path, self.stale_after = path, stale_after

    def _open(self):
        db = open_readonly(self.path, "mail")
        need(db, "mail", "folders", "messages", "meta")
        return db

    def _fresh(self, db):
        stamp = _float(_meta(db, "last_ok"))
        if stamp is None:       # a file that no pass has finished yet: the newest folder listing is the best evidence
            row = db.execute("SELECT MAX(listed_at) FROM folders").fetchone()
            stamp = row[0] if row else None
        return freshness(stamp, self.stale_after)

    def list_folders(self, args):
        db = self._open()
        try:
            rows = db.execute("SELECT path, total, unread, rows, listed_at, complete, is_primary FROM folders ORDER BY ord").fetchall()
            folders = [{"path": r["path"], "total": r["total"], "unread": r["unread"], "messagesStored": r["rows"],
                        "complete": bool(r["complete"]), "mainAccount": bool(r["is_primary"]),
                        **freshness(r["listed_at"], self.stale_after)} for r in rows]
            return {**self._fresh(db), "folders": folders}
        finally:
            db.close()

    def list_messages(self, args):
        folder = _text_arg(args, "folder", required=True)
        limit, offset = _limit(args.get("limit")), _offset(args.get("offset"))
        db = self._open()
        try:
            where, params = ["folder = ?"], [folder]
            if _flag(args, "unread_only"):
                where.append("read = 0")
            if _flag(args, "flagged_only"):
                where.append("flagged = 1")
            since = _text_arg(args, "since")
            if since:
                where.append("date >= ?")
                params.append(since)
            clause = " AND ".join(where)
            total = db.execute("SELECT COUNT(*) FROM messages WHERE " + clause, params).fetchone()[0]
            rows = db.execute("SELECT item FROM messages WHERE " + clause + " ORDER BY ord LIMIT ? OFFSET ?", params + [limit, offset]).fetchall()
            stored = self._stored(db, folder)
            out = {**self._fresh(db), "folder": folder, "total": total, "offset": offset, "messages": [
                _mail_row(json.loads(r[0]), folder, json.loads(r[0]).get("id") in stored) for r in rows]}
            f = db.execute("SELECT listed_at FROM folders WHERE path=?", (folder,)).fetchone()
            out["folderSynced"] = freshness(f[0] if f else None, self.stale_after)
            if f is None:
                raise ToolError("no such folder in the mail cache: " + folder)
            return out
        finally:
            db.close()

    @staticmethod
    def _stored(db, folder):
        if "bodies" not in tables_of(db):
            return set()
        return {r[0] for r in db.execute("SELECT id FROM bodies WHERE folder=?", (folder,))}

    def get_message(self, args):
        folder, mid = _text_arg(args, "folder", required=True), _text_arg(args, "id", required=True, maximum=1000)
        limit = int(args.get("max_chars") or 20000)
        db = self._open()
        try:
            row = db.execute("SELECT item FROM messages WHERE folder=? AND id=?", (folder, mid)).fetchone()
            if row is None:
                raise ToolError("no such message in the mail cache (it may be older than the mirror's window, or gone)")
            item = json.loads(row[0])
            out = {**self._fresh(db), **_mail_row(item, folder, False)}
            body = None
            if "bodies" in tables_of(db):
                b = db.execute("SELECT data, fetched_at FROM bodies WHERE folder=? AND id=?", (folder, mid)).fetchone()
                if b is not None:
                    try:
                        body = json.loads(zlib.decompress(b[0]).decode())
                    except (zlib.error, ValueError):
                        body = None
                    out["bodyFetchedAt"] = iso(b[1])
            out["bodyStored"] = body is not None
            if body is None:
                out["note"] = "the body is not stored yet (the mirror's background fill has not reached it, or it is older than the body age limit); the list fields are all there is"
                return out
            text = body.get("text") or ""
            out.update({"subject": body.get("subject") or out["subject"], "fromAddresses": body.get("from"), "toAddresses": body.get("to"),
                        "cc": body.get("cc"), "replyTo": body.get("replyTo"), "messageId": body.get("messageId"),
                        "inReplyTo": body.get("inReplyTo"), "references": body.get("references"),
                        "text": text[:limit], "textTruncated": len(text) > limit,
                        "attachments": [{"part": a.get("part"), "name": a.get("name"), "contentType": a.get("contentType"),
                                         "size": a.get("size"), "inline": bool(a.get("inline"))} for a in body.get("attachments") or []]})
            if _flag(args, "include_html") and body.get("document"):
                out["html"] = body["document"][:limit * 4]
            return out
        finally:
            db.close()

    def search(self, args):
        text = _text_arg(args, "query", required=True)
        folder = _text_arg(args, "folder")
        limit, offset = _limit(args.get("limit")), _offset(args.get("offset"))
        db = self._open()
        try:
            have = tables_of(db)
            out = {**self._fresh(db)}
            if "mail_fts" in have and "fts_docs" in have:
                where, params = "mail_fts MATCH ?", [fts_query(text)]
                if folder:
                    where += " AND m.folder = ?"
                    params.append(folder)
                if _flag(args, "unread_only"):
                    where += " AND m.read = 0"
                sql = ("FROM mail_fts JOIN fts_docs d ON d.rowid = mail_fts.rowid JOIN messages m ON m.folder = d.folder AND m.id = d.id WHERE " + where)
                try:
                    total = db.execute("SELECT COUNT(*) " + sql, params).fetchone()[0]
                    rows = db.execute("SELECT m.item, snippet(mail_fts, 3, '[', ']', '...', 14) AS hit " + sql +
                                      " ORDER BY m.date DESC LIMIT ? OFFSET ?", params + [limit, offset]).fetchall()
                except sqlite3.OperationalError as exc:
                    raise ToolError("the mail search index cannot be read (%s)" % str(exc)[:80])
                out["index"] = "fts5"
                out["results"] = [{**_mail_row(json.loads(r["item"]), json.loads(r["item"]).get("folderPath"), False), "match": r["hit"]} for r in rows]
            else:
                like = like_pattern(text)
                where = ("(json_extract(item,'$.subject') LIKE ?1 ESCAPE '\\' OR json_extract(item,'$.author') LIKE ?1 ESCAPE '\\' "
                         "OR json_extract(item,'$.recipients') LIKE ?1 ESCAPE '\\' OR json_extract(item,'$.preview') LIKE ?1 ESCAPE '\\')")
                params = [like]
                if folder:
                    where += " AND folder = ?2"
                    params.append(folder)
                total = db.execute("SELECT COUNT(*) FROM messages WHERE " + where, params).fetchone()[0]
                rows = db.execute("SELECT item, folder FROM messages WHERE " + where + " ORDER BY date DESC LIMIT %d OFFSET %d" % (limit, offset), params)
                out["index"] = "like"
                out["results"] = [_mail_row(json.loads(r["item"]), r["folder"], False) for r in rows]
            out["total"] = total
            return out
        finally:
            db.close()

    def calendar_events(self, args):
        db = self._open()
        try:
            need(db, "mail", "events", "calendars")
            now = time.time()
            lo = self._time(args.get("start"), now)
            hi = self._time(args.get("end"), now + 14 * 86400)
            if hi <= lo:
                raise ToolError("end must be after start")
            where, params = ["end > ?", "start < ?"], [int(lo * 1000), int(hi * 1000)]
            cal = _text_arg(args, "calendar_id")
            if cal:
                where.append("cal = ?")
                params.append(cal)
            text = _text_arg(args, "query")
            if text:
                where.append("(subject LIKE ? ESCAPE '\\' OR json_extract(data,'$.location') LIKE ? ESCAPE '\\' OR json_extract(data,'$.bodyPreview') LIKE ? ESCAPE '\\')")
                params += [like_pattern(text)] * 3
            limit = _limit(args.get("limit"), 100)
            rows = db.execute("SELECT data FROM events WHERE " + " AND ".join(where) + " ORDER BY start, key LIMIT ?", params + [limit]).fetchall()
            events = []
            for r in rows:
                ev = json.loads(r[0])
                events.append({"calendarId": ev.get("calendarId"), "key": ev.get("key"), "subject": ev.get("subject"),
                               "start": iso((ev.get("start") or 0) / 1000), "end": iso((ev.get("end") or 0) / 1000),
                               "allDay": bool(ev.get("isAllDay")), "location": ev.get("location"), "organizer": ev.get("organizer"),
                               "attendees": ev.get("attendees"), "cancelled": bool(ev.get("cancelled")), "showAs": ev.get("showAs"),
                               "bodyPreview": ev.get("bodyPreview")})
            cals = [json.loads(r[0]) for r in db.execute("SELECT data FROM calendars ORDER BY ord")]
            window = _meta(db, "calendar_window")
            return {**freshness(_float(_meta(db, "calendar_synced_at")), self.stale_after),
                    "calendarError": _meta(db, "calendar_error") or None,
                    "mirroredWindow": json.loads(window) if window else None,
                    "calendars": [{"id": c.get("id"), "name": c.get("name"), "writable": bool(c.get("writable"))} for c in cals],
                    "from": iso(lo), "to": iso(hi), "events": events}
        finally:
            db.close()

    @staticmethod
    def _time(value, default):
        if value in (None, ""):
            return default
        if not isinstance(value, str):
            raise ToolError("start and end are ISO 8601 times (2030-01-31 or 2030-01-31T09:00:00Z)")
        text = value.strip().replace("Z", "+00:00")
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            raise ToolError("start and end are ISO 8601 times (2030-01-31 or 2030-01-31T09:00:00Z)")
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()


# --- the Teams tools (Rusty Teams backend mirror) -------------------------------------

class TeamsTools:
    def __init__(self, path, stale_after):
        self.path, self.stale_after = path, stale_after

    def _open(self):
        db = open_readonly(self.path, "Teams")
        need(db, "Teams", "chats", "messages")
        return db

    def _fresh(self, db):
        stamps = []
        for key in TEAMS_META_KEYS:
            value = _meta(db, key)
            if value and value.isdigit():
                stamps.append(int(value) / 1000)
        if stamps:
            when = max(stamps)
        else:
            try:
                when = os.stat(self.path).st_mtime
            except OSError:
                when = None
        out = freshness(when, self.stale_after)
        out["schemaVersion"] = db.execute("PRAGMA user_version").fetchone()[0]
        return out

    def _run(self, db, sql, params):
        try:
            return db.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            raise ToolError("the Teams cache has another schema than this tool knows (%s)" % str(exc)[:100])

    def list_chats(self, args):
        limit, offset = _limit(args.get("limit")), _offset(args.get("offset"))
        db = self._open()
        try:
            where, params = [], []
            kind = _text_arg(args, "kind")
            if kind:
                where.append("kind = ?")
                params.append(kind)
            if _flag(args, "unread_only"):
                where.append("unread > 0")
            title = _text_arg(args, "title_contains")
            if title:
                where.append("(title LIKE ? ESCAPE '\\' OR member_summary LIKE ? ESCAPE '\\')")
                params += [like_pattern(title)] * 2
            clause = (" WHERE " + " AND ".join(where)) if where else ""
            rows = self._run(db, "SELECT id, kind, title, member_summary, last_message_at, unread FROM chats" + clause +
                             " ORDER BY last_message_at DESC LIMIT ? OFFSET ?", params + [limit, offset])
            out = {**self._fresh(db), "chats": [
                {"id": r["id"], "kind": r["kind"], "title": r["title"], "members": r["member_summary"],
                 "lastMessageAt": iso(r["last_message_at"] / 1000) if r["last_message_at"] else None, "unread": r["unread"]} for r in rows]}
            if _flag(args, "include_channels"):
                have = tables_of(db)
                if {"channels", "teams"} <= have:
                    chans = self._run(db, "SELECT c.id, c.name, t.name AS team, c.last_message_at, c.unread FROM channels c "
                                          "JOIN teams t ON t.id = c.team_id ORDER BY c.last_message_at DESC LIMIT ?", [limit])
                    out["channels"] = [{"id": r["id"], "name": r["name"], "team": r["team"], "unread": r["unread"],
                                        "lastMessageAt": iso(r["last_message_at"] / 1000) if r["last_message_at"] else None} for r in chans]
                else:
                    out["channels"] = []
            return out
        finally:
            db.close()

    def get_messages(self, args):
        conv = _text_arg(args, "conversation_id", required=True, maximum=1000)
        limit = _limit(args.get("limit"), 30)
        db = self._open()
        try:
            params = [conv]
            clause = "conversation_id = ?"
            before = _text_arg(args, "before")
            if before:
                moment = MailTools._time(before, None)
                clause += " AND created_at < ?"
                params.append(int(moment * 1000))
            if not _flag(args, "include_deleted"):
                clause += " AND deleted = 0"
            rows = self._run(db, "SELECT message_id, sender_id, sender_name, created_at, edited_at, deleted, body_html, attachments_json "
                                 "FROM messages WHERE " + clause + " ORDER BY created_at DESC, message_id DESC LIMIT ?", params + [limit])
            messages = []
            for r in rows:
                try:
                    attachments = [a.get("name") or a.get("title") or "attachment" for a in json.loads(r["attachments_json"] or "[]") if isinstance(a, dict)]
                except ValueError:
                    attachments = []
                messages.append({"id": r["message_id"], "from": r["sender_name"], "fromId": r["sender_id"], "at": iso(r["created_at"] / 1000),
                                 "editedAt": iso(r["edited_at"] / 1000) if r["edited_at"] else None, "deleted": bool(r["deleted"]),
                                 "text": html_text(r["body_html"]), "attachments": attachments})
            known = self._run(db, "SELECT 1 FROM chats WHERE id=?", [conv])
            if not known and "channels" in tables_of(db):
                known = self._run(db, "SELECT 1 FROM channels WHERE id=?", [conv])
            if not messages and not known:
                raise ToolError("no such conversation in the Teams cache")
            return {**self._fresh(db), "conversationId": conv, "order": "newest first", "messages": messages}
        finally:
            db.close()

    def search(self, args):
        text = _text_arg(args, "query", required=True)
        conv = _text_arg(args, "conversation_id", maximum=1000)
        limit = _limit(args.get("limit"))
        db = self._open()
        try:
            have = tables_of(db)
            out = self._fresh(db)
            if {"message_search", "search_keys"} <= have:
                params = [fts_query(text)]
                where = "message_search MATCH ?"
                if conv:
                    where += " AND k.conversation_id = ?"
                    params.append(conv)
                rows = self._run(db, "SELECT m.conversation_id, m.message_id, m.sender_name, m.created_at, m.body_html, "
                                     "snippet(message_search, 0, '[', ']', '...', 14) AS hit FROM message_search "
                                     "JOIN search_keys k ON k.id = message_search.rowid "
                                     "JOIN messages m ON m.conversation_id = k.conversation_id AND m.message_id = k.message_id "
                                     "WHERE " + where + " AND m.deleted = 0 ORDER BY m.created_at DESC LIMIT ?", params + [limit])
                out["index"] = "fts5"
            else:
                params = [like_pattern(text)]
                where = "body_html LIKE ? ESCAPE '\\'"
                if conv:
                    where += " AND conversation_id = ?"
                    params.append(conv)
                rows = self._run(db, "SELECT conversation_id, message_id, sender_name, created_at, body_html, '' AS hit FROM messages "
                                     "WHERE " + where + " AND deleted = 0 ORDER BY created_at DESC LIMIT ?", params + [limit])
                out["index"] = "like"
            titles = {}
            for r in self._run(db, "SELECT id, title FROM chats", []):
                titles[r["id"]] = r["title"]
            out["results"] = [{"conversationId": r["conversation_id"], "conversation": titles.get(r["conversation_id"]), "id": r["message_id"],
                               "from": r["sender_name"], "at": iso(r["created_at"] / 1000), "match": r["hit"] or html_text(r["body_html"])[:200]}
                              for r in rows]
            return out
        finally:
            db.close()


# --- the tool table --------------------------------------------------------------------

def _schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


S = {"type": "string"}
N = {"type": "integer"}
B = {"type": "boolean"}


def build_tools(config):
    stale = config.get("stale", DEFAULT_STALE)
    tools = []
    if config.get("mail_db"):
        mail = MailTools(config["mail_db"], stale)
        tools += [
            ("mail_list_folders", "List the mailbox folders held in the server-side mail cache with message counts and when each was last synced.",
             _schema({}), mail.list_folders),
            ("mail_list_messages", "List messages of one folder from the mail cache, newest first.",
             _schema({"folder": S, "limit": N, "offset": N, "unread_only": B, "flagged_only": B, "since": S}, ["folder"]), mail.list_messages),
            ("mail_get_message", "Read one cached message: headers, text body and attachment list (no attachment bytes).",
             _schema({"folder": S, "id": S, "max_chars": N, "include_html": B}, ["folder", "id"]), mail.get_message),
            ("mail_search", "Full-text search over cached mail (subject, sender, recipients and stored body text).",
             _schema({"query": S, "folder": S, "limit": N, "offset": N, "unread_only": B}, ["query"]), mail.search),
            ("calendar_list_events", "List cached calendar events between two ISO times (default: the next 14 days).",
             _schema({"start": S, "end": S, "calendar_id": S, "query": S, "limit": N}), mail.calendar_events),
        ]
    if config.get("teams_db"):
        teams = TeamsTools(config["teams_db"], stale)
        tools += [
            ("teams_list_chats", "List cached Teams chats (newest activity first), optionally with team channels.",
             _schema({"limit": N, "offset": N, "kind": S, "unread_only": B, "title_contains": S, "include_channels": B}), teams.list_chats),
            ("teams_get_messages", "Read cached messages of one Teams chat or channel, newest first.",
             _schema({"conversation_id": S, "limit": N, "before": S, "include_deleted": B}, ["conversation_id"]), teams.get_messages),
            ("teams_search", "Full-text search over cached Teams messages.",
             _schema({"query": S, "conversation_id": S, "limit": N}, ["query"]), teams.search),
        ]
    return {name: {"description": desc, "inputSchema": schema, "run": fn} for name, desc, schema, fn in tools}


class Server:
    def __init__(self, config):
        self.tools = build_tools(config)

    def listing(self):
        return [{"name": n, "description": t["description"], "inputSchema": t["inputSchema"],
                 "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}}
                for n, t in self.tools.items()]

    def call(self, name, arguments):
        tool = self.tools.get(name)
        if tool is None:
            raise KeyError(name)
        if not isinstance(arguments, dict):
            return self._result({"error": "arguments must be an object"}, True)
        unknown = set(arguments) - set(tool["inputSchema"]["properties"])
        if unknown:
            return self._result({"error": "unknown argument(s): " + ", ".join(sorted(unknown))}, True)
        try:
            return self._result(tool["run"](arguments), False)
        except ToolError as exc:
            return self._result({"error": str(exc)}, True)
        except Exception as exc:    # never take the server down, never leak a traceback
            return self._result({"error": "the tool failed (%s)" % exc.__class__.__name__}, True)

    @staticmethod
    def _result(data, is_error):
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=1)}], "structuredContent": data if not is_error else {"error": data["error"]},
                "isError": is_error}

    def handle(self, message):
        """One JSON-RPC message -> the response dict, or None for a notification."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "not a JSON-RPC 2.0 request"}}
        mid, method, params = message.get("id"), message.get("method"), message.get("params") or {}
        if "method" not in message:
            return None     # a response from the client: nothing to do
        if mid is None and "id" not in message:
            return None     # notification
        def ok(result):
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        def fail(code, text):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}
        if method == "initialize":
            wanted = params.get("protocolVersion")
            return ok({"protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0],
                       "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": SERVER_NAME, "version": VERSION},
                       "instructions": "Read-only access to server-side caches of mail, calendar and Teams. Every result says when the cache was last synced (syncedAt) and whether that is stale."})
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": self.listing()})
        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return fail(-32602, "tools/call needs a tool name")
            try:
                return ok(self.call(params["name"], params.get("arguments") or {}))
            except KeyError:
                return fail(-32602, "unknown tool: " + params["name"][:80])
        return fail(-32601, "method not found: %s" % str(method)[:80])


# --- transports ------------------------------------------------------------------------

def serve_stdio(server, stdin=None, stdout=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = handle_payload(server, payload)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()


def handle_payload(server, payload):
    if isinstance(payload, list):
        replies = [r for r in (server.handle(m) for m in payload) if r is not None]
        return replies or None
    return server.handle(payload)


def is_loopback(host):
    host = (host or "").strip("[]")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def make_http_app(server, path="/mcp", token=None):
    from aiohttp import web
    import asyncio

    @web.middleware
    async def guard(request, handler):
        if not is_loopback(request.remote):
            return web.Response(status=403, text="loopback only")
        host = request.headers.get("Host", "")
        name = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
        if not is_loopback(name):
            return web.Response(status=403, text="loopback host names only")
        origin = request.headers.get("Origin")
        if origin:
            from urllib.parse import urlsplit
            if not is_loopback(urlsplit(origin).hostname or ""):
                return web.Response(status=403, text="origin not allowed")
        if token:
            given = request.headers.get("Authorization", "")
            if not given.startswith("Bearer ") or not hmac.compare_digest(given[7:].encode(), token.encode()):
                return web.Response(status=401, text="a bearer token is required", headers={"WWW-Authenticate": "Bearer"})
        return await handler(request)

    async def post(request):
        body = await request.read()      # raises 413 above client_max_size
        try:
            payload = json.loads(body)
        except ValueError:
            return web.json_response({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status=400)
        reply = await asyncio.to_thread(handle_payload, server, payload)
        if reply is None:
            return web.Response(status=202)
        return web.json_response(reply, headers={"Cache-Control": "no-store"})

    async def not_allowed(request):
        return web.Response(status=405, headers={"Allow": "POST"}, text="this server only answers POST (no event stream)")

    app = web.Application(middlewares=[guard], client_max_size=MAX_REQUEST_BYTES)
    app.router.add_post(path, post)
    app.router.add_route("*", path, not_allowed)
    return app


def run_http(server, listen, path, token):
    from aiohttp import web
    host, _, port = listen.rpartition(":")
    if not is_loopback(host):
        raise SystemExit("cache_mcp: --http must name a loopback address (127.0.0.1 or ::1), not %r" % host)
    web.run_app(make_http_app(server, path, token), host=host.strip("[]"), port=int(port), print=None)


def settings(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    env = lambda name: environ.get(PREFIX + name) or None
    parser = argparse.ArgumentParser(description="Read-only MCP server over the mail, calendar and Teams caches")
    parser.add_argument("--stdio", action="store_true", help="speak newline-delimited JSON-RPC on stdin/stdout")
    parser.add_argument("--http", default=env("HTTP"), metavar="HOST:PORT", help="streamable HTTP on a loopback address")
    parser.add_argument("--path", default=env("PATH") or "/mcp", help="URL path of the HTTP endpoint")
    parser.add_argument("--mail-db", default=env("MAIL_DB"), help="the Flectar mirror SQLite file of one owner")
    parser.add_argument("--teams-db", default=env("TEAMS_DB"), help="the Rusty Teams backend cache.sqlite3 of one owner")
    parser.add_argument("--token-file", default=env("TOKEN_FILE"), help="file holding a bearer token the HTTP transport requires")
    parser.add_argument("--stale-seconds", type=int, default=int(env("STALE_SECONDS") or DEFAULT_STALE))
    args = parser.parse_args(argv)
    if not (args.stdio or args.http) or (args.stdio and args.http):
        parser.error("choose exactly one of --stdio and --http")
    if not (args.mail_db or args.teams_db):
        parser.error("give at least one of --mail-db and --teams-db (there are no default paths)")
    token = None
    if args.token_file:
        with open(args.token_file) as fh:
            token = fh.read().strip() or None
        if token is None:
            parser.error("the token file is empty")
    return args, {"mail_db": args.mail_db, "teams_db": args.teams_db, "stale": args.stale_seconds}, token


def main(argv=None):
    args, config, token = settings(argv)
    server = Server(config)
    if args.stdio:
        serve_stdio(server)
    else:
        run_http(server, args.http, args.path, token)


if __name__ == "__main__":
    main()
