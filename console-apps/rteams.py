"""Rusty Teams inside the console.

Rusty Teams is an alternative Teams UI: a WebAssembly app (index.html,
web_app.js, web_app_bg.wasm, NotoColorEmoji.ttf, each optionally with .br and
.gz siblings) served same-origin at /rteams/ and shown in an iframe by the
console. It talks only to relative URLs under /rteams/bridge/..., which this
module reverse-proxies, on an allow-list, to a separate backend process on
loopback (setting RTEAMS_BACKEND_URL, default http://127.0.0.1:18395).

Settings (see console_apps_host.py; every one is MALRUNAR_CONSOLE_APPS_<NAME>):
RTEAMS=1 enables it, RTEAMS_DIR names the bundle folder (default STATE/rteams-bundle),
RTEAMS_BACKEND_URL and RTEAMS_BACKEND_TOKEN name the backend, RTEAMS_SNAPSHOT_DIR the
folder the backend keeps its offline copy in (default
STATE/rteams-backend/data/snapshot), PWA_ORIGIN the canonical origin when the host's
pwa service holds none.

Every upstream request carries X-Bridge-Token, whose value comes from the
RTEAMS_BACKEND_TOKEN setting. The token is popped from os.environ at import (so
programs this process starts never inherit it), is never logged and is never
sent to the browser: only the status, Content-Type, Cache-Control (and for the
snapshot and the call video also ETag and Content-Encoding) of an upstream
answer are passed on.

Access: only the console's owner user (users.DEFAULT_USER) may use any of
/rteams/ and /api/rteams/; everyone else gets 403. The one exception is
GET /api/rteams/call-guard, which the backend calls over loopback: it answers
only a request that came straight in over loopback (no forwarding headers, a
loopback Host) and tells whether the host sees a call in progress.

Same-origin rules. The wasm app cannot add custom headers (an X-Requested-With
check as in the host's own routes) to its own requests, so every request that is
not GET/HEAD/OPTIONS under /rteams/ is instead refused with 403 unless
  * Sec-Fetch-Site, when the browser sends it, is "same-origin", and
  * Origin, when the browser sends it, is the console's own origin: the
    canonical origin (the host's pwa service, else PWA_ORIGIN) or the scheme and
    host this request arrived on (scheme from X-Forwarded-Proto when the TLS proxy
    sets it).
A browser sends at least one of the two headers on every cross-site POST, so a
page elsewhere cannot make the signed-in browser post. A client that sends
neither (curl, a native client) passes the owner check only.
The settings route, which our own console code calls, also needs the
X-Requested-With header below. Bridge GETs (including the event streams) are
refused when Sec-Fetch-Site says cross-site.

The backend can be down: GET health then answers 200 with ok=false (the app shows
itself offline and read-only), and the snapshot routes serve the two files the
backend left on disk (meta.json and home.sqlite3.br) so the app's offline copy
still loads.

Also here: the per-user setting that says which Teams UI the console shows
("console", "rteams" or "both"), kept in rteams-ui.json in the user's state
directory.
"""
import asyncio
import contextlib
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from yarl import URL

import bundle_serve
import console_apps_host as host
import users

CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = host.app_csrf("rteams")
UI_CHOICES = ("console", "rteams", "both")
SETTINGS_FILE = "rteams-ui.json"
BUNDLE_FILES = {
    "index.html": "text/html; charset=utf-8",
    "web_app.js": "text/javascript",
    "web_app_bg.wasm": "application/wasm",
    "NotoColorEmoji.ttf": "font/ttf",
}
GUARDED = ("/rteams", "/api/rteams/")
GUARD_PATH = "/api/rteams/call-guard"
BRIDGE_PREFIX = "/rteams/bridge/"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
# Popped, not read: nothing this process starts may inherit it.
_TOKEN = host.pop_setting("RTEAMS_BACKEND_TOKEN", "")
BACKEND_URL = (host.setting("RTEAMS_BACKEND_URL") or "http://127.0.0.1:18395").rstrip("/")
TOKEN_HEADER = "X-Bridge-Token"
MAX_JSON_BYTES = 1024 * 1024
MAX_SCRIPT_BYTES = 30 * 1024 * 1024
CONFIG = web.AppKey("rteams_config", dict)
ID = r"[A-Za-z0-9_-][A-Za-z0-9._-]*"

