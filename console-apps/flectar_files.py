"""Message content straight from the mail client's own files.

The mail client (Thunderbird) keeps every downloaded message on disk: one `.eml` file per message
in a maildir-store folder (`<folder>/cur/<key>.eml`), or all of a folder's messages in one
berkeley mbox file. When the setting FLECTAR_PROFILE_DIR names that profile directory (read-only is
enough) this module

  * maps every folder the host lists to its place on disk (nested `.sbd` directories, percent and
    modified-UTF-7 names; a folder whose name cannot be derived is matched by the Message-IDs it holds),
  * indexes the files (Message-ID -> file, or mbox offset), at start and then on every change
    (inotify through ctypes on Linux, a periodic rescan everywhere and as the safety net),
  * parses the messages found there into the mirror's body store and full-text index, so no body
    needs to be pulled through the host's mail API, and serves attachment bytes by reading the file,
  * watches the calendar database for change, so the calendar is read when it changed and not by polling.

What it does NOT do: flags (read, starred, answered) and unread counts live in the folder index files
(`.msf`, Mork), which are not parsed here. They keep coming from the host's mail API with its cheap check
(the folder list with counts), as before. Membership and flags therefore stay the host's; the files supply
content and a faster, free change signal (a file appearing or vanishing makes the folder be read now).

Identity: the host names a message by Thunderbird's `messageId`, the Message-ID header without its angle
brackets (rk-mail-fields.js `id: msgHdr.messageId`), and a folder by its URI (`folderPath`). So the key of a
file-derived row is (folder URI, Message-ID header), the same as the host's, without any join. Two files of
one folder with the same Message-ID are one id to the host: the newest file is kept and the rest counted
as duplicates. A message with no Message-ID gets a synthesised one from Thunderbird that the file cannot
give: it is skipped (counted as `noMessageId`) and its body comes from the host as before.

Nothing here imports the bridge or the host. stdlib only.
"""
import base64
import ctypes
import ctypes.util
import email
import email.policy
import email.utils
import html.parser
import json
import mmap
import os
import re
import select
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import shutil
from datetime import datetime, timezone
from email.parser import BytesHeaderParser
from urllib.parse import unquote, urlsplit

SETTLE = 2.0            # seconds a file must be unchanged (and older than) before it is read
RESCAN = 900            # seconds between full rescans when inotify works (the safety net)
RESCAN_NO_WATCH = 120   # ... and when it does not
CALENDAR_SAFETY = 21600 # seconds between calendar syncs when the calendar file reports changes by itself
HEADER_BYTES = 1 << 16
MAX_PARSE = 64 << 20    # a message file larger than this is not parsed for its body
SBD = ".sbd"
STORE_ROOTS = ("ImapMail", "Mail")


def log(*a):
    print(time.strftime("%H:%M:%S"), "files", *a, file=sys.stderr, flush=True)


# --- folder names ---------------------------------------------------------------------

def utf7_decode(text):
    """IMAP modified UTF-7 (RFC 3501 5.1.3) to str; text that is not valid is returned as it is."""
    def run(match):
        chunk = match.group(1)
        if chunk == "":
            return "&"
        data = chunk.replace(",", "/")
        data += "=" * (-len(data) % 4)
        try:
            return base64.b64decode(data).decode("utf-16-be")
        except (ValueError, UnicodeDecodeError):
            return match.group(0)
    return re.sub(r"&([^-]*)-", run, text)


def norm(name):
    """What two spellings of a folder name share: percent-decoded, modified-UTF-7 decoded, case folded."""
    return utf7_decode(unquote(name)).casefold()


def split_uri(uri):
    """(scheme, server host, [folder name parts]) of a folder URI such as imap://user%40example.org@mail.example.org/A/B."""
    parts = urlsplit(uri)
    host = unquote(parts.netloc.rpartition("@")[2])
    names = [p for p in parts.path.split("/") if p]
    return parts.scheme, host, names


def split_user(uri):
    """The user name of a folder URI (percent-decoded), or ""."""
    netloc = urlsplit(uri).netloc
    return unquote(netloc.rpartition("@")[0]) if "@" in netloc else ""


# --- reading messages ---------------------------------------------------------------------

def strip_id(value):
    return (value or "").strip().strip("<>").strip()


def header_id(raw_head):
    """The Message-ID of a message from its first bytes, as the host spells it, or None."""
    try:
        message = BytesHeaderParser(policy=email.policy.default).parsebytes(raw_head)
        value = message.get("message-id")
    except Exception:
        return None
    return strip_id(str(value)) or None if value is not None else None


