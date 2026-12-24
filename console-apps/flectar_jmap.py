"""JMAP front for a console's mail API, for Flectar Mail.

Lets Flectar Mail (a JMAP client) read and write the user's mailbox through the
console's own /api/mail/* routes, which it calls over loopback with the owner's
Remote-User header. What the host calls itself (the account id, the request
header value its mail routes expect) is set by set_host(), not built in.
Nothing happens at import: configure() sets the backend and the state
directory, loads the saved state and starts the background threads, once.
The aiohttp layer in flectar.py calls the plain functions at the bottom
(session, handle, upload, download, wait_for_change, add/remove_listener).
"""
import base64, collections, collections.abc, concurrent.futures, os, email, email.policy, hashlib, json, queue, re, sys, threading, time
from pathlib import Path
import urllib.error, urllib.parse, urllib.request
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
import flectar_caldav as caldav

BACKEND = ""        # base URL of the console on loopback, set by configure()
HEADERS = {}        # extra headers for every backend call, set by configure()
STATE_DIR = None    # Path of previews.json, drafts.json, real_drafts.json, snapshot.json
ACCOUNT = "console"     # the JMAP account id; set_host() replaces it with the host's tag
MAIL_CSRF = "console-mail"   # the X-Requested-With value the host's mail routes want; set_host()
TEXT_CLASS = "console-text"  # class of the <pre> the host's mail routes wrap a plain-text-only body in; set_host()
CORE, MAIL, SUBMISSION = ("urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail", "urn:ietf:params:jmap:submission")
LOCK = threading.Lock()
POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2)   # background body prefetch
INTERACTIVE = [0]   # opened-message requests in flight; prefetch yields to them

LISTS = {}      # email id -> list item
DETAILS_BYTES = 32 << 20    # about this much memory for remembered bodies; an evicted one is read again (detail())


def approx_bytes(value):
    """The memory a decoded JSON value takes, roughly (shared objects are counted every time)."""
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        size += sum(approx_bytes(k) + approx_bytes(v) for k, v in value.items())
    elif isinstance(value, list):
        size += sum(map(approx_bytes, value))
    return size


class SizedLRU(collections.abc.MutableMapping):
    """A dict holding at most `limit` bytes (approx_bytes of keys and values): the least recently used
    entries go first, and a value above the limit is not kept at all. The caller does the locking."""

    def __init__(self, limit):
        self.limit, self.size = limit, 0
        self.data = collections.OrderedDict()     # key -> (value, bytes), least recently used first

    def __getitem__(self, key):
        value = self.data[key][0]
        self.data.move_to_end(key)
        return value

    def __setitem__(self, key, value):
        self.pop(key, None)
        size = approx_bytes(key) + approx_bytes(value)
        if size > self.limit:
            return
        self.data[key] = (value, size)
        self.size += size
        while self.size > self.limit:
            self.size -= self.data.popitem(last=False)[1][1]

    def __delitem__(self, key):
        self.size -= self.data.pop(key)[1]

    def __iter__(self):
        return iter(list(self.data))     # a copy: reading an entry reorders the data

    def __len__(self):
        return len(self.data)


DETAILS = SizedLRU(DETAILS_BYTES)    # email id -> detail
BLOBS = {}      # blob id -> bytes (uploads)
DRAFT_MIDS = {}  # Message-ID (no brackets) -> email id of a draft held here
IMPORTS = {}    # imported email id -> dict(blob, mailbox, keywords)
THREADS = {}    # thread id -> set(email id)
FAILED = {}     # email id -> when its body last could not be read
DRAFT_FILE = None   # held drafts (STATE_DIR/drafts.json), kept across restarts


def load_drafts():
    try:
        with open(DRAFT_FILE) as fh:
            saved = json.load(fh)
    except Exception:
        return
    for eid, d in saved.items():
        msg = email.message_from_bytes(base64.b64decode(d["raw"]), policy=email.policy.default)
        IMPORTS[eid] = {"msg": msg, "mailbox": d.get("mailbox")}
        if d.get("mid"):
            DRAFT_MIDS[d["mid"]] = eid


def save_drafts():
    mids = {eid: mid for mid, eid in DRAFT_MIDS.items()}
    out = {eid: {"raw": base64.b64encode(imp["msg"].as_bytes()).decode(), "mailbox": imp["mailbox"], "mid": mids.get(eid)}
           for eid, imp in list(IMPORTS.items())}
    try:
        with open(DRAFT_FILE + ".tmp", "w") as fh:
            json.dump(out, fh)
        os.replace(DRAFT_FILE + ".tmp", DRAFT_FILE)
    except Exception as exc:
        log("drafts save", repr(exc)[:80])
FOLDERS = {"at": 0, "data": None}
MIRROR = None   # the flectar_mirror.Mirror behind the lists, set by set_mirror(); None keeps the old live reads
MIRROR_WAIT = 90    # seconds a request waits for the first fill of a new mirror


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def b64(s):
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


def mailbox_id(path):
    return "m" + b64(path)


def mailbox_path(mid):
    return unb64(mid[1:])


def email_id(folder, msgid):
    return "e" + b64(json.dumps([folder, msgid]))


def split_email_id(eid):
    folder, msgid = json.loads(unb64(eid[1:]))
    return folder, msgid


BACKGROUND = threading.local()      # set in the mirror's own threads: their calls to the host do not count as interactive
ACTIVE = [0]                        # calls to the host in flight from requests (not from the mirror's own threads)
ACTIVE_LOCK = threading.Lock()


def host_busy():
    """True while a request of a client is using the host's mail client: the mirror's own calls wait."""
    return ACTIVE[0] > 0 or INTERACTIVE[0] > 0


def backend(method, path, body=None, timeout=120):
    req = urllib.request.Request(BACKEND + path, method=method,
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={**HEADERS, "Content-Type": "application/json", "X-Requested-With": MAIL_CSRF})
    counted = not getattr(BACKGROUND, "on", False)
    if counted:
        with ACTIVE_LOCK:
            ACTIVE[0] += 1
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            return resp.headers, data
    except urllib.error.HTTPError as exc:
        raise Backend(exc.code, exc.read().decode(errors="replace")[:300])
    finally:
        if counted:
            with ACTIVE_LOCK:
                ACTIVE[0] -= 1


class Backend(Exception):
    def __init__(self, status, text):
        super().__init__(f"{status}: {text}")
        self.status, self.text = status, text


def jget(path):
    return json.loads(backend("GET", path)[1])


class MirrorFilling(Exception):
    pass


def mirror():
    """The mirror once it holds a first full copy (waiting for the first fill of a new
    one), None when there is none."""
    m = MIRROR
    if m is None:
        return None
    if not m.ready and not m.wait_ready(MIRROR_WAIT):
        raise Err("serverFail", "The saved copy of the mailbox is still being filled; try again in a minute")
    return m


def set_mirror(m):
    global MIRROR
    MIRROR = m


def folders(force=False):
    m = MIRROR
    if m is not None and m.ready:
        return m.folders_data()     # until the first fill is done the old cheap live read answers (the session must not hang)
    with LOCK:
        if not force and FOLDERS["data"] and time.time() - FOLDERS["at"] < 20:
            return FOLDERS["data"]
    data = jget("/api/mail/folders")
    with LOCK:
        FOLDERS.update(at=time.time(), data=data)
    return data


ROLES = {"inbox": "inbox", "sent": "sent", "drafts": "drafts", "junk": "junk", "trash": "trash", "archive": "archive"}


NAME_ROLES = {"archive": "archive", "deleted items": "trash", "junk email": "junk", "sent items": "sent", "drafts": "drafts"}


def account_of(path):
    return path.split("://", 1)[-1].split("/", 1)[0]


def primary_account(data):
    """The mailbox the roles (Inbox, Archive, Trash …) belong to: the first one
    with an inbox. The client has one set of roles, so another account's folders
    stay plain folders, or Archive would move mail between accounts."""
    for f in data["folders"]:
        if f["type"] == "inbox":
            return account_of(f["path"])
    return account_of(data["folders"][0]["path"]) if data["folders"] else ""


def top_folder(path):
    rest = path.split("://", 1)[1].split("/", 1)
    return urllib.parse.unquote(rest[1].split("/", 1)[0]).lower() if len(rest) > 1 else ""