# method, path under /bridge/ (a full match), what it is. Anything else is a
# 404, so a new backend route is never exposed by accident.
JSON, STREAM, SNAPSHOT, VIDEO = "json", "stream", "snapshot", "video"
BRIDGE_ROUTES = [
    ("GET", r"health", JSON),
    ("GET", r"snapshot/meta", JSON),
    ("GET", r"snapshot", SNAPSHOT),
    ("GET", r"call/state", JSON),
    ("GET", r"call/video/.+", VIDEO),
    ("POST", r"request", JSON),
    ("POST", r"script", JSON),
    ("POST", r"realtime/open", JSON),
    ("GET", rf"realtime/{ID}/events", STREAM),
    ("POST", rf"realtime/{ID}/(?:activity|resend|stop)", JSON),
    ("POST", r"call/command", JSON),
    ("GET", r"call/events", STREAM),
]
SCRIPT = re.compile(r"^script$")
FORWARD_REQUEST_HEADERS = ("Last-Event-ID",)
# What a binary answer carries on from the backend, and what a browser's conditional request carries to it.
BINARY_RESPONSE_HEADERS = ("ETag", "Content-Encoding", "Cache-Control", "Vary")
BINARY_REQUEST_HEADERS = ("If-None-Match", "Accept-Encoding")
MAX_SNAPSHOT_BYTES = 1024 * 1024 * 1024
MAX_FRAME_BYTES = 16 * 1024 * 1024
# A call video stream id: segments of letters, digits and . _ : @ = + -, joined by "/", each starting with a
# letter or a digit (so no empty or dot segment), decoded once. Nothing else reaches the backend.
STREAM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@=+-]*(?:/[A-Za-z0-9][A-Za-z0-9._:@=+-]*)*")
VIDEO_PREFIX = "call/video/"
MAX_STREAM_ID = 200
SNAPSHOT_META = "meta.json"
SNAPSHOT_BODY = "home.sqlite3.br"
SYNCED_AT_KEYS = ("mirrorSyncedAt", "syncedAt", "synced_at", "updatedAt")
ETAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e]{1,128}"')


def enabled():
    return host.flag("RTEAMS")


def bundle_dir(state_dir):
    return Path(host.setting("RTEAMS_DIR") or Path(state_dir) / "rteams-bundle")


def snapshot_dir(state_dir):
    return Path(host.setting("RTEAMS_SNAPSHOT_DIR") or Path(state_dir) / "rteams-backend" / "data" / "snapshot")


def _canonical_origin(request):
    return host.canonical_origin(request)


def _own_origins(request):
    return {_canonical_origin(request), host.request_origin(request)}


def _forbidden(text):
    return web.json_response({"error": text}, status=403)


def _json_error(message, status):
    return web.json_response({"error": message}, status=status, headers={"Cache-Control": "no-store"})


@web.middleware
async def rteams_guard(request, handler):
    path = request.path
    if not any(path.startswith(prefix) for prefix in GUARDED) or path == GUARD_PATH:
        return await handler(request)
    if users.request_user(request) != users.DEFAULT_USER:
        return _forbidden("Rusty Teams belongs to another user")
    site = request.headers.get("Sec-Fetch-Site")
    if request.method not in SAFE_METHODS:
        if site is not None and site != "same-origin":
            return _forbidden("Same-origin request required")
        origin = request.headers.get("Origin")
        if origin is not None and origin.rstrip("/") not in _own_origins(request):
            return _forbidden("Same-origin request required")
        if path.startswith("/api/rteams/") and request.headers.get(CSRF_HEADER) != CSRF_VALUE:
            return _forbidden("Missing Rusty Teams request header")
    elif path.startswith(BRIDGE_PREFIX) and site is not None and site != "same-origin":
        return _forbidden("Same-origin request required")
    return await handler(request)


# --- the setting --------------------------------------------------------------

def _settings_path(app, user):
    return users.user_dir(app[CONFIG]["state_dir"], user) / SETTINGS_FILE


def read_settings(app, user):
    out = {"teams": "console"}
    try:
        saved = json.loads(_settings_path(app, user).read_text())
    except (OSError, ValueError):
        return out
    if isinstance(saved, dict) and saved.get("teams") in UI_CHOICES:
        out["teams"] = saved["teams"]
    return out


