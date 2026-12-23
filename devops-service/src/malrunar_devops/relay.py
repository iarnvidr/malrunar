"""A loopback relay that lets another container run stdio programs (typically MCP servers) inside this one.

A container that keeps the Azure CLI sign-in is often one nothing else can start processes in (there is no container
socket in the caller). The relay offers exactly one thing: a stdio pipe to a fresh program, chosen by NAME from a table
the consumer's adapter supplies. A client can never say what is executed, only which of those names.

    client connects to 127.0.0.1:<port>  (same network namespace as this container)
    client sends   <greeting> <service token>[ <name>]\\n     no name means the adapter's default program
    relay answers  OK\\n   and starts the program; from here the connection IS the child's stdin and stdout
    either side closing ends the other: the child's whole process group is killed and reaped

At most a fixed number of connections run at once (a sidecar's pids limit is small: a connection costs two threads and
the program's own processes); anything else is refused with `BUSY`. The relay never reads or logs what passes through
it, and a failed handshake (wrong token, unknown name, bad line, a program that cannot be set up) gets no explanation
beyond closing the connection. `relay_client.py` is the other end. It starts only when the consumer calls
ensure_started(programs). Standard library only.

    from malrunar_devops.relay import Program, ensure_started
    ensure_started({"tools": Program(lambda: ["/opt/example/tools-mcp"])}, default="tools")

Settings: MALRUNAR_DEVOPS_TOKEN_FILE (required), MALRUNAR_DEVOPS_RELAY_PORT (18394),
MALRUNAR_DEVOPS_RELAY_GREETING (MALRUNAR-RELAY), MALRUNAR_DEVOPS_RELAY_MAX_CONNECTIONS (8).
"""
from dataclasses import dataclass
import hmac
import os
import re
import select
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

from .service_token import current_token

HOST = "127.0.0.1"
DEFAULT_PORT = 18394
DEFAULT_GREETING = "MALRUNAR-RELAY"
DEFAULT_MAX_CONNECTIONS = 8
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
GREETING = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
HANDSHAKE_TIMEOUT = 5
MAX_AGE = 12 * 3600
REAP_WAIT = 5


@dataclass(frozen=True)
class Program:
    """What a name starts. Both callables run once per connection.

    command() returns the argv. setup(), when given, returns (environment, working directory) for the child; without it
    the child inherits this process's environment and directory."""
    command: Callable[[], list]
    setup: Optional[Callable[[], tuple]] = None


def read_line(connection, limit):
    data = b""
    while not data.endswith(b"\n"):
        chunk = connection.recv(1)
        if not chunk or len(data) >= limit:
            return None
        data += chunk
    return data


def stop_group(process):
    """End the child and anything it started, and always reap it."""
    if process is None or process.poll() is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        try:
            process.wait(REAP_WAIT)
            break
        except subprocess.TimeoutExpired:
            continue
    try:
        process.wait(REAP_WAIT)
    except subprocess.TimeoutExpired:
        pass


def requested_name(line, greeting, token, names, default):
    """The program name a greeting line asks for, or None when the token is wrong or the line is not one of the two
    accepted forms. Both token comparisons always run, in constant time."""
    body = line[len(greeting) + 1:].strip()
    expected = token.encode()
    whole = hmac.compare_digest(body, expected)
    head, space, name = body.rpartition(b" ")
    named = hmac.compare_digest(head, expected) and bool(space)
    if whole:
        return default
    if named and name.isascii() and name.decode() in names:
        return name.decode()
    return None