ACCOUNT_SCHEME = ACCOUNT + "account://"   # path of a synthetic top-level mailbox that holds a shared account's folders
RIGHTS = ("mayReadItems", "mayAddItems", "mayRemoveItems", "maySetSeen", "maySetKeywords", "mayCreateChild",
          "mayRename", "mayDelete", "maySubmit")


def is_container(mid):
    """True for the synthetic mailbox of a shared account (it holds no messages)."""
    try:
        return mailbox_path(mid).startswith(ACCOUNT_SCHEME)
    except Exception:
        return False


def shared_accounts(data, primary):
    """Path-account key -> display name of every IMAP account besides the main
    one (a shared mailbox). Local Folders and other non-IMAP accounts are left out."""
    named = {a.get("id"): a for a in data.get("accounts") or []}
    out = {}
    for f in data["folders"]:
        key = account_of(f["path"])
        if key == primary or key in out:
            continue
        acc = named.get(f.get("accountId"))
        if (acc and acc.get("type") == "imap") or (not acc and f["path"].startswith("imap://")):
            out[key] = (acc or {}).get("name") or key
    return out


def mirror_folders(data):
    """{path: (is the main account, total, unread)} of the folders the mirror keeps: every
    mail folder of the main account and of the shared accounts, in folder-list order."""
    primary = primary_account(data)
    shared = shared_accounts(data, primary)
    out = {}
    for f in data["folders"]:
        key = account_of(f["path"])
        if key != primary and key not in shared:
            continue    # Local Folders and other accounts that are not mail the client can use
        if top_folder(f["path"]) in SKIP_TOP:
            continue    # calendar, contacts and the like are not mail folders
        out[f["path"]] = (key == primary, f.get("total", 0), f.get("unread", 0))
    return out


def mailbox_objects():
    data = folders()
    out, seen_roles = [], set()
    paths = {f["path"] for f in data["folders"]}
    primary = primary_account(data)
    shared = shared_accounts(data, primary)
    kids = {}   # shared account key -> [total, unread, first sortOrder]
    for i, f in enumerate(data["folders"]):
        key = account_of(f["path"])
        if key != primary and key not in shared:
            continue    # Local Folders and other accounts that are not mail the client can use
        if top_folder(f["path"]) in SKIP_TOP:
            continue    # calendar, contacts and the like are not mail folders
        role = ROLES.get(f["type"]) or NAME_ROLES.get(f["name"].lower())
        if key != primary or f.get("depth", 0) > 0:
            role = None
        if role in seen_roles:
            role = None
        if role:
            seen_roles.add(role)
        parent = None
        if f.get("depth", 0) > 0 and "/" in f["path"].split("://", 1)[1]:
            cand = f["path"].rsplit("/", 1)[0]
            parent = mailbox_id(cand) if cand in paths else None
        name = f["name"]
        if key in shared:
            if parent is None:
                parent = mailbox_id(ACCOUNT_SCHEME + key)
            if f["type"] == "inbox" or name.lower() == "inbox":
                name = "Inbox"
            tot = kids.setdefault(key, [0, 0, i])
            tot[0] += f.get("total", 0)
            tot[1] += f.get("unread", 0)
        unread = f.get("unread", 0)
        out.append({"id": mailbox_id(f["path"]), "name": name, "parentId": parent, "role": role,
                    "sortOrder": i, "totalEmails": f.get("total", 0), "unreadEmails": unread,
                    "totalThreads": f.get("total", 0), "unreadThreads": unread, "isSubscribed": True,
                    "myRights": {k: True for k in RIGHTS}})
    # One top-level mailbox per shared account, ahead of its folders, no role.
    tops = []
    for key, label in shared.items():
        if key not in kids:
            continue
        total, unread, first = kids[key]
        tops.append({"id": mailbox_id(ACCOUNT_SCHEME + key), "name": label, "parentId": None, "role": None,
                     "sortOrder": first, "totalEmails": total, "unreadEmails": unread,
                     "totalThreads": total, "unreadThreads": unread, "isSubscribed": True,
                     "myRights": {k: k == "mayReadItems" for k in RIGHTS}})
    return tops + out


def mailboxes_state():
    return mailboxes_state_of(folders())


def mailboxes_state_of(data):
    sig = [(f["path"], f.get("total", 0), f.get("unread", 0)) for f in data["folders"]]
    return "ms" + hashlib.sha1(json.dumps(sig).encode()).hexdigest()[:12]


def addr_list(text):
    out = []
    for name, addr in getaddresses([text or ""]):
        if addr or name:
            out.append({"name": name or None, "email": addr})
    return out


def keywords_of(item):
    kw = {}
    if item.get("read"):
        kw["$seen"] = True
    if item.get("flagged"):
        kw["$flagged"] = True
    for tag in item.get("tags") or []:
        kw[str(tag)] = True
    return kw


def remember(item, folder):
    eid = email_id(folder, item["id"])
    item = dict(item, _folder=folder)
    with LOCK:
        LISTS[eid] = item
        THREADS.setdefault(str(item.get("threadId", eid)), set()).add(eid)
    return eid


def list_object(eid, item):
    folder = item["_folder"]
    sender = addr_list(item.get("author"))
    return {
        "id": eid, "blobId": eid, "threadId": "t%s" % item.get("threadId", eid),
        "mailboxIds": {mailbox_id(folder): True}, "keywords": keywords_of(item),
        "size": item.get("size") or 0, "receivedAt": item.get("date"), "sentAt": item.get("date"),
        "subject": item.get("subject") or "", "from": sender, "sender": None,
        "to": addr_list(item.get("recipients")), "cc": None, "bcc": None, "replyTo": None,
        "messageId": [item["id"]] if item.get("id") else None, "inReplyTo": None, "references": None,
        "preview": (item.get("preview") or PREVIEWS.get(eid) or "")[:256], "hasAttachment": bool(item.get("hasAttachment")),
    }


HEAD_STRIP = re.compile(r'^<meta charset="utf-8">.*?</style>', re.S)


def fetch_detail(folder, msgid):
    """One message as the mail client route answers it (a call to the host's mail client)."""
    q = "/api/mail/message?folder=%s&id=%s&remote=1" % (urllib.parse.quote(folder, safe=""), urllib.parse.quote(msgid, safe=""))
    return jget(q)


def fetch_detail_background(folder, msgid):
    """fetch_detail() for the mirror's own backfill thread."""
    BACKGROUND.on = True
    try:
        return fetch_detail(folder, msgid)
    finally:
        BACKGROUND.on = False


def detail(eid):
    """A message with its body: remembered in this process, else from the mirror's copy, and only
    then from the mail client (whose answer the mirror keeps for the next time)."""
    with LOCK:
        d = DETAILS.get(eid)
    if d is not None:
        return d
    folder, msgid = split_email_id(eid)
    d = MIRROR.body(folder, msgid) if MIRROR is not None else None
    if d is not None and d.get("hasHtml") and not d.get("document"):
        d = None    # parsed from the mail client's file: it has the text, the host builds the safe HTML once
    if d is None:
        d = fetch_detail(folder, msgid)
        if MIRROR is not None:
            try:
                MIRROR.put_body(folder, msgid, d)
            except Exception as exc:
                log("keep body", eid[:20], repr(exc)[:100])
    with LOCK:
        DETAILS[eid] = d
    return d


def body_parts(eid, d):
    text = d.get("text") or ""
    html_doc = d.get("document") or ""
    html_doc = HEAD_STRIP.sub("", html_doc, count=1)
    values, text_body, html_body = {}, [], []
    values["t"] = {"value": text, "isEncodingProblem": False, "isTruncated": False}
    text_body.append({"partId": "t", "blobId": None, "size": len(text.encode()), "type": "text/plain", "charset": "utf-8"})
    if d.get("document") and ('<pre class="%s">' % TEXT_CLASS) not in d["document"]:
        values["h"] = {"value": html_doc, "isEncodingProblem": False, "isTruncated": False}
        html_body.append({"partId": "h", "blobId": None, "size": len(html_doc.encode()), "type": "text/html", "charset": "utf-8"})
    else:
        html_body = text_body
    attachments = []
    for a in d.get("attachments") or []:
        attachments.append({"partId": None, "blobId": "a%s.%s" % (eid, a["part"]), "size": a.get("size") or 0,
                            "name": a.get("name"), "type": a.get("contentType") or "application/octet-stream",
                            "disposition": "inline" if a.get("inline") else "attachment", "cid": a.get("cid"),
                            "charset": None, "language": None, "location": None})
    return values, text_body, html_body, attachments


