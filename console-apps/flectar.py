"""Flectar Mail inside the console.

Flectar Mail is an alternative mail and calendar UI: a WebAssembly app served
at /flectar/ (shown in an iframe by the console) that speaks JMAP at /jmap/*
and CalDAV at /jmap/caldav/*. Those two protocols are answered by the bridge
modules flectar_jmap.py and flectar_caldav.py, which turn them into calls to
the console's own /api/mail/* and /api/calendar/* routes over loopback, as the
owner.

Reads come from a SQLite mirror (flectar_mirror.py) that a task started with the
app keeps current by calling the mail client directly; the setting FLECTAR_MIRROR=0
turns that off and gives the old live reads. While the sign-in is lapsed or the
mail server cannot be reached the bridge is read-only (GET /api/flectar/status
says so, and so does the "flectar" key of the page config).

Settings (see console_apps_host.py): MALRUNAR_CONSOLE_APPS_FLECTAR=1 enables it (and
the mail routes must exist: the host registers this only next to mail), _DIR names
the folder with the bundle (index.html, flectar_browser.js, flectar_browser_bg.wasm,
source.tar.gz; default STATE/flectar-bundle), _MIRROR=0 turns the mirror off and
_PWA_ORIGIN names the canonical origin when the host's pwa service does not hold one.

Also here: the per-user setting that says which UI the console shows for mail
and for calendar ("console", "flectar" or "both"), kept in flectar-ui.json in
the user's state directory.

The page-config object page_config() returns carries, besides the setting and
"available", the installed bundle's "bundle" ({"version"} or None) and "status"
({"readOnly", "reason"}); a front end that does not know them ignores them.
"""
import asyncio
import json
import os
import threading
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

import bundle_serve
import flectar_caldav
import flectar_jmap
import flectar_mirror
import console_apps_host as host
import mail
import users

CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = host.app_csrf("flectar")
UI_CHOICES = ("console", "flectar", "both")
SETTINGS_FILE = "flectar-ui.json"
BUNDLE_FILES = {
    "index.html": "text/html; charset=utf-8",
    "flectar_browser.js": "text/javascript",
    "flectar_browser_bg.wasm": "application/wasm",
    "source.tar.gz": "application/gzip",
}
# The Flectar client cannot send the console's X-Requested-With headers, so
# these paths are protected by the owner check plus the same-origin rules below.
GUARDED = ("/flectar", "/jmap", "/.well-known/jmap", "/api/flectar/")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
DAV_METHODS = ("PROPFIND", "REPORT", "PUT", "DELETE", "OPTIONS", "GET")
CONFIG = web.AppKey("flectar_config", dict)
MIRROR = web.AppKey("flectar_mirror", object)


def enabled():
    return host.flag("FLECTAR")


def bundle_dir(state_dir):
    return Path(host.setting("FLECTAR_DIR") or Path(state_dir) / "flectar-bundle")


def _origin(request):
    """The origin the browser must be on. The host's pwa service holds the
    console's canonical origin for its own same-origin checks, so reuse it; with
    none, the PWA_ORIGIN setting; with that unset too, the scheme and host this
    request arrived on (the scheme from X-Forwarded-Proto when a TLS proxy sets it)."""
    return host.canonical_origin(request)


def _forbidden(text):
    return web.json_response({"error": text}, status=403)


@web.middleware
async def flectar_guard(request, handler):
    path = request.path
    if not any(path.startswith(prefix) for prefix in GUARDED):
        return await handler(request)
    if users.request_user(request) != users.DEFAULT_USER:
        return _forbidden("Flectar Mail belongs to another user")
    if request.method not in SAFE_METHODS:
        site = request.headers.get("Sec-Fetch-Site")
        if site is not None and site != "same-origin":
            return _forbidden("Same-origin request required")
        origin = request.headers.get("Origin")
        if origin is not None and origin.rstrip("/") != _origin(request):
            return _forbidden("Same-origin request required")
        if path.startswith("/api/flectar/") and request.headers.get(CSRF_HEADER) != CSRF_VALUE:
            return _forbidden("Missing Flectar request header")
    return await handler(request)


# --- the setting --------------------------------------------------------------

def _settings_path(app, user):
    return users.user_dir(app[CONFIG]["state_dir"], user) / SETTINGS_FILE


def read_settings(app, user):
    out = {"mail": "console", "calendar": "console"}
    try:
        saved = json.loads(_settings_path(app, user).read_text())
    except (OSError, ValueError):
        return out
    if isinstance(saved, dict):
        for key in out:
            if saved.get(key) in UI_CHOICES:
                out[key] = saved[key]
    return out


