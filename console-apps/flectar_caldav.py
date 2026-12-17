"""CalDAV face over a console's calendar API (/api/calendar/*).

Flectar's own CalDAV client talks to this; the console's calendar service (Graph
behind the Thunderbird/Outlook login) stays the source of truth. Served under
/jmap/caldav/ next to the JMAP routes. configure() sets the console's loopback URL and the headers of every call.

  /jmap/caldav/                 server root (principal discovery)
  /jmap/caldav/principal/       principal -> calendar-home-set
  /jmap/caldav/home/            collection list (one per console calendar)
  /jmap/caldav/home/<cal>/      a calendar; events at <cal>/<eventfile>.ics
"""
import base64
import datetime as dt
import hashlib
import json
import re
import time
import urllib.parse
import urllib.request
import urllib.error
from xml.sax.saxutils import escape

BASE = "/jmap/caldav"
CONSOLE = ""     # base URL of the console on loopback, set by configure()
CALENDAR_CSRF = "console-calendar"   # the X-Requested-With value the host's calendar routes want; set_csrf()
CSRF = {"X-Requested-With": CALENDAR_CSRF, "Content-Type": "application/json"}


def set_csrf(value):
    global CALENDAR_CSRF
    CALENDAR_CSRF = value


def configure(console, headers=None):
    global CONSOLE, CSRF
    CONSOLE = console.rstrip("/")
    CSRF = {**(headers or {}), "X-Requested-With": CALENDAR_CSRF, "Content-Type": "application/json"}
    _cache.update(at=0, events=[])
    _cals.update(at=0, list=[])

_cache = {"at": 0, "events": []}
_cals = {"at": 0, "list": []}
STATE = {"signed_out": False, "error_at": 0.0}   # what the calendar service last said about the Microsoft sign-in
SIGNED_OUT_TRUST = 300      # seconds an error that said "signed out" counts without being heard again
READONLY = []                   # functions that return a reason (str) while writes must be refused


def signed_out():
    """The status read said so, or a call was refused as signed out in the last few minutes."""
    return STATE["signed_out"] or time.time() - STATE["error_at"] < SIGNED_OUT_TRUST


def read_only():
    for probe in READONLY:
        reason = probe()
        if reason:
            return reason
    return None


def need_privileges():
    return 403, b'<?xml version="1.0" encoding="utf-8"?><d:error xmlns:d="DAV:"><d:need-privileges/></d:error>', "application/xml; charset=utf-8", {}


