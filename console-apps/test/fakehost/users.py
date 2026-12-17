"""Stand-in for the host's `users` module: only what console-apps relies on (see the README, "Host interface")."""
from pathlib import Path

DEFAULT_USER = "zzowner"
USERS = [DEFAULT_USER, "zzguest"]


def request_user(request):
    """The user named by the Remote-User header, or None when the host does not know them."""
    name = (request.headers.get("Remote-User") or "").strip().lower()
    return name if name in USERS else None


def user_dir(state_dir, user):
    """Per-user state: the owner's files are in the state directory itself."""
    return Path(state_dir) if user == DEFAULT_USER else Path(state_dir) / "users" / user