def complete_head(raw_head):
    """True when the bytes hold the whole header block (a blank line ends it): a file cut off earlier is not ready."""
    return b"\n\n" in raw_head or b"\r\n\r\n" in raw_head


def _leaves(part):
    if part.get_content_type() == "message/rfc822" or not part.is_multipart():
        yield part
        return
    for child in part.iter_parts():
        yield from _leaves(child)


def _text(part):
    try:
        content = part.get_content()
        return content if isinstance(content, str) else content.decode("utf-8", "replace")
    except Exception:
        payload = part.get_payload(decode=True) or b""
        return payload.decode(part.get_content_charset() or "utf-8", "replace") if payload else ""


def _bytes(part):
    if part.get_content_type() == "message/rfc822":
        inner = part.get_payload()
        inner = inner[0] if isinstance(inner, list) and inner else inner
        return inner.as_bytes() if hasattr(inner, "as_bytes") else b""
    return part.get_payload(decode=True) or b""


def _cid(value):
    return (value or "").strip().strip("<>").strip()


def _addresses(message, name):
    try:
        header = message.get(name)
        if header is None:
            return []
        return [{"name": a.display_name, "email": a.addr_spec} for a in getattr(header, "addresses", ()) if a.addr_spec]
    except Exception:
        return []


def _header(message, name):
    try:
        value = message.get(name)
        return str(value).strip() if value is not None else ""
    except Exception:
        return ""


class _Plain(html.parser.HTMLParser):
    BREAKS = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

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


def html_to_text(value):
    if not value:
        return ""
    parser = _Plain()
    try:
        parser.feed(value)
        parser.close()
    except Exception:
        return re.sub(r"<[^>]*>", " ", value)
    return re.sub(r"\n\s*\n+", "\n\n", "".join(parser.out)).strip()


def utc_iso(value):
    """A Date header as the host writes dates: UTC, milliseconds, Z."""
    try:
        moment = email.utils.parsedate_to_datetime(str(value))
    except (TypeError, ValueError, IndexError):
        return ""
    if moment is None:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_message(raw, folder=None):
    """A message file as the (id, detail) the mirror stores: `detail` has the shape of the host's message
    route (so the bridge cannot tell the difference) except that it has no sanitised `document`: the
    host builds that, and this module does not write HTML for a browser. `hasHtml` says whether the message
    has an HTML body, so a reader that wants to show it fetches it from the host once."""
    message = email.message_from_bytes(raw, policy=email.policy.default)
    mid = strip_id(_header(message, "message-id"))
    html_part = message.get_body(preferencelist=("html",))
    text_part = message.get_body(preferencelist=("plain",))
    html_body = _text(html_part) if html_part is not None else None
    plain = _text(text_part) if text_part is not None else None
    referenced = (html_body or "").lower()
    bodies = {id(p) for p in (html_part, text_part) if p is not None}
    attachments = []
    for index, part in enumerate(_leaves(message)):
        if id(part) in bodies or part.get_content_maintype() == "multipart":
            continue
        ctype = part.get_content_type()
        disposition = (part.get_content_disposition() or "").lower()
        if ctype in ("text/plain", "text/html") and disposition != "attachment" and not part.get_filename():
            continue
        payload = _bytes(part)
        cid = _cid(part.get("Content-ID"))
        name = part.get_filename() or ""
        if not name:
            name = "attachment-%d%s" % (index + 1, ".eml" if ctype == "message/rfc822" else ".bin")
        attachments.append({"part": index, "name": name, "contentType": ctype, "size": len(payload),
                            "inline": bool(cid) and ("cid:" + cid.lower()) in referenced})
    text = plain if plain is not None else html_to_text(html_body)
    detail = {"id": mid, "folder": folder, "subject": _header(message, "subject"), "from": _addresses(message, "from"),
              "to": _addresses(message, "to"), "cc": _addresses(message, "cc"), "replyTo": _addresses(message, "reply-to"),
              "date": utc_iso(_header(message, "date")), "messageId": mid, "inReplyTo": _cid(_header(message, "in-reply-to")),
              "references": [_cid(x) for x in _header(message, "references").split() if x.strip()],
              "text": text, "attachments": attachments, "invites": [], "calendarLinks": [], "remoteContent": False,
              "partial": False, "hasHtml": html_body is not None, "source": "file"}
    return mid, detail