PRIMED = {}     # folder -> time its list was last read to fill LISTS


PRIME_LOCK = threading.Lock()


def prime_folder(folder, pages=4):
    # One thread lists the folder; the others wait for it instead of finding
    # the list unfinished and answering with blanks.
    with PRIME_LOCK:
        now = time.time()
        if now - PRIMED.get(folder, 0) < 30:
            return
        PRIMED[folder] = now
        for page in range(pages):
            q = "/api/mail/messages?folder=%s&offset=%d&limit=200" % (urllib.parse.quote(folder, safe=""), page * 200)
            res = jget(q)
            items = res.get("messages") or []
            for item in items:
                remember(item, item.get("folderPath") or folder)
            if len(items) < 200:
                break


def import_object(eid):
    imp = IMPORTS[eid]
    msg = imp["msg"]
    def side(h):
        return addr_list(str(msg[h])) if msg[h] else None
    body = msg.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body else ""
    mailbox = imp["mailbox"]
    return {"id": eid, "blobId": eid, "threadId": "t" + eid, "mailboxIds": {mailbox: True} if mailbox else {},
            "keywords": {"$draft": True, "$seen": True}, "size": len(msg.as_bytes()),
            "receivedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "sentAt": None,
            "subject": str(msg["Subject"] or ""), "from": side("From"), "sender": None, "to": side("To"), "cc": side("Cc"),
            "bcc": side("Bcc"), "replyTo": None, "messageId": [str(msg["Message-ID"]).strip("<>")] if msg["Message-ID"] else None,
            "inReplyTo": None, "references": None, "preview": text[:256], "hasAttachment": False}


def full_object(eid, props, args):
    if eid in IMPORTS:
        return import_object(eid)
    item = d = None
    if MIRROR is not None:
        # The mirror is newer than anything remembered from an earlier list.
        folder, msgid = split_email_id(eid)
        mirrored = MIRROR.item(folder, msgid)
        if mirrored is not None:
            remember(mirrored, folder)
            item = dict(mirrored, _folder=folder)
    if item is None:
        with LOCK:
            item = LISTS.get(eid)
    if item is None:
        # Not listed in this process yet (after a restart, or a client that
        # remembers ids): list the folder again so the preview, subject and
        # flags are real, never blanks that would overwrite the client's copy.
        folder, msgid = split_email_id(eid)
        prime_folder(folder)
        with LOCK:
            item = LISTS.get(eid)
    if item is None:
        folder, msgid = split_email_id(eid)
        d = detail(eid)
        item = {"id": msgid, "_folder": folder, "subject": d.get("subject") or "", "date": d.get("date"),
                "author": d.get("fromText") or "", "preview": (d.get("text") or "")[:256]}
    obj = list_object(eid, item)
    need_detail = bool(set(props) & {"bodyValues", "textBody", "htmlBody", "attachments", "bodyStructure"}) \
        or any(args.get(k) for k in ("fetchTextBodyValues", "fetchHTMLBodyValues", "fetchAllBodyValues"))
    if need_detail:
        d = d or detail(eid)
        values, text_body, html_body, attachments = body_parts(eid, d)
        obj["cc"] = d.get("cc") or None
        obj["replyTo"] = d.get("replyTo") or None
        obj["to"] = d.get("to") or obj["to"]
        obj["from"] = d.get("from") or obj["from"]
        obj["inReplyTo"] = [d["inReplyTo"]] if d.get("inReplyTo") else None
        obj["references"] = d.get("references") or None
        obj["hasAttachment"] = any(not a["disposition"] == "inline" for a in attachments)
        obj["textBody"], obj["htmlBody"], obj["attachments"] = text_body, html_body, attachments
        want = set()
        if args.get("fetchTextBodyValues") or args.get("fetchAllBodyValues"):
            want |= {p["partId"] for p in text_body}
        if args.get("fetchHTMLBodyValues") or args.get("fetchAllBodyValues"):
            want |= {p["partId"] for p in html_body}
        obj["bodyValues"] = {k: v for k, v in values.items() if k in want}
        limit = args.get("maxBodyValueBytes")
        if limit:
            for v in obj["bodyValues"].values():
                if len(v["value"].encode()) > limit:
                    v["value"] = v["value"].encode()[:limit].decode("utf-8", "ignore")
                    v["isTruncated"] = True
        obj["bodyStructure"] = {"partId": "t", "type": "text/plain", "size": text_body[0]["size"]}
        obj["blobId"] = eid
    return obj


class Err(Exception):
    def __init__(self, kind, description=""):
        super().__init__(description)
        self.kind, self.description = kind, description


def m_mailbox_get(a):
    objs = mailbox_objects()
    ids = a.get("ids")
    props = a.get("properties")
    state = mailboxes_state()
    if ids is None:
        lst, nf = objs, []
    else:
        byid = {o["id"]: o for o in objs}
        lst = [byid[i] for i in ids if i in byid]
        nf = [i for i in ids if i not in byid]
    if props:
        lst = [{k: v for k, v in o.items() if k in set(props) | {"id"}} for o in lst]
    return {"accountId": ACCOUNT, "state": state, "list": lst, "notFound": nf}


def filter_conditions(flt):
    """All the plain conditions of a possibly nested JMAP filter."""
    if not flt:
        return []
    if "operator" in flt:
        out = []
        for sub in flt.get("conditions") or []:
            out += filter_conditions(sub)
        return out
    return [flt]


PREVIEW_FILE = None   # STATE_DIR/previews.json, so a restart keeps them
PREVIEWS = {}   # email id -> preview text read from the message body
PREVIEW_FILL = {"running": False}
PREVIEW_MAX = 600   # newest messages without a preview that get one read


def clean_preview(text):
    return " ".join((text or "").split())[:200]


def save_previews():
    try:
        with open(PREVIEW_FILE + ".tmp", "w") as fh:
            json.dump(PREVIEWS, fh)
        os.replace(PREVIEW_FILE + ".tmp", PREVIEW_FILE)
    except Exception as exc:
        log("previews save", repr(exc)[:80])


def fill_previews(items):
    """Reads the body of the newest messages the console has no preview for,
    one at a time, so the list shows text for the mail people look at. The rest
    keep an empty preview until opened; reading all of them would mean
    downloading the whole mailbox through Thunderbird."""
    if PREVIEW_FILL["running"]:
        return
    PREVIEW_FILL["running"] = True

    def work():
        try:
            todo = [m for m in items if not (m.get("preview") or "").strip()
                    and email_id(m["folderPath"], m["id"]) not in PREVIEWS][:PREVIEW_MAX]
            for m in todo:
                eid = email_id(m["folderPath"], m["id"])
                try:
                    stored = MIRROR.body(m["folderPath"], m["id"]) if MIRROR is not None else None
                    PREVIEWS[eid] = clean_preview((stored or fetch_detail(m["folderPath"], m["id"])).get("text"))
                except Exception as exc:
                    PREVIEWS[eid] = ""
                    log("preview", eid[:12], repr(exc)[:80])
                time.sleep(0.15)
                if len(PREVIEWS) % 25 == 0:
                    save_previews()
            save_previews()
        finally:
            PREVIEW_FILL["running"] = False

    threading.Thread(target=work, daemon=True).start()


ALL = {"key": None, "at": 0.0, "items": []}
ALL_LOCK = threading.Lock()
# Folders of the account that hold calendar, contact or other non-mail items.
SKIP_TOP = {"calendar", "contacts", "notes", "tasks", "journal", "sync issues", "conversation history", "rss feeds", "outbox"}


def mail_folders():
    data = folders()
    primary = primary_account(data)
    out = []
    for f in data["folders"]:
        if account_of(f["path"]) != primary or not f.get("total"):
            continue
        if top_folder(f["path"]) in SKIP_TOP:
            continue
        out.append(f["path"])
    return out


FOLDER_LISTS = {}   # folder path -> dict(sig, after, at, items): its list as last read
DIRTY = {}          # folder path -> time until which its list is read again every time


