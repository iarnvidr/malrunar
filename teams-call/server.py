#!/usr/bin/env python3
"""Owner-only Unix HTTP broker for the already-signed-in Firefox Teams UI.

It deliberately has no Microsoft API client or credential store. The controlling
application owns web authentication/CSRF; filesystem ownership protects this private hop.
Native messaging is restricted to the packaged extension ID.
"""
import asyncio
from collections import OrderedDict
import copy
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys
import time
import uuid
from urllib.parse import urlsplit

from aiohttp import web

ACTIONS = ("open-meeting", "open-chat", "continue-web", "join", "answer-audio", "answer-video", "decline",
           "call-audio", "call-video", "mute", "unmute", "camera-on", "camera-off", "hang-up", "focus")
LIVE = {"prejoin", "incoming", "ringing", "connecting", "connected"}
STATES = LIVE | {"idle", "ended", "signed-out", "unavailable"}
HOSTS = {"teams.microsoft.com", "teams.cloud.microsoft"}
CHAT_ID = re.compile(r"19:[A-Za-z0-9._~:+\-=]{1,256}@(?:thread\.(?:v2|tacv2)|unq\.gbl\.spaces)\Z")
MARKER = re.compile(r"TEAMSCALL_[a-f0-9]{16,64}\Z")
FRESH_SECONDS = 5
ACTION_SECONDS = 8


def runtime_dir():
    return os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/malrunar-teams-call-{os.getuid()}"


def socket_path():
    return Path(os.environ.get("MALRUNAR_TEAMS_CALL_SOCKET") or str(Path(runtime_dir()) / "teams-call.sock"))


def safe_url(value, meeting=False):
    if not isinstance(value, str) or not value or len(value) > 4096 or re.search(r"[\x00-\x20\x7f\\]", value):
        return False
    try:
        url = urlsplit(value)
        valid = (url.scheme == "https" and url.hostname in HOSTS and not url.username and not url.password
                 and url.port in (None, 443))
        if meeting:
            valid = valid and bool(re.fullmatch(r"/l/meetup-join/[^/]+(?:/[^/]+)?/?|/meet/\d+/?", url.path))
        return valid
    except ValueError:
        return False


def short(value, limit=240):
    return value[:limit] if isinstance(value, str) else None


def no_capture():
    return {"allowed": False, "windowTitleToken": None, "activeTeamsTab": False}


class ActionError(Exception):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code, self.status = code, status


