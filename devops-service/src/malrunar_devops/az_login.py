"""Narrow, token-authenticated `az login` for a DevOps sidecar.

A container that keeps the Azure CLI sign-in is often one nothing else can start processes in, and the DevOps RPC has no
sign-in action. This standalone loopback endpoint (next to the RPC, same service token, same network namespace) starts
`az login --use-device-code` and reports its device code, so the sign-in can be completed from the consumer's own UI:

  POST /az-login   start (or join) a login; answers {state, code} once the code is known
  GET  /az-login   {state: idle|starting|waiting|complete|failed, code}
  GET  /az-token   {state: ok|expired|signed_out|unknown}: whether the stored Azure CLI login can still get an
                   access token for Azure DevOps (or the audience the consumer chose)
  GET  /az-token?scope=<name>   the same for one of the other fixed audiences (by default: powerbi)

Every request needs `Authorization: Bearer <service token>`. Only fixed fields leave this module: never az's output,
tokens or account details. It starts only when the consumer calls ensure_started(tenant). Standard library only.

Settings: MALRUNAR_DEVOPS_TOKEN_FILE (required), MALRUNAR_DEVOPS_AZ_LOGIN_PORT (18393),
MALRUNAR_DEVOPS_AZ (the `az` to run; default: the image's, else the one on PATH).
"""
import hmac
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .service_token import current_token

HOST = "127.0.0.1"
DEFAULT_PORT = 18393
IMAGE_AZ = "/opt/malrunar/devops-service/venv/bin/az"
CODE = re.compile(r"enter the code ([A-Z0-9-]{4,20}) to authenticate", re.IGNORECASE)
TENANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
LOGIN_TIMEOUT = 15 * 60  # the device code itself expires after 15 minutes
CODE_WAIT = 30
# A sidecar usually has a small pids limit that it shares with the DevOps service, so everything here is bounded:
# requests in flight, threads in the process, and az children per run.
MAX_REQUESTS = 8
THREAD_CAP = 48
REQUEST_TIMEOUT = 40  # seconds a connection may sit idle before its thread is released
REAP_WAIT = 5
DEVOPS_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"  # Azure DevOps, a public Microsoft resource id
POWERBI_RESOURCE = "https://analysis.windows.net/powerbi/api"  # the Fabric / Power BI audience
TOKEN_SCOPES = {"powerbi": POWERBI_RESOURCE}  # GET /az-token?scope=<name>; no scope means the main audience
TOKEN_TIMEOUT = 30
TOKEN_TTL = 60  # seconds a probe result is reused
TOKEN_STATES = ("ok", "expired", "signed_out", "unknown")
# What az says when the stored login can no longer renew (matched in memory, never returned).
EXPIRED_MARKERS = ("aadsts70043", "aadsts700082", "aadsts50173", "aadsts50076", "aadsts50079",
                   "interaction_required", "refresh token has expired", "has expired")
SIGNED_OUT_MARKERS = ("az login", "no subscription", "not logged in", "az account set")


def azure_binary():
    configured = os.environ.get("MALRUNAR_DEVOPS_AZ") or IMAGE_AZ
    if os.access(configured, os.X_OK):
        return configured
    return shutil.which("az")


def stop_group(process):
    """End the process and everything it started, and always reap it (no zombie, no orphan)."""
    if process is None:
        return
    if process.poll() is None:
        for target in (lambda: os.killpg(process.pid, signal.SIGKILL), process.kill):
            try:
                target()
                break
            except Exception:
                continue
    try:
        process.wait(timeout=REAP_WAIT)
    except Exception:
        pass


def run_group(command, timeout, **kwargs):
    """subprocess.run in its own process group: on a timeout (or any error) the whole group is killed and reaped."""
    process = subprocess.Popen(command, start_new_session=True, **kwargs)
    try:
        _, stderr = process.communicate(timeout=timeout)
    except BaseException:
        stop_group(process)
        raise
    finally:
        if process.poll() is None:
            stop_group(process)
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
    return subprocess.CompletedProcess(command, process.returncode, None, stderr)