def write_settings(app, user, settings):
    path = _settings_path(app, user)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(settings))
    os.replace(tmp, path)


def available(app):
    """The bundle is installed and the backend token is configured."""
    return bool(app[CONFIG]["token"]) and (bundle_dir(app[CONFIG]["state_dir"]) / "index.html").is_file()


def _settings_body(app, user):
    return {**read_settings(app, user), "available": available(app)}


def page_config(request):
    """The "rteams" key of the page config for the requesting user."""
    app, user = request.app, users.request_user(request)
    if user != users.DEFAULT_USER:
        return {"available": False, "teams": "console"}
    return {**_settings_body(app, user), "bundle": bundle_info(request)}


async def get_settings(request):
    return web.json_response(_settings_body(request.app, users.request_user(request)), headers={"Cache-Control": "no-store"})


async def put_settings(request):
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or "teams" not in body:
        return web.json_response({"error": "Send teams"}, status=400)
    if body["teams"] not in UI_CHOICES:
        return web.json_response({"error": f"teams must be one of {', '.join(UI_CHOICES)}"}, status=400)
    user = users.request_user(request)
    write_settings(request.app, user, {"teams": body["teams"]})
    return web.json_response(_settings_body(request.app, user), headers={"Cache-Control": "no-store"})


# --- the bundle ---------------------------------------------------------------

async def rteams_redirect(request):
    raise web.HTTPFound("/rteams/")


async def bundle_file(request):
    # The unversioned URL: index.html with its references versioned (no-cache,
    # validators), any other file revalidated; see bundle_serve.
    return bundle_serve.serve(request, bundle_dir(request.app[CONFIG]["state_dir"]), request.match_info.get("name") or "index.html",
                              BUNDLE_FILES, "/rteams")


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


# --- the bridge proxy ---------------------------------------------------------

def _match(method, tail):
    for allowed_method, pattern, kind in BRIDGE_ROUTES:
        if method == allowed_method and re.fullmatch(pattern, tail):
            return kind
    return None


class TooLarge(Exception):
    pass


async def _read_body(request, limit):
    if request.content_length is not None and request.content_length > limit:
        raise TooLarge
    chunks, size = [], 0
    async for chunk in request.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > limit:
            raise TooLarge
        chunks.append(chunk)
    return b"".join(chunks)


def _upstream_headers(request, content_type=None):
    headers = {TOKEN_HEADER: request.app[CONFIG]["token"], "Accept": "text/event-stream" if content_type is None else "application/json"}
    if content_type is not None:
        headers["Content-Type"] = "application/json"
    for name in FORWARD_REQUEST_HEADERS:
        if name in request.headers:
            headers[name] = request.headers[name]
    return headers


async def _bridge(request):
    cfg = request.app[CONFIG]
    tail = request.rel_url.raw_path[len(BRIDGE_PREFIX):]
    kind = _match(request.method, tail)
    if kind is None:
        return _json_error("No such route", 404)
    if not cfg["token"]:
        return _json_error("Rusty Teams is not set up in this container (no backend token)", 503)
    url = f"{cfg['backend']}/bridge/{tail}" + (f"?{request.query_string}" if request.query_string else "")
    if kind == STREAM:
        return await _stream(request, url)
    if kind == SNAPSHOT:
        return await _snapshot(request)
    if kind == VIDEO:
        return await _video(request, tail)
    body = None
    if request.method == "POST":
        try:
            body = await _read_body(request, MAX_SCRIPT_BYTES if SCRIPT.match(tail) else MAX_JSON_BYTES)
        except TooLarge:
            return _json_error("That is too large to send", 413)
    try:
        async with ClientSession(timeout=ClientTimeout(total=120)) as session:
            async with session.request(request.method, url, data=body, allow_redirects=False,
                                       headers=_upstream_headers(request, "json" if body is not None else None)) as upstream:
                if upstream.status >= 500 and tail in OFFLINE_ROUTES:
                    return await _offline(request, tail)
                data = await upstream.read()
                on_command = _call_hooks(request.app)[0]
                if on_command and tail == "call/command" and upstream.status == 200:
                    with _hook():
                        on_command(body, data)
                headers = {"Cache-Control": upstream.headers.get("Cache-Control", "no-store")}
                return web.Response(status=upstream.status, body=data, headers=headers,
                                    content_type=(upstream.content_type or "application/json"))
    except (ClientError, asyncio.TimeoutError, OSError):
        if tail in OFFLINE_ROUTES:
            return await _offline(request, tail)
        return _json_error("Rusty Teams backend is not reachable", 503)


