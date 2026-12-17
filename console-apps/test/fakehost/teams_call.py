"""Stand-in for the host's `teams_call` module: a client in app[CLIENT] and get_state(app, owner)."""
from aiohttp import web

CLIENT = web.AppKey("teams_call_client", object)


async def get_state(app, owner):
    """The call state of `owner`: a dict with "available" and "state" (the host's real one has more)."""
    return await app[CLIENT].state(owner)