def _call(method, path, body=None, timeout=90):
    req = urllib.request.Request(CONSOLE + path, method=method, headers=CSRF,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode(errors="replace")
        try:
            if json.loads(text).get("signedOut"):
                STATE["error_at"] = time.time()
        except (ValueError, AttributeError):
            pass
        raise RuntimeError("%s %s -> %s %s" % (method, path, exc.code, text[:200]))


MIRROR = None               # the flectar_mirror.Mirror that holds the calendar copy; None reads the console every time
WROTE_UNTIL = [0.0]         # after a write the console is read for a while (the copy catches up with the next sync)
WRITE_BYPASS = 0       # the write went into the mirror's copy itself (write-through); raise to read the console for a while instead


def set_mirror(m):
    global MIRROR
    MIRROR = m


def _mirrored():
    m = MIRROR
    return m if m is not None and m.calendar_synced() else None


def wrote():
    """A write went through: read the console directly for a while and have the copy synced."""
    _cache["at"] = 0
    WROTE_UNTIL[0] = time.time() + WRITE_BYPASS
    if MIRROR is not None:
        MIRROR.calendar_dirty()


def calendars(force=False):
    """The calendars: from the mirror's copy once it has one (the console is read by its sync), else live."""
    m = _mirrored()
    if m is not None and not force and time.time() >= WROTE_UNTIL[0]:
        return m.calendar_list()
    try:
        return live_calendars(force)
    except Exception:
        if m is not None:
            return m.calendar_list()    # the console cannot be reached: what was last copied
        raise


def events(force=False):
    m = _mirrored()
    if m is not None and not force and time.time() >= WROTE_UNTIL[0]:
        return m.calendar_events()
    try:
        return live_events(force)
    except Exception:
        if m is not None:
            return m.calendar_events()
        raise


def live_events_between(start, end):
    """The console's events between two ISO times (at most a year apart): what the mirror's sync reads."""
    return _call("GET", "/api/calendar/events?start=%s&end=%s" % (start, end)).get("events", [])


def live_calendars(force=False):
    if not force and _cals["list"] and time.time() - _cals["at"] < 60:
        return _cals["list"]
    st = _call("GET", "/api/calendar/status")
    STATE["signed_out"] = bool(st.get("signedOut")) or st.get("state") == "signed-out"
    _cals.update(at=time.time(), list=st.get("calendars") or [])
    return _cals["list"]


def live_events(force=False):
    if not force and _cache["events"] and time.time() - _cache["at"] < 20:
        return _cache["events"]
    now = dt.datetime.now(dt.timezone.utc)
    out = {}
    # the console caps a request at 366 days: two windows cover -1y .. +1y
    try:
        for lo, hi in ((-365, 0), (0, 365)):
            s = (now + dt.timedelta(days=lo)).strftime("%Y-%m-%dT%H:%M:%SZ")
            e = (now + dt.timedelta(days=hi)).strftime("%Y-%m-%dT%H:%M:%SZ")
            for ev in _call("GET", "/api/calendar/events?start=%s&end=%s" % (s, e)).get("events", []):
                out[(ev.get("calendarId"), ev["key"])] = ev
    except Exception:
        if not _cache["events"]:
            raise
        return _cache["events"]     # the last copy read, while the calendar cannot be reached (it is not kept across a restart)
    _cache.update(at=time.time(), events=list(out.values()))
    return _cache["events"]


def _b64(s):
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


def cal_slug(cal_id):
    return _b64(cal_id)


def event_href(cal_id, key):
    return "%s/home/%s/e%s.ics" % (BASE, cal_slug(cal_id), _b64(key))


def etag_of(ev):
    return '"%s"' % hashlib.sha1(json.dumps(ev, sort_keys=True).encode()).hexdigest()[:20]


def ics_text(s):
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n")


def _utc(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def to_ics(ev):
    d = lambda s: s.replace("-", "")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//malrunar//console calendar//EN", "BEGIN:VEVENT",
             "UID:" + ev["key"], "DTSTAMP:" + _utc(ev.get("lastModifiedMs") or ev["start"])]
    if ev.get("isAllDay") and ev.get("allDayStart"):
        lines.append("DTSTART;VALUE=DATE:" + d(ev["allDayStart"]))
        lines.append("DTEND;VALUE=DATE:" + d(ev["allDayEnd"] or ev["allDayStart"]))
    else:
        lines.append("DTSTART:" + _utc(ev["start"]))
        lines.append("DTEND:" + _utc(ev["end"]))
    lines.append("SUMMARY:" + ics_text(ev.get("subject") or "(no title)"))
    if ev.get("location"):
        lines.append("LOCATION:" + ics_text(ev["location"]))
    if ev.get("bodyPreview"):
        lines.append("DESCRIPTION:" + ics_text(ev["bodyPreview"]))
    org = ev.get("organizer") or {}
    if org.get("address"):
        lines.append("ORGANIZER;CN=%s:mailto:%s" % (ics_text(org.get("name") or org["address"]).replace(":", " "), org["address"]))
    for a in ev.get("attendees") or []:
        addr = (a.get("address") or a.get("emailAddress", {}).get("address") or "")
        if addr:
            name = (a.get("name") or addr).replace(":", " ").replace(";", " ").replace(",", " ")
            lines.append("ATTENDEE;CN=%s;PARTSTAT=NEEDS-ACTION:mailto:%s" % (name, addr))
    if ev.get("cancelled"):
        lines.append("STATUS:CANCELLED")
    lines.append("TRANSP:" + ("TRANSPARENT" if ev.get("showAs") == "free" else "OPAQUE"))
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


def _unfold(text):
    return re.sub(r"\r?\n[ \t]", "", text)


def _unescape(v):
    return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) in "nN" else m.group(1), v)


