"""Stand-in for the host's `app` module: wires flectar and rteams the way the host's app.py does.

The three calls it makes into console-apps are the whole contract with the host's app.py:
    flectar.enabled() / flectar.register(app, state_dir, port) / flectar.page_config(request)
    rteams.enabled()  / rteams.register(app, state_dir)        / rteams.page_config(request)
The page config is the JSON in the page's template, with "<" escaped.
"""
import json
import os
from pathlib import Path

from aiohttp import web

import flectar
import mail
import pwa
import rteams
import users

FLECTAR = web.AppKey("flectar_registered", bool)
RTEAMS = web.AppKey("rteams_registered", bool)
INDEX = Path("/nonexistent/index.html")
PUSH_URL_FILE = "/nonexistent/push-url"
LISTEN_PORT = 8080


def state_dir():
    return os.environ.get("ZZHOST_STATE_DIR", "/nonexistent/state")


@web.middleware
async def require_authenticated_user(request, handler):
    if request.path == "/health":
        return await handler(request)
    if not request.headers.get("Remote-User"):
        return web.json_response({"error": "Authentication required"}, status=401)
    if not users.request_user(request):
        return web.json_response({"error": "No access"}, status=403)
    return await handler(request)


async def index(request):
    config = json.dumps({
        "user": users.request_user(request),
        **({"flectar": flectar.page_config(request)} if request.app.get(FLECTAR) else {}),
        **({"rteams": rteams.page_config(request)} if request.app.get(RTEAMS) else {}),
    }).replace("<", "\\u003c")
    return web.Response(text=INDEX.read_text().replace("__CONFIG__", config).replace("__TITLE__", "ZZ console"),
                        content_type="text/html")


def create_app(origin=None):
    """origin: what the host's pwa service holds as the console's canonical origin (None: no pwa service)."""
    app = web.Application(middlewares=[require_authenticated_user])
    if origin:
        app[pwa.STATE] = pwa.Service(origin)
    app.router.add_get("/", index)
    if mail.ENABLED:
        mail.register(app)
        if flectar.enabled():
            flectar.register(app, state_dir(), LISTEN_PORT)
            app[FLECTAR] = True
    if rteams.enabled():
        rteams.register(app, state_dir())
        app[RTEAMS] = True
    return app