def write_settings(app, user, settings):
    path = _settings_path(app, user)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(settings))
    os.replace(tmp, path)


def available(app):
    return (bundle_dir(app[CONFIG]["state_dir"]) / "index.html").is_file()


def _settings_body(app, user):
    return {**read_settings(app, user), "available": available(app)}


def page_config(request):
    """The "flectar" key of the page config for the requesting user: the setting and
    "available" (what the host's front end reads), plus "bundle" (the installed bundle's
    version, its assets are at /flectar/v/<version>/) and "status" (read-only or not)."""
    app, user = request.app, users.request_user(request)
    if user != users.DEFAULT_USER:
        return {"available": False, "mail": "console", "calendar": "console"}
    return {**_settings_body(app, user), "bundle": bundle_info(request), "status": status_config(request)}


def _mail_probe():
    return "signed-out" if mail.signed_out() else None


def _calendar_probe():
    return "calendar-signed-out" if flectar_caldav.signed_out() else None


def status_body():
    """Whether Flectar can only read right now, and why: the Microsoft sign-in lapsed
    (mail or calendar) or the mail server cannot be reached. The saved copy is what it reads."""
    reason = flectar_jmap.read_only()
    mirror = flectar_jmap.MIRROR
    return {"readOnly": bool(reason), "reason": reason, "since": mail.signed_out(),
            "mirror": mirror.status() if mirror is not None else None}


def status_config(request):
    """The small "status" part of the page config (owner only)."""
    if users.request_user(request) != users.DEFAULT_USER:
        return {"readOnly": False, "reason": None}
    body = status_body()
    return {"readOnly": body["readOnly"], "reason": body["reason"]}


async def get_status(request):
    return web.json_response({**status_body(), "bundle": bundle_info(request)}, headers={"Cache-Control": "no-store"})


async def get_settings(request):
    return web.json_response(_settings_body(request.app, users.request_user(request)), headers={"Cache-Control": "no-store"})


async def put_settings(request):
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not any(key in body for key in ("mail", "calendar")):
        return web.json_response({"error": "Send mail and/or calendar"}, status=400)
    user = users.request_user(request)
    settings = read_settings(request.app, user)
    for key in ("mail", "calendar"):
        if key in body:
            if body[key] not in UI_CHOICES:
                return web.json_response({"error": f"{key} must be one of {', '.join(UI_CHOICES)}"}, status=400)
            settings[key] = body[key]
    write_settings(request.app, user, settings)
    return web.json_response(_settings_body(request.app, user), headers={"Cache-Control": "no-store"})


# --- the bundle ---------------------------------------------------------------

async def flectar_redirect(request):
    raise web.HTTPFound("/flectar/")


async def bundle_file(request):
    # The unversioned URL: index.html with its references versioned (no-cache,
    # validators), any other file revalidated; see bundle_serve.
    return bundle_serve.serve(request, bundle_dir(request.app[CONFIG]["state_dir"]), request.match_info.get("name") or "index.html",
                              BUNDLE_FILES, "/flectar")


async def versioned_bundle_file(request):
    return bundle_serve.serve_versioned(request, bundle_dir(request.app[CONFIG]["state_dir"]), request.match_info["version"],
                                        request.match_info["name"], BUNDLE_FILES)


def bundle_info(request):
    """The bundle's version for the page config (None when it is not installed
    or the user may not see it)."""
    if users.request_user(request) != users.DEFAULT_USER:
        return None
    version = bundle_serve.bundle_version(bundle_dir(request.app[CONFIG]["state_dir"]), BUNDLE_FILES)
    return {"version": version} if version else None


# --- JMAP and CalDAV ----------------------------------------------------------

_configure_lock = threading.Lock()


def _ensure_configured(app):
    """Starts the bridge on first use (in a worker thread), not at import. With the
    mirror on, app start is first use (start_mirror); with it off (or no mail), an app
    that never gets a /jmap request starts nothing."""
    cfg = app[CONFIG]
    with _configure_lock:
        if cfg.get("configured"):
            return
        flectar_jmap.configure(cfg["backend"], cfg["bridge_dir"], cfg["headers"])
        cfg["configured"] = True


def _run(app, fn, *args):
    def call():
        _ensure_configured(app)
        return fn(*args)
    return asyncio.to_thread(call)


def _json(data, status=200):
    return web.Response(status=status, body=json.dumps(data).encode(), content_type="application/json",
                        headers={"Cache-Control": "no-store"})