def mark_dirty(*paths, wait=False):
    # The console's list trails the mail server after a move or a delete.
    with LOCK:
        for path in paths:
            DIRTY[path] = time.time() + 90
    if MIRROR is not None:
        MIRROR.mark_dirty(*paths)
        if wait:
            MIRROR.wait_clean()     # the folders are read again before the request answers


def write_through(folder, msgid, changes=None, remove=False):
    """The mail server took a write: the mirror takes it too, in the same request (a failed write never gets
    here, so the mirror is untouched by it). What this cannot know (the id the server gave a moved message,
    the copy a delete puts in Trash) the dirty-folder read that follows settles."""
    m = MIRROR
    if m is None:
        return
    try:
        if remove:
            m.write_remove(folder, msgid)
        else:
            if "read" in changes or "flagged" in changes:
                m.write_flags(folder, msgid, changes.get("read"), changes.get("flagged"))
            if changes.get("moveTo"):
                m.write_move(folder, msgid, changes["moveTo"])
        push_notify()
    except Exception as exc:
        log("write-through", repr(exc)[:120])


def list_folder(path, after, unread=False, flagged=False):
    items, offset = [], 0
    while True:
        q = "/api/mail/messages?folder=%s&offset=%d&limit=200" % (urllib.parse.quote(path, safe=""), offset)
        if unread:
            q += "&unread=1"
        if flagged:
            q += "&flagged=1"
        res = jget(q)
        batch = res.get("messages") or []
        mine = set(REAL.values())
        for item in batch:
            item["folderPath"] = item.get("folderPath") or path
            if item.get("id") in mine:
                continue    # the copy in Drafts of a draft the client holds itself
            if not after or (item.get("date") or "") >= after:
                items.append(item)
        if not batch or not res.get("hasMore") or (after and (batch[-1].get("date") or "") < after):
            return items
        offset += 200


def folder_items(path, sig, after):
    """A folder's list, read again only when its counts changed, something was
    changed in it through here, or ten minutes passed (a star set elsewhere
    changes no count)."""
    now = time.time()
    with LOCK:
        hit = FOLDER_LISTS.get(path)
        dirty = DIRTY.get(path, 0) > now
    if hit and not dirty and hit["sig"] == sig and hit["after"] == after and now - hit["at"] < 600:
        return hit["items"]
    items = list_folder(path, after)
    with LOCK:
        FOLDER_LISTS[path] = {"sig": sig, "after": after, "at": now, "items": items}
    return items


def all_messages(after, unread, flagged, fresh=False):
    """The newest messages of every mail folder of the main account, newest
    first, as the console lists them. The client's many pages cost one pass,
    and a pass reads only the folders that changed."""
    key = (after, unread, flagged)
    plain = not unread and not flagged
    m = mirror()
    if m is not None:
        return mirror_messages(m, after, unread, flagged)
    with ALL_LOCK:
        if not fresh and ALL["key"] == key and time.time() - ALL["at"] < (10 if plain else 60):
            return ALL["items"]
        items = []
        if plain:
            sigs = {f["path"]: (f.get("total"), f.get("unread")) for f in folders(force=True)["folders"]}
            for path in mail_folders():
                items += folder_items(path, sigs.get(path), after)
        else:
            for path in mail_folders():
                items += list_folder(path, after, unread, flagged)
        items = sorted(items, key=lambda m: m.get("date") or "", reverse=True)
        # The same Message-ID twice in a folder is one id to the client, and a
        # repeated id makes its paging start over.
        seen, unique = set(), []
        for item in items:
            eid = email_id(item["folderPath"], item["id"])
            if eid not in seen:
                seen.add(eid)
                unique.append(item)
        items = unique
        for item in items:
            remember(item, item["folderPath"])
        ALL.update(key=key, at=time.time(), items=items)
        fill_previews(items)
        return items


def mirror_messages(m, after, unread, flagged):
    """all_messages() from the mirror: no call to Thunderbird. Kept per mirror revision,
    because the client reads the list a page at a time."""
    key = (after or m.window(), unread, flagged, m.rev)
    with ALL_LOCK:
        if ALL["key"] == key and ALL.get("mirror") is m:
            return ALL["items"]
        seen, unique = set(), []
        for item in m.primary_items(key[0], unread, flagged):
            eid = email_id(item["folderPath"], item["id"])
            if eid not in seen:
                seen.add(eid)
                unique.append(item)
        mine = set(REAL.values())
        unique = [item for item in unique if item.get("id") not in mine]
        for item in unique:
            remember(item, item["folderPath"])
        ALL.update(key=key, at=time.time(), items=unique, mirror=m)
        if not read_only():
            fill_previews(unique)
        return unique


# The change journal: what the mailbox looked like at each state, so the
# client can ask "what changed since" instead of reading everything again.
SNAP_FILE = None   # STATE_DIR/snapshot.json
SNAP = {"epoch": hashlib.sha1(str(time.time()).encode()).hexdigest()[:8], "n": 0, "after": None, "items": {}}
JOURNAL = []    # (state number reached, created, updated, destroyed)
SNAP_LOCK = threading.Lock()


def email_state():
    if MIRROR is not None:
        return MIRROR.email_state()
    return "e%s.%d" % (SNAP["epoch"], SNAP["n"])


def window_start():
    if SNAP["after"]:
        return SNAP["after"]
    return default_window()


def default_window():
    t = time.gmtime()
    year, month = (t.tm_year, t.tm_mon - 6) if t.tm_mon > 6 else (t.tm_year - 1, t.tm_mon + 6)
    return "%04d-%02d-%02dT00:00:00Z" % (year, month, min(t.tm_mday, 28))


def refresh_snapshot():
    """Reads the mailbox and records what changed since the last look. With the mirror
    the refresher does that in the background; all there is to do here is to wait
    for it when this very client has just written something."""
    m = mirror()
    if m is not None:
        m.wait_clean()
        return
    with SNAP_LOCK:
        items = all_messages(window_start(), False, False, fresh=True)
        cur = {email_id(m["folderPath"], m["id"]): "%d%d" % (bool(m.get("read")), bool(m.get("flagged"))) for m in items}
        old = SNAP["items"]
        created = cur.keys() - old.keys()
        destroyed = old.keys() - cur.keys()
        updated = {k for k in cur.keys() & old.keys() if cur[k] != old[k]}
        if SNAP["n"] and not (created or destroyed or updated):
            return
        SNAP["n"] += 1
        SNAP["items"] = cur
        JOURNAL.append((SNAP["n"], created, updated, destroyed))
        del JOURNAL[:-300]
        log("state", email_state(), "+%d ~%d -%d" % (len(created), len(updated), len(destroyed)))
        try:
            with open(SNAP_FILE + ".tmp", "w") as fh:
                json.dump(SNAP, fh)
            os.replace(SNAP_FILE + ".tmp", SNAP_FILE)
        except Exception as exc:
            log("snapshot save", repr(exc)[:80])


def journal_view(n):
    """(epoch, number reached, the journal steps after number n)."""
    m = mirror()
    if m is not None:
        steps = m.journal_after(n)
        return m.epoch, m.n, steps
    with SNAP_LOCK:
        return SNAP["epoch"], SNAP["n"], [j for j in JOURNAL if j[0] > n]


def m_email_changes(a):
    since = str(a.get("sinceState") or "")
    epoch = MIRROR.epoch if MIRROR is not None else SNAP["epoch"]
    prefix = "e%s." % epoch
    if not since.startswith(prefix) or not since[len(prefix):].isdigit():
        raise Err("cannotCalculateChanges", "state from another journal")
    refresh_snapshot()
    n = int(since[len(prefix):])
    limit = int(a.get("maxChanges") or 500)
    _, current, steps = journal_view(n)
    if n > current or (n < current and (not steps or steps[0][0] != n + 1)):
        raise Err("cannotCalculateChanges", "the journal does not reach back that far")
    created, updated, destroyed, reached = set(), set(), set(), n
    for num, c, u, d in steps:
        if reached > n and len(created) + len(updated) + len(destroyed) + len(c) + len(u) + len(d) > limit:
            break
        for i in c:
            if i in destroyed:
                destroyed.discard(i)
                updated.add(i)
            else:
                created.add(i)
        updated |= {i for i in u if i not in created}
        for i in d:
            updated.discard(i)
            if i in created:
                created.discard(i)
            else:
                destroyed.add(i)
        reached = num
    return {"accountId": ACCOUNT, "oldState": since, "newState": prefix + str(reached),
            "hasMoreChanges": reached < current, "created": sorted(created), "updated": sorted(updated),
            "destroyed": sorted(destroyed)}