def attachment_bytes(raw, part):
    """(content type, name, bytes) of leaf number `part` of a message file, numbered as the host numbers them; None if absent."""
    message = email.message_from_bytes(raw, policy=email.policy.default)
    for index, leaf in enumerate(_leaves(message)):
        if index == part:
            return leaf.get_content_type(), leaf.get_filename() or "", _bytes(leaf)
    return None


# --- the folders on disk ----------------------------------------------------------------------

class Located:
    """One folder on disk: kind "maildir" (a directory with cur/) or "mbox" (a file)."""

    def __init__(self, kind, path):
        self.kind, self.path = kind, path

    def key(self):
        return (self.kind, self.path)


def _entries(directory):
    try:
        return {entry.name: entry for entry in os.scandir(directory)}
    except OSError:
        return {}


def _classify(entry):
    """Located for a directory entry that is a folder: a maildir directory, or an mbox file."""
    name = entry.name
    if name.startswith(".") or name.endswith((".msf", ".dat", ".sbd", ".html", ".json", ".log", ".tmp")):
        return None
    try:
        if entry.is_dir(follow_symlinks=False):
            if os.path.isdir(os.path.join(entry.path, "cur")):
                return Located("maildir", entry.path)
            return None
        if entry.is_file(follow_symlinks=False):
            return Located("mbox", entry.path)
    except OSError:
        return None
    return None


PREF_SERVER = re.compile(r'^user_pref\("mail\.server\.(server\d+)\.(hostname|userName|directory-rel)",\s*"((?:[^"\\]|\\.)*)"\);')


