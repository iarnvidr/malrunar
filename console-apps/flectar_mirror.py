"""The server-side copy of the mailbox that Flectar Mail reads.

One SQLite file per user (STATE/users/<owner>/flectar/mirror.sqlite3, WAL, mode
0600) holds the folder list, the message list rows of every mail folder of every
mail account (the shared mailbox included), the change journal behind JMAP
Email/changes, and a few meta values (state epoch and number, window, readiness,
last upstream error). A Refresher task, started with the app, keeps it current
by calling the mail client directly every 20-60 seconds:

  listFolders -> re-list only the folders whose (total, unread) changed (and
  those written to through the bridge, and, slowly, each one now and then
  because a star changes no count) -> diff into the journal -> wake the push
  stream.

The JMAP bridge (flectar_jmap.py) then answers folder lists, message lists,
Email/changes and the state strings from here without a single call to
Thunderbird, and the state strings (epoch, number, journal) survive a restart,
so the client asks for a delta and not a full resync.

Stage 3 keeps the rest of the mailbox and the calendar in the same file:

  bodies        the full message (text, html document, headers, attachment list) of every
                mirrored message younger than BODY_DAYS, newest first, filled by BodyBackfill
                (one message at a time, paused while a client waits for the mail client) and
                by every message a client opens; oldest dropped first above the size cap
  attachments   attachment bytes, only the ones somebody asked for, least recently used first
  mail_fts      SQLite FTS5 over subject, sender, recipients and body text
  calendars,    the calendar list and the events of a window (-1 year .. +2 years), filled
  events        by CalendarSync

Nothing in this module imports the bridge: what it needs to know about the
mail model (which folders to mirror, how an email id is made) is passed in.
"""
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PAGE = 200                  # messages per getRecentMessages call
JOURNAL_KEEP = 1000         # journal steps kept
RELIST_AFTER = 600          # seconds after which a folder is due a re-read whatever its counts say (one per pass, while a client listens)
DIRTY_FOR = 90              # seconds a folder written through the bridge is read again on every pass
FAST, SLOW = 20, 60         # seconds between passes while a client listens / when none does
FAILS_BEFORE_READONLY = 2   # failed passes in a row that count as "upstream is down"
BODY_DAYS = 180             # bodies are kept for messages this young; the headers are kept for the whole window
BODY_BYTES = 2 << 30        # cap on the stored bodies (their compressed size)
ATTACHMENT_BYTES = 512 << 20    # cap on the stored attachment bytes (least recently used go first)
SCHEMA_VERSION = 3          # a file with another version (or none, but tables) is dropped and rebuilt: it is only a cache
STALE_AFTER = 1800          # seconds after which a folder's copy is reported as stale
IDLE_RELIST_AFTER = 3600    # seconds between full comparisons of one folder while no client listens
IDLE_MAX = 180              # the longest wait between two passes while nothing changes and no client listens
SLOW_CALL = 5.0             # a host call that takes longer than this (seconds) counts as "the host is slow"
BACKOFF_MAX = 120           # the longest pause the load gate puts in front of a mirror call
CALENDAR_SAFETY = 21600     # seconds between calendar syncs while the calendar file reports changes itself
BODY_RETRY = 3600           # seconds before a body that could not be read is asked for again
CALENDAR_PAST_DAYS = 365
CALENDAR_FUTURE_DAYS = 730

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS folders(
    path TEXT PRIMARY KEY, ord INTEGER NOT NULL, is_primary INTEGER NOT NULL,
    total INTEGER, unread INTEGER,
    listed_at REAL, listed_after TEXT, complete INTEGER NOT NULL DEFAULT 0, rows INTEGER NOT NULL DEFAULT 0,
    err TEXT, err_at REAL);