def serve_connection(connection, token_file, programs, default=None, greeting=DEFAULT_GREETING, max_age=MAX_AGE):
    connection.settimeout(HANDSHAKE_TIMEOUT)
    token = current_token(token_file)
    if not token:
        return
    line = read_line(connection, len(greeting) + len(token.encode()) + 40)
    if not line or not line.startswith(greeting.encode() + b" "):
        return
    name = requested_name(line, greeting, token, programs, default)
    if name is None:
        return
    try:
        program = programs[name]
        argv = program.command()
        environment, cwd = program.setup() if program.setup else (None, None)
    except Exception:                                # a program that cannot be set up: closed like a bad token
        return
    connection.sendall(b"OK\n")
    connection.settimeout(None)
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True, env=environment, cwd=cwd)
    ended = threading.Event()               # the client is gone (its half of the pipe closed)
    started = time.monotonic()

    def upstream():          # client -> child
        try:
            while True:
                data = connection.recv(65536)
                if not data:
                    break
                process.stdin.write(data)
                process.stdin.flush()
        except (OSError, ValueError):
            pass
        finally:
            ended.set()
            try:
                process.stdin.close()
            except OSError:
                pass

    # Two threads per connection (this one and `upstream`) and no timers: a sidecar's pids limit is small.
    threading.Thread(target=upstream, daemon=True).start()
    fd = process.stdout.fileno()
    gone_at = None
    try:
        while True:                                  # child -> client
            if select.select([fd], [], [], 1.0)[0]:
                data = os.read(fd, 65536)
                if not data:
                    break
                connection.sendall(data)
            if ended.is_set():                       # a child that does not end once its input is gone is stopped
                gone_at = gone_at or time.monotonic()
                if time.monotonic() - gone_at >= REAP_WAIT:
                    break
            if time.monotonic() - started >= max_age:
                break
    except OSError:
        pass
    finally:
        ended.set()
        stop_group(process)
        for pipe in (process.stdout, process.stdin):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class Relay(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, programs, token_file, default=None, greeting=DEFAULT_GREETING,
                 limit=DEFAULT_MAX_CONNECTIONS, max_age=MAX_AGE):
        if not programs or not all(NAME.fullmatch(name) for name in programs):
            raise ValueError("program names must be lower-case letters, digits and hyphens, at most 32")
        if default is not None and default not in programs:
            raise ValueError("the default program is not in the table")
        if not GREETING.fullmatch(greeting):
            raise ValueError("MALRUNAR_DEVOPS_RELAY_GREETING must be one word of letters, digits, . _ -")
        if limit < 1:
            raise ValueError("MALRUNAR_DEVOPS_RELAY_MAX_CONNECTIONS must be at least 1")
        self.programs, self.default, self.greeting = dict(programs), default, greeting
        self.token_file, self.max_age = token_file, max_age
        self.slots = threading.BoundedSemaphore(limit)
        super().__init__(address, socketserver.BaseRequestHandler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b"BUSY\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def finish_request(self, request, client_address):
        try:
            serve_connection(request, self.token_file, self.programs, self.default, self.greeting, self.max_age)
        except Exception:                            # one bad connection must not take the DevOps service down
            pass
        finally:
            self.slots.release()


_lock = threading.Lock()
_server = None


def _number(name, default, lowest, highest):
    text = os.environ.get(name) or str(default)
    if not text.isdigit() or not lowest <= int(text) <= highest:
        raise ValueError(f"{name} must be a number from {lowest} to {highest}")
    return int(text)


def ensure_started(programs, default=None):
    """Start the relay once per process and say whether it is up. Never raises: the DevOps service must not depend on
    it. `programs` maps each name a client may ask for to a Program; `default` is the one a greeting without a name
    starts (none: a name is required)."""
    global _server
    with _lock:
        if _server is not None:
            return True
        token_file = os.environ.get("MALRUNAR_DEVOPS_TOKEN_FILE")
        server = None
        try:
            if not token_file:
                raise ValueError("MALRUNAR_DEVOPS_TOKEN_FILE is not set")
            port = _number("MALRUNAR_DEVOPS_RELAY_PORT", DEFAULT_PORT, 1, 65535)
            limit = _number("MALRUNAR_DEVOPS_RELAY_MAX_CONNECTIONS", DEFAULT_MAX_CONNECTIONS, 1, 256)
            greeting = os.environ.get("MALRUNAR_DEVOPS_RELAY_GREETING") or DEFAULT_GREETING
            server = Relay((HOST, port), programs, token_file, default=default, greeting=greeting, limit=limit)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            _server = server
        except Exception as problem:  # no thread left, a badly typed table: the DevOps service goes on
            print(f"relay: not started: {problem}", file=sys.stderr)
            if server is not None:
                server.server_close()
        return _server is not None