class Login:
    """One `az login` at a time. State is plain data; output is never stored."""

    def __init__(self, tenant, popen=subprocess.Popen, binary=azure_binary):
        self.tenant, self.popen, self.binary = tenant, popen, binary
        self.lock = threading.Lock()
        self.state, self.code = "idle", ""
        self.process = None

    def snapshot(self):
        with self.lock:
            return {"state": self.state, "code": self.code}

    def start(self):
        with self.lock:
            if self.state in ("starting", "waiting"):
                return False
            if threading.active_count() >= THREAD_CAP:
                self.state, self.code = "failed", ""
                return False
            self.state, self.code = "starting", ""
        try:
            threading.Thread(target=self.run, daemon=True).start()
        except RuntimeError:
            # No thread to run it on: never leave "starting" behind (every later request would wait for nothing).
            self.finish("failed")
            return False
        return True

    def command(self):
        binary = self.binary()
        if not binary:
            return None
        # -o none: the account/subscription listing is never printed.
        return [binary, "login", "--use-device-code", "--tenant", self.tenant,
                "--allow-no-subscriptions", "-o", "none"]

    def finish(self, state):
        with self.lock:
            self.state, self.code = state, ""

    def run(self):
        command = self.command()
        if command is None:
            return self.finish("failed")
        process = None
        try:
            process = self.popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True,
                                 env={**os.environ, "AZURE_CORE_LOGIN_EXPERIENCE_V2": "off",
                                      "AZURE_CORE_COLLECT_TELEMETRY": "false"})
            self.process = process
            timer = threading.Timer(LOGIN_TIMEOUT, stop_group, (process,))
            timer.daemon = True
            timer.start()
            try:
                for line in process.stdout:
                    match = CODE.search(line)
                    if match:
                        with self.lock:
                            self.state, self.code = "waiting", match[1].upper()
                rc = process.wait()
            finally:
                timer.cancel()
            self.finish("complete" if rc == 0 else "failed")
        except Exception:
            self.finish("failed")
        finally:
            stop_group(process)  # whatever happened: no az (or child of it) outlives this run
            self.process = None


class TokenProbe:
    """Can the stored Azure CLI login still get an access token for one audience right now?

    Runs `az account get-access-token` with stdout discarded (that command prints the bearer token) and stderr read
    only to tell "expired" from "signed out". The answer is one of TOKEN_STATES; neither stream, nor any token, ever
    leaves this class. The result is cached briefly and one probe runs at a time.
    """

    def __init__(self, tenant, run=run_group, binary=azure_binary, clock=time.monotonic, ttl=TOKEN_TTL,
                 resource=DEVOPS_RESOURCE):
        self.tenant, self.run, self.binary, self.clock, self.ttl = tenant, run, binary, clock, ttl
        self.resource = resource
        self.lock = threading.Lock()
        self.cached = None  # (clock time, state)

    def command(self):
        binary = self.binary()
        if not binary:
            return None
        return [binary, "account", "get-access-token", "--tenant", self.tenant,
                "--resource", self.resource, "-o", "none"]

    def probe(self):
        command = self.command()
        if command is None:
            return "unknown"
        try:
            result = self.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, timeout=TOKEN_TIMEOUT, errors="replace", text=True,
                              env={**os.environ, "AZURE_CORE_COLLECT_TELEMETRY": "false"})
        except Exception:
            return "unknown"
        if result.returncode == 0:
            return "ok"
        text = str(result.stderr or "").lower()
        if any(marker in text for marker in EXPIRED_MARKERS):
            return "expired"
        if any(marker in text for marker in SIGNED_OUT_MARKERS):
            return "signed_out"
        return "unknown"

    def check(self):
        with self.lock:
            now = self.clock()
            if self.cached and now - self.cached[0] < self.ttl:
                return {"state": self.cached[1]}
            state = self.probe()
            self.cached = (self.clock(), state)
            return {"state": state}