# --- the backend is down: what is answered from disk -----------------------------

OFFLINE_ROUTES = ("health", "snapshot/meta")


def _read_meta(state_dir):
    """(raw bytes, parsed object) of the snapshot's meta.json, or (None, None)."""
    try:
        raw = (snapshot_dir(state_dir) / SNAPSHOT_META).read_bytes()
        meta = json.loads(raw)
    except (OSError, ValueError):
        return None, None
    return (raw, meta) if isinstance(meta, dict) else (None, None)


def _synced_at(meta):
    if meta:
        for key in SYNCED_AT_KEYS:
            value = meta.get(key)
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                return value
    return None


async def _offline(request, tail):
    state_dir = request.app[CONFIG]["state_dir"]
    raw, meta = await asyncio.to_thread(_read_meta, state_dir)
    if tail == "health":
        # 200 with ok=false: the app reads it as "offline, read-only", where a 503 would be an error.
        return web.json_response({"ok": False, "protocol": 1, "session": "backend down", "signedIn": False, "calls": False,
                                  "mirrorSyncedAt": _synced_at(meta)}, headers={"Cache-Control": "no-store"})
    if raw is None:
        return _json_error("Rusty Teams backend is not reachable", 503)
    return web.Response(status=200, body=raw, content_type="application/json",
                        headers={"Cache-Control": "no-cache", "X-Snapshot-Source": "disk"})


def _disk_snapshot(state_dir):
    """(status, body, etag) of the snapshot on disk; status 200 only when meta.json is valid and
    its "bytes" equals the length of the body file."""
    raw, meta = _read_meta(state_dir)
    if raw is None:
        return 503, None, None
    try:
        body = (snapshot_dir(state_dir) / SNAPSHOT_BODY).read_bytes()
    except OSError:
        return 503, None, None
    expected = meta.get("bytes")
    if type(expected) is not int or expected != len(body):
        return 503, None, None
    etag = meta.get("etag")
    # meta.json holds the bare tag and the backend sends it in quotes: the same answer here, because a page
    # compares the header with the description.
    if isinstance(etag, str) and ETAG.fullmatch(f'"{etag}"'):
        etag = f'"{etag}"'
    elif not isinstance(etag, str) or not ETAG.fullmatch(etag):
        etag = '"disk-%d-%s"' % (len(body), hashlib.sha256(raw).hexdigest()[:16])
    return 200, body, etag


def _etag_matches(header, etag):
    if not header:
        return False
    if header.strip() == "*":
        return True
    weak = lambda tag: tag.strip()[2:] if tag.strip().startswith("W/") else tag.strip()
    return weak(etag) in {weak(tag) for tag in header.split(",")}


async def _snapshot_from_disk(request):
    status, body, etag = await asyncio.to_thread(_disk_snapshot, request.app[CONFIG]["state_dir"])
    if status != 200:
        return _json_error("Rusty Teams backend is not reachable and there is no complete saved copy", 503)
    headers = {"ETag": etag, "Cache-Control": "no-cache", "X-Snapshot-Source": "disk", "X-Content-Type-Options": "nosniff"}
    if _etag_matches(request.headers.get("If-None-Match"), etag):
        return web.Response(status=304, headers=headers)
    return web.Response(status=200, body=body, content_type="application/vnd.sqlite3", headers={**headers, "Content-Encoding": "br"})


async def _read_limited(upstream, limit):
    """The whole body of an answer, or None when it is longer than limit."""
    chunks, size = [], 0
    async for chunk in upstream.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _binary_headers(request):
    headers = {TOKEN_HEADER: request.app[CONFIG]["token"]}
    for name in BINARY_REQUEST_HEADERS:
        if name in request.headers:
            headers[name] = request.headers[name]
    return headers