CREATE TABLE IF NOT EXISTS messages(
    folder TEXT NOT NULL, id TEXT NOT NULL, ord INTEGER NOT NULL, date TEXT NOT NULL,
    read INTEGER NOT NULL, flagged INTEGER NOT NULL, item TEXT NOT NULL,
    PRIMARY KEY(folder, id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS messages_date ON messages(date);
CREATE TABLE IF NOT EXISTS journal(n INTEGER PRIMARY KEY, created TEXT NOT NULL, updated TEXT NOT NULL, destroyed TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bodies(
    folder TEXT NOT NULL, id TEXT NOT NULL, mdate TEXT NOT NULL, fetched_at REAL NOT NULL, size INTEGER NOT NULL, data BLOB NOT NULL,
    PRIMARY KEY(folder, id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS bodies_mdate ON bodies(mdate);
CREATE TABLE IF NOT EXISTS body_errors(folder TEXT NOT NULL, id TEXT NOT NULL, at REAL NOT NULL, error TEXT, PRIMARY KEY(folder, id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS attachments(
    folder TEXT NOT NULL, id TEXT NOT NULL, part INTEGER NOT NULL, ctype TEXT NOT NULL, size INTEGER NOT NULL, used REAL NOT NULL, data BLOB NOT NULL,
    PRIMARY KEY(folder, id, part)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS attachments_used ON attachments(used);
CREATE TABLE IF NOT EXISTS fts_docs(rowid INTEGER PRIMARY KEY, folder TEXT NOT NULL, id TEXT NOT NULL, UNIQUE(folder, id));
CREATE TABLE IF NOT EXISTS filemap(
    folder TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL, start INTEGER NOT NULL, stop INTEGER NOT NULL,
    flags INTEGER NOT NULL DEFAULT 0, mtime REAL NOT NULL DEFAULT 0, PRIMARY KEY(folder, id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS calendars(id TEXT PRIMARY KEY, ord INTEGER NOT NULL, data TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS events(
    cal TEXT NOT NULL, key TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL, subject TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(cal, key)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS events_start ON events(start);
"""
FTS_SCHEMA = ("CREATE VIRTUAL TABLE IF NOT EXISTS mail_fts USING fts5(subject, author, recipients, body, "
              "tokenize='unicode61 remove_diacritics 2')")


def log(*a):
    print(time.strftime("%H:%M:%S"), "mirror", *a, file=sys.stderr, flush=True)


def _sig(read, flagged):
    return "%d%d" % (bool(read), bool(flagged))


def _pack(ids):
    return zlib.compress(json.dumps(sorted(ids)).encode())


def _unpack(blob):
    return set(json.loads(zlib.decompress(blob).decode())) if isinstance(blob, (bytes, bytearray)) else set(json.loads(blob))


class Listing:
    """One folder as the refresher read it: its message items (newest first, within the window)."""

    def __init__(self, items, complete, after, reason="changed"):
        """reason: why it was read: "changed" (a count moved, a write went through the bridge, first read)
        or "reconcile" (nothing said it changed: a periodic full comparison)."""
        self.items, self.complete, self.after, self.reason = items, complete, after, reason


class Mirror:
    def __init__(self, path, email_id, default_after=lambda: None, legacy_snapshot=None, body_days=BODY_DAYS,
                 body_bytes=BODY_BYTES, attachment_bytes=ATTACHMENT_BYTES, clock=time.time, stale_after=STALE_AFTER):
        """path: the SQLite file. email_id(folder, message id) -> the JMAP email id.
        default_after(): the window start while the client has named none.
        legacy_snapshot: the old snapshot.json (epoch, n, after, items), imported
        once so a client holding a state from before the mirror still gets a delta.
        body_days, body_bytes, attachment_bytes: how old a message may be for its body to be kept, and
        the caps on the stored bodies and attachment bytes (see the module docstring)."""
        self.body_days, self.body_bytes, self.attachment_bytes, self.clock = body_days, body_bytes, attachment_bytes, clock
        self.stale_after = stale_after
        self.path = Path(path)
        self.email_id = email_id
        self.default_after = default_after
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.wlock, self.rlock = threading.RLock(), threading.RLock()
        self.cond = threading.Condition()
        self.dirty = {}             # folder path -> time until which it is read on every pass
        self.started = self.done = 0     # passes started / finished
        self.need_pass = 0          # the pass number that will include the latest write through the bridge
        self.waker = None           # set by the refresher: called (from any thread) to start a pass now
        self.calendar_waker = None  # set by CalendarSync: called (from any thread) to sync the calendar now
        self.calendar_push = False  # True while the calendar file reports its own changes (a sync is then not polled for)
        self.files = None           # the flectar_files.FileIngest, when a profile directory is given
        self.file_reader = None     # function (folder, id) -> the message file's bytes
        self.rebuilt = None         # {"reason", "at"} when this process had to drop an unusable file
        self.rev = 0                # counts the passes that changed rows: readers cache by it
        self.backfill = {"state": "off", "total": 0, "done": 0, "failed": 0, "pending": 0, "updatedAt": None}
        self._start(legacy_snapshot)

    # --- the file: a cache that can always be thrown away ------------------------------

    def _connect(self):
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        tables = self.db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
        if version != SCHEMA_VERSION and (version or tables):
            raise sqlite3.DatabaseError("schema version %s, this code writes %s" % (version or "none", SCHEMA_VERSION))
        if tables:
            check = self.db.execute("PRAGMA quick_check").fetchone()[0]
            if check != "ok":
                raise sqlite3.DatabaseError("corrupt: " + str(check)[:100])
        self.db.executescript(SCHEMA)
        try:
            self.db.execute(FTS_SCHEMA)
            self.fts = True
        except sqlite3.OperationalError:
            self.fts = False    # a SQLite without FTS5: search falls back to LIKE
        self.db.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)
        self.rdb = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.rdb.row_factory = sqlite3.Row
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(str(self.path) + suffix, 0o600)
            except OSError:
                pass

    def _discard(self):
        for db in (getattr(self, "db", None), getattr(self, "rdb", None)):
            try:
                if db is not None:
                    db.close()
            except sqlite3.Error:
                pass
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(str(self.path) + suffix)
            except OSError:
                pass

    def _start(self, legacy, reason=None):
        """Opens the file. One that cannot be read, is corrupt, or has another schema version is deleted and
        started again: nothing lives only here (the mailbox is the mail server's, drafts and settings are kept
        elsewhere), a new epoch only makes a client fetch the lists again."""
        self.fails = 0
        self.last_sig = None
        if reason is None:
            try:
                self._connect()
            except sqlite3.DatabaseError as exc:
                reason = str(exc)[:200]
        if reason is not None:
            self._discard()
            self._connect()
            self.rebuilt = {"reason": reason, "at": self.clock()}
            log("rebuilt the mirror file:", reason)
        self.ready = False
        self._load_meta(legacy)
        if self.rebuilt:
            self.ready = False

    def rebuild(self, reason):
        """The file turned out unusable while running (SQLite says it is malformed): throw it away and
        start again; the refresher fills it."""
        with self.wlock, self.rlock:
            self._start(None, reason or "unusable")
            self.rev += 1
        with self.cond:
            self.cond.notify_all()

    # --- meta ----------------------------------------------------------------

    def _meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return default if row is None else row[0]

    def _set_meta(self, key, value):
        self.db.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def _load_meta(self, legacy):
        with self.wlock:
            self.epoch = self._meta("epoch")
            if self.epoch is None:
                legacy = legacy if isinstance(legacy, dict) else {}
                self.epoch = str(legacy.get("epoch") or hashlib.sha1((str(time.time()) + str(os.getpid())).encode() + os.urandom(8)).hexdigest()[:8])
                self._set_meta("epoch", self.epoch)
                self._set_meta("n", str(int(legacy.get("n") or 0)))
                if legacy.get("after"):
                    self._set_meta("after", legacy["after"])
                if legacy.get("items"):
                    self._set_meta("baseline", json.dumps(legacy["items"]))
            self.n = int(self._meta("n", "0"))
            self.after = self._meta("after")
            self.ready = self._meta("ready") == "1"
            self.last_ok = float(self._meta("last_ok", "0"))
            self.last_error = self._meta("last_error") or None

    # --- state ---------------------------------------------------------------

    def email_state(self):
        return "e%s.%d" % (self.epoch, self.n)

    def window(self):
        """The oldest date the mirror keeps (an ISO date string), or None for all time."""
        return self.after or self.default_after()

    def set_window(self, after):
        """The client named the window its message lists follow. Wakes the refresher
        when it reaches further back than what is stored."""
        if not after or after == self.after:
            return
        with self.wlock:
            current = self.window()
            earlier = current is not None and after < current
            self.after = after
            self._set_meta("after", after)
        if earlier and self.waker:
            self.waker()

    def status(self):
        with self.rlock:
            folders = self.rdb.execute("SELECT COUNT(*) FROM folders").fetchone()[0]
            rows = self.rdb.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            bodies = self.rdb.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM bodies").fetchone()
            attachments = self.rdb.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM attachments").fetchone()
        return {"ready": self.ready, "state": self.email_state(), "folders": folders, "messages": rows,
                "refreshedAt": self.last_ok or None, "error": self.last_error, "failedPasses": self.fails,
                "bodies": {"count": bodies[0], "bytes": bodies[1], "capBytes": self.body_bytes, "days": self.body_days,
                           "attachments": attachments[0], "attachmentBytes": attachments[1], "attachmentCapBytes": self.attachment_bytes,
                           "search": "fts5" if self.fts else "like"},
                "backfill": dict(self.backfill), "calendar": self.calendar_status(), "corrections": self.corrections(),
                "staleAfter": self.stale_after, "folderStatus": self.folder_status(),
                "rebuilt": self.rebuilt, "files": self.file_status()}

    def note_ok(self):
        with self.wlock:
            self.fails = 0
            self.last_ok = time.time()
            self._set_meta("last_ok", repr(self.last_ok))
            if self.last_error:
                self.last_error = None
                self._set_meta("last_error", "")

    def note_error(self, exc):
        with self.wlock:
            self.fails += 1
            self.last_error = (str(exc) or exc.__class__.__name__)[:200]
            self._set_meta("last_error", self.last_error)

    def upstream_failed(self):
        """True after enough failed refreshes in a row: Thunderbird cannot be reached."""
        return self.fails >= FAILS_BEFORE_READONLY

    # --- writes through the bridge ------------------------------------------------

    def mark_dirty(self, *paths):
        """Folders the bridge wrote to: read again on every pass for a while, and now."""
        with self.cond:
            until = time.time() + DIRTY_FOR
            for path in paths:
                self.dirty[path] = until
            self.need_pass = self.started + 1
        if self.waker:
            self.waker()

    def dirty_until(self, path):
        return self.dirty.get(path, 0)

    def wait_clean(self, timeout=8):
        """Waits (at most `timeout` seconds) for the pass that picks up the latest write
        through the bridge. True when there is nothing to wait for or it finished."""
        deadline = time.time() + timeout
        with self.cond:
            while self.done < self.need_pass:
                left = deadline - time.time()
                if left <= 0:
                    return False
                self.cond.wait(left)
        return True

    def wait_ready(self, timeout):
        deadline = time.time() + timeout
        with self.cond:
            while not self.ready:
                left = deadline - time.time()
                if left <= 0:
                    return False
                self.cond.wait(min(left, 1))
        return True

    def pass_started(self):
        with self.cond:
            self.started += 1

    def pass_finished(self):
        with self.cond:
            self.done = self.started
            self.cond.notify_all()

    # --- the refresher's side -------------------------------------------------------

    def folder_rows(self):
        with self.rlock:
            return {row["path"]: dict(row) for row in self.rdb.execute("SELECT * FROM folders")}

    def apply_pass(self, window, data, plan, listings, final=True):
        """Writes what a pass read, in one transaction.

        data:     the listFolders answer (kept as is, for the bridge's folder list)
        plan:     {path: (is_primary, total, unread)}, in folder order: every folder that is mirrored now
        listings: {path: Listing} for the folders that were read again
        final:    False while the first fill is still going (rows are written, nothing else)

        Returns True when the journal moved or the folder list changed."""
        with self.wlock:
            created, updated, destroyed = set(), set(), set()
            track = self.ready
            removed = False
            self.db.execute("BEGIN IMMEDIATE")
            try:
                existing = {row[0]: row for row in self.db.execute("SELECT path, is_primary, rows FROM folders")}
                # Folders that are gone, and rows older than the window.
                for path in existing.keys() - plan.keys():
                    removed = True
                    if track and existing[path][1]:
                        destroyed |= self._eids(path)
                    self.db.execute("DELETE FROM messages WHERE folder=?", (path,))
                    self.db.execute("DELETE FROM folders WHERE path=?", (path,))
                if window:
                    for folder, mid, read, flagged, primary in self.db.execute(
                            "SELECT m.folder, m.id, m.read, m.flagged, f.is_primary FROM messages m JOIN folders f ON f.path = m.folder "
                            "WHERE m.date < ?", (window,)).fetchall():
                        if track and primary:
                            destroyed.add(self.email_id(folder, mid))
                    removed = self.db.execute("DELETE FROM messages WHERE date < ?", (window,)).rowcount > 0 or removed
                    self.db.execute("UPDATE folders SET rows = (SELECT COUNT(*) FROM messages WHERE folder = folders.path)")
                for order, (path, (primary, total, unread)) in enumerate(plan.items()):
                    was = self.db.execute("SELECT is_primary FROM folders WHERE path=?", (path,)).fetchone()
                    listing = listings.get(path)
                    if listing is None:
                        if was is None:
                            self.db.execute("INSERT INTO folders(path, ord, is_primary, total, unread) VALUES(?,?,?,?,?)",
                                            (path, order, int(primary), total, unread))
                        else:
                            self.db.execute("UPDATE folders SET ord=?, is_primary=? WHERE path=?", (order, int(primary), path))
                        continue
                    old = {}
                    if track and was is not None and was[0]:
                        old = {self.email_id(path, row[0]): _sig(row[1], row[2])
                               for row in self.db.execute("SELECT id, read, flagged FROM messages WHERE folder=?", (path,))}
                    if listing.reason == "reconcile" and was is not None:
                        self._count_corrections(path, window, listing)
                    self.db.execute("DELETE FROM messages WHERE folder=?", (path,))
                    seen, rows = set(), []
                    for index, item in enumerate(listing.items):
                        mid = item.get("id")
                        if mid is None or mid in seen:
                            continue
                        seen.add(mid)
                        rows.append((path, mid, index, item.get("date") or "", int(bool(item.get("read"))), int(bool(item.get("flagged"))),
                                     json.dumps(item, separators=(",", ":"))))
                    self.db.executemany("INSERT INTO messages(folder, id, ord, date, read, flagged, item) VALUES(?,?,?,?,?,?,?)", rows)
                    self._index_listing(path, listing.items)
                    self.db.execute(
                        "INSERT INTO folders(path, ord, is_primary, total, unread, listed_at, listed_after, complete, rows) VALUES(?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(path) DO UPDATE SET ord=excluded.ord, is_primary=excluded.is_primary, total=excluded.total, "
                        "unread=excluded.unread, listed_at=excluded.listed_at, listed_after=excluded.listed_after, complete=excluded.complete, rows=excluded.rows, "
                        "err=NULL, err_at=NULL",
                        (path, order, int(primary), total, unread, self.clock(), listing.after, int(listing.complete), len(rows)))
                    if track and primary:
                        new = {self.email_id(path, row[1]): _sig(row[4], row[5]) for row in rows}
                        created |= new.keys() - old.keys()
                        destroyed |= old.keys() - new.keys()
                        updated |= {k for k in new.keys() & old.keys() if new[k] != old[k]}
                moved = False
                if final:
                    if not self.ready:
                        created, updated, destroyed = self._against_baseline()
                        moved = self._record(created, updated, destroyed, force=self.n == 0)
                        self._set_meta("ready", "1")
                        self.db.execute("DELETE FROM meta WHERE key='baseline'")
                    else:
                        moved = self._record(created, updated, destroyed)
                    self._set_meta("folders_data", json.dumps(data))
                if listings or removed:
                    self._prune_orphans()
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            if listings or destroyed or not self.ready:
                self.rev += 1
            if final:
                with self.cond:
                    self.ready = True
                    self.cond.notify_all()
            return moved

    def _eids(self, path):
        return {self.email_id(path, row[0]) for row in self.db.execute("SELECT id FROM messages WHERE folder=?", (path,))}

    def _against_baseline(self):
        """Completes the first fill: everything now mirrored for the main account, compared
        with what an earlier version of the bridge had told the client (nothing, when new)."""
        cur = {self.email_id(row[0], row[1]): _sig(row[2], row[3]) for row in self.db.execute(
            "SELECT m.folder, m.id, m.read, m.flagged FROM messages m JOIN folders f ON f.path = m.folder WHERE f.is_primary = 1")}
        old = json.loads(self._meta("baseline") or "{}")
        return cur.keys() - old.keys(), {k for k in cur.keys() & old.keys() if cur[k] != old[k]}, old.keys() - cur.keys()

    def _record(self, created, updated, destroyed, force=False):
        if not (created or updated or destroyed or force):
            return False
        self.n += 1
        self.db.execute("INSERT INTO journal(n, created, updated, destroyed) VALUES(?,?,?,?)",
                        (self.n, _pack(created), _pack(updated), _pack(destroyed)))
        self.db.execute("DELETE FROM journal WHERE n <= ?", (self.n - JOURNAL_KEEP,))
        self._set_meta("n", str(self.n))
        log("state", self.email_state(), "+%d ~%d -%d" % (len(created), len(updated), len(destroyed)))
        return True

    # --- reads (no upstream call, ever) ---------------------------------------------

    def folders_data(self):
        with self.rlock:
            row = self.rdb.execute("SELECT value FROM meta WHERE key='folders_data'").fetchone()
        return json.loads(row[0]) if row else None

    def folder(self, path):
        with self.rlock:
            row = self.rdb.execute("SELECT * FROM folders WHERE path=?", (path,)).fetchone()
        return dict(row) if row else None

    def journal_after(self, n):
        """[(number, created, updated, destroyed)] of the steps after number n, oldest first."""
        with self.rlock:
            rows = self.rdb.execute("SELECT n, created, updated, destroyed FROM journal WHERE n > ? ORDER BY n", (n,)).fetchall()
        return [(row["n"], _unpack(row["created"]), _unpack(row["updated"]), _unpack(row["destroyed"])) for row in rows]

    def primary_items(self, after=None, unread=False, flagged=False):
        """Every message of the main account's mail folders, newest first (ties in folder order)."""
        sql = "SELECT m.item FROM messages m JOIN folders f ON f.path = m.folder WHERE f.is_primary = 1"
        args = []
        if after:
            sql += " AND m.date >= ?"
            args.append(after)
        if unread:
            sql += " AND m.read = 0"
        if flagged:
            sql += " AND m.flagged = 1"
        sql += " ORDER BY m.date DESC, f.ord, m.ord"
        with self.rlock:
            return [json.loads(row[0]) for row in self.rdb.execute(sql, args)]

    def folder_page(self, path, offset, limit, unread=False, flagged=False, partial_ok=False):
        """One page of a folder as (items, totalMatches), or None when the mirror cannot say
        what the mail server would (the folder is not listed, or the page reaches past the window).
        partial_ok: answer with what there is (read-only mode: nothing else to ask)."""
        with self.rlock:
            row = self.rdb.execute("SELECT * FROM folders WHERE path=?", (path,)).fetchone()
            if row is None or row["listed_at"] is None:
                return None
            where, args = "folder = ?", [path]
            if unread:
                where += " AND read = 0"
            if flagged:
                where += " AND flagged = 1"
            matching = self.rdb.execute("SELECT COUNT(*) FROM messages WHERE " + where, args).fetchone()[0]
            if not row["complete"] and not partial_ok:
                if flagged:
                    return None
                if unread:
                    if matching != row["unread"]:
                        return None
                elif offset + limit > row["rows"]:
                    return None
            items = [json.loads(r[0]) for r in self.rdb.execute(
                "SELECT item FROM messages WHERE " + where + " ORDER BY ord LIMIT ? OFFSET ?", args + [limit, offset])]
        if flagged or partial_ok:
            total = matching
        else:
            total = row["unread"] if unread else row["total"]
        return items, total

    def item(self, folder, mid):
        with self.rlock:
            row = self.rdb.execute("SELECT item FROM messages WHERE folder=? AND id=?", (folder, mid)).fetchone()
        return json.loads(row[0]) if row else None

    def search(self, text, folder=None, unread=False, offset=0, limit=50):
        """Subject, sender, recipients and preview contain `text`: (items, total). For when the
        mail server cannot be asked."""
        like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where = ("(json_extract(item,'$.subject') LIKE ?1 ESCAPE '\\' OR json_extract(item,'$.author') LIKE ?1 ESCAPE '\\' "
                 "OR json_extract(item,'$.recipients') LIKE ?1 ESCAPE '\\' OR json_extract(item,'$.preview') LIKE ?1 ESCAPE '\\')")
        args = [like]
        if folder:
            where += " AND folder = ?2"
            args.append(folder)
        if unread:
            where += " AND read = 0"
        with self.rlock:
            total = self.rdb.execute("SELECT COUNT(*) FROM messages WHERE " + where, args).fetchone()[0]
            rows = self.rdb.execute("SELECT item FROM messages WHERE " + where + " ORDER BY date DESC LIMIT %d OFFSET %d" % (int(limit), int(offset)), args)
            return [json.loads(row[0]) for row in rows], total

    # --- reconciliation: what the incremental path missed ----------------------------------

    def _count_corrections(self, path, window, listing):
        """Inside apply_pass, for a folder read again only because it was due (nothing said it changed): how it
        differs from the rows held. Every difference is something the count check could not see (a delete
        and an arrival that cancel out, a move in and out, a star or a read mark changed in another client)."""
        sql, args = "SELECT id, read, flagged FROM messages WHERE folder=?", [path]
        if window:
            sql += " AND date >= ?"
            args.append(window)
        old = {row[0]: _sig(row[1], row[2]) for row in self.db.execute(sql, args)}
        new = {item["id"]: _sig(item.get("read"), item.get("flagged")) for item in listing.items if item.get("id") is not None}
        found = {"removed": len(old.keys() - new.keys()), "added": len(new.keys() - old.keys()),
                 "flags": sum(1 for k in old.keys() & new.keys() if old[k] != new[k])}
        found = {kind: n for kind, n in found.items() if n}
        if not found:
            return
        total = json.loads(self._meta("corrections") or "{}")
        for kind, n in found.items():
            total[kind] = total.get(kind, 0) + n
            log("reconcile: the incremental refresh missed %d %s in %s" % (n, kind, path[-60:]))
        total["total"] = total.get("total", 0) + sum(found.values())
        total["last"] = {"folder": path, "kinds": found, "at": self.clock()}
        self._set_meta("corrections", json.dumps(total))

    def corrections(self):
        """{"total", "removed", "added", "flags", "last"}: the corrections the periodic comparison made.
        Non-zero means the incremental refresh has a gap."""
        with self.rlock:
            row = self.rdb.execute("SELECT value FROM meta WHERE key='corrections'").fetchone()
        data = json.loads(row[0]) if row else {}
        return {"total": data.get("total", 0), "removed": data.get("removed", 0), "added": data.get("added", 0),
                "flags": data.get("flags", 0), "last": data.get("last")}

    def note_folder_error(self, path, exc):
        with self.wlock:
            self.db.execute("UPDATE folders SET err=?, err_at=? WHERE path=?", ((str(exc) or exc.__class__.__name__)[:200], self.clock(), path))

    def folder_sync(self, path):
        """(synced at, stale, last error) of one folder: when its rows were last read from the mail server."""
        with self.rlock:
            row = self.rdb.execute("SELECT listed_at, err FROM folders WHERE path=?", (path,)).fetchone()
        if row is None or row["listed_at"] is None:
            return None, True, row["err"] if row else None
        return row["listed_at"], self.clock() - row["listed_at"] > self.stale_after, row["err"]

    def overall_sync(self):
        """(oldest sync of the main account's folders, stale?) for a list across all of them."""
        with self.rlock:
            rows = self.rdb.execute("SELECT listed_at FROM folders WHERE is_primary = 1").fetchall()
        times = [r[0] for r in rows]
        if not times or None in times:
            return None, True
        oldest = min(times)
        return oldest, self.clock() - oldest > self.stale_after

    def folder_status(self):
        """One entry per folder for /api/flectar/status."""
        now = self.clock()
        with self.rlock:
            rows = self.rdb.execute("SELECT path, rows, total, unread, listed_at, complete, err, err_at FROM folders ORDER BY ord").fetchall()
        return [{"path": r["path"], "messages": r["rows"], "total": r["total"], "unread": r["unread"], "syncedAt": r["listed_at"],
                 "complete": bool(r["complete"]), "stale": r["listed_at"] is None or now - r["listed_at"] > self.stale_after,
                 "error": r["err"], "errorAt": r["err_at"]} for r in rows]

    # --- write-through: the bridge's own writes, applied once the mail server took them -------

    def _adjust_counts(self, folder, total=0, unread=0):
        self.db.execute("UPDATE folders SET total = MAX(COALESCE(total,0) + ?, 0), unread = MAX(COALESCE(unread,0) + ?, 0) WHERE path=?",
                        (total, unread, folder))

    def write_flags(self, folder, mid, read=None, flagged=None):
        """A read mark or a star the mail server accepted. False (nothing changed) when the message is not held."""
        with self.wlock:
            row = self.db.execute("SELECT m.read, m.flagged, m.item, f.is_primary FROM messages m JOIN folders f ON f.path = m.folder "
                                  "WHERE m.folder=? AND m.id=?", (folder, mid)).fetchone()
            if row is None:
                return False
            new_read = row[0] if read is None else int(bool(read))
            new_flagged = row[1] if flagged is None else int(bool(flagged))
            if (new_read, new_flagged) == (row[0], row[1]):
                return True
            item = json.loads(row[2])
            item["read"], item["flagged"] = bool(new_read), bool(new_flagged)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("UPDATE messages SET read=?, flagged=?, item=? WHERE folder=? AND id=?",
                                (new_read, new_flagged, json.dumps(item, separators=(",", ":")), folder, mid))
                if new_read != row[0]:
                    self._adjust_counts(folder, unread=1 if not new_read else -1)
                if row[3] and self.ready:
                    self._record(set(), {self.email_id(folder, mid)}, set())
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.rev += 1
        return True

    def _drop_message(self, folder, mid):
        if self.fts:
            self.db.execute("DELETE FROM mail_fts WHERE rowid IN (SELECT rowid FROM fts_docs WHERE folder=? AND id=?)", (folder, mid))
            self.db.execute("DELETE FROM fts_docs WHERE folder=? AND id=?", (folder, mid))
        for table in ("bodies", "body_errors", "attachments"):
            self.db.execute("DELETE FROM %s WHERE folder=? AND id=?" % table, (folder, mid))

    def write_remove(self, folder, mid):
        """A message the mail server deleted or moved away from `folder`."""
        with self.wlock:
            row = self.db.execute("SELECT m.read, m.item, f.is_primary FROM messages m JOIN folders f ON f.path = m.folder "
                                  "WHERE m.folder=? AND m.id=?", (folder, mid)).fetchone()
            if row is None:
                return None
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("DELETE FROM messages WHERE folder=? AND id=?", (folder, mid))
                self.db.execute("UPDATE folders SET rows = MAX(rows - 1, 0) WHERE path=?", (folder,))
                self._adjust_counts(folder, total=-1, unread=0 if row[0] else -1)
                self._drop_message(folder, mid)
                if row[2] and self.ready:
                    self._record(set(), set(), {self.email_id(folder, mid)})
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.rev += 1
        return json.loads(row[1])

    def write_move(self, folder, mid, target):
        """A message the mail server moved from `folder` to `target`: the row leaves one folder and joins the
        other (the target is read again by the next pass, which settles the id the server gave it)."""
        item = self.write_remove(folder, mid)
        if item is None:
            return False
        with self.wlock:
            row = self.db.execute("SELECT is_primary, listed_at FROM folders WHERE path=?", (target,)).fetchone()
            if row is None or row[1] is None:
                return True     # a folder not held yet: the pass reads it
            item["folderPath"] = target
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("UPDATE messages SET ord = ord + 1 WHERE folder=?", (target,))
                self.db.execute("INSERT OR REPLACE INTO messages(folder, id, ord, date, read, flagged, item) VALUES(?,?,?,?,?,?,?)",
                                (target, mid, 0, item.get("date") or "", int(bool(item.get("read"))), int(bool(item.get("flagged"))),
                                 json.dumps(item, separators=(",", ":"))))
                self.db.execute("UPDATE folders SET rows = rows + 1 WHERE path=?", (target,))
                self._adjust_counts(target, total=1, unread=0 if item.get("read") else 1)
                self._index_listing(target, [item])
                if row[0] and self.ready:
                    self._record({self.email_id(target, mid)}, set(), set())
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.rev += 1
        return True

    def put_event(self, ev):
        """An event the console accepted (create or update)."""
        key = ev.get("key") if isinstance(ev, dict) else None
        if key is None:
            return False
        with self.wlock:
            self.db.execute("INSERT OR REPLACE INTO events(cal, key, start, end, subject, data) VALUES(?,?,?,?,?,?)",
                            (ev.get("calendarId") or "default", key, int(ev.get("start") or 0), int(ev.get("end") or ev.get("start") or 0),
                             ev.get("subject") or "", json.dumps(ev, separators=(",", ":"))))
        return True

    def delete_event(self, cal, key):
        with self.wlock:
            self.db.execute("DELETE FROM events WHERE cal=? AND key=?", (cal or "default", key))

    # --- the file ingest: which file holds which message -------------------------------------

    def set_filemap(self, folder, found):
        """Replaces what is known about the message files of a folder with {id: Ref}; returns (added, removed) counts."""
        with self.wlock:
            old = {row[0] for row in self.db.execute("SELECT id FROM filemap WHERE folder=?", (folder,))}
            new = set(found)
            self.db.execute("BEGIN IMMEDIATE")
            try:
                for mid in old - new:
                    self.db.execute("DELETE FROM filemap WHERE folder=? AND id=?", (folder, mid))
                for mid, ref in found.items():
                    self.db.execute("INSERT OR REPLACE INTO filemap(folder, id, kind, path, start, stop, flags, mtime) VALUES(?,?,?,?,?,?,?,?)",
                                    (folder, mid, ref.kind, ref.path, ref.start, ref.end or 0, ref.flags, ref.mtime))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        return len(new - old), len(old - new)

    def drop_filemap_except(self, folders):
        with self.wlock:
            for (folder,) in self.db.execute("SELECT DISTINCT folder FROM filemap").fetchall():
                if folder not in folders:
                    self.db.execute("DELETE FROM filemap WHERE folder=?", (folder,))

    def file_ref(self, folder, mid):
        import flectar_files
        with self.rlock:
            row = self.rdb.execute("SELECT kind, path, start, stop, flags, mtime FROM filemap WHERE folder=? AND id=?", (folder, mid)).fetchone()
        return flectar_files.Ref(row[0], row[1], row[2], row[3], row[4], row[5]) if row else None

    def read_file(self, folder, mid):
        """The bytes of the message file behind (folder, id), or None when no file is known or it cannot be read."""
        reader = self.file_reader
        return reader(folder, mid) if reader else None

    def pending_file_bodies(self, limit):
        """[(folder, id)] of messages with a row and a known file but no body, newest first."""
        cutoff = self.body_cutoff()
        retry = self.clock() - BODY_RETRY
        with self.rlock:
            return [(r[0], r[1]) for r in self.rdb.execute(
                "SELECT m.folder, m.id FROM messages m JOIN filemap f ON f.folder = m.folder AND f.id = m.id "
                "LEFT JOIN bodies b ON b.folder = m.folder AND b.id = m.id "
                "LEFT JOIN body_errors e ON e.folder = m.folder AND e.id = m.id "
                "WHERE b.id IS NULL AND m.date >= ? AND (e.id IS NULL OR e.at < ?) ORDER BY m.date DESC LIMIT ?", (cutoff, retry, limit))]

    def overlap(self, folder, ids):
        """How many of `ids` are rows of `folder`."""
        ids = list(ids)
        with self.rlock:
            return sum(self.rdb.execute("SELECT COUNT(*) FROM messages WHERE folder=? AND id IN (%s)" % ",".join("?" * len(chunk)),
                                        [folder] + chunk).fetchone()[0] for chunk in (ids[i:i + 400] for i in range(0, len(ids), 400)))

    def file_status(self):
        files = self.files
        if files is None:
            return {"enabled": False}
        with self.rlock:
            file_only = self.rdb.execute(
                "SELECT COUNT(*) FROM filemap f WHERE NOT EXISTS (SELECT 1 FROM messages m WHERE m.folder = f.folder AND m.id = f.id)").fetchone()[0]
            host_only = self.rdb.execute(
                "SELECT COUNT(*) FROM messages m WHERE m.folder IN (SELECT DISTINCT folder FROM filemap) AND "
                "NOT EXISTS (SELECT 1 FROM filemap f WHERE f.folder = m.folder AND f.id = m.id)").fetchone()[0]
            mapped = self.rdb.execute("SELECT COUNT(*) FROM filemap").fetchone()[0]
        return {**files.status, "messagesWithFile": mapped, "fileOnly": file_only, "hostOnly": host_only}

    # --- stage 3: full text search ------------------------------------------------------

    def _fts_put(self, folder, mid, subject, author, recipients, body):
        """Writes (or replaces) the search row of one message. Inside a transaction of self.db."""
        if not self.fts:
            return
        row = self.db.execute("SELECT rowid FROM fts_docs WHERE folder=? AND id=?", (folder, mid)).fetchone()
        if row is None:
            rowid = self.db.execute("INSERT INTO fts_docs(folder, id) VALUES(?, ?)", (folder, mid)).lastrowid
        else:
            rowid = row[0]
            self.db.execute("DELETE FROM mail_fts WHERE rowid=?", (rowid,))
        self.db.execute("INSERT INTO mail_fts(rowid, subject, author, recipients, body) VALUES(?,?,?,?,?)",
                        (rowid, subject or "", author or "", recipients or "", body or ""))

    def _index_listing(self, folder, items):
        """Search rows for the messages of a listing that have none yet (a subject never changes)."""
        if not self.fts:
            return
        known = {row[0] for row in self.db.execute("SELECT id FROM fts_docs WHERE folder=?", (folder,))}
        for item in items:
            mid = item.get("id")
            if mid is None or mid in known:
                continue
            known.add(mid)
            self._fts_put(folder, mid, item.get("subject"), item.get("author"), item.get("recipients"), item.get("preview"))

    def _prune_orphans(self):
        """Drops what belongs to messages that are no longer mirrored (inside a transaction of self.db)."""
        gone = "NOT EXISTS (SELECT 1 FROM messages m WHERE m.folder = %s.folder AND m.id = %s.id)"
        if self.fts:
            self.db.execute("DELETE FROM mail_fts WHERE rowid IN (SELECT rowid FROM fts_docs WHERE " + gone % ("fts_docs", "fts_docs") + ")")
            self.db.execute("DELETE FROM fts_docs WHERE " + gone % ("fts_docs", "fts_docs"))
        for table in ("bodies", "body_errors", "attachments"):
            self.db.execute("DELETE FROM %s WHERE " % table + gone % (table, table))

    def search_text(self, text, folder=None, unread=False, offset=0, limit=50):
        """Full-text search over subject, sender, recipients and body text: (items, total), newest
        first, the same items the lists hold. Every word of `text` must occur (prefix match on the last)."""
        terms = [word for word in "".join(ch if ch.isalnum() else " " for ch in text).split() if word]
        if not terms:
            return [], 0
        if not self.fts:
            return self.search(text, folder, unread, offset, limit)
        query = " ".join('"%s"' % word for word in terms[:-1] + [terms[-1]])
        query = query + "*" if not query.endswith("*") else query
        where = "mail_fts MATCH ?1"
        args = [query]
        join = "FROM mail_fts JOIN fts_docs d ON d.rowid = mail_fts.rowid JOIN messages m ON m.folder = d.folder AND m.id = d.id "
        if folder:
            where += " AND m.folder = ?2"
            args.append(folder)
        if unread:
            where += " AND m.read = 0"
        with self.rlock:
            total = self.rdb.execute("SELECT COUNT(*) " + join + "WHERE " + where, args).fetchone()[0]
            rows = self.rdb.execute("SELECT m.item " + join + "WHERE " + where + " ORDER BY m.date DESC LIMIT %d OFFSET %d" % (
                int(limit), int(offset)), args).fetchall()
        return [json.loads(row[0]) for row in rows], total

    # --- stage 3: bodies ----------------------------------------------------------------

    def body_cutoff(self):
        """The oldest message date whose body is kept (an ISO date string)."""
        t = time.gmtime(self.clock() - self.body_days * 86400)
        age = "%04d-%02d-%02dT00:00:00Z" % (t.tm_year, t.tm_mon, t.tm_mday)
        floor = self._meta("body_floor") or ""
        return max(age, floor)

    def body(self, folder, mid):
        """The stored message (the dict the mail client route /api/mail/message answers), or None."""
        with self.rlock:
            row = self.rdb.execute("SELECT data FROM bodies WHERE folder=? AND id=?", (folder, mid)).fetchone()
        if row is None:
            return None
        try:
            return json.loads(zlib.decompress(row[0]).decode())
        except (zlib.error, ValueError):
            return None

    def put_body(self, folder, mid, detail):
        """Keeps a message body read from the mail client. False when it is not kept (the message is not
        mirrored, older than the body age limit, only partly readable)."""
        if not isinstance(detail, dict) or detail.get("partial"):
            return False
        with self.wlock:
            row = self.db.execute("SELECT date, item FROM messages WHERE folder=? AND id=?", (folder, mid)).fetchone()
            if row is None or (row[0] or "") < self.body_cutoff():
                return False
            blob = zlib.compress(json.dumps(detail, separators=(",", ":")).encode())
            item = json.loads(row[1])
            body = detail.get("text") or ""
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("INSERT OR REPLACE INTO bodies(folder, id, mdate, fetched_at, size, data) VALUES(?,?,?,?,?,?)",
                                (folder, mid, row[0] or "", self.clock(), len(blob), blob))
                self.db.execute("DELETE FROM body_errors WHERE folder=? AND id=?", (folder, mid))
                self._fts_put(folder, mid, detail.get("subject") or item.get("subject"), item.get("author"),
                              item.get("recipients") or detail.get("toText"), body)
                self._enforce_body_cap()
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        return True

    def _enforce_body_cap(self):
        """Inside a transaction: the oldest bodies go while the stored bytes are above the cap. The date of
        the newest one dropped becomes the floor the backfill does not go below (it would fetch it again)."""
        total = self.db.execute("SELECT COALESCE(SUM(size), 0) FROM bodies").fetchone()[0]
        while total > self.body_bytes:
            batch = self.db.execute("SELECT folder, id, mdate, size FROM bodies ORDER BY mdate LIMIT 25").fetchall()
            if not batch:
                break
            for folder, mid, mdate, size in batch:
                self.db.execute("DELETE FROM bodies WHERE folder=? AND id=?", (folder, mid))
                self._fts_restore(folder, mid)
                total -= size
                self._set_meta("body_floor", max(self._meta("body_floor") or "", mdate))
                if total <= self.body_bytes:
                    break

    def _fts_restore(self, folder, mid):
        """The search row of a message that lost its body: the list fields only."""
        row = self.db.execute("SELECT item FROM messages WHERE folder=? AND id=?", (folder, mid)).fetchone()
        if row is not None:
            item = json.loads(row[0])
            self._fts_put(folder, mid, item.get("subject"), item.get("author"), item.get("recipients"), item.get("preview"))

    def prune_bodies(self):
        """Drops the bodies of messages older than the age limit."""
        cutoff = self.body_cutoff()
        with self.wlock:
            old = self.db.execute("SELECT folder, id FROM bodies WHERE mdate < ?", (cutoff,)).fetchall()
            if not old:
                return 0
            self.db.execute("BEGIN IMMEDIATE")
            try:
                for folder, mid in old:
                    self.db.execute("DELETE FROM bodies WHERE folder=? AND id=?", (folder, mid))
                    self._fts_restore(folder, mid)
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        return len(old)

    def bodies_full(self):
        with self.rlock:
            total = self.rdb.execute("SELECT COALESCE(SUM(size), 0) FROM bodies").fetchone()[0]
        return total >= self.body_bytes * 0.98

    def pending_bodies(self, limit, retry_before):
        """[(folder, id, date)] of the messages without a body, newest first: the ones the backfill reads next."""
        cutoff = self.body_cutoff()
        with self.rlock:
            return [tuple(row) for row in self.rdb.execute(
                "SELECT m.folder, m.id, m.date FROM messages m "
                "LEFT JOIN bodies b ON b.folder = m.folder AND b.id = m.id "
                "LEFT JOIN body_errors e ON e.folder = m.folder AND e.id = m.id "
                "WHERE b.id IS NULL AND m.date >= ? AND (e.id IS NULL OR e.at < ?) "
                + ("AND (e.id IS NOT NULL OR NOT EXISTS (SELECT 1 FROM filemap f WHERE f.folder = m.folder AND f.id = m.id)) " if self.files is not None else "")
                + "ORDER BY m.date DESC LIMIT ?",
                (cutoff, retry_before, limit))]

    def body_counts(self, retry_before):
        """(messages inside the body age limit, with a body, that failed lately)."""
        cutoff = self.body_cutoff()
        with self.rlock:
            total = self.rdb.execute("SELECT COUNT(*) FROM messages WHERE date >= ?", (cutoff,)).fetchone()[0]
            done = self.rdb.execute("SELECT COUNT(*) FROM bodies WHERE mdate >= ?", (cutoff,)).fetchone()[0]
            failed = self.rdb.execute(
                "SELECT COUNT(*) FROM body_errors e JOIN messages m ON m.folder = e.folder AND m.id = e.id "
                "LEFT JOIN bodies b ON b.folder = e.folder AND b.id = e.id WHERE b.id IS NULL AND m.date >= ? AND e.at >= ?",
                (cutoff, retry_before)).fetchone()[0]
        return total, done, failed

    def note_body_error(self, folder, mid, exc):
        with self.wlock:
            self.db.execute("INSERT OR REPLACE INTO body_errors(folder, id, at, error) VALUES(?,?,?,?)",
                            (folder, mid, self.clock(), (str(exc) or exc.__class__.__name__)[:200]))

    # --- stage 3: attachments -------------------------------------------------------------

    def attachment(self, folder, mid, part):
        """(content type, bytes) of a stored attachment, or None."""
        with self.rlock:
            row = self.rdb.execute("SELECT ctype, data FROM attachments WHERE folder=? AND id=? AND part=?", (folder, mid, part)).fetchone()
        if row is None:
            return None
        with self.wlock:
            self.db.execute("UPDATE attachments SET used=? WHERE folder=? AND id=? AND part=?", (self.clock(), folder, mid, part))
        return row[0], bytes(row[1])

    def put_attachment(self, folder, mid, part, ctype, data):
        """Keeps the bytes of an attachment somebody asked for; the least recently used go above the cap.
        False when it cannot be kept (the message is not mirrored, or it alone exceeds the cap)."""
        if len(data) > self.attachment_bytes:
            return False
        with self.wlock:
            if self.db.execute("SELECT 1 FROM messages WHERE folder=? AND id=?", (folder, mid)).fetchone() is None:
                return False
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("INSERT OR REPLACE INTO attachments(folder, id, part, ctype, size, used, data) VALUES(?,?,?,?,?,?,?)",
                                (folder, mid, part, ctype or "application/octet-stream", len(data), self.clock(), data))
                total = self.db.execute("SELECT COALESCE(SUM(size), 0) FROM attachments").fetchone()[0]
                if total > self.attachment_bytes:
                    for f, i, pt, size in self.db.execute("SELECT folder, id, part, size FROM attachments ORDER BY used").fetchall():
                        if total <= self.attachment_bytes:
                            break
                        if (f, i, pt) == (folder, mid, part):
                            continue
                        self.db.execute("DELETE FROM attachments WHERE folder=? AND id=? AND part=?", (f, i, pt))
                        total -= size
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        return True

    # --- stage 3: calendar -----------------------------------------------------------------

    def calendar_synced(self):
        return bool(self._meta("calendar_synced_at"))

    def calendar_status(self):
        with self.rlock:
            cals = self.rdb.execute("SELECT COUNT(*) FROM calendars").fetchone()[0]
            events = self.rdb.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            meta = {row[0]: row[1] for row in self.rdb.execute(
                "SELECT key, value FROM meta WHERE key IN ('calendar_synced_at','calendar_error','calendar_window')")}
        window = json.loads(meta["calendar_window"]) if meta.get("calendar_window") else None
        return {"calendars": cals, "events": events, "syncedAt": float(meta["calendar_synced_at"]) if meta.get("calendar_synced_at") else None,
                "error": meta.get("calendar_error") or None, "window": window}

    def put_calendar(self, calendars, events, lo_ms, hi_ms):
        """One calendar sync: the calendar list, and the events of [lo_ms, hi_ms) replaced by `events`
        (events that started earlier but end inside the window are written too)."""
        with self.wlock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("DELETE FROM calendars")
                for order, cal in enumerate(calendars):
                    self.db.execute("INSERT OR REPLACE INTO calendars(id, ord, data) VALUES(?,?,?)", (cal["id"], order, json.dumps(cal)))
                self.db.execute("DELETE FROM events WHERE start >= ? AND start < ?", (lo_ms, hi_ms))
                self.db.execute("DELETE FROM events WHERE end < ?", (lo_ms,))
                for ev in events:
                    key = ev.get("key")
                    if key is None:
                        continue
                    self.db.execute("INSERT OR REPLACE INTO events(cal, key, start, end, subject, data) VALUES(?,?,?,?,?,?)",
                                    (ev.get("calendarId") or "default", key, int(ev.get("start") or 0), int(ev.get("end") or ev.get("start") or 0),
                                     ev.get("subject") or "", json.dumps(ev, separators=(",", ":"))))
                self._set_meta("calendar_synced_at", repr(self.clock()))
                self._set_meta("calendar_error", "")
                self._set_meta("calendar_window", json.dumps({"from": lo_ms, "to": hi_ms}))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def note_calendar_error(self, exc):
        with self.wlock:
            self._set_meta("calendar_error", (str(exc) or exc.__class__.__name__)[:200])

    def calendar_list(self):
        with self.rlock:
            return [json.loads(row[0]) for row in self.rdb.execute("SELECT data FROM calendars ORDER BY ord")]

    def calendar_events(self, lo_ms=None, hi_ms=None, cal=None, text=None):
        """The events ending after lo_ms and starting before hi_ms, by start."""
        where, args = ["1"], []
        if lo_ms is not None:
            where.append("end > ?")
            args.append(lo_ms)
        if hi_ms is not None:
            where.append("start < ?")
            args.append(hi_ms)
        if cal:
            where.append("cal = ?")
            args.append(cal)
        if text:
            like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(subject LIKE ? ESCAPE '\\' OR json_extract(data,'$.location') LIKE ? ESCAPE '\\' "
                         "OR json_extract(data,'$.bodyPreview') LIKE ? ESCAPE '\\')")
            args += [like, like, like]
        with self.rlock:
            return [json.loads(row[0]) for row in self.rdb.execute(
                "SELECT data FROM events WHERE " + " AND ".join(where) + " ORDER BY start, key", args)]

    def calendar_dirty(self):
        """The bridge wrote to the calendar: sync it now."""
        if self.calendar_waker:
            self.calendar_waker()

    def close(self):
        with self.wlock, self.rlock:
            for db in (self.db, self.rdb):
                try:
                    db.close()
                except sqlite3.Error:
                    pass


class HostGate:
    """Every call the mirror makes to the host's mail client goes through here (the refresher's and the
    body backfill's): one at a time, never started while an interactive request is using the mail client
    (busy()), and followed by a pause that doubles (2 s up to `max_backoff`) after a call that failed or took
    longer than `slow` seconds and halves after a good one. A message that is simply not there (404) is not
    a failure. The gate only delays the mirror: it never marks anything read-only."""

    def __init__(self, busy=lambda: False, slow=SLOW_CALL, max_backoff=BACKOFF_MAX, clock=time.monotonic, first_pause=2.0):
        self.busy, self.slow, self.max_backoff, self.clock, self.first_pause = busy, slow, max_backoff, clock, first_pause
        self.lock = asyncio.Lock()
        self.pause = 0.0
        self.until = 0.0
        self.calls = self.slow_calls = self.errors = 0
        self.in_flight = self.peak = 0

    def _worse(self):
        self.pause = min(max(self.pause * 2, self.first_pause), self.max_backoff)
        self.until = self.clock() + self.pause

    def _better(self):
        self.pause = self.pause / 2 if self.pause >= self.first_pause else 0.0

    async def run(self, fn, *args):
        async with self.lock:
            while True:
                wait = self.until - self.clock()
                if wait > 0:
                    await asyncio.sleep(min(wait, 0.5))
                elif self.busy():
                    await asyncio.sleep(0.05)
                else:
                    break
            started = self.clock()
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
            try:
                result = fn(*args)
                if hasattr(result, "__await__"):
                    result = await result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.errors += 1
                if getattr(exc, "status", None) not in (404, 410):
                    self._worse()
                raise
            finally:
                self.in_flight -= 1
            self.calls += 1
            if self.clock() - started > self.slow:
                self.slow_calls += 1
                self._worse()
            else:
                self._better()
            return result

    def stats(self):
        return {"calls": self.calls, "slowCalls": self.slow_calls, "errors": self.errors, "pauseSeconds": self.pause}


class Refresher:
    """Keeps a Mirror current. All the mail knowledge comes in as functions:

    fetch_folders()            -> the listFolders answer (async)
    fetch_page(path, offset)   -> one getRecentMessages page, {"messages", "hasMore"} (async)
    classify(data)             -> {path: (is_primary, total, unread)} of the folders to mirror, in order
    state_of(data)             -> a string that changes when a folder count changes
    exclude()                  -> message ids to leave out of the lists
    on_change()                -> called when the journal moved or a folder count changed
    listeners()                -> how many clients are listening for changes
    """

    def __init__(self, mirror, fetch_folders, fetch_page, classify, state_of, exclude=lambda: (), on_change=lambda: None,
                 listeners=lambda: 0, clock=time.time, gate=None):
        self.mirror, self.fetch_folders, self.fetch_page = mirror, fetch_folders, fetch_page
        self.gate = gate or HostGate()
        self.quiet = 0      # passes in a row that read nothing but the folder list and found no change
        self.classify, self.state_of, self.exclude, self.on_change = classify, state_of, exclude, on_change
        self.listeners, self.clock = listeners, clock
        self.wake = None
        self.task = None
        self.loop = None
        # Its own thread: the default executor also serves every waiting Flectar request.
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="flectar-mirror")

    # --- life cycle ---------------------------------------------------------------

    def start(self):
        self.loop = asyncio.get_running_loop()
        self.wake = asyncio.Event()
        self.mirror.waker = self.nudge
        self.task = asyncio.create_task(self.run(), name="flectar-mirror")

    async def stop(self):
        self.mirror.waker = None
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
        self.executor.shutdown(wait=False)

    async def blocking(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self.executor, fn, *args)

    def nudge(self):
        """Starts a pass now; callable from any thread."""
        loop = self.loop
        if loop is not None and self.wake is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self.wake.set)
            except RuntimeError:
                pass

    async def run(self):
        while True:
            await self.guarded_pass()
            if self.listeners() > 0:
                wait = FAST
            else:
                # An idle mailbox costs one folder list per pass, and the passes get further apart (up to IDLE_MAX).
                wait = min(SLOW * (2 ** min(self.quiet, 4)), IDLE_MAX)
            try:
                await asyncio.wait_for(self.wake.wait(), wait)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()

    async def guarded_pass(self):
        """One pass whose failure is only recorded: the copy stays as it was."""
        try:
            await self.refresh_once()
        except asyncio.CancelledError:
            raise
        except sqlite3.DatabaseError as exc:
            text = str(exc).lower()
            if any(word in text for word in ("malformed", "not a database", "corrupt")):
                log("the mirror file is unusable:", str(exc)[:120])
                await self.blocking(self.mirror.rebuild, str(exc))
            else:
                self.mirror.note_error(exc)
        except Exception as exc:
            self.mirror.note_error(exc)
            if self.mirror.fails in (1, FAILS_BEFORE_READONLY):
                log("refresh failed", repr(exc)[:160])

    # --- one pass -----------------------------------------------------------------

    def needs(self, path, row, plan_entry, window, now):
        """"now" for a folder that must be read on this pass (never read, a count moved, written to
        through the bridge, the window reaches further back), "stale" for one that is only due a
        re-read (a star changes no count), else None."""
        primary, total, unread = plan_entry
        if row is None or row["listed_at"] is None:
            return "now"
        if (row["total"], row["unread"], bool(row["is_primary"])) != (total, unread, bool(primary)):
            return "now"
        if self.mirror.dirty_until(path) > now:
            return "now"
        if row["listed_after"] is not None and (window is None or window < row["listed_after"]):
            return "now"    # the client wants to look further back than this folder was read
        if now - row["listed_at"] > (RELIST_AFTER if self.listeners() > 0 else IDLE_RELIST_AFTER):
            return "stale"
        return None

    async def read_folder(self, path, window, reason="changed"):
        items, offset, dropped = [], 0, False
        excluded = set(self.exclude())
        while True:
            res = await self.gate.run(self.fetch_page, path, offset)
            batch = res.get("messages") or []
            for item in batch:
                item["folderPath"] = item.get("folderPath") or path
                if item.get("id") in excluded:
                    continue    # the copy in Drafts of a draft the client holds itself
                if not window or (item.get("date") or "") >= window:
                    items.append(item)
                else:
                    dropped = True
            if not batch or not res.get("hasMore") or (window and (batch[-1].get("date") or "") < window):
                # complete: every message of the folder is here, none left out for being older than the window
                return Listing(items, (not batch or not res.get("hasMore")) and not dropped, window, reason)
            offset += PAGE

    async def refresh_once(self):
        self.mirror.pass_started()
        try:
            await self._pass()
        finally:
            self.mirror.pass_finished()

    async def _pass(self):
        mirror = self.mirror
        data = await self.gate.run(self.fetch_folders)
        plan = self.classify(data)
        window = mirror.window()
        now = self.clock()
        rows = await self.blocking(mirror.folder_rows)
        verdicts = {path: self.needs(path, rows.get(path), entry, window, now) for path, entry in plan.items()}
        todo = [path for path, verdict in verdicts.items() if verdict == "now"]
        # The periodic full comparison: of the folders only due a re-read (nothing said they changed), the one
        # compared longest ago, one per pass.
        stale = sorted((path for path, verdict in verdicts.items() if verdict == "stale"), key=lambda p: rows[p]["listed_at"])
        reconcile = set(stale[:1])
        todo += stale[:1]
        listings, failed, first_fill = {}, 0, not mirror.ready
        for path in todo:
            primary, total, unread = plan[path]
            try:
                reason = "reconcile" if path in reconcile else "changed"
                listing = Listing([], True, window, reason) if total == 0 else await self.read_folder(path, window, reason)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failed += 1
                log("list", path[-60:], repr(exc)[:120])
                await self.blocking(mirror.note_folder_error, path, exc)
                continue
            if first_fill:
                # Rows are kept as they arrive, so a restart in the middle of the first fill resumes.
                await self.blocking(mirror.apply_pass, window, data, plan, {path: listing}, False)
            else:
                listings[path] = listing
        if first_fill and todo and failed == len(todo):
            raise RuntimeError("no folder could be listed")
        moved = await self.blocking(mirror.apply_pass, window, data, plan, listings, True)
        sig = self.state_of(data)
        changed = moved or (mirror.last_sig is not None and sig != mirror.last_sig)
        mirror.last_sig = sig
        mirror.note_ok()    # a folder that failed keeps its old sig, so the next pass reads it again
        self.quiet = 0 if (changed or first_fill or len(todo) > len(reconcile)) else self.quiet + 1
        if changed:
            self.on_change()


class BodyBackfill:
    """Reads the body of every mirrored message younger than the age limit, newest first, one at a
    time, and keeps it in the mirror. Resumable (what is stored is skipped), and polite: it goes through
    the shared HostGate, waits while the mirror is filling or the mail server cannot be reached, and pauses
    `delay` seconds between two messages. Its own failures are never counted as "the mail server is down".

    fetch_body(folder, id) -> the message dict of the mail client route (sync; runs in its own thread)
    gate                   -> the HostGate shared with the Refresher (one mirror call at a time, interactive first)
    """

    IDLE = 30           # seconds between looks when there is nothing to read
    BATCH = 20          # messages picked per round

    def __init__(self, mirror, fetch_body, gate=None, delay=1.0, clock=time.time, idle=None):
        self.mirror, self.fetch_body, self.delay, self.clock = mirror, fetch_body, delay, clock
        self.gate = gate or HostGate()
        self.idle = self.IDLE if idle is None else idle
        self.task = None
        self.wake = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="flectar-backfill")

    def start(self):
        self.wake = asyncio.Event()
        self.mirror.backfill["state"] = "starting"
        self.task = asyncio.create_task(self.run(), name="flectar-backfill")

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
        self.executor.shutdown(wait=False)

    async def blocking(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self.executor, fn, *args)

    def nudge(self):
        if self.wake is not None:
            self.wake.set()

    async def run(self):
        while True:
            try:
                worked = await self.step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                worked = 0
                log("backfill", repr(exc)[:160])
            if not worked:
                try:
                    await asyncio.wait_for(self.wake.wait(), self.idle)
                except asyncio.TimeoutError:
                    pass
                self.wake.clear()

    def _progress(self, state):
        total, done, failed = self.mirror.body_counts(self.clock() - BODY_RETRY)
        self.mirror.backfill = {"state": state, "total": total, "done": done, "failed": failed,
                                "pending": max(total - done - failed, 0), "updatedAt": self.clock()}

    async def step(self):
        """One round; returns how many messages it read."""
        mirror = self.mirror
        if not mirror.ready:
            return 0
        await self.blocking(mirror.prune_bodies)
        if mirror.upstream_failed():
            await self.blocking(self._progress, "paused")
            return 0
        if await self.blocking(mirror.bodies_full):
            await self.blocking(self._progress, "capped")
            return 0
        rows = await self.blocking(mirror.pending_bodies, self.BATCH, self.clock() - BODY_RETRY)
        if not rows:
            await self.blocking(self._progress, "complete")
            return 0
        read = 0
        for folder, mid, _date in rows:
            if mirror.upstream_failed():
                break
            try:
                detail = await self.gate.run(self.blocking, self.fetch_body, folder, mid)
                kept = await self.blocking(mirror.put_body, folder, mid, detail)
                if not kept:
                    # Partly readable (or gone): not asked for again for a while.
                    await self.blocking(mirror.note_body_error, folder, mid, RuntimeError("body not kept"))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.blocking(mirror.note_body_error, folder, mid, exc)
            read += 1
            if self.delay:
                await asyncio.sleep(self.delay)
        await self.blocking(self._progress, "running")
        return read


class CalendarSync:
    """Keeps the calendar list and the events of a window (past_days back, future_days ahead) in the
    mirror: every 5 minutes while a client listens, every 15 otherwise, and now after a write.

    fetch_calendars()        -> the list of calendar dicts (sync)
    fetch_events(start, end) -> the event dicts between two ISO times, at most a year apart (sync)
    """

    FAST, SLOW = 300, 900
    SPAN_DAYS = 365         # the most one request to the host may cover (its cap is 366)

    def __init__(self, mirror, fetch_calendars, fetch_events, listeners=lambda: 0, past_days=CALENDAR_PAST_DAYS,
                 future_days=CALENDAR_FUTURE_DAYS, clock=time.time):
        self.mirror, self.fetch_calendars, self.fetch_events = mirror, fetch_calendars, fetch_events
        self.listeners, self.past_days, self.future_days, self.clock = listeners, past_days, future_days, clock
        self.task = self.wake = self.loop = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="flectar-calendar")

    def start(self):
        self.loop = asyncio.get_running_loop()
        self.wake = asyncio.Event()
        self.mirror.calendar_waker = self.nudge
        self.task = asyncio.create_task(self.run(), name="flectar-calendar")

    async def stop(self):
        self.mirror.calendar_waker = None
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
        self.executor.shutdown(wait=False)

    def nudge(self):
        loop = self.loop
        if loop is not None and self.wake is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self.wake.set)
            except RuntimeError:
                pass

    async def blocking(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self.executor, fn, *args)

    async def run(self):
        while True:
            try:
                await self.sync_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.blocking(self.mirror.note_calendar_error, exc)
                log("calendar", repr(exc)[:160])
            try:
                if getattr(self.mirror, "calendar_push", False):
                    interval = CALENDAR_SAFETY      # the calendar file says when it changed: this is only the safety net
                else:
                    interval = self.FAST if self.listeners() > 0 else self.SLOW
                await asyncio.wait_for(self.wake.wait(), interval)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()

    def _read(self):
        now = self.clock()
        lo, hi = now - self.past_days * 86400, now + self.future_days * 86400
        calendars = self.fetch_calendars()
        if not calendars and self.mirror.calendar_synced():
            raise RuntimeError("the calendar list came back empty (signed out?); the saved copy stays")
        events = {}
        step = self.SPAN_DAYS * 86400
        start = lo
        while start < hi:
            end = min(start + step, hi)
            for ev in self.fetch_events(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start)),
                                        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end))):
                events[(ev.get("calendarId") or "default", ev.get("key"))] = ev
            start = end
        return calendars, list(events.values()), int(lo * 1000), int(hi * 1000)

    async def sync_once(self):
        calendars, events, lo, hi = await self.blocking(self._read)
        await self.blocking(self.mirror.put_calendar, calendars, events, lo, hi)