async def _events(request):
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store"})
    await response.prepare(request)
    await _run(request.app, flectar_jmap.add_listener)
    try:
        while True:
            if await _run(request.app, flectar_jmap.wait_for_change, 25):
                data = await _run(request.app, flectar_jmap.state_change)
                await response.write(b"event: state\ndata: " + json.dumps(data).encode() + b"\n\n")
                break   # closeafter=state: the client opens a new stream after its sync
            await response.write(b"event: ping\ndata: {}\n\n")
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        flectar_jmap.remove_listener()
    try:
        await response.write_eof()
    except ConnectionResetError:
        pass
    return response


async def _dav(request, path, method=None):
    method = method or request.method
    body = await request.read()
    if not path.startswith("/jmap/caldav"):
        return _json({"error": "not found"}, 404)
    try:
        code, data, ctype, extra = await _run(request.app, flectar_caldav.handle, method, path, request.headers, body)
    except (BrokenPipeError, ConnectionResetError):
        raise
    except Exception as exc:
        flectar_jmap.log("DAV", method, path, repr(exc))
        return web.Response(status=502, text=str(exc))
    flectar_jmap.log("DAV", method, path[-60:], code, len(body), "bytes in")
    return web.Response(status=code, body=data, headers={"Content-Type": ctype, "Cache-Control": "no-store", **extra})


async def jmap(request):
    # The raw path, as the bridge saw it: percent-escapes are still in place.
    path = urlsplit(request.raw_path).path
    app, method = request.app, request.method
    if path.startswith("/jmap/caldav"):
        # The browser build sends every calendar request as a POST that names
        # the method it stands for: the proxy in front of the console knows
        # neither REPORT nor what to do with a login header on PROPFIND.
        if method == "POST" and request.headers.get("X-Flectar-Method", "").upper() in DAV_METHODS:
            return await _dav(request, path, request.headers["X-Flectar-Method"].upper())
        if method in DAV_METHODS:
            return await _dav(request, path)
        return _json({"error": "not found"}, 404)
    if method == "OPTIONS":
        return _json({"error": "not found"}, 404)
    try:
        if method == "GET":
            if path in flectar_jmap.SESSION_PATHS:
                return _json(await _run(app, flectar_jmap.session, _origin(request)))
            if path.startswith("/jmap/download/"):
                code, data, ctype = await _run(app, flectar_jmap.download, path)
                return web.Response(status=code, body=data, headers={"Content-Type": ctype, "Cache-Control": "no-store"})
            if path.startswith("/jmap/events"):
                return await _events(request)
        elif method == "POST":
            if path == "/jmap/api":
                payload = json.loads(await request.read())
                return _json(await _run(app, flectar_jmap.handle, payload))
            if path.startswith("/jmap/upload/"):
                if flectar_jmap.read_only():
                    return _json({"type": "forbidden", "description": flectar_jmap.READONLY_TEXT}, 403)
                body = await request.read()
                ctype = request.headers.get("Content-Type", "application/octet-stream")
                return _json(await _run(app, flectar_jmap.upload, body, ctype), 201)
        return _json({"error": "not found"}, 404)
    except (BrokenPipeError, ConnectionResetError):
        raise
    except Exception as exc:
        flectar_jmap.log(method, request.path, repr(exc))
        return _json({"error": str(exc)}, 502)


async def well_known(request):
    return await jmap(request)


def _number(name, default, kind=int):
    """A numeric setting; an unreadable value is the default."""
    try:
        return kind(host.setting(name, default))
    except (TypeError, ValueError):
        return default


class _Threaded:
    """Gives a helper that runs in its own thread the stop() the app's cleanup awaits."""

    def __init__(self, helper):
        self.helper = helper

    async def stop(self):
        await asyncio.to_thread(self.helper.stop)


def mirror_enabled():
    return host.setting("FLECTAR_MIRROR", "1") != "0"