def parse_ics(text):
    """Minimal VEVENT reader for what Flectar writes."""
    text = _unfold(text)
    m = re.search(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S)
    body = m.group(1) if m else ""
    props = {}
    for line in body.splitlines():
        if ":" not in line:
            continue
        head, value = line.split(":", 1)
        name, *params = head.split(";")
        props.setdefault(name.upper(), []).append((params, value))

    def first(n):
        return props.get(n, [([], None)])[0]

    out = {}
    params, v = first("SUMMARY")
    out["subject"] = _unescape(v or "").strip() or "(no title)"
    for n, key in (("DTSTART", "start"), ("DTEND", "end")):
        params, v = first(n)
        if v is None:
            continue
        if "VALUE=DATE" in [p.upper() for p in params] or re.fullmatch(r"\d{8}", v):
            out["isAllDay"] = True
            out[key] = "%s-%s-%s" % (v[0:4], v[4:6], v[6:8])
        elif v.endswith("Z"):
            out[key] = dt.datetime.strptime(v, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc).isoformat().replace("+00:00", "Z")
        else:
            tz = None
            for p in params:
                if p.upper().startswith("TZID="):
                    tz = p[5:]
            naive = dt.datetime.strptime(v, "%Y%m%dT%H%M%S")
            try:
                import zoneinfo
                aware = naive.replace(tzinfo=zoneinfo.ZoneInfo(tz or "Europe/Copenhagen"))
            except Exception:
                aware = naive.replace(tzinfo=dt.timezone.utc)
            out[key] = aware.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    if out.get("isAllDay") and "end" not in out and "start" in out:
        d = dt.date.fromisoformat(out["start"]) + dt.timedelta(days=1)
        out["end"] = d.isoformat()
    params, v = first("LOCATION")
    out["location"] = _unescape(v or "")
    params, v = first("DESCRIPTION")
    out["body"] = _unescape(v or "")
    att = []
    for params, v in props.get("ATTENDEE", []):
        if v.lower().startswith("mailto:"):
            att.append(v[7:])
    out["attendees"] = att
    return out


# --- WebDAV responses ---------------------------------------------------------

NS = ('xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" '
      'xmlns:cs="http://calendarserver.org/ns/" xmlns:a="http://apple.com/ns/ical/"')


def _resp(href, props_ok, status="HTTP/1.1 200 OK"):
    return "<d:response><d:href>%s</d:href><d:propstat><d:prop>%s</d:prop><d:status>%s</d:status></d:propstat></d:response>" % (
        escape(href), props_ok, status)


def _multistatus(responses, extra=""):
    return ('<?xml version="1.0" encoding="utf-8"?><d:multistatus %s>%s%s</d:multistatus>' % (NS, "".join(responses), extra)).encode()


def _ctag():
    h = hashlib.sha1()
    for ev in sorted(events(), key=lambda e: (e.get("calendarId") or "", e["key"])):
        h.update(etag_of(ev).encode())
    return h.hexdigest()[:20]


def _cal_ctag(cal_id):
    h = hashlib.sha1()
    for ev in sorted((e for e in events() if (e.get("calendarId") or "default") == cal_id), key=lambda e: e["key"]):
        h.update(etag_of(ev).encode())
    return h.hexdigest()[:20]


def _cal_props(cal):
    privs = "<d:privilege><d:read/></d:privilege>"
    if cal.get("writable"):
        privs += "<d:privilege><d:write/></d:privilege><d:privilege><d:write-content/></d:privilege><d:privilege><d:bind/></d:privilege><d:privilege><d:unbind/></d:privilege>"
    return ("<d:resourcetype><d:collection/><c:calendar/></d:resourcetype><d:displayname>%s</d:displayname>"
            "<c:supported-calendar-component-set><c:comp name=\"VEVENT\"/></c:supported-calendar-component-set>"
            "<cs:getctag>%s</cs:getctag><d:current-user-privilege-set>%s</d:current-user-privilege-set>") % (
        escape(cal.get("name") or "Calendar"), _cal_ctag(cal["id"]), privs)


def _find_cal(slug):
    cal_id = _unb64(slug)
    for c in calendars():
        if c["id"] == cal_id:
            return c
    return None


def _event_by_href(path):
    m = re.fullmatch(re.escape(BASE) + r"/home/([^/]+)/e([^/]+)\.ics", path)
    if not m:
        return None, None, None
    cal = _find_cal(m.group(1))
    key = _unb64(m.group(2))
    for ev in events():
        if ev["key"] == key:
            return cal, key, ev
    return cal, key, None