class Bridge:
    def __init__(self, clock=time.time, monotonic=time.monotonic, action_timeout=ACTION_SECONDS):
        self.clock, self.monotonic, self.action_timeout = clock, monotonic, action_timeout
        self.instance = None
        self.seen = None
        self.snapshots = []
        self.pending = {}
        self.consumed = OrderedDict()
        self.last_meeting_open = float("-inf")
        self.busy = False
        self.boot = uuid.uuid4().hex
        self.generation = 0

    def sanitize(self, value, now):
        if not isinstance(value, dict):
            return None
        observed = value.get("observedAt")
        if type(observed) not in (int, float) or not now - 3 <= observed <= now + 1:
            return None
        sid, revision = value.get("sessionId"), value.get("revision")
        if not isinstance(sid, str) or not 1 <= len(sid) <= 160 or type(revision) is not int or revision < 0:
            return None
        state = value.get("state")
        if state not in STATES:
            return None
        context = value.get("context") if isinstance(value.get("context"), dict) else {}
        if not safe_url(context.get("url")):
            return None
        chat_id = context.get("chatId")
        chat_id = chat_id if isinstance(chat_id, str) and CHAT_ID.fullmatch(chat_id) else None
        capabilities = value.get("capabilities") if isinstance(value.get("capabilities"), dict) else {}
        capabilities = {action: capabilities.get(action) is True for action in ACTIONS}
        allowed = ({"answer-audio", "answer-video", "decline"} if state == "incoming" else
                   {"continue-web", "join", "mute", "unmute", "camera-on", "camera-off"} if state == "prejoin" else
                   {"hang-up", "mute", "unmute", "camera-on", "camera-off"} if state in {"ringing", "connecting", "connected"} else
                   {"call-audio", "call-video"} if state == "idle" and chat_id else set()) | {"focus"}
        capabilities = {action: enabled and action in allowed for action, enabled in capabilities.items()}
        # Open operations are broker-wide, never supplied by a web page.
        capabilities["open-meeting"] = capabilities["open-chat"] = False
        capture = value.get("capture") if isinstance(value.get("capture"), dict) else {}
        token = capture.get("windowTitleToken")
        capture = ({"allowed": True, "windowTitleToken": token, "activeTeamsTab": True}
                   if capture.get("allowed") is True and capture.get("activeTeamsTab") is True
                   and isinstance(token, str) and MARKER.fullmatch(token) and state in LIVE else no_capture())
        return {"state": state, "sessionId": sid, "revision": revision,
                "title": short(value.get("title")), "caller": short(value.get("caller")),
                "muted": value.get("muted") if type(value.get("muted")) is bool else None,
                "cameraOn": value.get("cameraOn") if type(value.get("cameraOn")) is bool else None,
                "context": {"chatId": chat_id, "url": context["url"], "title": short(context.get("title"))},
                "capabilities": capabilities, "capture": capture, "observedAt": observed,
                "selected": value.get("selected") is True, "active": value.get("active") is True,
                "error": short(value.get("error")), "_received": self.monotonic()}

    def current(self):
        now = self.clock()
        connected = self.seen is not None and self.monotonic() - self.seen <= FRESH_SECONDS
        valid = [s for s in self.snapshots if connected and self.monotonic() - s["_received"] <= 3
                 and now - s["observedAt"] <= FRESH_SECONDS]
        live = [s for s in valid if s["state"] in LIVE]
        choices = live or [s for s in valid if s["selected"]] or [s for s in valid if s["active"]] or valid
        ambiguous = len(live) > 1
        chosen = choices[0] if choices and not ambiguous else None
        if chosen:
            result = {key: copy.deepcopy(value) for key, value in chosen.items() if not key.startswith("_") and key not in {"selected", "active"}}
        else:
            result = {"state": "unavailable", "sessionId": f"browser:{self.boot}:{self.generation}", "revision": 0,
                      "title": None, "caller": None, "muted": None, "cameraOn": None,
                      "context": {"chatId": None, "url": None, "title": None},
                      "capabilities": dict.fromkeys(ACTIONS, False), "capture": no_capture(),
                      "observedAt": now if connected else 0,
                      "error": "Multiple Teams calls are visible. Select one in the desktop." if ambiguous else
                      "Open Teams or a meeting in the work browser." if connected else "The Teams browser bridge is not connected."}
        result.update(enabled=True, available=connected, ambiguous=ambiguous)
        if connected and not live and not ambiguous:
            result["capabilities"].update({"open-meeting": True, "open-chat": True})
        if ambiguous or not connected:
            result["capabilities"] = dict.fromkeys(ACTIONS, False)
            result["capture"] = no_capture()
        result["sessions"] = [{"sessionId": s["sessionId"], "state": s["state"], "title": s["title"], "caller": s["caller"]} for s in valid]
        return result

    def exchange(self, payload):
        if not isinstance(payload, dict) or payload.get("type") != "exchange":
            raise ActionError("invalid-exchange", "Invalid native message.", 400)
        instance = payload.get("instanceId")
        if not isinstance(instance, str) or not 1 <= len(instance) <= 80:
            raise ActionError("invalid-exchange", "Invalid browser instance.", 400)
        now = self.clock()
        if self.instance != instance:
            for pending in self.pending.values():
                if not pending["future"].done():
                    pending["future"].set_exception(ActionError("browser-restarted", "The work browser reconnected. Refresh before retrying."))
            self.pending.clear()
            self.consumed.clear()
            self.generation += 1
        self.instance, self.seen = instance, self.monotonic()
        snapshots = payload.get("snapshots", [])
        if not isinstance(snapshots, list) or len(snapshots) > 32:
            raise ActionError("invalid-exchange", "Too many browser sessions.", 400)
        self.snapshots = [safe for value in snapshots if (safe := self.sanitize(value, now)) is not None]
        # Preserve current snapshots indefinitely. Reap obsolete snapshot keys,
        # not a still-visible target that a timeout/repeated click could reuse.
        active_keys = {(s["sessionId"], s["revision"]) for s in self.snapshots}
        for key, consumed_at in list(self.consumed.items()):
            if key not in active_keys and self.monotonic() - consumed_at > 300:
                self.consumed.pop(key, None)
        accepted = []
        results = payload.get("results", [])
        if not isinstance(results, list) or len(results) > 32:
            raise ActionError("invalid-exchange", "Invalid action results.", 400)
        for result in results:
            if not isinstance(result, dict) or not isinstance(result.get("id"), str):
                continue
            accepted.append(result["id"])
            pending = self.pending.get(result["id"])
            if pending and not pending["future"].done() and now < pending["command"]["expiresAt"]:
                if result.get("ok") is True and result.get("status") in {"opened", "executed"}:
                    pending["future"].set_result({"ok": True, "action": pending["command"]["action"], "status": result["status"]})
                else:
                    code = result.get("error")
                    if code not in {"expired-action", "stale-session", "snapshot-consumed", "unsupported-action", "wrong-chat", "active-call", "invalid-target", "missing-tab"}:
                        code = "browser-action-failed"
                    pending["future"].set_exception(ActionError(code, "The Teams control was not executed. Refresh or use the desktop."))
        commands = []
        for pending in self.pending.values():
            if not pending["future"].done() and not pending["delivered"] and now < pending["command"]["expiresAt"]:
                commands.append(pending["command"])
                pending["delivered"] = True
        return {"ok": True, "requestId": payload.get("requestId"), "acceptedResults": accepted, "commands": commands}

    async def action(self, body):
        if not isinstance(body, dict) or set(body) - {"action", "sessionId", "revision", "url", "chatId"}:
            raise ActionError("invalid-action", "Invalid Teams action fields.", 400)
        action = body.get("action")
        if action not in ACTIONS:
            raise ActionError("invalid-action", "Unsupported Teams action.", 400)
        if self.busy:
            raise ActionError("action-in-progress", "Wait for the current Teams action to finish.")
        current = self.current()
        if not current["available"]:
            raise ActionError("browser-unavailable", "The signed-in work browser bridge is unavailable.", 503)
        if body.get("sessionId") != current["sessionId"] or type(body.get("revision")) is not int or body["revision"] != current["revision"]:
            raise ActionError("stale-session", "This Teams state changed. Refresh before retrying.")
        if not current["capabilities"].get(action):
            raise ActionError("unsupported-action", "That Teams control is not available in this state.")
        if action == "open-meeting" and not safe_url(body.get("url"), meeting=True):
            raise ActionError("invalid-target", "Use a Teams meeting URL on an approved Microsoft host.", 400)
        if action in {"open-chat", "call-audio", "call-video"}:
            chat_id = body.get("chatId")
            if not isinstance(chat_id, str) or not CHAT_ID.fullmatch(chat_id):
                raise ActionError("invalid-target", "Select an existing Teams chat.", 400)
            if action != "open-chat" and chat_id != current["context"]["chatId"]:
                raise ActionError("wrong-chat", "The visible Teams chat does not match the requested recipient.")
        key = (current["sessionId"], current["revision"])
        if action == "open-meeting":
            # Opening an explicit meeting creates a new window. After leaving it,
            # Teams can return to the exact same older idle chat revision.
            now = self.monotonic()
            if now - self.last_meeting_open < 3:
                raise ActionError("action-in-progress", "Wait for Teams to open the selected meeting.")
            self.last_meeting_open = now
        elif action != "focus":
            if key in self.consumed:
                raise ActionError("snapshot-consumed", "An action was already sent for this Teams state. Wait for an observed state change or inspect the desktop.")
            self.consumed[key] = self.monotonic()
            active_keys = {(s["sessionId"], s["revision"]) for s in self.snapshots} | {key}
            while len(self.consumed) > 256:
                stale = next((item for item in self.consumed if item not in active_keys), None)
                if stale is None:
                    break
                self.consumed.pop(stale, None)
        command = {key: body[key] for key in ("action", "sessionId", "revision", "url", "chatId") if key in body}
        command.update(id=uuid.uuid4().hex, expiresAt=self.clock() + self.action_timeout)
        future = asyncio.get_running_loop().create_future()
        self.pending[command["id"]] = {"command": command, "future": future, "delivered": False}
        self.busy = True
        try:
            result = await asyncio.wait_for(future, timeout=self.action_timeout)
            return {**result, "state": self.current()}
        except asyncio.TimeoutError:
            raise ActionError("action-timeout", "No browser acknowledgement. The call state is unknown; refresh before retrying.", 504) from None
        finally:
            self.pending.pop(command["id"], None)
            self.busy = False