async def start_mirror(app):
    """Opens the mirror and starts its refresher with the app, so the first Flectar
    request finds the mailbox already copied, not a cold start."""
    if mail.CLIENT not in app or not mirror_enabled():
        return
    cfg = app[CONFIG]
    client = app[mail.CLIENT]
    await asyncio.to_thread(_ensure_configured, app)
    legacy = flectar_jmap._load(cfg["bridge_dir"] / "snapshot.json", None)
    mirror = await asyncio.to_thread(
        flectar_mirror.Mirror, cfg["bridge_dir"] / "mirror.sqlite3", flectar_jmap.email_id, flectar_jmap.default_window, legacy,
        body_days=_number("FLECTAR_BODY_DAYS", flectar_mirror.BODY_DAYS), body_bytes=_number("FLECTAR_BODY_BYTES", flectar_mirror.BODY_BYTES),
        attachment_bytes=_number("FLECTAR_ATTACHMENT_BYTES", flectar_mirror.ATTACHMENT_BYTES),
        stale_after=_number("FLECTAR_STALE_SECONDS", flectar_mirror.STALE_AFTER))
    # One gate for every call the mirror makes to the mail client: one at a time, interactive requests first.
    gate = flectar_mirror.HostGate(busy=flectar_jmap.host_busy, first_pause=_number("FLECTAR_BACKOFF_SECONDS", 2.0, float))
    refresher = flectar_mirror.Refresher(
        mirror,
        fetch_folders=lambda: host.folders_data(client),
        fetch_page=lambda path, offset: host.list_messages(client, path, offset, flectar_mirror.PAGE),
        classify=flectar_jmap.mirror_folders, state_of=flectar_jmap.mailboxes_state_of,
        exclude=lambda: set(flectar_jmap.REAL.values()), on_change=flectar_jmap.push_notify,
        listeners=lambda: flectar_jmap.PUSH["listeners"], gate=gate)
    flectar_jmap.set_mirror(mirror)
    flectar_caldav.set_mirror(mirror)
    refresher.start()
    helpers = []
    if host.setting("FLECTAR_BACKFILL", "1") != "0":
        backfill = flectar_mirror.BodyBackfill(mirror, flectar_jmap.fetch_detail_background, gate=gate,
                                               delay=_number("FLECTAR_BACKFILL_DELAY", 1.0, float))
        backfill.start()
        helpers.append(backfill)
    profile = host.setting("FLECTAR_PROFILE_DIR")
    if profile and os.path.isdir(profile):
        import flectar_files
        ingest = flectar_files.FileIngest(mirror, profile, watch=host.setting("FLECTAR_FILE_WATCH", "1") != "0")
        ingest.start()
        helpers.append(_Threaded(ingest))
    elif profile:
        flectar_jmap.log("FLECTAR_PROFILE_DIR is not a directory; the mail client's API is used for message content")
    calendar = flectar_mirror.CalendarSync(
        mirror, lambda: flectar_caldav.live_calendars(True), flectar_caldav.live_events_between,
        listeners=lambda: flectar_jmap.PUSH["listeners"],
        past_days=_number("FLECTAR_CALENDAR_PAST_DAYS", flectar_mirror.CALENDAR_PAST_DAYS),
        future_days=_number("FLECTAR_CALENDAR_FUTURE_DAYS", flectar_mirror.CALENDAR_FUTURE_DAYS))
    calendar.start()
    helpers.append(calendar)
    app[MIRROR] = (mirror, refresher, helpers)


async def stop_mirror(app):
    if MIRROR not in app:
        return
    mirror, refresher, helpers = app[MIRROR]
    for helper in helpers:
        await helper.stop()
    await refresher.stop()
    if flectar_jmap.MIRROR is mirror:
        flectar_jmap.set_mirror(None)
        flectar_caldav.set_mirror(None)
    mirror.close()


def register(app, state_dir, port):
    """state_dir: the console's state directory; port: the port it listens on
    (the bridge calls the console back on 127.0.0.1)."""
    app[CONFIG] = {
        "state_dir": str(state_dir),
        "backend": f"http://127.0.0.1:{port}",
        "bridge_dir": users.user_dir(state_dir, users.DEFAULT_USER) / "flectar",
        "headers": {"Remote-User": users.DEFAULT_USER},
    }
    app.middlewares.append(flectar_guard)
    flectar_jmap.set_host(host.host_stem(), host.mail_csrf(), host.calendar_csrf())
    # One notion of "read-only" for mail and calendar: the Microsoft sign-in lapsed, or the mail server is down.
    flectar_jmap.READONLY_PROBES[:] = [_mail_probe, _calendar_probe]
    flectar_caldav.READONLY[:] = [flectar_jmap.read_only]
    app.on_startup.append(start_mirror)
    app.on_cleanup.append(stop_mirror)
    app.router.add_get("/api/flectar/status", get_status)
    app.router.add_get("/api/flectar/settings", get_settings)
    app.router.add_put("/api/flectar/settings", put_settings)
    app.router.add_get("/flectar", flectar_redirect)
    app.router.add_get("/flectar/", bundle_file)
    app.router.add_get("/flectar/v/{version}/{name}", versioned_bundle_file)
    app.router.add_get("/flectar/{name}", bundle_file)
    app.router.add_get("/.well-known/jmap", well_known)
    app.router.add_route("*", "/jmap{tail:.*}", jmap)