def _copy_binary_headers(upstream, headers):
    for name in BINARY_RESPONSE_HEADERS:
        if name in upstream.headers:
            headers[name] = upstream.headers[name]
    headers.setdefault("Cache-Control", "no-cache")
    headers["X-Content-Type-Options"] = "nosniff"
    return headers


async def _snapshot(request):
    """GET snapshot: the backend's binary snapshot as it is (still compressed, Content-Encoding and
    ETag kept, a conditional request honoured); the copy on disk when the backend cannot answer."""
    url = f"{request.app[CONFIG]['backend']}/bridge/snapshot"
    try:
        async with ClientSession(timeout=ClientTimeout(total=300), auto_decompress=False) as session:
            async with session.get(url, headers=_binary_headers(request), allow_redirects=False) as upstream:
                if upstream.status >= 500:
                    return await _snapshot_from_disk(request)
                if upstream.status == 304:
                    return web.Response(status=304, headers=_copy_binary_headers(upstream, {}))
                data = await _read_limited(upstream, MAX_SNAPSHOT_BYTES)
                if data is None:
                    return _json_error("The snapshot is too large", 502)
                if upstream.status != 200:
                    return web.Response(status=upstream.status, body=data, content_type=(upstream.content_type or "application/json"),
                                        headers={"Cache-Control": "no-store"})
                return web.Response(status=200, body=data, content_type=(upstream.content_type or "application/octet-stream"),
                                    headers=_copy_binary_headers(upstream, {}))
    except (ClientError, asyncio.TimeoutError, OSError):
        return await _snapshot_from_disk(request)


def video_stream(tail):
    """The stream id of a call/video/<id> path (the id may be percent-encoded once), or None
    when it is not a plain id: nothing that is not letters, digits and . _ : @ = + - and "/"
    between non-empty segments gets through, so it can neither end a path segment early nor
    climb out of it."""
    decoded = unquote(tail[len(VIDEO_PREFIX):])
    if not decoded or len(decoded) > MAX_STREAM_ID or not STREAM_ID.fullmatch(decoded):
        return None
    return decoded


async def _video(request, tail):
    """GET call/video/<stream>: one JPEG frame. 200, 204 (no frame yet), 304 (the ETag still
    matches) and 404 (no such stream) are the backend's; anything else is an error here."""
    stream = video_stream(tail)
    if stream is None:
        return _json_error("No such route", 404)
    # Every character that is not a plain letter or digit is escaped, "/" and ":" included.
    url = URL(f"{request.app[CONFIG]['backend']}/bridge/{VIDEO_PREFIX}{quote(stream, safe='')}", encoded=True)
    headers = _binary_headers(request)
    headers.pop("Accept-Encoding", None)
    try:
        async with ClientSession(timeout=ClientTimeout(total=30), auto_decompress=False) as session:
            async with session.get(url, headers=headers, allow_redirects=False) as upstream:
                status = upstream.status
                if status in (204, 304):
                    return web.Response(status=status, headers=_copy_binary_headers(upstream, {}))
                if status == 404:
                    return _json_error("No such stream", 404)
                if status != 200:
                    return _json_error("Rusty Teams backend could not give the frame", 503 if status >= 500 else 502)
                data = await _read_limited(upstream, MAX_FRAME_BYTES)
                if data is None or upstream.content_type != "image/jpeg":
                    return _json_error("Rusty Teams backend sent something that is not a frame", 502)
                return web.Response(status=200, body=data, content_type="image/jpeg", headers=_copy_binary_headers(upstream, {}))
    except (ClientError, asyncio.TimeoutError, OSError):
        return _json_error("Rusty Teams backend is not reachable", 503)


# --- call hooks: what a host may follow ----------------------------------------------

@contextlib.contextmanager
def _hook():
    """A hook is the host's own code: its failure is reported to the event loop and changes nothing here."""
    try:
        yield
    except Exception as exc:
        asyncio.get_running_loop().call_exception_handler({"message": "rteams call hook failed", "exception": exc})


def set_call_hooks(app, on_command=None, replay=None):
    """Optional: let the host follow the calls made through the bridge. Call it after register() and before the
    application starts. Each hook may be left out.

    on_command(body, answer): both bytes, after the backend answered POST call/command with 200.
    replay(): an iterable of bytes, each a complete server-sent event, written first to every new call/events
    stream (a ring that is still pending, say).

    Both are plain functions that run on the event loop, so they must not block."""
    app[CONFIG]["call_hooks"] = (on_command, replay)