def server_prefs(profile):
    """{(server host, user name): relative directory} from the client's prefs.js (hostname, userName, directory-rel
    of each mail.server.*): the folder of an account is not always named after its host (a second account on the
    same host lives in `<host>-1`), so the directory is read from the settings and not guessed from the name."""
    servers = {}
    try:
        with open(os.path.join(profile, "prefs.js"), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                match = PREF_SERVER.match(line)
                if match:
                    servers.setdefault(match.group(1), {})[match.group(2)] = match.group(3).replace("\\\\", "\\").replace('\\"', '"')
    except OSError:
        return {}
    out = {}
    for entry in servers.values():
        rel, host = entry.get("directory-rel", ""), entry.get("hostname")
        if host and rel.startswith("[ProfD]"):
            out[(host.casefold(), (entry.get("userName") or "").casefold())] = rel[len("[ProfD]"):].strip("/")
    return out


def server_dirs(profile):
    """{(server host, user name or None): directory} of the mail stores in a profile. Accounts named in prefs.js are
    keyed by host and user; every other directory under the store roots is keyed by its name (user None)."""
    found = {}
    for root in STORE_ROOTS:
        for name, entry in _entries(os.path.join(profile, root)).items():
            try:
                if entry.is_dir(follow_symlinks=False):
                    found[(name.casefold(), None)] = entry.path
            except OSError:
                pass
    for (host, user), rel in server_prefs(profile).items():
        path = os.path.normpath(os.path.join(profile, rel))
        if path.startswith(os.path.normpath(profile) + os.sep) and os.path.isdir(path):
            found[(host, user)] = path
    return found


def _server_base(profile_servers, host, user):
    """The directory of the account a folder URI names: host and user from prefs.js, else the directory named like the host."""
    host, user = host.casefold(), (user or "").casefold()
    if (host, user) in profile_servers:
        return profile_servers[(host, user)]
    if any(h == host and u is not None for (h, u) in profile_servers):
        return None     # the settings know accounts on this host and none is this user's: never another account's folder
    return profile_servers.get((host, None))


def locate(profile_servers, uri):
    """Where the host's folder `uri` is on disk, or None. Walks `<server>/<A>.sbd/<B>` by comparing names
    with norm() so percent-escapes and modified UTF-7 do not matter."""
    scheme, host, names = split_uri(uri)
    base = _server_base(profile_servers, host, split_user(uri))
    if base is None or not names:
        return None
    for depth, name in enumerate(names):
        wanted = norm(name)
        entries = _entries(base)
        last = depth == len(names) - 1
        if last:
            for entry_name, entry in entries.items():
                found = _classify(entry)
                if found is not None and norm(entry_name) == wanted:
                    return found
            return None
        for entry_name, entry in entries.items():
            if entry_name.endswith(SBD) and norm(entry_name[:-len(SBD)]) == wanted and entry.is_dir(follow_symlinks=False):
                base = entry.path
                break
        else:
            return None
    return None


def all_folders(profile_servers):
    """Every folder on disk of every server: [Located]."""
    out = []

    def walk(directory):
        for name, entry in sorted(_entries(directory).items()):
            found = _classify(entry)
            if found is not None:
                out.append(found)
            if name.endswith(SBD):
                walk(entry.path)

    for base in sorted(set(profile_servers.values())):
        walk(base)
    return out


# --- maildir and mbox listings -------------------------------------------------------------------

def read_head(path, count=HEADER_BYTES):
    with open(path, "rb") as fh:
        return fh.read(count)


class Ref:
    """Where a message is: a file (maildir) or a byte range of an mbox file."""
    __slots__ = ("kind", "path", "start", "end", "flags", "mtime")

    def __init__(self, kind, path, start=0, end=None, flags=0, mtime=0.0):
        self.kind, self.path, self.start, self.end, self.flags, self.mtime = kind, path, start, end, flags, mtime

    def read(self):
        with open(self.path, "rb") as fh:
            if self.kind == "maildir":
                return fh.read(MAX_PARSE)
            fh.seek(self.start)
            return strip_envelope(fh.read(min(self.end - self.start, MAX_PARSE)))


def strip_envelope(raw):
    """An mbox message without its `From ` line, with `>From ` lines unquoted (mboxo)."""
    if raw.startswith(b"From "):
        newline = raw.find(b"\n")
        raw = raw[newline + 1:] if newline >= 0 else b""
    return re.sub(rb"(?m)^>(>*From )", rb"\1", raw)


class MaildirScanner:
    """Lists the message files of maildir folders. A file is taken only once it is whole: not changed since the
    last look and older than SETTLE, and with a complete header block (a half-written file is skipped until it is)."""

    def __init__(self, settle=SETTLE, clock=time.time):
        self.settle, self.clock = settle, clock
        self.cache = {}     # path -> (size, mtime_ns, id or None)
        self.waiting = set()    # files seen but not ready

    def scan(self, directory):
        """({message id: Ref}, stats) of one maildir folder; the newest file wins when several have one id."""
        found, stats = {}, {"files": 0, "duplicates": 0, "noMessageId": 0, "notReady": 0}
        now = self.clock()
        for sub in ("cur", "new"):
            for name, entry in _entries(os.path.join(directory, sub)).items():
                if name.startswith(".") or not name.endswith(".eml"):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                stats["files"] += 1
                known = self.cache.get(entry.path)
                if known and known[0] == st.st_size and known[1] == st.st_mtime_ns:
                    mid = known[2]
                else:
                    steady = now - st.st_mtime >= self.settle and st.st_size > 0
                    previous = self.cache.get(("seen", entry.path))
                    self.cache[("seen", entry.path)] = (st.st_size, st.st_mtime_ns)
                    if not steady or (previous is not None and previous != (st.st_size, st.st_mtime_ns)):
                        stats["notReady"] += 1
                        continue
                    try:
                        head = read_head(entry.path)
                    except OSError:
                        continue
                    if not complete_head(head) and st.st_size > len(head):
                        stats["notReady"] += 1
                        continue
                    mid = header_id(head)
                    self.cache[entry.path] = (st.st_size, st.st_mtime_ns, mid)
                if mid is None:
                    stats["noMessageId"] += 1
                    continue
                ref = Ref("maildir", entry.path, 0, st.st_size, 0, st.st_mtime)
                if mid in found:
                    stats["duplicates"] += 1
                    if found[mid].mtime >= ref.mtime:
                        continue
                found[mid] = ref
        return found, stats


MOZ_STATUS = re.compile(rb"(?im)^X-Mozilla-Status:\s*([0-9a-f]{1,4})\s*$")
MOZ_DELETED = 0x0008


class MboxState:
    """How far an mbox file has been read: the offset of the first message not yet taken, a fingerprint of the
    start of the file (a compaction rewrites it), the size and inode last seen, and the messages found."""

    def __init__(self):
        self.offset = 0
        self.size = 0
        self.inode = None
        self.mtime_ns = 0
        self.fingerprint = b""
        self.messages = {}      # id -> Ref


MBOX_SEPARATOR = re.compile(rb"\n\r?\nFrom ")


def mbox_boundaries(fh, start, size):
    """Offsets of the lines that begin a message (`From ` after a blank line, or at `start`) from `start` on, and the
    end of what was looked at. The file is searched through a memory map, so a large folder costs a scan at the
    speed of the disk and no memory."""
    if size <= start:
        return [], start
    try:
        view = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
    except (ValueError, OSError):
        return [], start
    try:
        end = min(size, len(view))
        offsets = [start] if view[start:start + 5] == b"From " else []
        for match in MBOX_SEPARATOR.finditer(view, start, end):
            offsets.append(match.end() - 5)
        return offsets, end
    finally:
        view.close()


class MboxScanner:
    def __init__(self, settle=SETTLE, clock=time.time):
        self.settle, self.clock = settle, clock
        self.states = {}    # path -> MboxState
        self.resets = 0     # times a file was read again from the start (compaction, truncation, replacement)

    def scan(self, path):
        """({id: Ref}, stats) of one mbox folder, reading only what was appended since the last look.
        A message marked deleted (X-Mozilla-Status bit 8) is left out, and marking is re-read when the file
        changed without growing; a smaller file, another inode or a changed start means the folder was
        compacted: everything is read again."""
        stats = {"files": 0, "duplicates": 0, "noMessageId": 0, "notReady": 0, "rescanned": False, "deleted": 0}
        try:
            st = os.stat(path)
        except OSError:
            self.states.pop(path, None)
            return {}, stats
        state = self.states.get(path)
        with open(path, "rb") as fh:
            fingerprint = fh.read(512)
            if state is not None and (st.st_size < state.offset or st.st_ino != state.inode or fingerprint[:256] != state.fingerprint[:256]):
                state = None
                self.resets += 1
                stats["rescanned"] = True
            if state is None:
                state = self.states[path] = MboxState()
                state.inode, state.fingerprint = st.st_ino, fingerprint
            if st.st_size == state.size and st.st_mtime_ns == state.mtime_ns:
                return self._result(state, stats)
            if st.st_size == state.size:
                self._refresh_flags(fh, state)       # Thunderbird marks a deletion in place
            else:
                offsets, end = mbox_boundaries(fh, state.offset, st.st_size)
                whole = self.clock() - st.st_mtime >= self.settle
                bounds = offsets + [end]
                for index, begin in enumerate(offsets):
                    last = index == len(offsets) - 1
                    if last and not whole:
                        stats["notReady"] += 1
                        break
                    finish = bounds[index + 1]
                    fh.seek(begin)
                    chunk = fh.read(min(finish - begin, HEADER_BYTES))
                    mid = header_id(strip_envelope(chunk))
                    match = MOZ_STATUS.search(chunk)
                    flags = int(match.group(1), 16) if match else 0
                    state.offset = finish
                    if mid is None:
                        stats["noMessageId"] += 1
                        continue
                    ref = Ref("mbox", path, begin, finish, flags, st.st_mtime)
                    if mid in state.messages:
                        stats["duplicates"] += 1
                    state.messages[mid] = ref
            if stats["notReady"]:
                state.size, state.mtime_ns = -1, -1     # an unfinished message at the end: look again at the next scan
            else:
                state.size, state.mtime_ns = st.st_size, st.st_mtime_ns
        return self._result(state, stats)

    @staticmethod
    def _refresh_flags(fh, state):
        for ref in state.messages.values():
            fh.seek(ref.start)
            match = MOZ_STATUS.search(fh.read(2048))
            ref.flags = int(match.group(1), 16) if match else ref.flags

    @staticmethod
    def _result(state, stats):
        live = {mid: ref for mid, ref in state.messages.items() if not ref.flags & MOZ_DELETED}
        stats["deleted"] = len(state.messages) - len(live)
        stats["files"] = len(state.messages)
        return live, stats


# --- inotify through ctypes -----------------------------------------------------------------------

IN_MODIFY, IN_ATTRIB, IN_CLOSE_WRITE, IN_MOVED_FROM, IN_MOVED_TO = 0x2, 0x4, 0x8, 0x40, 0x80
IN_CREATE, IN_DELETE, IN_DELETE_SELF, IN_MOVE_SELF = 0x100, 0x200, 0x400, 0x800
WATCH_MASK = IN_MODIFY | IN_ATTRIB | IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE | IN_DELETE_SELF | IN_MOVE_SELF


class Inotify:
    """The Linux change notification API, called directly; `available` is False elsewhere or when it is refused."""

    def __init__(self, enabled=True):
        self.fd = -1
        self.watches = {}   # wd -> path
        self.paths = {}     # path -> wd
        self.libc = None
        if not enabled or not sys.platform.startswith("linux"):
            return
        try:
            self.libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
            self.fd = self.libc.inotify_init1(os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
        except (OSError, AttributeError):
            self.fd = -1

    @property
    def available(self):
        return self.fd >= 0

    def add(self, path):
        if not self.available or path in self.paths:
            return bool(path in self.paths)
        wd = self.libc.inotify_add_watch(self.fd, os.fsencode(path), WATCH_MASK)
        if wd < 0:
            return False    # no such directory, or the watch limit
        self.watches[wd] = path
        self.paths[path] = wd
        return True

    def clear(self):
        for wd in list(self.watches):
            self.libc.inotify_rm_watch(self.fd, wd)
        self.watches.clear()
        self.paths.clear()

    def wait(self, timeout):
        """The set of watched paths that had an event, waiting up to `timeout` seconds."""
        if not self.available:
            time.sleep(min(timeout, 1.0))
            return set()
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return set()
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return set()
        changed, offset = set(), 0
        while offset + 16 <= len(data):
            wd, mask, _cookie, length = struct.unpack_from("iIII", data, offset)
            offset += 16 + length
            path = self.watches.get(wd)
            if path is not None:
                changed.add(path)
        return changed

    def close(self):
        if self.available:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1


# --- the calendar file -----------------------------------------------------------------------------

CALENDAR_COLUMNS = {"cal_id", "id", "title", "event_start", "event_end", "last_modified"}


class CalendarFile:
    """Watches Thunderbird's local calendar database (calendar-data/*.sqlite). It reads it read-only and
    only to know that it changed and that its schema is the one this code knows (a `cal_events` table with
    the columns CALENDAR_COLUMNS); on a schema it does not know, `usable` is False and the caller keeps
    polling the host. The events themselves still come from the host's calendar route, because a stored event
    may be the master of a recurring series, and expanding a series is the host's job."""

    def __init__(self, profile):
        self.dir = os.path.join(profile, "calendar-data")
        self.last = None
        self.reason = None

    def files(self):
        try:
            return sorted(os.path.join(self.dir, n) for n in os.listdir(self.dir) if n.endswith(".sqlite"))
        except OSError:
            return []

    def stat_key(self):
        key = []
        for path in self.files():
            for suffix in ("", "-wal"):
                try:
                    st = os.stat(path + suffix)
                    key.append((path + suffix, st.st_size, st.st_mtime_ns))
                except OSError:
                    pass
        return tuple(key)

    def _open(self, path):
        try:
            db = sqlite3.connect("file:%s?mode=ro" % path.replace("?", "%3f"), uri=True, timeout=1)
            db.execute("SELECT 1 FROM sqlite_master LIMIT 1")
            return db, None
        except sqlite3.Error:
            pass
        # Locked or in the middle of a checkpoint: read a copy (the WAL beside it too).
        tmp = tempfile.mkdtemp(prefix="calcopy")
        try:
            for suffix in ("", "-wal"):
                if os.path.exists(path + suffix):
                    shutil.copy2(path + suffix, os.path.join(tmp, "c.sqlite" + suffix))
            db = sqlite3.connect(os.path.join(tmp, "c.sqlite"), timeout=1)
            db.execute("SELECT 1 FROM sqlite_master LIMIT 1")
            return db, tmp
        except sqlite3.Error:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    def check(self):
        """(usable, number of events, newest modification) from the database; usable is False on an unknown schema."""
        files = self.files()
        if not files:
            self.reason = "no calendar database"
            return False, 0, None
        count, newest, seen = 0, None, False
        for path in files:
            try:
                db, tmp = self._open(path)
            except sqlite3.Error as exc:
                self.reason = "cannot read %s: %s" % (os.path.basename(path), str(exc)[:80])
                return False, 0, None
            try:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "cal_events" not in tables:
                    continue    # another calendar file (the cache, or a provider with other tables)
                columns = {r[1] for r in db.execute("PRAGMA table_info(cal_events)")}
                if not CALENDAR_COLUMNS <= columns:
                    self.reason = "unknown cal_events schema in %s" % os.path.basename(path)
                    return False, 0, None
                n, last = db.execute("SELECT COUNT(*), MAX(last_modified) FROM cal_events").fetchone()
                count, seen = count + n, True
                newest = max(newest or 0, last or 0)
            except sqlite3.Error as exc:
                self.reason = "cannot query: %s" % str(exc)[:80]
                return False, 0, None
            finally:
                db.close()
                if tmp:
                    shutil.rmtree(tmp, ignore_errors=True)
        if not seen:
            self.reason = "no cal_events table in any calendar database"
            return False, 0, None
        if count == 0:
            # an empty local calendar says nothing about the calendar the host shows (that one lives elsewhere):
            # its (never) changes must not stop the polling
            self.reason = "the local calendar database holds no events"
            return False, 0, None
        self.reason = None
        return True, count, newest

    def changed(self):
        """True when a calendar file changed since the last call (by size and modification time, no read)."""
        key = self.stat_key()
        moved = key != self.last
        self.last = key
        return moved


# --- the ingest: files -> mirror ------------------------------------------------------------------------

class FileIngest:
    """Runs in its own thread. Keeps the mirror's `filemap` (which file holds which message) and the stored
    bodies current from the profile directory, and tells the mirror when a folder's membership changed on
    disk (so the host's list is read now) and when the calendar file changed."""

    def __init__(self, mirror, profile, settle=SETTLE, rescan=None, clock=time.time, watch=True, parse_batch=50):
        self.mirror, self.profile, self.clock = mirror, profile, clock
        self.settle, self.parse_batch = settle, parse_batch
        self.maildirs, self.mboxes = MaildirScanner(settle, clock), MboxScanner(settle, clock)
        self.inotify = Inotify(enabled=watch)
        self.bases = set()
        self.rescan = rescan or (RESCAN if self.inotify.available else RESCAN_NO_WATCH)
        self.calendar = CalendarFile(profile)
        self.mapping = {}       # folder uri -> Located
        self.group = {}         # watched path -> set of folder uris to rescan
        self.stats = {}         # folder uri -> scan stats
        self.unmapped = []
        self.thread = None
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.last_full = 0.0
        self.error = None
        self.status = {"enabled": True, "watch": self.inotify.available, "folders": 0, "mapped": 0, "unmapped": [],
                       "files": 0, "duplicates": 0, "noMessageId": 0, "notReady": 0, "parsed": 0, "parseErrors": 0,
                       "lastScanAt": None, "error": None, "calendar": {"usable": False, "reason": "not checked", "events": None}}
        mirror.files = self
        mirror.file_reader = self.read_raw

    # -- life cycle

    def start(self):
        self.thread = threading.Thread(target=self.run, name="flectar-files", daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.wake.set()
        if self.thread:
            self.thread.join(5)
        self.inotify.close()
        self.mirror.files = None
        self.mirror.file_reader = None

    def nudge(self):
        self.wake.set()

    def run(self):
        while not self.stopping.is_set():
            try:
                self.cycle()
            except Exception as exc:
                self.error = repr(exc)[:200]
                self.status["error"] = self.error
                log("cycle failed", self.error)
            self.wait()

    def wait(self):
        """Sleeps until a watched directory changes, the calendar file is due a look, a nudge or the rescan time."""
        tick = 5.0
        deadline = self.last_full + self.rescan
        while not self.stopping.is_set():
            left = deadline - self.clock()
            if left <= 0:
                return
            changed = self.inotify.wait(min(tick, left)) if self.inotify.available else (self.wake.wait(min(tick, left)) and set())
            if self.wake.is_set():
                self.wake.clear()
                return
            if changed & self.bases:
                return      # a folder appeared or vanished on a server: map them all again
            if changed:
                time.sleep(0.5)     # a burst of events is one change
                self.inotify.wait(0)
                self.pending = {uri for path in changed for uri in self.group.get(path, ())}
                self.scan_some(self.pending)
                self.ingest_bodies()
            if self.calendar.changed() and self.status["calendar"].get("usable"):
                self.mirror.calendar_dirty()

    # -- one full cycle

    def cycle(self):
        mirror = self.mirror
        servers = server_dirs(self.profile)
        uris = [path for path in mirror.folder_rows()]
        self.map_folders(servers, uris)
        mirror.drop_filemap_except(set(self.mapping))
        self.scan_some(set(self.mapping))
        self.adopt_by_overlap(servers)
        self.ingest_bodies()
        ok, count, newest = self.calendar.check()
        self.calendar.last = self.calendar.stat_key()
        self.status["calendar"] = {"usable": ok, "reason": self.calendar.reason, "events": count if ok else None}
        mirror.calendar_push = ok
        self.last_full = self.clock()
        self.status["lastScanAt"] = self.last_full

    def map_folders(self, servers, uris):
        self.inotify.clear()
        self.group.clear()
        mapping, unmapped = {}, []
        for uri in uris:
            found = locate(servers, uri)
            if found is None:
                known = self.mapping.get(uri)
                if known is not None and os.path.exists(known.path):
                    found = known
            if found is None:
                unmapped.append(uri)
                continue
            mapping[uri] = found
            if found.kind == "maildir":
                for sub in ("cur", "new"):
                    self._watch(os.path.join(found.path, sub), uri)
            else:
                self._watch(os.path.dirname(found.path), uri)
        self.bases = set(servers.values())
        for base in self.bases:
            self._watch(base, None)
        for base in list(self.bases):
            for name, entry in _entries(base).items():
                if name.endswith(SBD):
                    self._watch(entry.path, None)
                    self.bases.add(entry.path)
        self.mapping = {**{u: l for u, l in self.mapping.items() if u not in mapping and u in uris and os.path.exists(l.path)}, **mapping}
        self.unmapped = [u for u in unmapped if u not in self.mapping]
        self.status["folders"], self.status["mapped"] = len(uris), len(self.mapping)
        self.status["unmapped"] = self.unmapped[:50]

    def _watch(self, path, uri):
        if self.inotify.add(path) or path in self.inotify.paths:
            self.group.setdefault(path, set())
            if uri is not None:
                self.group[path].add(uri)

    def adopt_by_overlap(self, servers):
        """Folders the host lists whose name could not be matched on disk: the disk folder (not yet claimed) whose
        message ids overlap the folder's rows most, when one clearly wins, is that folder."""
        if not self.unmapped:
            return
        claimed = {l.key() for l in self.mapping.values()}
        free = [loc for loc in all_folders(servers) if loc.key() not in claimed]
        for loc in free:
            ids = self._sample_ids(loc)
            if len(ids) < 1:
                continue
            best, score, second = None, 0, 0
            for uri in self.unmapped:
                overlap = self.mirror.overlap(uri, ids)
                if overlap > score:
                    best, second, score = uri, score, overlap
                elif overlap > second:
                    second = overlap
            if best is not None and score >= max(1, int(0.6 * len(ids))) and score > second:
                self.mapping[best] = loc
                self.unmapped.remove(best)
                log("matched by message ids:", best[-50:], "->", os.path.basename(loc.path))
                self.scan_some({best})
        self.status["unmapped"] = self.unmapped[:50]

    def _sample_ids(self, loc, count=20):
        ids = []
        if loc.kind == "maildir":
            scanner = MaildirScanner(0.0, self.clock)
            found, _ = scanner.scan(loc.path)
            ids = list(found)[:count]
        else:
            scanner = MboxScanner(0.0, self.clock)
            found, _ = scanner.scan(loc.path)
            ids = list(found)[:count]
        return ids

    def scan_some(self, uris):
        mirror = self.mirror
        for uri in list(uris):
            loc = self.mapping.get(uri)
            if loc is None:
                continue
            try:
                found, stats = self.maildirs.scan(loc.path) if loc.kind == "maildir" else self.mboxes.scan(loc.path)
            except OSError as exc:
                log("scan", uri[-50:], repr(exc)[:100])
                continue
            self.stats[uri] = stats
            added, removed = mirror.set_filemap(uri, found)
            if mirror.ready and (added or removed):
                mirror.mark_dirty(uri)      # the folder changed on disk: the host's list is read now
        agg = {k: sum(s.get(k, 0) for s in self.stats.values()) for k in ("files", "duplicates", "noMessageId", "notReady")}
        self.status.update(agg)
        self.status["lastScanAt"] = self.clock()

    def ingest_bodies(self):
        """Parses the files of messages that have a row but no body yet, newest first, a batch at a time."""
        mirror = self.mirror
        if not mirror.ready:
            return
        while not self.stopping.is_set():
            rows = mirror.pending_file_bodies(self.parse_batch)
            if not rows:
                return
            for folder, mid in rows:
                ref = mirror.file_ref(folder, mid)
                try:
                    raw = ref.read()
                    parsed_id, detail = parse_message(raw, folder)
                    detail["id"] = mid
                    if not mirror.put_body(folder, mid, detail):
                        mirror.note_body_error(folder, mid, RuntimeError("body not kept"))
                    self.status["parsed"] += 1
                except Exception as exc:
                    self.status["parseErrors"] += 1
                    mirror.note_body_error(folder, mid, exc)

    def read_raw(self, folder, mid):
        """The bytes of a message file for the bridge (attachments), or None."""
        ref = self.mirror.file_ref(folder, mid)
        if ref is None:
            return None
        try:
            return ref.read()
        except OSError:
            return None
