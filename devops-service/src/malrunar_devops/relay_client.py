#!/usr/bin/env python3
"""stdio <-> a program that runs behind the relay (relay.py) in another container of the same network namespace.

Use it as the command of a stdio MCP server entry: `python3 relay_client.py [name]` gets a fresh program per session,
while the sign-in that program uses stays in the relay's container. Without a name the relay starts its default program.
This file is self-contained (standard library only): copy it into the calling image on its own.

Nothing is printed to stdout except what the program sends; problems go to stderr and the exit status.

Settings: MALRUNAR_DEVOPS_TOKEN_FILE (required: the service token file the relay also reads),
MALRUNAR_DEVOPS_RELAY_HOST (127.0.0.1; the token is sent in clear text, so keep it on loopback),
MALRUNAR_DEVOPS_RELAY_PORT (18394), MALRUNAR_DEVOPS_RELAY_GREETING (MALRUNAR-RELAY).

Exit status: 0 the program ended, 64 a bad argument, 69 the relay is not reachable or busy, 77 the service token is
unreadable or refused (or the relay does not know the name), 78 a missing or unusable setting.
"""
import os
import re
import socket
import sys
import threading
from pathlib import Path

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) > 1 or (argv and not NAME.fullmatch(argv[0])):
        print("usage: relay_client.py [name]", file=sys.stderr)
        return 64
    name = argv[0] if argv else ""
    label = f"relay {name}" if name else "relay"
    token_file = os.environ.get("MALRUNAR_DEVOPS_TOKEN_FILE")
    if not token_file:
        print(f"{label}: MALRUNAR_DEVOPS_TOKEN_FILE is not set", file=sys.stderr)
        return 78
    port = os.environ.get("MALRUNAR_DEVOPS_RELAY_PORT") or "18394"
    if not port.isdigit() or not 0 < int(port) < 65536:
        print(f"{label}: MALRUNAR_DEVOPS_RELAY_PORT must be a port number", file=sys.stderr)
        return 78
    host = os.environ.get("MALRUNAR_DEVOPS_RELAY_HOST") or "127.0.0.1"
    greeting = os.environ.get("MALRUNAR_DEVOPS_RELAY_GREETING") or "MALRUNAR-RELAY"
    try:
        token = Path(token_file).read_text().strip()
    except OSError:
        token = ""
    if not token:
        print(f"{label}: the service token file is missing or empty", file=sys.stderr)
        return 77
    try:
        connection = socket.create_connection((host, int(port)), timeout=5)
    except OSError:
        print(f"{label}: the relay is not reachable", file=sys.stderr)
        return 69
    answer = b""
    try:
        connection.sendall(f"{greeting} {token}{' ' if name else ''}{name}\n".encode())
        connection.settimeout(10)
        while not answer.endswith(b"\n") and len(answer) < 16:
            chunk = connection.recv(1)
            if not chunk:
                break
            answer += chunk
    except OSError:
        pass
    if answer == b"BUSY\n":
        print(f"{label}: the relay is busy", file=sys.stderr)
        return 69
    if answer != b"OK\n":
        print(f"{label}: the relay refused the connection", file=sys.stderr)
        return 77
    connection.settimeout(None)

    def pump_in():
        try:
            while True:
                data = os.read(0, 65536)
                if not data:
                    break
                connection.sendall(data)
        except OSError:
            pass
        try:
            connection.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    threading.Thread(target=pump_in, daemon=True).start()
    try:
        while True:
            data = connection.recv(65536)
            if not data:
                break
            view = memoryview(data)
            while view:
                view = view[os.write(1, view):]
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