def _call_hooks(app):
    return app[CONFIG].get("call_hooks") or (None, None)


# --- the call guard -------------------------------------------------------------------

LOOPBACK_ADDRESSES = ("127.0.0.1", "::1")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
FORWARDING_HEADERS = ("forwarded", "x-real-ip", "via", "cf-connecting-ip", "true-client-ip", "client-ip", "x-client-ip")


def _loopback_direct(request):
    """The request came in over loopback and was not forwarded by a proxy."""
    if request.remote not in LOOPBACK_ADDRESSES:
        return False
    for name in request.headers:
        lower = name.lower()
        if lower.startswith("x-forwarded-") or lower in FORWARDING_HEADERS:
            return False
    try:
        hostname = urlsplit("//" + request.host).hostname
    except ValueError:
        return False
    return hostname in LOOPBACK_HOSTS


async def call_guard(request):
    """GET /api/rteams/call-guard -> {"busy": bool, "reason": str}: whether a call is in progress as
    the host sees it, so the backend can hold back work that would disturb one. Loopback only.
    The answer is {"busy": false, ...} with the reason when the host cannot tell."""
    if not _loopback_direct(request):
        return _forbidden("The call guard answers loopback requests only")
    busy, reason = await host.call_state(request.app)
    return web.json_response({"busy": busy, "reason": reason}, headers={"Cache-Control": "no-store"})


async def _stream(request, url):
    """Server-Sent Events, relayed chunk by chunk with no total timeout. The
    upstream connection is closed as soon as the browser goes away, also while
    the backend is quiet (a handler is not cancelled by a disconnect, so the
    wait for the next chunk is polled against the transport)."""
    session = ClientSession(timeout=ClientTimeout(total=None, connect=10, sock_connect=10, sock_read=None))
    try:
        try:
            upstream = await session.get(url, headers=_upstream_headers(request), allow_redirects=False)
        except (ClientError, asyncio.TimeoutError, OSError):
            return _json_error("Rusty Teams backend is not reachable", 503)
        try:
            if upstream.status != 200:
                return web.Response(status=upstream.status, body=await upstream.read(), content_type=(upstream.content_type or "application/json"),
                                    headers={"Cache-Control": "no-store"})
            response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store",
                                                               "X-Accel-Buffering": "no"})
            await response.prepare(request)
            replay = _call_hooks(request.app)[1]
            pending = None
            try:
                if replay and request.path == BRIDGE_PREFIX + "call/events":
                    frames = []
                    with _hook():
                        frames = list(replay())
                    for frame in frames:
                        await response.write(frame)
                while True:
                    pending = asyncio.ensure_future(upstream.content.readany())
                    while True:
                        done, _ = await asyncio.wait({pending}, timeout=1)
                        if done:
                            break
                        transport = request.transport
                        if transport is None or transport.is_closing():
                            return response
                    chunk = pending.result()
                    pending = None
                    if not chunk:
                        break
                    await response.write(chunk)
                await response.write_eof()
            except (ConnectionResetError, ClientError, OSError, asyncio.CancelledError):
                pass
            finally:
                if pending is not None and not pending.done():
                    pending.cancel()
            return response
        finally:
            upstream.close()
    finally:
        await session.close()


async def bridge(request):
    return await _bridge(request)


def register(app, state_dir):
    """state_dir: the console's state directory."""
    app[CONFIG] = {"state_dir": str(state_dir), "backend": BACKEND_URL, "token": _TOKEN}
    app.middlewares.append(rteams_guard)
    app.router.add_get("/api/rteams/settings", get_settings)
    app.router.add_put("/api/rteams/settings", put_settings)
    app.router.add_get(GUARD_PATH, call_guard)
    app.router.add_get("/rteams", rteams_redirect)
    app.router.add_get("/rteams/", bundle_file)
    app.router.add_route("*", "/rteams/bridge/{tail:.*}", bridge)
    app.router.add_get("/rteams/v/{version}/{name}", versioned_bundle_file)
    app.router.add_get("/rteams/{name}", bundle_file)