# Push: one look at the folder counts every 20 seconds while a client listens.
PUSH = {"seq": 0, "sig": None, "listeners": 0, "running": False}
PUSH_COND = threading.Condition()


def push_notify():
    """The mirror's refresher saw something change: wake every listening event stream."""
    with PUSH_COND:
        PUSH["seq"] += 1
        PUSH_COND.notify_all()


def push_watch():
    while True:
        time.sleep(20)
        with PUSH_COND:
            if not PUSH["listeners"]:
                PUSH["running"] = False
                return
        try:
            sig = mailboxes_state_of(folders(force=True))
        except Exception as exc:
            log("push watch", repr(exc)[:80])
            continue
        with PUSH_COND:
            if PUSH["sig"] is not None and sig != PUSH["sig"]:
                PUSH["seq"] += 1
                PUSH_COND.notify_all()
            PUSH["sig"] = sig


def wait_for_change(timeout):
    """True when the folder counts changed while waiting."""
    with PUSH_COND:
        if not PUSH["running"] and MIRROR is None:
            PUSH["running"] = True
            threading.Thread(target=push_watch, daemon=True).start()
        seq = PUSH["seq"]
        PUSH_COND.wait_for(lambda: PUSH["seq"] != seq, timeout)
        return PUSH["seq"] != seq


def mailbox_page(path, pos, limit, unread, flagged):
    """One page of one folder, in the shape of /api/mail/messages: from the mirror when it
    can say what the mail server would (nothing is asked of Thunderbird), else from the
    mail server, and from whatever the mirror has when the mail server cannot be reached."""
    m = MIRROR
    if m is not None:
        got = m.folder_page(path, pos, limit, unread, flagged, partial_ok=bool(read_only()))
        if got is not None:
            return {"messages": got[0], "totalMatches": got[1]}
    q = "/api/mail/messages?folder=%s&offset=%d&limit=%d" % (urllib.parse.quote(path, safe=""), pos, limit)
    if unread:
        q += "&unread=1"
    if flagged:
        q += "&flagged=1"
    try:
        return jget(q)
    except Exception:
        got = m.folder_page(path, pos, limit, unread, flagged, partial_ok=True) if m is not None else None
        if got is None:
            raise
        return {"messages": got[0], "totalMatches": got[1]}


def search_messages(q, text, mb, unread, pos, limit):
    """Text search stays a question to Thunderbird (it reads bodies); with no mail server
    to ask, the mirror answers from subject, sender, recipients and preview."""
    m = MIRROR
    if m is not None and read_only():
        items, total = m.search_text(text, mailbox_path(mb) if mb else None, unread, pos, limit)
        return {"messages": items, "totalMatches": total}
    return jget(q)


def m_email_query(a):
    out = _email_query(a)
    m = MIRROR
    if m is not None and isinstance(out, dict):
        # How fresh what the list is made of is: the folder's last read from the mail server, and whether that
        # is older than the stale threshold.
        merged = {}
        for cond in filter_conditions(a.get("filter") or {}):
            merged.update(cond)
        mb = merged.get("inMailbox")
        try:
            if mb and not is_container(mb):
                synced, stale, err = m.folder_sync(mailbox_path(mb))
            else:
                synced, stale = m.overall_sync()
                err = None
            out["mirrorSyncedAt"] = synced
            if stale:
                out["mirrorStale"] = True
            if err:
                out["mirrorError"] = err
        except Exception as exc:
            log("freshness", repr(exc)[:100])
    return out


def _email_query(a):
    flt = a.get("filter") or {}
    for cond in filter_conditions(flt):
        header = cond.get("header")
        if header and str(header[0]).lower() == "message-id":
            # Only drafts held here carry a Message-ID the client chose.
            mid = (header[1] if len(header) > 1 else "").strip("<>")
            ids = [DRAFT_MIDS[mid]] if mid in DRAFT_MIDS and DRAFT_MIDS[mid] in IMPORTS else []
            out = {"accountId": ACCOUNT, "queryState": mailboxes_state(), "canCalculateChanges": False, "position": 0, "ids": ids}
            if a.get("calculateTotal"):
                out["total"] = len(ids)
            return out
    merged = {}
    for cond in filter_conditions(flt):
        merged.update(cond)
    flt = merged
    pos = int(a.get("position") or 0)
    limit = min(int(a.get("limit") or 50), 200)
    mb = flt.get("inMailbox")
    if mb and is_container(mb):
        out = {"accountId": ACCOUNT, "queryState": mailboxes_state(), "canCalculateChanges": False, "position": pos, "ids": []}
        if a.get("calculateTotal"):
            out["total"] = 0
        return out
    text = flt.get("text")
    unread = (flt.get("notKeyword") == "$seen")
    flagged = (flt.get("hasKeyword") == "$flagged")
    if text:
        q = "/api/mail/search?q=%s&offset=%d&limit=%d&body=1" % (urllib.parse.quote(text), pos, limit)
        if mb:
            q += "&folder=" + urllib.parse.quote(mailbox_path(mb), safe="")
        if unread:
            q += "&unread=1"
        res = search_messages(q, text, mb, unread, pos, limit)
        skip = {mailbox_path(m) for c in filter_conditions(a.get("filter") or {}) for m in c.get("inMailboxOtherThan") or []}
        if skip:
            res = dict(res, messages=[m for m in res.get("messages") or [] if m.get("folderPath") not in skip])
    elif not mb:
        # No mailbox named: every mail folder of the main account.
        items = all_messages(flt.get("after"), unread, flagged)
        if flt.get("after") and not unread and not flagged:
            if MIRROR is not None:
                MIRROR.set_window(flt["after"])     # the window the mirror and its journal follow
            elif SNAP["after"] != flt["after"]:
                SNAP["after"] = flt["after"]    # the window the journal follows
        page = items[pos:pos + limit]
        # The state of this very list, so a count that moves in some folder
        # mid-way does not make the client start its paging over.
        qstate = "q%d.%s" % (len(items), hashlib.sha1((items[0]["id"] if items else "").encode()).hexdigest()[:8])
        out = {"accountId": ACCOUNT, "queryState": qstate, "canCalculateChanges": False, "position": pos,
               "ids": [email_id(m["folderPath"], m["id"]) for m in page]}
        if a.get("calculateTotal"):
            out["total"] = len(items)
        return out
    else:
        res = mailbox_page(mailbox_path(mb), pos, limit, unread, flagged)
    ids = []
    mine = set(REAL.values())
    for item in res.get("messages") or []:
        if item.get("id") in mine:
            continue
        folder = item.get("folderPath") or mailbox_path(mb)
        ids.append(remember(item, folder))
    out = {"accountId": ACCOUNT, "queryState": mailboxes_state(), "canCalculateChanges": False, "position": pos, "ids": ids}
    if a.get("calculateTotal"):
        out["total"] = res.get("totalMatches") or len(ids)
    return out


def m_email_get(a):
    ids = a.get("ids") or []
    props = a.get("properties")
    lst, nf = [], []
    if not ids:
        # The client reads the state before a full sync and asks for the
        # changes since it afterwards.
        refresh_snapshot()

    def one(eid):
        try:
            obj = full_object(eid, props or ["from", "to", "subject"], a)
            return eid, obj
        except Exception as exc:  # unknown message
            log("email/get", eid[:20], str(exc)[:160])
            FAILED[eid] = time.time()
            return eid, None

    def yielding(eid):
        # A body Thunderbird could not read is not asked for again for an hour
        # by the background download; opening the message still tries.
        if time.time() - FAILED.get(eid, 0) < 3600:
            return eid, None
        while INTERACTIVE[0] > 0:
            time.sleep(0.2)
        return one(eid)

    if len(ids) <= 2:
        INTERACTIVE[0] += 1
        try:
            results = [one(e) for e in ids]
        finally:
            INTERACTIVE[0] -= 1
    else:
        results = POOL.map(yielding, ids)
    for eid, obj in results:
        if obj is None:
            nf.append(eid)
        else:
            if props:
                obj = {k: v for k, v in obj.items() if k in set(props) | {"id"}}
            lst.append(obj)
    return {"accountId": ACCOUNT, "state": email_state(), "list": lst, "notFound": nf}


