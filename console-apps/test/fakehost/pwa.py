"""Stand-in for the host's `pwa` module."""
from aiohttp import web

CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = "zz-console-pwa"
STATE = web.AppKey("pwa_service", object)


class Service:
    """What app[STATE] is: an object with the console's canonical origin."""

    def __init__(self, origin):
        self.origin = origin.rstrip("/")
