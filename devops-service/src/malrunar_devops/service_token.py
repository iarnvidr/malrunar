"""The service token: one owner-only file, shared by the RPC service, the sign-in endpoint and the relay."""
import os
from pathlib import Path
import stat


def read_token(path):
    if not path or not Path(path).is_absolute():
        raise ValueError("MALRUNAR_DEVOPS_TOKEN_FILE is required.")
    with open(path, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("The service token must be an owner-only regular file.")
        token = stream.read(4097).strip()
    if not 32 <= len(token) <= 4096:
        raise ValueError("Invalid service token length.")
    return token


def current_token(path):
    """The token as it is in the file now, or "" when the file is missing or unfit (nothing then authenticates)."""
    try:
        return read_token(path)
    except (OSError, ValueError):
        return ""