def update_flags(folder, msgid, **kw):
    backend("POST", "/api/mail/messages/update", dict(folder=folder, ids=[msgid], **kw))


def m_email_set(a):
    updated, not_updated, destroyed, not_destroyed, created, not_created = {}, {}, [], {}, {}, {}
    for eid, patch in (a.get("update") or {}).items():
        try:
            folder, msgid = split_email_id(eid)
            flat = {}
            for k, v in patch.items():
                if k == "keywords":
                    for kk, vv in v.items():
                        flat["keywords/" + kk] = vv
                elif k == "mailboxIds":
                    flat["mailboxIds"] = v
                else:
                    flat[k] = v
            changes = {}
            for k, v in flat.items():
                if k == "keywords/$seen":
                    changes["read"] = bool(v)
                elif k == "keywords/$flagged":
                    changes["flagged"] = bool(v)
                elif k.startswith("keywords/"):
                    pass
            def check_same_account(target):
                if target.startswith(ACCOUNT_SCHEME):
                    raise Err("forbidden", "a shared mailbox itself holds no messages; choose one of its folders")
                if account_of(target) != account_of(folder):
                    raise Err("forbidden", "a message cannot move to another account's folder here")
            if "mailboxIds" in flat:
                targets = [mailbox_path(m) for m, on in flat["mailboxIds"].items() if on]
                if targets and targets[0] != folder:
                    check_same_account(targets[0])
                    changes["moveTo"] = targets[0]
            for k, v in flat.items():
                if k.startswith("mailboxIds/") and v:
                    target = mailbox_path(k.split("/", 1)[1])
                    if target != folder:
                        check_same_account(target)
                        changes["moveTo"] = target
            if changes:
                update_flags(folder, msgid, **changes)
                write_through(folder, msgid, changes)
                mark_dirty(folder, *([changes["moveTo"]] if "moveTo" in changes else []))
                with LOCK:
                    DETAILS.pop(eid, None)
                    LISTS.pop(eid, None)
            updated[eid] = None
        except Exception as exc:
            log("email/set update", exc)
            not_updated[eid] = {"type": "serverFail", "description": str(exc)[:200]}
    for eid in a.get("destroy") or []:
        if eid in IMPORTS:
            IMPORTS.pop(eid, None)
            for k in [k for k, v in DRAFT_MIDS.items() if v == eid]:
                DRAFT_MIDS.pop(k, None)
                drop_draft(k)
            save_drafts()
            destroyed.append(eid)
            continue
        try:
            folder, msgid = split_email_id(eid)
            backend("POST", "/api/mail/messages/delete", {"folder": folder, "ids": [msgid]})
            write_through(folder, msgid, remove=True)
            mark_dirty(folder, *[f["path"] for f in folders()["folders"] if f["type"] == "trash"])
            destroyed.append(eid)
        except Exception as exc:
            not_destroyed[eid] = {"type": "serverFail", "description": str(exc)[:200]}
    for cid, spec in (a.get("create") or {}).items():
        try:
            created[cid] = create_email(spec)
        except Exception as exc:
            log("email/set create", exc)
            not_created[cid] = {"type": "serverFail", "description": str(exc)[:200]}
    new = email_state()
    out = {"accountId": ACCOUNT, "oldState": new, "newState": new}
    if updated:
        out["updated"] = updated
    if not_updated:
        out["notUpdated"] = not_updated
    if destroyed:
        out["destroyed"] = destroyed
    if not_destroyed:
        out["notDestroyed"] = not_destroyed
    if created:
        out["created"] = created
    if not_created:
        out["notCreated"] = not_created
    return out


def build_message(spec):
    """An Email/set create object -> an RFC 822 message."""
    msg = EmailMessage()
    for key, header in (("from", "From"), ("to", "To"), ("cc", "Cc"), ("bcc", "Bcc"), ("replyTo", "Reply-To")):
        if spec.get(key):
            msg[header] = ", ".join('"%s" <%s>' % (x.get("name") or "", x["email"]) if x.get("name") else x["email"] for x in spec[key])
    msg["Subject"] = spec.get("subject") or ""
    if spec.get("messageId"):
        msg["Message-ID"] = "<%s>" % str(spec["messageId"][0]).strip("<>")
    values = spec.get("bodyValues") or {}
    text = html = None
    for part in spec.get("textBody") or []:
        text = values.get(part.get("partId"), {}).get("value")
    for part in spec.get("htmlBody") or []:
        html = values.get(part.get("partId"), {}).get("value")
    msg.set_content(text or "")
    if html and html != text:
        msg.add_alternative(html, subtype="html")
    return msg


def create_email(spec):
    msg = build_message(spec) if "blobId" not in spec else email.message_from_bytes(BLOBS[spec["blobId"]], policy=email.policy.default)
    eid = "i" + hashlib.sha1(msg.as_bytes() + str(time.time()).encode()).hexdigest()[:20]
    mailboxes = [m for m, on in (spec.get("mailboxIds") or {}).items() if on]
    IMPORTS[eid] = {"msg": msg, "mailbox": mailboxes[0] if mailboxes else None}
    # Drafts are held here, not in the real Drafts folder: the console cannot
    # say which message a saved draft became, so every autosave would leave a
    # copy behind. They are written to drafts.json and survive a restart, until
    # sent or destroyed.
    mid = (spec.get("messageId") or [None])[0] or (str(msg["Message-ID"]) if msg["Message-ID"] else None)
    if mid:
        DRAFT_MIDS[mid.strip("<>")] = eid
        push_draft(mid.strip("<>"), eid)
    save_drafts()
    return {"id": eid, "blobId": eid, "threadId": "t" + eid, "size": len(msg.as_bytes())}


def m_email_import(a):
    created, not_created = {}, {}
    for cid, spec in (a.get("emails") or {}).items():
        try:
            if spec.get("blobId") not in BLOBS:
                raise Err("blobNotFound", "upload the message first")
            created[cid] = create_email(spec)
        except Exception as exc:
            log("email/import", exc)
            not_created[cid] = {"type": "serverFail", "description": str(exc)[:200]}
    new = mailboxes_state()
    out = {"accountId": ACCOUNT, "oldState": new, "newState": new}
    if created:
        out["created"] = created
    if not_created:
        out["notCreated"] = not_created
    return out


def sender_identity(msg):
    """The identity of another IMAP account (a shared mailbox) that the message
    is from, or None. Mail from the main account's own addresses is sent as
    before, with no sender named."""
    data = folders()
    primary = primary_account(data)
    primary_id = next((f.get("accountId") for f in data["folders"] if account_of(f["path"]) == primary), None)
    shared_ids = {f.get("accountId") for f in data["folders"] if account_of(f["path"]) in shared_accounts(data, primary)}
    shared_ids.discard(None)
    shared_ids.discard(primary_id)
    sender = (parseaddr(str(msg["From"] or ""))[1] or "").casefold()
    if not sender:
        return None
    for ident in data.get("identities") or []:
        if ident.get("accountId") in shared_ids and str(ident.get("email", "")).casefold() == sender:
            return ident.get("id")
    return None


def msg_fields(msg):
    to = ", ".join(a.addresses[0].addr_spec if hasattr(a, "addresses") else str(a) for a in [msg["To"]]) if msg["To"] else ""
    def plain(h):
        return ", ".join(x.strip() for x in str(msg[h]).split(",")) if msg[h] else ""
    body = msg.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body else ""
    attachments = []
    for part in msg.iter_attachments():
        data = part.get_payload(decode=True) or b""
        attachments.append({"name": part.get_filename() or "attachment", "contentType": part.get_content_type(),
                            "base64": base64.b64encode(data).decode()})
    out = {"to": plain("To"), "cc": plain("Cc"), "bcc": plain("Bcc"), "subject": str(msg["Subject"] or ""), "body": text}
    if attachments:
        out["attachments"] = attachments
    return out


# Drafts also go to the real Drafts folder, so they show in Outlook and
# survive this bridge. The console saves a draft without saying which message
# it became, so the new one is found by listing Drafts before and after; the
# next save names it as the one to replace. One worker does this in order.
REAL_FILE = None   # STATE_DIR/real_drafts.json
REAL = {}          # the client's Message-ID -> id of the copy in Drafts
DRAFT_Q = queue.Queue()


