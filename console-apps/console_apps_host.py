"""The seam between the console-apps modules and the console that hosts them.

Everything the modules need to know about the host that is not a plain import
lives here, so the rest of the code names no product, host or variable prefix:

* settings: every setting is read from MALRUNAR_CONSOLE_APPS_<NAME> first. A host
  that already configures the modules through variables of its own (a fixed prefix
  in front of the same <NAME>) keeps working: the prefix is given in
  MALRUNAR_CONSOLE_APPS_ENV_PREFIX, or, when that is unset, found by looking for
  exactly one prefix in front of a known <NAME> (FLECTAR, RTEAMS, PWA_ORIGIN, ...)
  among the environment variables;
* what the host calls itself: its mail module's request header value is
  "<tag>-mail", so <tag> and the values for Flectar, Rusty Teams and the calendar
  routes come from the host's own constants;
* the two mail reads the Flectar mirror needs, folders_data() and list_messages(),
  built on the host's mail client object when the host has no such functions of its
  own (a host that has them is used directly);
* the host's view of a running call, for the call guard.

The interface the modules rely on is listed in the component's README ("Host
interface").
"""
import os
import re
import sys
from datetime import datetime, timezone

OWN_PREFIX = "MALRUNAR_CONSOLE_APPS_"
PREFIX_VARIABLE = OWN_PREFIX + "ENV_PREFIX"
KNOWN_NAMES = ("FLECTAR", "FLECTAR_DIR", "FLECTAR_MIRROR", "RTEAMS", "RTEAMS_DIR", "RTEAMS_BACKEND_URL",
               "RTEAMS_BACKEND_TOKEN", "PWA_ORIGIN")
_PREFIX_SHAPE = re.compile(r"[A-Z][A-Z0-9_]*_")
INTERFACE_VERSION = 1


def legacy_prefix(environ=None):
    """The host's own variable prefix ("" when it has none)."""
    environ = os.environ if environ is None else environ
    explicit = environ.get(PREFIX_VARIABLE)
    if explicit is not None:
        return explicit
    found = set()
    for key in environ:
        if key.startswith("MALRUNAR_"):
            continue
        for name in KNOWN_NAMES:
            if key.endswith(name):
                prefix = key[:-len(name)]
                if _PREFIX_SHAPE.fullmatch(prefix):
                    found.add(prefix)
    if len(found) > 1:
        _warn_once("several variable prefixes stand in front of known setting names (%s); none is used. Set %s to the host's prefix"
                   % (", ".join(sorted(found)), PREFIX_VARIABLE))
    return found.pop() if len(found) == 1 else ""


_WARNED = set()


def _warn_once(text):
    if text not in _WARNED:
        _WARNED.add(text)
        print("console-apps:", text, file=sys.stderr, flush=True)


def setting(name, default=None, environ=None):
    """MALRUNAR_CONSOLE_APPS_<name>, else <host prefix><name>, else default."""
    environ = os.environ if environ is None else environ
    if OWN_PREFIX + name in environ:
        return environ[OWN_PREFIX + name]
    prefix = legacy_prefix(environ)
    if prefix and prefix + name in environ:
        return environ[prefix + name]
    return default


def pop_setting(name, default=""):
    """Like setting(), and removes the variable (a secret that programs this process
    starts must not inherit)."""
    value = setting(name, default)
    os.environ.pop(OWN_PREFIX + name, None)
    prefix = legacy_prefix()
    if prefix:
        os.environ.pop(prefix + name, None)
    return value


def flag(name, default=False):
    value = setting(name)
    return default if value is None else value == "1"


# --- what the host calls itself ----------------------------------------------

def _host_value(module_name, attribute):
    module = sys.modules.get(module_name)
    if module is None:
        try:
            module = __import__(module_name)
        except ImportError:
            return None
    value = getattr(module, attribute, None)
    return value if isinstance(value, str) and value else None


def host_tag():
    """The host's short name for itself: the part of its request header value
    in front of the last "-" ("<tag>-mail", "<tag>-pwa", "<tag>-teams")."""
    for module_name in ("mail", "pwa", "teams"):
        value = _host_value(module_name, "CSRF_VALUE")
        if value and "-" in value:
            return value.rpartition("-")[0]
    return "console"


def host_stem():
    """The first word of the host's tag ("<stem>-...-mail"): what the host's own code names its JMAP account, its
    shared-account mailboxes ("<stem>account://") and its plain-text wrapper class ("<stem>-text") after. The
    ACCOUNT_STEM setting overrides it."""
    return setting("ACCOUNT_STEM") or host_tag().partition("-")[0]


