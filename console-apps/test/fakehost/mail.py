"""Stand-in for the host's `mail` module, as released: the attributes console-apps uses and two routes of /api/mail/.

It has no folders_data() or list_messages(): console-apps supplies them on top of the client object.
"""
import json
import os
from pathlib import Path

from aiohttp import web

import users

CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = "zz-console-mail"
CLIENT = web.AppKey("mail_client", object)
ALL_TIME_DAYS = 36500
PAGE_LIMIT = 200
ENABLED = False


class MailError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def signed_out():
    """The time the sign-in lapsed (text), or None while signed in: read from the file the tests write."""
    try:
        return Path(os.environ["ZZHOST_SIGNED_OUT_FILE"]).read_text().strip() or "unknown time"
    except (KeyError, OSError):
        return None


def _page(result, offset, limit):
    if isinstance(result, list):
        return {"messages": result, "totalMatches": len(result), "offset": offset, "limit": limit, "hasMore": False}
    return {key: result.get(key) for key in ("messages", "totalMatches", "offset", "limit", "hasMore")}


@web.middleware
async def guard(request, handler):
    if request.path.startswith("/api/mail/"):
        if users.request_user(request) != users.DEFAULT_USER:
            return web.json_response({"error": "This mailbox belongs to another user"}, status=403)
        if request.method not in ("GET", "HEAD") and request.headers.get(CSRF_HEADER) != CSRF_VALUE:
            return web.json_response({"error": "Missing mail request header"}, status=403)
        try:
            return await handler(request)
        except MailError as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)
    return await handler(request)


async def folders(request):
    client = request.app[CLIENT]
    folder_list = await client.call("listFolders", {})
    if not client.accounts:
        client.accounts = await client.call("listAccounts", {})
    accounts = [{"id": a.get("id"), "name": a.get("name"), "type": a.get("type"), "identities": a.get("identities", [])}
                for a in client.accounts]
    return web.json_response({"folders": [{"name": f.get("name"), "path": f.get("path"), "type": f.get("type")} for f in folder_list],
                              "accounts": accounts, "signedOutSince": signed_out()})


async def messages(request):
    query = request.query
    offset, limit = int(query.get("offset", 0)), max(1, min(PAGE_LIMIT, int(query.get("limit", 50))))
    result = await request.app[CLIENT].call("getRecentMessages", {
        "folderPath": query["folder"], "daysBack": ALL_TIME_DAYS, "maxResults": limit, "offset": offset,
        "includeSubfolders": False, "unreadOnly": query.get("unread") == "1", "flaggedOnly": query.get("flagged") == "1"})
    return web.json_response(_page(result, offset, limit))


def register(app, client=None):
    app.middlewares.append(guard)
    if client is not None:
        app[CLIENT] = client
    app.router.add_get("/api/mail/folders", folders)
    app.router.add_get("/api/mail/messages", messages)