def authorized(header, token_file):
    token = current_token(token_file)
    sent = header[7:] if header.startswith("Bearer ") else ""
    return bool(token) and hmac.compare_digest(sent.encode(), token.encode())


class BoundedServer(ThreadingHTTPServer):
    """One thread per request, but never more than MAX_REQUESTS at once: a flood (or a stuck client) is answered 503
    on the spot instead of using up the container's pids."""
    daemon_threads = True

    def __init__(self, *args, limit=MAX_REQUESTS, **kwargs):
        super().__init__(*args, **kwargs)
        self.slots = threading.BoundedSemaphore(limit)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.0 503 Busy\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()  # the thread could not be started
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def make_server(login, token_file, host=HOST, port=DEFAULT_PORT, token_probe=None, limit=MAX_REQUESTS,
                scope_probes=None):
    scope_probes = scope_probes or {}

    class Handler(BaseHTTPRequestHandler):
        server_version = "malrunar-az-login"
        timeout = REQUEST_TIMEOUT

        def log_message(self, *args):  # no access log: nothing of a request is kept
            pass

        def reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def check(self, path="/az-login"):
            if self.path.split("?", 1)[0] != path or (path != "/az-token" and "?" in self.path):
                self.reply(404, {"error": "Not found"})
            elif not authorized(self.headers.get("Authorization", ""), token_file):
                self.reply(401, {"error": "Unauthorized"})
            else:
                return True
            return False

        def do_GET(self):
            if self.path.split("?", 1)[0] == "/az-token" and token_probe is not None:
                if self.check("/az-token"):
                    query = self.path.partition("?")[2]
                    if not query:
                        self.reply(200, token_probe.check())
                    elif query.startswith("scope=") and query[6:] in scope_probes:
                        self.reply(200, scope_probes[query[6:]].check())
                    else:
                        self.reply(400, {"error": "Unknown scope"})
            elif self.check():
                self.reply(200, login.snapshot())

        def do_POST(self):
            if not self.check():
                return
            started = login.start()
            deadline = time.monotonic() + CODE_WAIT
            # Answer as soon as the code is known (or the login ended).
            while time.monotonic() < deadline:
                if login.snapshot()["state"] != "starting":
                    break
                time.sleep(0.2)
            self.reply(200 if started or login.snapshot()["state"] != "idle" else 409, login.snapshot())

    return BoundedServer((host, port), Handler, limit=limit)


_started = threading.Lock()
_server = None


def ensure_started(tenant, resource=DEVOPS_RESOURCE, scopes=None):
    """Start the endpoint once per process and say whether it is up. Never raises: the DevOps service must not depend
    on it. `tenant` is the Entra tenant to sign in to; `scopes` maps the names GET /az-token?scope= accepts to their
    audiences (default: TOKEN_SCOPES)."""
    global _server
    with _started:
        if _server is not None:
            return True
        token_file = os.environ.get("MALRUNAR_DEVOPS_TOKEN_FILE")
        server = None
        try:
            if not token_file:
                raise ValueError("MALRUNAR_DEVOPS_TOKEN_FILE is not set")
            if not isinstance(tenant, str) or not TENANT.fullmatch(tenant):
                raise ValueError("the tenant must be a tenant id or domain name")
            try:
                port = int(os.environ.get("MALRUNAR_DEVOPS_AZ_LOGIN_PORT") or DEFAULT_PORT)
                if not 0 < port < 65536:
                    raise ValueError
            except ValueError:
                raise ValueError("MALRUNAR_DEVOPS_AZ_LOGIN_PORT must be a port number") from None
            probes = {name: TokenProbe(tenant, resource=audience)
                      for name, audience in (TOKEN_SCOPES if scopes is None else scopes).items()}
            server = make_server(Login(tenant), token_file, port=port,
                                 token_probe=TokenProbe(tenant, resource=resource), scope_probes=probes)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            _server = server
        except Exception as problem:  # no thread left, a badly typed scopes table: the DevOps service goes on
            print(f"az-login: not started: {problem}", file=sys.stderr)
            if server is not None:
                server.server_close()
        return _server is not None