def special_folder(kind):
    data = folders()
    primary = primary_account(data)
    for f in data["folders"]:
        if f["type"] == kind and account_of(f["path"]) == primary:
            return f["path"]
    return None


def save_real():
    try:
        with open(REAL_FILE + ".tmp", "w") as fh:
            json.dump(REAL, fh)
        os.replace(REAL_FILE + ".tmp", REAL_FILE)
    except Exception as exc:
        log("real drafts save", repr(exc)[:80])


def drafts_listed(path):
    q = "/api/mail/messages?folder=%s&offset=0&limit=200" % urllib.parse.quote(path, safe="")
    return jget(q).get("messages") or []


def purge_from_trash(msgid):
    """A replaced or dropped draft is moved to Trash by the console; an
    autosave every few seconds would fill it, so that copy is deleted."""
    trash = special_folder("trash")
    if not trash:
        return
    for _ in range(4):
        time.sleep(2)
        try:
            res = json.loads(backend("POST", "/api/mail/messages/delete", {"folder": trash, "ids": [msgid]})[1])
            if (res.get("result") or {}).get("deleted"):
                return
        except Backend:
            pass
    log("draft copy left in Trash", msgid[:20])


def push_draft(mid, eid):
    def job():
        if DRAFT_MIDS.get(mid) != eid or eid not in IMPORTS:
            return      # a newer save, or a delete, came after this one
        path = special_folder("drafts")
        if not path:
            return
        fields = msg_fields(IMPORTS[eid]["msg"])
        before = {m["id"] for m in drafts_listed(path)}
        old = REAL.get(mid)
        if old:
            fields["replacesDraft"] = {"folder": path, "id": old}
        backend("POST", "/api/mail/drafts", fields)
        new = None
        for _ in range(8):
            time.sleep(1.5)
            found = [m["id"] for m in drafts_listed(path) if m["id"] not in before and (m.get("subject") or "") == fields["subject"]]
            if len(found) == 1:
                new = found[0]
                break
        if new:
            REAL[mid] = new
        else:
            REAL.pop(mid, None)
            log("draft saved but not found in Drafts", mid[:20])
        save_real()
        mark_dirty(path)
        if old:
            purge_from_trash(old)
    DRAFT_Q.put(job)


def drop_draft(mid, force=False):
    def job():
        if not force and mid in DRAFT_MIDS:
            return      # saved again since: the next save replaces the copy
        old = REAL.pop(mid, None)
        save_real()
        path = special_folder("drafts")
        if old and path:
            backend("POST", "/api/mail/messages/delete", {"folder": path, "ids": [old]})
            mark_dirty(path)
            purge_from_trash(old)
    DRAFT_Q.put(job)


def draft_worker():
    while True:
        job = DRAFT_Q.get()
        try:
            job()
        except Exception as exc:
            log("draft sync", repr(exc)[:200])