@web.middleware
async def errors(request, handler):
    try:
        if request.headers.get("Origin") or request.headers.get("Sec-Fetch-Site"):
            raise ActionError("browser-http-forbidden", "Use the authenticated controlling application.", 403)
        response = await handler(request)
    except ActionError as error:
        response = web.json_response({"ok": False, "code": error.code, "error": str(error)}, status=error.status)
    except (json.JSONDecodeError, UnicodeDecodeError):
        response = web.json_response({"ok": False, "code": "invalid-json", "error": "Invalid JSON."}, status=400)
    response.headers["Cache-Control"] = "no-store"
    return response


def create_app(bridge=None):
    bridge = bridge or Bridge()
    app = web.Application(middlewares=[errors], client_max_size=128 * 1024)

    async def state(request):
        return web.json_response(bridge.current())

    async def health(request):
        return web.json_response({"ok": True, "browserConnected": bridge.current()["available"]})

    async def action(request):
        return web.json_response(await bridge.action(await request.json()))

    async def exchange(request):
        return web.json_response(bridge.exchange(await request.json()))

    app.router.add_get("/state", state)
    app.router.add_get("/health", health)
    app.router.add_post("/actions", action)
    app.router.add_post("/extension/exchange", exchange)
    return app


def prepare_socket(path):
    if not path.is_absolute():
        raise RuntimeError("Teams socket must be absolute")
    parent = path.parent
    parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise RuntimeError("Teams socket requires an owner-only runtime directory")
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.getuid():
        raise RuntimeError("Refusing to replace an unsafe Teams socket path")
    # Never steal a socket from a running bridge. Only remove a confirmed stale
    # owner-owned socket; all non-refused errors are blockers.
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(0.5)
        probe.connect(str(path))
    except ConnectionRefusedError:
        path.unlink()
    else:
        raise RuntimeError("Teams bridge is already running")
    finally:
        probe.close()


def main():
    path = socket_path()
    if not path.is_absolute():
        print("malrunar-teams-call: configuration error: MALRUNAR_TEAMS_CALL_SOCKET must be an absolute path", file=sys.stderr)
        raise SystemExit(78)
    prepare_socket(path)
    old_umask = os.umask(0o177)
    try:
        # aiohttp creates a Unix socket only; umask guarantees 0600 from bind,
        # not a later chmod with an exposure window. Disable request logging.
        web.run_app(create_app(), path=str(path), access_log=None, print=None)
    finally:
        os.umask(old_umask)


if __name__ == "__main__":
    main()
