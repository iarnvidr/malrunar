#!/usr/bin/env python3
"""Firefox length-framed native messaging -> fixed owner-only Unix HTTP route.

Only the installed extension can launch this host. No HTTP port, subprocess,
arbitrary path, method, command, cookie, password or token is accepted.
"""
import http.client
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import sys
import tempfile

MAX_MESSAGE = 128 * 1024
EXTENSION_ID = "teams-call-bridge@malrunar.invalid"
SESSION = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def runtime_dir():
    return os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/malrunar-teams-call-{os.getuid()}"


def socket_path():
    return Path(os.environ.get("MALRUNAR_TEAMS_CALL_SOCKET") or str(Path(runtime_dir()) / "teams-call.sock"))


def video_root():
    return Path(os.environ.get("MALRUNAR_TEAMS_CALL_VIDEO_DIR") or str(Path(runtime_dir()) / "teams-call-video"))


def read_exact(stream, length):
    data = bytearray()
    while len(data) < length:
        chunk = stream.read(length - len(data))
        if not chunk:
            if not data:
                return None
            raise ValueError("truncated native message")
        data.extend(chunk)
    return bytes(data)


def read_message(stream):
    size = read_exact(stream, 4)
    if size is None:
        return None
    length = struct.unpack("=I", size)[0]
    if length < 2 or length > MAX_MESSAGE:
        raise ValueError("invalid native message size")
    payload = read_exact(stream, length)
    if payload is None:
        raise ValueError("truncated native message")
    message = json.loads(payload)
    if not isinstance(message, dict) or message.get("type") not in {"exchange", "video-frame"}:
        raise ValueError("invalid native message")
    return message


def write_message(stream, message):
    data = json.dumps(message, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if len(data) > MAX_MESSAGE:
        raise ValueError("native response too large")
    stream.write(struct.pack("=I", len(data)))
    stream.write(data)
    stream.flush()


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=2)
        self.path = Path(path)

    def connect(self):
        info = self.path.lstat()
        parent = self.path.parent.lstat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077
                or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) & 0o077):
            raise ValueError("unsafe native socket")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


def exchange(message, path):
    body = json.dumps(message, separators=(",", ":"), ensure_ascii=True).encode()
    if len(body) > MAX_MESSAGE:
        raise ValueError("native message too large")
    connection = UnixHTTP(path)
    try:
        connection.request("POST", "/extension/exchange", body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = response.read(MAX_MESSAGE + 1)
        if response.status != 200 or len(data) > MAX_MESSAGE:
            raise ValueError("bridge exchange failed")
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("invalid bridge response")
        return value
    finally:
        connection.close()


def write_video_frame(message, root=None):
    root = video_root() if root is None else Path(root)
    if not root.is_absolute():
        raise ValueError("MALRUNAR_TEAMS_CALL_VIDEO_DIR must be absolute")
    session = message.get("sessionId")
    encoded = message.get("jpeg")
    if not isinstance(session, str) or not SESSION.fullmatch(session) or not isinstance(encoded, str):
        raise ValueError("invalid video frame")
    jpeg = base64.b64decode(encoded, validate=True)
    if len(jpeg) > 88 * 1024 or not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
        raise ValueError("invalid JPEG")
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe video directory")
    # Keep just the latest frame. The session digest prevents a reader from
    # consuming the preceding call's frame even between atomic writes.
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(hashlib.sha256(session.encode("ascii")).digest())
            file.write(jpeg)
            file.flush()
            os.replace(temporary, root / "latest")
        finally:
            temporary.unlink(missing_ok=True)


def main(argv=None, source=None, target=None):
    argv = sys.argv if argv is None else argv
    # Recovery/sign-in profiles receive the enterprise add-on policy too. Only
    # the normal shared work-browser launcher opts in to this bridge.
    if os.environ.get("MALRUNAR_TEAMS_CALL_BROWSER_BRIDGE") != "1":
        return 1
    # Firefox passes the manifest path then the calling add-on ID. Requiring
    # that ID also prevents accidental execution as a generic HTTP forwarder.
    if len(argv) != 3 or argv[2] != EXTENSION_ID:
        return 1
    source = sys.stdin.buffer if source is None else source
    target = sys.stdout.buffer if target is None else target
    while True:
        try:
            message = read_message(source)
            if message is None:
                return 0
            if message["type"] == "video-frame":
                try:
                    write_video_frame(message)
                except (OSError, ValueError):
                    pass  # The console rejects an absent or expired frame.
                continue
            try:
                response = exchange(message, socket_path())
            except (OSError, ValueError, http.client.HTTPException):
                response = {"ok": False, "requestId": message.get("requestId"), "error": "bridge-unavailable", "commands": []}
            write_message(target, response)
        except (OSError, ValueError, UnicodeDecodeError):
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