def mail_csrf():
    return _host_value("mail", "CSRF_VALUE") or host_tag() + "-mail"


def calendar_csrf():
    return _host_value("teams", "CSRF_VALUE") or host_tag() + "-teams"


def app_csrf(name):
    """The X-Requested-With value of the module's own settings routes: "<tag>-<name>"."""
    return "%s-%s" % (host_tag(), name)


# --- origin --------------------------------------------------------------------

def request_origin(request):
    """The scheme and host this request arrived on (the scheme from X-Forwarded-Proto
    when a TLS proxy sets it)."""
    scheme = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() or request.scheme
    return "%s://%s" % (scheme, request.host)


def canonical_origin(request):
    """The origin the browser must be on: the host's own canonical origin when it has
    one (its pwa service), else the PWA_ORIGIN setting, else the one this request came on."""
    import pwa
    if pwa.STATE in request.app:
        origin = getattr(request.app[pwa.STATE], "origin", None)
        if origin:
            return origin.rstrip("/")
    configured = setting("PWA_ORIGIN")
    if configured:
        return configured.rstrip("/")
    return request_origin(request)


# --- the two mail reads of the mirror -----------------------------------------

def _mail():
    import mail
    return mail


def _page(result, offset, limit):
    if isinstance(result, list):
        return {"messages": result, "totalMatches": len(result), "offset": offset, "limit": limit, "hasMore": False}
    return {key: result.get(key) for key in ("messages", "totalMatches", "offset", "limit", "hasMore")}


async def folders_data(client):
    """What GET /api/mail/folders answers, read straight from the mail client: the
    host's own folders_data() when it has one."""
    mail = _mail()
    native = getattr(mail, "folders_data", None)
    if native is not None:
        return await native(client)
    folder_list = await client.call("listFolders", {})
    if not isinstance(folder_list, list):
        raise mail.MailError("The mail client returned no folder list")
    if not client.accounts:
        try:
            client.accounts = await client.call("listAccounts", {})
        except mail.MailError:
            client.accounts = []
    accounts = [{
        "id": account.get("id"),
        "name": account.get("name"),
        "type": account.get("type"),
        "identities": [
            {**identity, "accountId": account.get("id"), "accountName": account.get("name")}
            for identity in account.get("identities", [])
        ],
    } for account in client.accounts or []]
    identities = [identity for account in accounts for identity in account["identities"]]
    return {
        "folders": [{"name": f.get("name"), "path": f.get("path"), "type": f.get("type"),
                     "accountId": f.get("accountId"), "total": f.get("totalMessages", 0),
                     "unread": f.get("unreadMessages", 0), "depth": f.get("depth", 0)} for f in folder_list],
        "accounts": accounts,
        "identities": identities,
        "signedOutSince": mail.signed_out(),
        "checkedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


async def list_messages(client, folder, offset=0, limit=50, unread=False, flagged=False):
    """What GET /api/mail/messages answers for one page of a folder: the host's own
    list_messages() when it has one."""
    mail = _mail()
    native = getattr(mail, "list_messages", None)
    if native is not None:
        return await native(client, folder, offset, limit, unread, flagged)
    result = await client.call("getRecentMessages", {
        "folderPath": folder, "daysBack": getattr(mail, "ALL_TIME_DAYS", 36500), "maxResults": limit, "offset": offset,
        "includeSubfolders": False, "unreadOnly": unread, "flaggedOnly": flagged})
    return _page(result, offset, limit)


# --- calls ---------------------------------------------------------------------

DEFAULT_CALL_STATES = frozenset({"prejoin", "incoming", "ringing", "connecting", "connected"})


async def call_state(app):
    """(busy, reason) from the host's Teams call state; (False, reason) says why it
    could not be told (the host has no call support, or does not answer)."""
    import users
    try:
        import teams_call
    except ImportError:
        return False, "the host has no call support"
    client_key = getattr(teams_call, "CLIENT", None)
    get_state = getattr(teams_call, "get_state", None)
    if client_key is None or get_state is None or client_key not in app:
        return False, "the host has no call support"
    try:
        state = await get_state(app, users.DEFAULT_USER)
    except Exception as exc:     # the host's answer is not ours to explain: not busy, and say so
        return False, "the call state could not be read: %s" % type(exc).__name__
    if not isinstance(state, dict) or state.get("available") is not True:
        return False, "no call is visible"
    states = DEFAULT_CALL_STATES
    media = sys.modules.get("teams_media")
    if media is not None and isinstance(getattr(media, "CALL_STATES", None), (set, frozenset)):
        states = media.CALL_STATES
    value = state.get("state")
    if value in states:
        return True, "a call is %s" % value
    return False, "no call"