def m_submission_set(a):
    created, not_created, updated_emails = {}, {}, {}
    for cid, spec in (a.get("create") or {}).items():
        eid = spec.get("emailId")
        imp = IMPORTS.get(eid)
        try:
            if not imp:
                raise Err("invalidProperties", "unknown email")
            fields = msg_fields(imp["msg"])
            if not fields["to"] and not fields["cc"]:
                raise Err("invalidProperties", "no recipient")
            fields["kind"] = "new"
            sender = sender_identity(imp["msg"])
            if sender:
                fields["from"] = sender
            fields.pop("bcc", None) if not fields.get("bcc") else None
            backend("POST", "/api/mail/send", fields, timeout=200)
            for k in [k for k, v in DRAFT_MIDS.items() if v == eid]:
                drop_draft(k, force=True)    # sent: its copy in Drafts goes
            mark_dirty(*[f["path"] for f in folders()["folders"] if f["type"] == "sent" or f["name"].lower() == "sent items"], wait=True)
            created[cid] = {"id": "s" + eid, "undoStatus": "final", "sendAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        except Exception as exc:
            log("submission", exc)
            not_created[cid] = {"type": "serverFail", "description": str(exc)[:200]}
    new = mailboxes_state()
    out = {"accountId": ACCOUNT, "oldState": new, "newState": new}
    if created:
        out["created"] = created
    if not_created:
        out["notCreated"] = not_created
    return out


def m_thread_get(a):
    lst, nf = [], []
    for tid in a.get("ids") or []:
        raw = tid[1:]
        with LOCK:
            members = sorted(THREADS.get(raw, []))
        if members:
            lst.append({"id": tid, "emailIds": members})
        else:
            nf.append(tid)
    return {"accountId": ACCOUNT, "state": mailboxes_state(), "list": lst, "notFound": nf}


def m_identity_get(a):
    lst = []
    for ident in folders().get("identities", []):
        lst.append({"id": ident["id"], "name": ident.get("name") or "", "email": ident["email"], "replyTo": None, "bcc": None,
                    "textSignature": "", "htmlSignature": "", "mayDelete": False})
    return {"accountId": ACCOUNT, "state": "i1", "list": lst, "notFound": []}


def m_mailbox_set(a):
    out = {"accountId": ACCOUNT, "oldState": mailboxes_state(), "newState": mailboxes_state()}
    for k in ("create",):
        if a.get(k):
            out["notCreated"] = {cid: {"type": "forbidden"} for cid in a[k]}
    for k, nk in (("update", "notUpdated"), ):
        if a.get(k):
            out[nk] = {i: {"type": "forbidden"} for i in a[k]}
    if a.get("destroy"):
        out["notDestroyed"] = {i: {"type": "forbidden"} for i in a["destroy"]}
    return out


def cannot(_a):
    raise Err("cannotCalculateChanges", "No change journal")


def m_submission_query(_a):
    return {"accountId": ACCOUNT, "queryState": "x", "canCalculateChanges": False, "position": 0, "ids": []}


METHODS = {
    "Core/echo": lambda a: a, "Mailbox/get": m_mailbox_get, "Mailbox/set": m_mailbox_set, "Mailbox/changes": cannot,
    "Email/query": m_email_query, "Email/get": m_email_get, "Email/set": m_email_set, "Email/import": m_email_import, "Email/changes": m_email_changes,
    "Email/queryChanges": cannot, "Thread/get": m_thread_get, "Thread/changes": cannot, "Identity/get": m_identity_get,
    "EmailSubmission/set": m_submission_set, "EmailSubmission/query": m_submission_query,
    "EmailSubmission/get": lambda a: {"accountId": ACCOUNT, "state": "x", "list": [], "notFound": a.get("ids") or []},
    "VacationResponse/get": lambda a: {"accountId": ACCOUNT, "state": "v", "list": [], "notFound": ["singleton"]},
}


def resolve_refs(args, previous):
    out = dict(args)
    for key in list(args):
        if key.startswith("#"):
            ref = args[key]
            name, resp = previous[ref["resultOf"]]
            vals = [resp]
            for part in [p for p in ref["path"].split("/") if p]:
                nxt = []
                for v in vals:
                    if part == "*":
                        nxt.extend(v if isinstance(v, list) else [])
                    elif isinstance(v, list):
                        nxt.append(v[int(part)])
                    else:
                        nxt.append(v[part])
                vals = nxt
            out[key[1:]] = vals if ("*" in ref["path"]) else vals[0]
            del out[key]
    return out


READONLY_PROBES = []    # functions that return a reason (str) while the mailbox or calendar can only be read


def read_only():
    """Why the bridge only reads right now (signed out of Microsoft, or the mail server
    cannot be reached), or None."""
    for probe in READONLY_PROBES:
        try:
            reason = probe()
        except Exception:
            continue
        if reason:
            return reason
    if MIRROR is not None and MIRROR.upstream_failed():
        return "unreachable"
    return None


WRITE_METHODS = ("Email/set", "Email/import", "EmailSubmission/set", "Mailbox/set")
READONLY_TEXT = "The mailbox is read-only while the Microsoft sign-in is lapsed or the mail server cannot be reached"


def session_state():
    """Changes when the bridge flips between read-write and read-only, so a client that
    watches it fetches the session again."""
    return "s1" if not read_only() else "s1-readonly"


def handle(payload):
    responses, previous = [], {}
    for name, args, cid in payload.get("methodCalls", []):
        try:
            fn = METHODS.get(name)
            if fn is None:
                log("UNKNOWN METHOD", name)
                raise Err("unknownMethod", name)
            args = resolve_refs(args, previous)
            if name in WRITE_METHODS and read_only():
                raise Err("accountReadOnly", READONLY_TEXT)
            log("call", name, json.dumps({k: (v if k != "ids" else "%d ids" % len(v or [])) for k, v in args.items()})[:1200])
            resp = fn(args)
        except Err as exc:
            name, resp = "error", {"type": exc.kind, "description": exc.description}
        except Exception as exc:
            log("ERROR", name, repr(exc))
            name, resp = "error", {"type": "serverFail", "description": str(exc)[:200]}
        previous[cid] = (name, resp)
        responses.append([name, resp, cid])
    return {"methodResponses": responses, "sessionState": session_state()}


def session(origin):
    ident = (folders().get("identities") or [{}])[0]
    return {
        "capabilities": {
            CORE: {"maxSizeUpload": 26214400, "maxConcurrentUpload": 4, "maxSizeRequest": 10485760, "maxConcurrentRequests": 8,
                   "maxCallsInRequest": 32, "maxObjectsInGet": 200, "maxObjectsInSet": 200, "collationAlgorithms": ["i;ascii-casemap"]},
            MAIL: {}, SUBMISSION: {},
        },
        "accounts": {ACCOUNT: {"name": ident.get("email", "Mail"), "isPersonal": True, "isReadOnly": False,
                               "accountCapabilities": {
                                   MAIL: {"maxMailboxesPerEmail": 1, "maxMailboxDepth": None, "maxSizeMailboxName": 255,
                                          "maxSizeAttachmentsPerEmail": 26214400, "emailQuerySortOptions": ["receivedAt"],
                                          "mayCreateTopLevelMailbox": False},
                                   SUBMISSION: {"maxDelayedSend": 0, "submissionExtensions": {}}}}},
        "primaryAccounts": {CORE: ACCOUNT, MAIL: ACCOUNT, SUBMISSION: ACCOUNT},
        "username": ident.get("email", ACCOUNT), "state": session_state(),
        "apiUrl": origin + "/jmap/api", "downloadUrl": origin + "/jmap/download/{accountId}/{blobId}/{name}?accept={type}",
        "uploadUrl": origin + "/jmap/upload/{accountId}", "eventSourceUrl": origin + "/jmap/events?types={types}&closeafter={closeafter}&ping={ping}",
    }


def synth_message(eid):
    d = detail(eid)
    msg = EmailMessage()
    def hdr(name, addrs):
        if addrs:
            msg[name] = ", ".join('"%s" <%s>' % (x.get("name") or "", x["email"]) for x in addrs)
    hdr("From", d.get("from")); hdr("To", d.get("to")); hdr("Cc", d.get("cc"))
    msg["Subject"] = d.get("subject") or ""
    msg["Date"] = d.get("date") or ""
    if d.get("messageId"):
        msg["Message-ID"] = "<%s>" % d["messageId"].strip("<>")
    msg.set_content(d.get("text") or "")
    doc = HEAD_STRIP.sub("", d.get("document") or "", count=1)
    if d.get("document") and ('class="%s"' % TEXT_CLASS) not in d["document"]:
        msg.add_alternative(doc, subtype="html")
    return msg.as_bytes()


# --- The functions flectar.py calls (in a worker thread) ----------------------

CONFIGURED = {"done": False}
CONFIG_LOCK = threading.Lock()


def _load(path, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return default


def set_host(tag, mail_csrf, calendar_csrf):
    """What the host calls itself: tag (the host's stem: JMAP account id, "<tag>account://" for the
    synthetic shared-account mailboxes and "<tag>-text" for its plain-text wrapper class, so ids a
    client or the mirror saved earlier stay valid), and the X-Requested-With values its mail and
    calendar routes want."""
    global ACCOUNT, ACCOUNT_SCHEME, MAIL_CSRF, TEXT_CLASS
    ACCOUNT = tag
    ACCOUNT_SCHEME = tag + "account://"
    MAIL_CSRF = mail_csrf
    TEXT_CLASS = tag + "-text"
    caldav.set_csrf(calendar_csrf)


def configure(backend, state_dir, headers=None):
    """Points the bridge at the console (loopback base URL), the directory for
    its saved state and the extra headers of every backend call; loads that
    state and starts the draft worker once. Safe to call again."""
    global BACKEND, HEADERS, STATE_DIR, DRAFT_FILE, PREVIEW_FILE, SNAP_FILE, REAL_FILE
    with CONFIG_LOCK:
        BACKEND = backend.rstrip("/")
        HEADERS = dict(headers or {})
        STATE_DIR = Path(state_dir)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        DRAFT_FILE = str(STATE_DIR / "drafts.json")
        PREVIEW_FILE = str(STATE_DIR / "previews.json")
        SNAP_FILE = str(STATE_DIR / "snapshot.json")
        REAL_FILE = str(STATE_DIR / "real_drafts.json")
        caldav.configure(BACKEND, HEADERS)
        PREVIEWS.clear()
        PREVIEWS.update(_load(PREVIEW_FILE, {}))
        REAL.clear()
        REAL.update(_load(REAL_FILE, {}))
        saved = _load(SNAP_FILE, None)
        if isinstance(saved, dict):
            SNAP.update(saved)
        load_drafts()
        if not CONFIGURED["done"]:
            CONFIGURED["done"] = True
            threading.Thread(target=draft_worker, daemon=True).start()


class ReadOnly(Exception):
    """The mailbox only reads right now (see read_only())."""


def upload(body, content_type="application/octet-stream"):
    """POST /jmap/upload/<account>: keeps the bytes, answers the blob record."""
    if read_only():
        raise ReadOnly(READONLY_TEXT)
    blob = "b" + hashlib.sha1(body).hexdigest()[:24]
    BLOBS[blob] = body
    return {"accountId": ACCOUNT, "blobId": blob, "type": content_type or "application/octet-stream", "size": len(body)}


def download(path):
    """GET /jmap/download/<account>/<blob>/<name>: (status, bytes, content type)."""
    _, _, _, acct, blob, *rest = path.split("/")
    blob = urllib.parse.unquote(blob)
    if blob.startswith("a"):
        eid, part = blob[1:].rsplit(".", 1)
        folder, msgid = split_email_id(eid)
        stored = MIRROR.attachment(folder, msgid, int(part)) if MIRROR is not None and part.isdigit() else None
        if stored is not None:
            return 200, stored[1], stored[0]
        raw = MIRROR.read_file(folder, msgid) if MIRROR is not None and part.isdigit() else None
        if raw is not None:
            import flectar_files
            got = flectar_files.attachment_bytes(raw, int(part))
            if got is not None:
                return 200, got[2], "application/octet-stream"     # as the host answers a download
        h, data = backend("GET", "/api/mail/attachment?folder=%s&id=%s&part=%s&download=1" % (
            urllib.parse.quote(folder, safe=""), urllib.parse.quote(msgid, safe=""), part))
        ctype = h.get("Content-Type", "application/octet-stream")
        if MIRROR is not None and part.isdigit():
            try:
                MIRROR.put_attachment(folder, msgid, int(part), ctype, data)
            except Exception as exc:
                log("keep attachment", eid[:20], repr(exc)[:100])
        return 200, data, ctype
    if blob in BLOBS:
        return 200, BLOBS[blob], "message/rfc822"
    if blob in IMPORTS:
        return 200, IMPORTS[blob]["msg"].as_bytes(), "message/rfc822"
    return 200, synth_message(blob), "message/rfc822"


def add_listener():
    with PUSH_COND:
        PUSH["listeners"] += 1
    if MIRROR is not None and MIRROR.waker:
        MIRROR.waker()      # a client is here: leave the slow idle rhythm now


def remove_listener():
    with PUSH_COND:
        PUSH["listeners"] -= 1


def state_change():
    """The StateChange object the event stream sends when folder counts change."""
    return {"@type": "StateChange", "changed": {ACCOUNT: {"Email": "changed", "Mailbox": mailboxes_state()}}}


SESSION_PATHS = ("/.well-known/jmap", "/jmap", "/jmap/", "/jmap/session")