def handle(method, path, headers, body):
    """Returns (status, body_bytes, content_type, extra_headers)."""
    path = urllib.parse.unquote(path)
    xml = lambda code, data, extra=None: (code, data, "application/xml; charset=utf-8", extra or {})
    depth = headers.get("Depth", "0")
    if method == "OPTIONS":
        return 200, b"", "text/plain", {"DAV": "1, calendar-access", "Allow": "OPTIONS, PROPFIND, REPORT, GET, PUT, DELETE"}
    root = BASE + "/"
    if method == "PROPFIND":
        if path in (BASE, root):
            return xml(207, _multistatus([_resp(root, "<d:resourcetype><d:collection/></d:resourcetype><d:current-user-principal><d:href>%s/principal/</d:href></d:current-user-principal>" % BASE)]))
        if path.rstrip("/") == BASE + "/principal":
            return xml(207, _multistatus([_resp(BASE + "/principal/",
                "<d:resourcetype><d:principal/></d:resourcetype><d:current-user-principal><d:href>%s/principal/</d:href></d:current-user-principal><c:calendar-home-set><d:href>%s/home/</d:href></c:calendar-home-set>" % (BASE, BASE))]))
        if path.rstrip("/") == BASE + "/home":
            r = [_resp(BASE + "/home/", "<d:resourcetype><d:collection/></d:resourcetype>")]
            if depth != "0":
                for c in calendars():
                    r.append(_resp("%s/home/%s/" % (BASE, cal_slug(c["id"])), _cal_props(c)))
            return xml(207, _multistatus(r))
        m = re.fullmatch(re.escape(BASE) + r"/home/([^/]+)/?", path)
        if m:
            cal = _find_cal(m.group(1))
            if not cal:
                return 404, b"", "text/plain", {}
            r = [_resp("%s/home/%s/" % (BASE, m.group(1)), _cal_props(cal))]
            if depth == "1":
                for ev in events():
                    if (ev.get("calendarId") or "default") == cal["id"]:
                        r.append(_resp(event_href(cal["id"], ev["key"]), "<d:getetag>%s</d:getetag>" % etag_of(ev)))
            return xml(207, _multistatus(r))
        cal, key, ev = _event_by_href(path)
        if ev:
            return xml(207, _multistatus([_resp(path, "<d:getetag>%s</d:getetag><d:resourcetype/>" % etag_of(ev))]))
        return 404, b"", "text/plain", {}

    if method == "REPORT":
        m = re.fullmatch(re.escape(BASE) + r"/home/([^/]+)/?", path)
        cal = _find_cal(m.group(1)) if m else None
        if not cal:
            return 404, b"", "text/plain", {}
        text = body.decode(errors="replace")
        if "sync-collection" in text:
            return 403, b'<?xml version="1.0"?><d:error xmlns:d="DAV:"><d:valid-sync-token/></d:error>', "application/xml", {}
        evs = [e for e in events() if (e.get("calendarId") or "default") == cal["id"]]
        if "calendar-multiget" in text:
            want = {urllib.parse.unquote(h) for h in re.findall(r"<(?:\w+:)?href>(.*?)</(?:\w+:)?href>", text)}
            evs = [e for e in evs if event_href(cal["id"], e["key"]) in want]
        r = [_resp(event_href(cal["id"], e["key"]),
                   "<d:getetag>%s</d:getetag><c:calendar-data>%s</c:calendar-data>" % (etag_of(e), escape(to_ics(e)))) for e in evs]
        return xml(207, _multistatus(r))

    if method == "GET":
        cal, key, ev = _event_by_href(path)
        if not ev:
            return 404, b"", "text/plain", {}
        return 200, to_ics(ev).encode(), "text/calendar; charset=utf-8", {"ETag": etag_of(ev)}

    if method in ("PUT", "DELETE") and read_only():
        return need_privileges()

    if method == "PUT":
        m = re.fullmatch(re.escape(BASE) + r"/home/([^/]+)/(?:e([^/]+)|[^/]+)\.ics", path)
        cal = _find_cal(m.group(1)) if m else None
        if not cal or not cal.get("writable"):
            return 403, b"read-only calendar", "text/plain", {}
        fields = parse_ics(body.decode(errors="replace"))
        _, key, ev = _event_by_href(path)
        payload = dict(fields)
        if ev:
            # keep the original rich body unless the user actually edited the description
            if payload.get("body") == (ev.get("bodyPreview") or ""):
                payload.pop("body", None)
            res = _call("POST", "/api/calendar/events/%s/update" % urllib.parse.quote(ev["key"], safe=""), payload)
        else:
            payload["calendarId"] = cal["id"]
            res = _call("POST", "/api/calendar/events", payload)
        wrote()
        new = res.get("event") or {}
        if MIRROR is not None and new:
            MIRROR.put_event(new)       # write-through: the copy has it before the request answers
        loc = event_href(cal["id"], new.get("key") or key or "")
        return 204 if ev else 201, b"", "text/plain", {"ETag": etag_of(new) if new else '"x"', "Location": loc}

    if method == "DELETE":
        cal, key, ev = _event_by_href(path)
        if not ev:
            return 404, b"", "text/plain", {}
        if not cal or not cal.get("writable"):
            return 403, b"read-only calendar", "text/plain", {}
        _call("POST", "/api/calendar/events/%s/delete" % urllib.parse.quote(ev["key"], safe=""), {})
        if MIRROR is not None:
            MIRROR.delete_event(ev.get("calendarId"), ev["key"])
        wrote()
        return 204, b"", "text/plain", {}

    return 405, b"", "text/plain", {}
