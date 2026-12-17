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

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS folders(
    path TEXT PRIMARY KEY, ord INTEGER NOT NULL, is_primary INTEGER NOT NULL,
    total INTEGER, unread INTEGER,
    listed_at REAL, listed_after TEXT, complete INTEGER NOT NULL DEFAULT 0, rows INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS messages(
    folder TEXT NOT NULL, id TEXT NOT NULL, ord INTEGER NOT NULL, date TEXT NOT NULL,
    read INTEGER NOT NULL, flagged INTEGER NOT NULL, item TEXT NOT NULL,
    PRIMARY KEY(folder, id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS messages_date ON messages(date);
CREATE TABLE IF NOT EXISTS journal(n INTEGER PRIMARY KEY, created TEXT NOT NULL, updated TEXT NOT NULL, destroyed TEXT NOT NULL);
"""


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

    def __init__(self, items, complete, after):
        self.items, self.complete, self.after = items, complete, after


class Mirror:
    def __init__(self, path, email_id, default_after=lambda: None, legacy_snapshot=None):
        """path: the SQLite file. email_id(folder, message id) -> the JMAP email id.
        default_after(): the window start while the client has named none.
        legacy_snapshot: the old snapshot.json (epoch, n, after, items), imported
        once so a client holding a state from before the mirror still gets a delta."""
        self.path = Path(path)
        self.email_id = email_id
        self.default_after = default_after
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self.wlock, self.rlock = threading.RLock(), threading.RLock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.rdb = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.rdb.row_factory = sqlite3.Row
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(str(self.path) + suffix, 0o600)
            except OSError:
                pass
        self.cond = threading.Condition()
        self.dirty = {}             # folder path -> time until which it is read on every pass
        self.started = self.done = 0     # passes started / finished
        self.need_pass = 0          # the pass number that will include the latest write through the bridge
        self.waker = None           # set by the refresher: called (from any thread) to start a pass now
        self.fails = 0
        self.last_sig = None
        self.rev = 0                # counts the passes that changed rows: readers cache by it
        self._load_meta(legacy_snapshot)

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
        return {"ready": self.ready, "state": self.email_state(), "folders": folders, "messages": rows,
                "refreshedAt": self.last_ok or None, "error": self.last_error, "failedPasses": self.fails}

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
            self.db.execute("BEGIN IMMEDIATE")
            try:
                existing = {row[0]: row for row in self.db.execute("SELECT path, is_primary, rows FROM folders")}
                # Folders that are gone, and rows older than the window.
                for path in existing.keys() - plan.keys():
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
                    self.db.execute("DELETE FROM messages WHERE date < ?", (window,))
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
                    self.db.execute(
                        "INSERT INTO folders(path, ord, is_primary, total, unread, listed_at, listed_after, complete, rows) VALUES(?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(path) DO UPDATE SET ord=excluded.ord, is_primary=excluded.is_primary, total=excluded.total, "
                        "unread=excluded.unread, listed_at=excluded.listed_at, listed_after=excluded.listed_after, complete=excluded.complete, rows=excluded.rows",
                        (path, order, int(primary), total, unread, time.time(), listing.after, int(listing.complete), len(rows)))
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

    def close(self):
        with self.wlock, self.rlock:
            for db in (self.db, self.rdb):
                try:
                    db.close()
                except sqlite3.Error:
                    pass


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
                 listeners=lambda: 0, clock=time.time):
        self.mirror, self.fetch_folders, self.fetch_page = mirror, fetch_folders, fetch_page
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
            wait = FAST if self.listeners() > 0 else SLOW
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
        if now - row["listed_at"] > RELIST_AFTER:
            return "stale"
        return None

    async def read_folder(self, path, window):
        items, offset, dropped = [], 0, False
        excluded = set(self.exclude())
        while True:
            res = await self.fetch_page(path, offset)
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
                return Listing(items, (not batch or not res.get("hasMore")) and not dropped, window)
            offset += PAGE

    async def refresh_once(self):
        self.mirror.pass_started()
        try:
            await self._pass()
        finally:
            self.mirror.pass_finished()

    async def _pass(self):
        mirror = self.mirror
        data = await self.fetch_folders()
        plan = self.classify(data)
        window = mirror.window()
        now = self.clock()
        rows = await self.blocking(mirror.folder_rows)
        verdicts = {path: self.needs(path, rows.get(path), entry, window, now) for path, entry in plan.items()}
        todo = [path for path, verdict in verdicts.items() if verdict == "now"]
        if self.listeners() > 0 or not mirror.ready:
            # Folders only due a re-read: the oldest one per pass, and only while a client is listening,
            # so an idle console puts no steady load on Thunderbird.
            stale = sorted((path for path, verdict in verdicts.items() if verdict == "stale"), key=lambda p: rows[p]["listed_at"])
            todo += stale[:1]
        listings, failed, first_fill = {}, 0, not mirror.ready
        for path in todo:
            primary, total, unread = plan[path]
            try:
                listing = Listing([], True, window) if total == 0 else await self.read_folder(path, window)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failed += 1
                log("list", path[-60:], repr(exc)[:120])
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
        if changed:
            self.on_change()
