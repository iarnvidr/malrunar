#!/usr/bin/env python3
"""MCP gateway: stdio MCP servers as Streamable HTTP MCP endpoints, protected by API keys or OAuth access tokens.

    POST   /mcp/<name>   JSON-RPC (one message or a batch); JSON or SSE answer; `initialize` opens a session
    POST   /mcp/<name> + <one-shot header>: 1   one request without a session: the gateway does the handshake, answers, ends the session
    POST   /mcp/<name>/<key>   the same, with the key in the path (only for keys created with --path-token; read-only)
    GET    /mcp/<name>   SSE stream for server-initiated messages of a session
    DELETE /mcp/<name>   end a session
    GET    /health       liveness, loopback only, no secrets

Every session owns a fresh stdio child, started from the operator's catalog (catalog.py) as the user the gateway runs as,
so whatever sign-in the child relies on stays on this host and the client only ever holds an API key. Authentication is
Authorization: Bearer <key> or X-API-Key: <key>, never the URL. The gateway fails closed: a key file it cannot trust, an MCP
without a valid tool policy, or any doubt about a key, means 401/503 (or no start) and no child is started.

Stdlib + aiohttp (and `cryptography` when OAuth is on). Never logs payloads, tool arguments, results or stderr of a
child; the audit log holds key id, MCP, method, tool name and status.
"""
import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlsplit

from multidict import MultiDict

from aiohttp import ClientSession, ClientTimeout, web

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import catalog as catalog_module  # noqa: E402
import enrich  # noqa: E402
import facade as facade_module  # noqa: E402
import keystore  # noqa: E402
import oauthdeny  # noqa: E402
import oidc  # noqa: E402
import policy as policy_module  # noqa: E402
import relay as relay_module  # noqa: E402
import stateless  # noqa: E402
from limits import RateLimiter  # noqa: E402

LOG = logging.getLogger('mcp-gateway')
ENV_PREFIX = 'MALRUNAR_MCP_GATEWAY_'
EX_CONFIG = 78                    # sysexits EX_CONFIG: a missing or invalid setting
SESSION_HEADER = 'Mcp-Session-Id'
HEADER_RE = re.compile(r'^[A-Za-z][A-Za-z0-9-]{0,63}$')
TOOL_NAME_RE = re.compile(r'^[A-Za-z0-9_.:/-]{1,96}$')

# JSON-RPC error codes this gateway adds (server-defined range).
E_TIMEOUT, E_UNAVAILABLE, E_EXITED, E_BUSY, E_FORBIDDEN = -32001, -32002, -32003, -32004, -32005
PROTOCOL_HEADER = 'MCP-Protocol-Version'


class SettingError(ValueError):
    """A missing or invalid setting; the message names the environment variable."""


def _env_int(env, name, default):
    try:
        return int(env.get(name, default))
    except ValueError:
        raise SettingError(f'{name} must be an integer') from None


def _env_float(env, name, default):
    try:
        return float(env.get(name, default))
    except ValueError:
        raise SettingError(f'{name} must be a number') from None


def _env_list(env, name):
    return tuple(part.strip() for part in env.get(name, '').split(',') if part.strip())


def _env_json_strings(env, name):
    """An object of string values from a JSON setting ({} when unset)."""
    raw = env.get(name, '').strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        raise SettingError(f'{name} must be a JSON object of strings') from None
    if not (isinstance(value, dict) and all(isinstance(k, str) and k and '=' not in k and isinstance(v, str) for k, v in value.items())):
        raise SettingError(f'{name} must be a JSON object of strings')
    return value


@dataclass
class Config:
    host: str = '127.0.0.1'
    port: int = 18800
    instance: str = 'default'                 # named in /health and the start event of the audit log
    state_dir: str = ''                       # audit log (required)
    secrets_dir: str = ''                     # keys, OAuth deny list and relay key (required, private to the gateway user)
    catalog_file: str = ''                    # the operator's catalog (required)
    policy_dir: str = ''                      # <dir>/<mcp name>.json for every MCP without a `policy` path of its own
    key_prefix: str = 'mcpgw_'                # API keys look like <prefix><id>.<secret>
    scope_prefix: str = 'mcp:'                # OAuth scopes: <prefix><mcp>, <prefix>* and <prefix>write
    one_shot_header: str = 'X-MCP-One-Shot'
    widget_prefix: str = enrich.DEFAULT_WIDGET_PREFIX
    realm: str = 'mcp-gateway'                # the realm of WWW-Authenticate
    resource_name: str = 'MCP {mcp}'          # resource_name of the OAuth protected-resource metadata
    instructions: str = enrich.DEFAULT_INSTRUCTIONS   # `instructions` of an MCP whose server sent none; {description} = catalog text
    child_env: dict = field(default_factory=dict)     # added to the environment of every child unless the gateway's own sets the name
    protected_pid_files: tuple = ()           # a process group that holds one of these pids is never killed as a group
    mcps: tuple = ()                          # empty = all in the catalog
    max_body: int = 16 * 1024 * 1024          # request body
    max_message: int = 64 * 1024 * 1024       # one line from a child (screenshots, mail bodies)
    idle_timeout: float = 240.0               # a session with nothing in flight and no open stream is closed after this many seconds
    idle_timeouts: dict = field(default_factory=dict)   # per MCP, from MALRUNAR_MCP_GATEWAY_IDLE_TIMEOUT_<NAME> (name upper-cased, - becomes _)
    handshake_timeout: float = 60.0           # a session that never receives a request after `initialize` is closed after this long (0 = off)
    one_shot: bool = True                     # honour the one-shot header (a single request without a session)
    stateless: bool = False                   # serve MCP 2026-07-28 requests without a session (server/discover, per-request _meta); off by default
    stateless_mcps: tuple = ()                # limit the stateless front to these MCPs (empty = all, when stateless is on)
    list_cache_seconds: float = 300.0         # the filtered tools/list of a stateless endpoint is kept this long per (MCP, read-only)
    max_session_age: float = 12 * 3600.0
    sse_after: float = 10.0                   # answer as SSE when a request is still open after this long
    ping_interval: float = 20.0               # SSE keep-alive comment; Cloudflare drops silent origins at ~100 s
    max_sessions_per_key: int = 6
    max_inflight_per_session: int = 8
    max_inflight_per_key: int = 16
    key_rate_per_min: float = 300
    key_burst: float = 60
    ip_rate_per_min: float = 600
    ip_burst: float = 120
    fail_rate_per_min: float = 10             # failed authentications per client IP
    fail_burst: float = 10
    global_fail_rate_per_min: float = 120
    global_fail_burst: float = 120
    trusted_peers: tuple = ('127.0.0.1', '::1')
    allowed_origins: tuple = ()
    stop_grace: float = 3.0
    audit_stderr: bool = True
    reap_interval: float = 2.0
    enrich: bool = True                       # annotations, titles, structuredContent, image text, version negotiation
    widgets: bool = True                      # ui:// widget resources and the tool metadata that links them
    oidc_issuer: str = ''                     # OAuth 2.1: the OpenID Connect issuer whose access tokens are accepted ('' = off)
    oidc_base_url: str = ''                   # the public origin of the MCP endpoints, for example https://mcp.example.org
    oidc_jwks_url: str = ''                   # default: <issuer>/jwks.json
    oidc_userinfo_url: str = ''               # default: <issuer>/api/oidc/userinfo, used for the owner check by username/group
    oidc_owners: tuple = ()                   # subjects or usernames allowed; empty = anyone the issuer authorises
    oidc_groups: tuple = ()                   # groups allowed (from the issuer's userinfo)
    oidc_clients: tuple = ()                  # OAuth client ids allowed; empty = any client of the issuer
    oidc_facade: bool = False                 # RFC 8414 metadata, RFC 7591 registration and the stateless redirect relay
    oidc_redirects: str = ''                  # extra 'https-redirect-uri=client_id' pairs, comma separated
    register_rate_per_min: float = 10         # POST /oauth/register per client IP
    register_burst: float = 5
    relay_rate_per_min: float = 60            # /oauth/authorize, /oauth/callback and /oauth/token per client IP
    relay_burst: float = 30
    oidc_write: bool = False                  # tell clients to request <scope prefix>write as well (tokens may then use write tools)
    oidc_client_chatgpt: str = 'mcp-chatgpt'  # the client ids (registered at the issuer) the OAuth facade maps the two connectors to
    oidc_client_claude: str = 'mcp-claude'

    @classmethod
    def from_env(cls, env=None):
        """The settings from MALRUNAR_MCP_GATEWAY_* variables. SettingError names the variable that is missing or invalid."""
        env = os.environ if env is None else env
        p = ENV_PREFIX
        for required in ('STATE_DIR', 'SECRETS_DIR', 'CATALOG'):
            if not env.get(p + required, '').strip():
                raise SettingError(f'{p}{required} is required but not set')
        try:
            keystore.check_prefix(env.get(p + 'KEY_PREFIX', cls.key_prefix))
        except ValueError as problem:
            raise SettingError(f'{p}KEY_PREFIX: {problem}') from None
        try:
            oidc.check_scope_prefix(env.get(p + 'SCOPE_PREFIX', cls.scope_prefix))
        except ValueError as problem:
            raise SettingError(f'{p}SCOPE_PREFIX: {problem}') from None
        header = env.get(p + 'ONE_SHOT_HEADER', cls.one_shot_header)
        if not HEADER_RE.fullmatch(header):
            raise SettingError(f'{p}ONE_SHOT_HEADER must be an HTTP header name (letters, digits and dashes)')
        for client_setting in ('OIDC_CLIENT_CHATGPT', 'OIDC_CLIENT_CLAUDE'):
            if not facade_module.CLIENT_ID_RE.fullmatch(env.get(p + client_setting, 'x')):
                raise SettingError(f'{p}{client_setting} must be an OAuth client id (letters, digits, dots, dashes, underscores)')
        return cls(
            host=env.get(p + 'HOST', cls.host), port=_env_int(env, p + 'PORT', cls.port),
            instance=env.get(p + 'INSTANCE', cls.instance),
            state_dir=env[p + 'STATE_DIR'].strip(), secrets_dir=env[p + 'SECRETS_DIR'].strip(),
            catalog_file=env[p + 'CATALOG'].strip(), policy_dir=env.get(p + 'POLICY_DIR', '').strip(),
            key_prefix=env.get(p + 'KEY_PREFIX', cls.key_prefix), scope_prefix=env.get(p + 'SCOPE_PREFIX', cls.scope_prefix),
            one_shot_header=header, widget_prefix=env.get(p + 'WIDGET_URI_PREFIX', cls.widget_prefix).rstrip('/'),
            realm=env.get(p + 'REALM', cls.realm), resource_name=env.get(p + 'RESOURCE_NAME', cls.resource_name),
            instructions=env.get(p + 'INSTRUCTIONS', cls.instructions),
            child_env=_env_json_strings(env, p + 'CHILD_ENV'),
            protected_pid_files=_env_list(env, p + 'PROTECTED_PID_FILES'),
            mcps=_env_list(env, p + 'MCPS'),
            max_body=_env_int(env, p + 'MAX_BODY', cls.max_body),
            max_message=_env_int(env, p + 'MAX_MESSAGE', cls.max_message),
            idle_timeout=_env_float(env, p + 'IDLE_TIMEOUT', cls.idle_timeout),
            idle_timeouts={name[len(p + 'IDLE_TIMEOUT_'):].lower().replace('_', '-'): _env_float(env, name, 0) for name, value in env.items()
                           if name.startswith(p + 'IDLE_TIMEOUT_') and value.strip()},
            handshake_timeout=_env_float(env, p + 'HANDSHAKE_TIMEOUT', cls.handshake_timeout),
            one_shot=env.get(p + 'ONE_SHOT', '1') != '0',
            stateless=env.get(p + 'STATELESS', '0') == '1',
            stateless_mcps=_env_list(env, p + 'STATELESS_MCPS'),
            list_cache_seconds=_env_float(env, p + 'LIST_CACHE_SECONDS', cls.list_cache_seconds),
            max_session_age=_env_float(env, p + 'MAX_SESSION_AGE', cls.max_session_age),
            sse_after=_env_float(env, p + 'SSE_AFTER', cls.sse_after),
            ping_interval=_env_float(env, p + 'PING_INTERVAL', cls.ping_interval),
            max_sessions_per_key=_env_int(env, p + 'MAX_SESSIONS_PER_KEY', cls.max_sessions_per_key),
            max_inflight_per_session=_env_int(env, p + 'MAX_INFLIGHT_PER_SESSION', cls.max_inflight_per_session),
            max_inflight_per_key=_env_int(env, p + 'MAX_INFLIGHT_PER_KEY', cls.max_inflight_per_key),
            key_rate_per_min=_env_float(env, p + 'KEY_RATE_PER_MIN', cls.key_rate_per_min),
            key_burst=_env_float(env, p + 'KEY_BURST', cls.key_burst),
            ip_rate_per_min=_env_float(env, p + 'IP_RATE_PER_MIN', cls.ip_rate_per_min),
            ip_burst=_env_float(env, p + 'IP_BURST', cls.ip_burst),
            fail_rate_per_min=_env_float(env, p + 'FAIL_RATE_PER_MIN', cls.fail_rate_per_min),
            fail_burst=_env_float(env, p + 'FAIL_BURST', cls.fail_burst),
            global_fail_rate_per_min=_env_float(env, p + 'GLOBAL_FAIL_RATE_PER_MIN', cls.global_fail_rate_per_min),
            global_fail_burst=_env_float(env, p + 'GLOBAL_FAIL_BURST', cls.global_fail_burst),
            allowed_origins=_env_list(env, p + 'ALLOWED_ORIGINS'),
            stop_grace=_env_float(env, p + 'STOP_GRACE', cls.stop_grace),
            audit_stderr=env.get(p + 'AUDIT_STDERR', '1') != '0',
            reap_interval=_env_float(env, p + 'REAP_INTERVAL', cls.reap_interval),
            enrich=env.get(p + 'ENRICH', '1') != '0', widgets=env.get(p + 'WIDGETS', '1') != '0',
            oidc_issuer=env.get(p + 'OIDC_ISSUER', '').strip().rstrip('/'),
            oidc_base_url=env.get(p + 'OIDC_BASE_URL', '').strip().rstrip('/'),
            oidc_jwks_url=env.get(p + 'OIDC_JWKS_URL', '').strip(),
            oidc_userinfo_url=env.get(p + 'OIDC_USERINFO_URL', '').strip(),
            oidc_owners=_env_list(env, p + 'OIDC_OWNERS'),
            oidc_groups=_env_list(env, p + 'OIDC_GROUPS'),
            oidc_clients=_env_list(env, p + 'OIDC_CLIENTS'),
            oidc_write=env.get(p + 'OIDC_WRITE', '0') == '1',
            oidc_facade=env.get(p + 'OIDC_FACADE', '0') == '1',
            oidc_redirects=env.get(p + 'OIDC_REDIRECTS', '').strip(),
            oidc_client_chatgpt=env.get(p + 'OIDC_CLIENT_CHATGPT', cls.oidc_client_chatgpt),
            oidc_client_claude=env.get(p + 'OIDC_CLIENT_CLAUDE', cls.oidc_client_claude),
            register_rate_per_min=_env_float(env, p + 'REGISTER_RATE_PER_MIN', cls.register_rate_per_min),
            register_burst=_env_float(env, p + 'REGISTER_BURST', cls.register_burst),
            relay_rate_per_min=_env_float(env, p + 'RELAY_RATE_PER_MIN', cls.relay_rate_per_min),
            relay_burst=_env_float(env, p + 'RELAY_BURST', cls.relay_burst),
        )


class AuditLog:
    """One JSON line per request or lifecycle event: ids, names and statuses, never content."""

    ROTATE_BYTES = 20 * 1024 * 1024

    def __init__(self, directory, name='audit.jsonl', also_stderr=True):
        self.path = os.path.join(directory, name)
        self.directory = directory
        self.also_stderr = also_stderr
        self.ok = True
        self._size = 0
        self._open()

    def _open(self):
        try:
            os.makedirs(self.directory, mode=0o700, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            self._handle = os.fdopen(fd, 'a', encoding='utf-8')
            self._size = os.fstat(fd).st_size
            self.ok = True
        except OSError:
            self._handle = None
            self.ok = False

    def write(self, **record):
        record = {'ts': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), **record}
        line = json.dumps(record, separators=(',', ':'), sort_keys=False)
        if self.also_stderr:
            print(line, file=sys.stderr, flush=True)
        if self._handle is None:
            self._open()
        if self._handle is None:
            self.ok = False
            return False
        try:
            self._handle.write(line + '\n')
            self._handle.flush()
            self._size += len(line) + 1
            self.ok = True
            if self._size > self.ROTATE_BYTES:
                self._rotate()
            return True
        except OSError:
            self.ok = False
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None
            return False

    def close(self):
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None

    def _rotate(self):
        try:
            self._handle.close()
            for index in (2, 1):
                if os.path.exists(f'{self.path}.{index}'):
                    os.replace(f'{self.path}.{index}', f'{self.path}.{index + 1}')
            os.replace(self.path, self.path + '.1')
        except OSError:
            pass
        self._open()


def rpc_error(ident, code, message, data=None):
    error = {'code': code, 'message': message}
    if data is not None:
        error['data'] = data
    return {'jsonrpc': '2.0', 'id': ident, 'error': error}


def id_key(ident):
    return (type(ident).__name__, ident)


def valid_id(ident):
    return isinstance(ident, (str, int)) and not isinstance(ident, bool)


def classify(message):
    """'request' | 'notification' | 'response' | None for a decoded JSON-RPC message."""
    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
        return None
    if 'method' in message:
        if not isinstance(message['method'], str):
            return None
        if 'id' in message:
            return 'request' if valid_id(message['id']) else None
        return 'notification'
    if 'id' in message and valid_id(message['id']) and ('result' in message) != ('error' in message):
        return 'response'
    return None


def tool_name(message):
    if message.get('method') != 'tools/call':
        return None
    name = (message.get('params') or {}).get('name') if isinstance(message.get('params'), dict) else None
    return name if isinstance(name, str) and TOOL_NAME_RE.match(name) else ('?' if name is not None else None)


@dataclass
class RequestCtx:
    sse_ok: bool = False              # the client of this POST accepts text/event-stream
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)


class Session:
    def __init__(self, gateway, sid, key, definition, now):
        self.gateway = gateway
        self.sid = sid
        self.key_id = key.id
        self.definition = definition
        self.proc = None
        self.created = self.last_active = now
        self.pending = {}                 # idkey -> RequestCtx
        self.meta = {}                    # idkey -> (method, tool, requested protocol version) of what is in flight
        self.protocol = None              # negotiated MCP version, set by the initialize answer
        self.readonly = False             # the key may only use read-only tools
        self.child_resources = False      # the child advertises resources of its own
        self.oauth = (key.subject, key.client, '') if getattr(key, 'oauth', False) else None
        self.progress = {}                # progressToken -> RequestCtx
        self.ctxs = []                    # in-flight contexts, oldest first
        self.get_queue = None
        self.backlog = deque(maxlen=64)
        self.closed = False
        self.used = False                 # a request (or stream) arrived after `initialize`
        self.one_shot = False
        self.modern = False               # answers go back in the 2026-07-28 shape (resultType, ttlMs, cacheScope)
        self.close_reason = ''
        self.exit_code = None
        self.stderr_bytes = 0
        self._write_lock = asyncio.Lock()
        self._tasks = []
        self.sid_short = hashlib.sha256(sid.encode()).hexdigest()[:8]

    # --- child process ------------------------------------------------------------------------------------
    async def start(self, env):
        self.proc = await asyncio.create_subprocess_exec(
            *self.definition.argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env, start_new_session=True,
            limit=self.gateway.cfg.max_message)
        self._tasks = [asyncio.ensure_future(self._read_stdout()), asyncio.ensure_future(self._drain_stderr())]

    async def _drain_stderr(self):
        # Drained so the child never blocks on a full pipe; the content is neither kept nor logged.
        try:
            while True:
                chunk = await self.proc.stderr.read(65536)
                if not chunk:
                    return
                self.stderr_bytes += len(chunk)
        except Exception:
            return

    async def _read_stdout(self):
        reason = 'child_exit'
        try:
            while True:
                try:
                    line = await self.proc.stdout.readline()
                except ValueError:
                    reason = 'message_too_large'
                    break
                if not line:
                    break
                self._dispatch(line)
        except asyncio.CancelledError:
            raise
        except Exception:
            reason = 'reader_error'
        self.gateway.spawn(self.close(reason))

    def _dispatch(self, line):
        line = line.strip()
        if not line:
            return
        try:
            message = json.loads(line)
        except ValueError:
            return                              # not JSON-RPC (a stray log line); dropped, never logged
        kind = classify(message)
        if kind == 'response':
            key = id_key(message['id'])
            ctx = self.pending.pop(key, None)
            if ctx is not None:
                ctx.queue.put_nowait(('response', key, self.gateway.enrich_response(self, key, message)))
            return
        if kind not in ('request', 'notification'):
            return
        target = None
        if message.get('method') == 'notifications/progress':
            token = (message.get('params') or {}).get('progressToken') if isinstance(message.get('params'), dict) else None
            target = self.progress.get(json.dumps(token)) if token is not None else None
        if target is not None:
            target.queue.put_nowait(('event', message))
        elif self.get_queue is not None:
            self.get_queue.put_nowait(message)
        else:
            carrier = next((ctx for ctx in self.ctxs if ctx.sse_ok), None)
            if carrier is not None:
                carrier.queue.put_nowait(('event', message))
            else:
                self.backlog.append(message)

    async def send(self, message):
        data = (json.dumps(message, separators=(',', ':')) + '\n').encode()
        async with self._write_lock:
            if self.closed or self.proc is None or self.proc.stdin is None or self.proc.stdin.is_closing():
                raise ConnectionError('session closed')
            self.proc.stdin.write(data)
            try:
                await self.proc.stdin.drain()
            except (ConnectionError, BrokenPipeError) as problem:
                raise ConnectionError('session closed') from problem

    async def close(self, reason):
        if self.closed:
            return
        self.closed = True
        self.close_reason = reason
        gateway = self.gateway
        gateway.sessions.pop(self.sid, None)
        proc = self.proc
        if proc is not None:
            await self._terminate(proc)
            self.exit_code = proc.returncode
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        for ctx in list(self.pending.values()) + list(self.ctxs):
            ctx.queue.put_nowait(('dead', reason))
        self.pending.clear()
        if self.get_queue is not None:
            self.get_queue.put_nowait(None)
        gateway.audit.write(event='session_close', mcp=self.definition.name, key=self.key_id, sid=self.sid_short,
                            reason=reason, exit=self.exit_code, stderr_bytes=self.stderr_bytes,
                            age_s=int(time.monotonic() - self.created))

    async def _terminate(self, proc):
        grace = self.gateway.cfg.stop_grace
        group = proc.pid
        try:
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), grace)
        except asyncio.TimeoutError:
            leader_only = self._protected_in(group)
            self._signal(proc.pid if leader_only else group, signal.SIGTERM, leader_only)
            try:
                await asyncio.wait_for(proc.wait(), grace)
            except asyncio.TimeoutError:
                self._signal(proc.pid if leader_only else group, signal.SIGKILL, leader_only)
                await proc.wait()
        # The leader may be gone while helpers (a browser the package started) live on: the whole group goes.
        # Never when a protected process is in it (MALRUNAR_MCP_GATEWAY_PROTECTED_PID_FILES: a long-lived process that something
        # else started, which a session ending must not be able to take down).
        if self._alive(group) and not self._protected_in(group):
            self._signal(group, signal.SIGTERM)
            await asyncio.sleep(min(1.0, grace))
            self._signal(group, signal.SIGKILL)

    def _protected_in(self, group):
        for path in self.gateway.cfg.protected_pid_files:
            try:
                with open(path, encoding='ascii') as handle:
                    if os.getpgid(int(handle.read().strip())) == group:
                        return True
            except (OSError, ValueError):
                continue
        return False

    @staticmethod
    def _alive(group):
        try:
            os.killpg(group, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    @staticmethod
    def _signal(target, sig, leader_only=False):
        try:
            (os.kill if leader_only else os.killpg)(target, sig)
        except (ProcessLookupError, PermissionError):
            pass


def sse_event(message):
    return b'event: message\ndata: ' + json.dumps(message, separators=(',', ':')).encode() + b'\n\n'


class Gateway:
    def __init__(self, cfg, clock=time.monotonic):
        self.cfg = cfg
        self.clock = clock
        all_mcps = catalog_module.load(cfg.catalog_file or None)
        selected = cfg.mcps or tuple(all_mcps)
        missing = [name for name in selected if name not in all_mcps]
        if missing:
            raise ValueError(f'unknown MCP in {ENV_PREFIX}MCPS: {", ".join(missing)}')
        if not selected:
            raise ValueError(f'the catalog ({cfg.catalog_file or "none"}) defines no MCP: there is nothing to serve')
        self.mcps = {name: all_mcps[name] for name in selected}
        self.catalog = all_mcps
        self.policies = self._load_policies()
        self.list_cache = {}                       # (MCP name, read-only) -> (expires, result) of a stateless tools/list
        self.keys = keystore.KeyReader(cfg.secrets_dir, cfg.key_prefix)
        self.last_used = keystore.LastUsed(cfg.secrets_dir)
        self.audit = AuditLog(cfg.state_dir, also_stderr=cfg.audit_stderr)
        self.ip_limit = RateLimiter(cfg.ip_rate_per_min, cfg.ip_burst)
        self.key_limit = RateLimiter(cfg.key_rate_per_min, cfg.key_burst)
        self.fail_limit = RateLimiter(cfg.fail_rate_per_min, cfg.fail_burst)
        self.global_fail_limit = RateLimiter(cfg.global_fail_rate_per_min, cfg.global_fail_burst, max_keys=1)
        self.sessions = {}
        self.background = set()          # strong references: asyncio only holds tasks weakly
        self.inflight_by_key = {}
        self.started = time.time()
        self._http = None
        self._reaper = None
        self.deny = oauthdeny.DenyList(cfg.secrets_dir)
        self.verifier = self._make_verifier()
        self.relay = None
        self.facade = self._make_facade()
        self.register_limit = RateLimiter(cfg.register_rate_per_min, cfg.register_burst)
        self.global_register_limit = RateLimiter(cfg.register_rate_per_min * 6, cfg.register_burst * 4, max_keys=1)

    def _load_policies(self):
        """The tool policy of every served MCP. An MCP without a readable, valid policy file is not served: ValueError names the file."""
        cfg = self.cfg
        policies = {}
        for name, definition in self.mcps.items():
            path = definition.policy or (os.path.join(cfg.policy_dir, name + '.json') if cfg.policy_dir else '')
            if not path:
                raise ValueError(f'MCP {name} has no tool policy: set "policy" in its catalog entry or {ENV_PREFIX}POLICY_DIR')
            policies[name] = policy_module.load(path, name)         # ValueError names the file
        return policies

    def refusal(self, definition, readonly, message):
        """None when a message may go to the child, else (audit reason, text) for a tools/call the gateway refuses.

        Not part of the optional enrichment: it holds with cfg.enrich off, for every key, on every path that forwards a call."""
        if message.get('method') != 'tools/call':
            return None
        params = message.get('params')
        name = params.get('name') if isinstance(params, dict) else None
        policy = self.policies[definition.name]
        if not policy.known(name):
            return 'policy_unlisted', "This tool is not in this MCP's tool policy"
        if readonly and not policy.is_read(name):
            return 'readonly_key', 'This key is read-only: the tool can change data and is not offered to it'
        return None

    def refuse_calls(self, definition, readonly, messages, kinds, batch, fields):
        """A Response when any tools/call of the POST is refused (then nothing of it runs), else None."""
        refused = [self.refusal(definition, readonly, message) for message in messages]
        first = next((item for item in refused if item), None)
        if first is None:
            return None
        fields['reason'] = first[0]
        errors = [rpc_error(message['id'], E_FORBIDDEN, (item or ('', 'Not run: another request in this batch was refused'))[1])
                  for message, kind, item in zip(messages, kinds, refused) if kind == 'request']
        if not errors:
            return self.respond(202)                 # only notifications: nothing to answer, nothing forwarded
        return self.respond(200, errors if batch else errors[0])

    def _make_facade(self):
        cfg = self.cfg
        if not cfg.oidc_facade:
            return None
        if self.verifier is None:
            raise ValueError(f'{ENV_PREFIX}OIDC_FACADE needs {ENV_PREFIX}OIDC_ISSUER and the other OIDC settings')
        redirects = {**facade_module.default_redirects(cfg.oidc_client_chatgpt, cfg.oidc_client_claude),
                     **facade_module.parse_redirects(cfg.oidc_redirects)}
        made = facade_module.Facade(issuer=cfg.oidc_issuer, base_url=cfg.oidc_base_url, http_get=self.fetch_json,
                                    redirects=redirects, patterns=facade_module.default_patterns(cfg.oidc_client_chatgpt))
        key = relay_module.load_or_create_key(cfg.secrets_dir)
        if key is None:
            LOG.error('the OAuth relay key in %s cannot be created or is not private; /oauth/authorize and /oauth/token stay off',
                      cfg.secrets_dir)
        self.relay = None if key is None else relay_module.Relay(
            facade=made, key=key, resources=[self.verifier.resource(name) for name in self.mcps])
        self.relay_limit = RateLimiter(cfg.relay_rate_per_min, cfg.relay_burst)
        self.global_relay_limit = RateLimiter(cfg.relay_rate_per_min * 6, cfg.relay_burst * 4, max_keys=1)
        # Clients discover the registration endpoint through the metadata of the server the protected resource names.
        self.verifier.authorization_server = made.advertised_issuer
        return made

    def _make_verifier(self):
        cfg = self.cfg
        if not cfg.oidc_issuer:
            return None
        parsed = urlsplit(cfg.oidc_base_url)
        if parsed.scheme != 'https' or not parsed.netloc or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
            raise ValueError(f'{ENV_PREFIX}OIDC_BASE_URL must be the public https origin of the MCP endpoints')
        if urlsplit(cfg.oidc_issuer).scheme != 'https':
            raise ValueError(f'{ENV_PREFIX}OIDC_ISSUER must be an https URL')
        if not (cfg.oidc_owners or cfg.oidc_groups):
            raise ValueError(f'set {ENV_PREFIX}OIDC_OWNERS or {ENV_PREFIX}OIDC_GROUPS: OAuth access is for the named owners only')
        return oidc.Verifier(
            issuer=cfg.oidc_issuer, base_url=cfg.oidc_base_url, mcps=tuple(self.mcps), http_get=self.fetch_json,
            jwks_url=cfg.oidc_jwks_url or None, userinfo_url=cfg.oidc_userinfo_url or cfg.oidc_issuer + '/api/oidc/userinfo',
            owners=cfg.oidc_owners, groups=cfg.oidc_groups, client_ids=cfg.oidc_clients, request_write=cfg.oidc_write,
            deny=lambda subject, client, jti: self.deny.blocked(subject, client, jti), scope_prefix=cfg.scope_prefix,
            key_prefix=cfg.key_prefix, resource_name=cfg.resource_name)

    async def fetch_json(self, url, headers):
        """GET a small JSON document from the issuer (its signing keys, its userinfo). Never follows redirects."""
        if self._http is None:
            self._http = ClientSession(timeout=ClientTimeout(total=8), headers={'User-Agent': 'malrunar-mcp-gateway/1.0'})
        async with self._http.get(url, headers=headers, allow_redirects=False) as response:
            raw = await self.read_body(response, 1024 * 1024)
            if raw is None:
                return 0, None
            try:
                return response.status, json.loads(raw)
            except ValueError:
                return response.status, None

    # --- helpers ---------------------------------------------------------------------------------------------
    def spawn(self, coroutine):
        task = asyncio.ensure_future(coroutine)
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return task

    def client_ip(self, request):
        peer = (request.transport.get_extra_info('peername') or ('unknown',))[0] if request.transport else 'unknown'
        if peer in self.cfg.trusted_peers:
            for header in ('CF-Connecting-IP', 'X-Forwarded-For'):
                value = request.headers.get(header, '').split(',')[0].strip()
                if value:
                    try:
                        return str(ipaddress.ip_address(value))
                    except ValueError:
                        continue
        return peer

    def child_env(self):
        """The gateway's own environment without its settings, plus the configured defaults (MALRUNAR_MCP_GATEWAY_CHILD_ENV)
        for the names it does not set. Nothing is built in; the catalog entry's `env` is applied on top by the caller."""
        env = {k: v for k, v in os.environ.items() if not k.startswith(ENV_PREFIX)}
        for name, value in self.cfg.child_env.items():
            env.setdefault(name, value)
        return env

    def enrich_response(self, session, key, message):
        """The child's answer as the client's protocol era wants it: enriched (below), and for a stateless request in the
        2026-07-28 shape (resultType, and ttlMs and cacheScope on lists). Never part of the optional enrichment."""
        pending = session.meta.get(key)
        method = pending[0] if pending else None
        message = self.enrich_legacy(session, key, message)
        if session.modern and method and isinstance(message.get('result'), dict):
            ttl_ms = int(self.cfg.list_cache_seconds * 1000)
            result = stateless.modernize_result(method, message['result'], ttl_ms)
            message = {**message, 'result': result}
            if method == 'tools/list' and 'nextCursor' not in result and ttl_ms > 0:
                self.list_cache[(session.definition.name, bool(session.readonly))] = (time.monotonic() + self.cfg.list_cache_seconds, result)
        return message

    def enrich_legacy(self, session, key, message):
        """The child's answer plus what current clients can use (enrich.py); the child's own answer on any doubt."""
        info = session.meta.pop(key, None)
        if info is None:
            return message
        method, tool, requested = info
        policy = self.policies[session.definition.name]
        if method == 'tools/list' and 'result' in message:
            # Not part of the optional enrichment: a tool outside the policy is never listed, and a read-only key never sees
            # a tool it may not call, even with enrichment switched off. Every page of a paged listing passes here.
            try:
                result = policy_module.filter_tools(message['result'], policy, session.readonly)
            except Exception:
                result = {'tools': []}
            message = {**message, 'result': result}
        if not isinstance(message.get('result'), dict):
            return message
        result = message['result']
        if not self.cfg.enrich:
            return message
        try:
            if method == 'initialize':
                session.child_resources = 'resources' in (result.get('capabilities') or {})
                result, session.protocol = enrich.decorate_initialize(
                    result, requested, session.definition, self.cfg.widgets, self.cfg.instructions)
            elif method == 'tools/list':
                result = enrich.decorate_tools(result, session.protocol or enrich.LEGACY_VERSION, self.cfg.widgets, policy,
                                               self.cfg.widget_prefix)
            elif method == 'tools/call':
                result = enrich.decorate_call(tool or '', result, session.protocol or enrich.LEGACY_VERSION, policy)
            else:
                return message
            return {**message, 'result': result}
        except Exception:                                        # never let a presentation detail break a call
            LOG.warning('enrichment failed for %s', method)
            return message

    @staticmethod
    def respond(status, body=None, headers=None):
        headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', **(headers or {})}
        if body is None:
            return web.Response(status=status, headers=headers)
        return web.Response(status=status, body=json.dumps(body, separators=(',', ':')).encode(),
                            content_type='application/json', headers=headers)

    def http_error(self, status, message, code=-32000, headers=None, data=None):
        return self.respond(status, rpc_error(None, code, message, data), headers)

    def limited(self, status, message, limit, retry, code=E_BUSY, ident=None, **info):
        """A 429/503 that says which limit was hit and when to retry (body `error.data` and the Retry-After header)."""
        retry = max(1, int(retry))
        return self.respond(status, rpc_error(ident, code, message, {'limit': limit, 'retryAfterSeconds': retry, **info}),
                            {'Retry-After': str(retry)})

    def idle_limit(self, definition):
        return self.cfg.idle_timeouts.get(definition.name) or definition.idle_timeout or self.cfg.idle_timeout

    def retry_after(self, sessions, floor=5, ceiling=120):
        """Seconds until the first of `sessions` that nothing is using expires, bounded; `floor` when all are busy."""
        now = time.monotonic()
        waits = [self.idle_limit(s.definition) - (now - s.last_active) for s in sessions if not s.ctxs and s.get_queue is None]
        return min(ceiling, max(floor, int(min(waits)) + 1)) if waits else floor

    def record(self, **fields):
        return self.audit.write(event='request', **fields)

    # --- authentication and limits ----------------------------------------------------------------------------
    def extract_token(self, request):
        bearer = None
        authorization = request.headers.get('Authorization', '')
        parts = authorization.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == 'bearer':
            bearer = parts[1].strip()
        header_key = request.headers.get('X-API-Key', '').strip() or None
        if bearer and header_key and bearer != header_key:
            return None
        return bearer or header_key

    def challenge(self, name, error=None, scope=None):
        """The WWW-Authenticate value: with OAuth on it points clients at this MCP's protected-resource metadata (RFC 9728)."""
        parts = [f'realm="{self.cfg.realm}"']
        if self.verifier is not None:
            parts.append(f'resource_metadata="{self.verifier.metadata_url(name)}"')
            parts.append(f'scope="{scope or self.verifier.scope_for(name)}"')
        if error:
            parts.append(f'error="{error}"')
        return 'Bearer ' + ', '.join(parts)

    def oauth_failure(self, problem, name, ip, fields):
        """The HTTP answer for an access token that was refused. The reason is a fixed code; the token is never echoed."""
        fields['reason'] = 'oidc_' + problem.reason
        if problem.status == 503:
            return self.http_error(503, 'Authentication is unavailable', headers={'Retry-After': '10'})
        if problem.reason != 'expired' and self.fail_auth(ip):          # an expired token is a client about to refresh, not an attack
            return self.limited(429, 'Too many failed authentication attempts (per-address limit)', 'auth_failures', 60, code=-32000)
        if problem.reason == 'insufficient_scope':
            return self.http_error(403, 'This token does not grant this MCP', headers={
                'WWW-Authenticate': self.challenge(name, 'insufficient_scope')})
        if problem.status == 403:                                  # not the owner, or a client that is not allowed: a challenge would only loop
            return self.http_error(403, 'Forbidden')
        return self.http_error(401, 'Unauthorized', headers={'WWW-Authenticate': self.challenge(name, 'invalid_token')})

    async def handle_as_metadata(self, request):
        """RFC 8414 (and OIDC discovery) metadata of the registration facade: the provider's endpoints plus registration."""
        if self.facade is None or request.query_string:
            return self.http_error(404, 'Not found')
        allowed, retry = self.ip_limit.allow(self.client_ip(request))
        if not allowed:
            return self.http_error(429, 'Too many requests', headers={'Retry-After': str(int(retry) + 1)})
        doc = await self.facade.metadata(openid=request.path.endswith('openid-configuration'))
        if doc is None:
            return self.respond(503, {'error': 'temporarily_unavailable'}, {'Retry-After': '10'})
        return self.respond(200, doc, {'Cache-Control': 'public, max-age=300'})

    async def handle_register(self, request):
        """RFC 7591 registration that only ever returns a client that already exists at the provider. Stores nothing."""
        if self.facade is None:
            return self.http_error(404, 'Not found')
        ip = self.client_ip(request)
        fields = {'ip': ip, 'mcp': None, 'http': 'POST', 'auth': 'none', 'rpc': 'register'}
        started = time.monotonic()
        response = await self._register(request, ip, fields)
        fields.update(status=response.status, ms=int((time.monotonic() - started) * 1000))
        self.record(**fields)
        return response

    @staticmethod
    async def read_body(response, limit):
        """The whole body of an upstream response, or None when it is larger than `limit`. (StreamReader.read(n) may return a part.)"""
        chunks, total = [], 0
        async for chunk in response.content.iter_chunked(16384):
            total += len(chunk)
            if total > limit:
                return None
            chunks.append(chunk)
        return b''.join(chunks)

    @staticmethod
    async def read_capped(request, limit, timeout=10):
        """The request body (bytes), None when it exceeds `limit`, False when the client is too slow."""
        chunks, total = [], 0

        async def read_all():
            nonlocal total
            while True:                                           # StreamReader.read(n) may return less than the body
                chunk = await request.content.read(4096)
                if not chunk:
                    return True
                total += len(chunk)
                if total > limit:
                    return False
                chunks.append(chunk)
        try:
            complete = await asyncio.wait_for(read_all(), timeout)
        except asyncio.TimeoutError:
            return False
        return b''.join(chunks) if complete else None

    async def _register(self, request, ip, fields):
        def refuse(status, error, description, reason, headers=None):
            fields['reason'] = reason
            return self.respond(status, {'error': error, 'error_description': description}, headers)
        ok_ip, retry = self.register_limit.allow(ip)
        ok_all, _ = self.global_register_limit.allow('*')
        if not (ok_ip and ok_all):
            return refuse(429, 'temporarily_unavailable', 'too many registrations', 'register_rate',
                          {'Retry-After': str(int(retry) + 1 if not ok_ip else 30)})
        if request.query_string or not request.headers.get('Content-Type', '').lower().startswith('application/json'):
            return refuse(400, 'invalid_client_metadata', 'send a JSON body', 'register_format')
        if request.content_length is not None and request.content_length > facade_module.MAX_BODY:
            return refuse(413, 'invalid_client_metadata', 'request too large', 'register_size')
        raw = await self.read_capped(request, facade_module.MAX_BODY)
        if raw is None:
            return refuse(413, 'invalid_client_metadata', 'request too large', 'register_size')
        if raw is False:
            return refuse(408, 'invalid_client_metadata', 'request timed out', 'register_timeout')
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return refuse(400, 'invalid_client_metadata', 'the body is not JSON', 'register_format')
        status, document = self.facade.register(body)
        if status == 201:
            fields['client'] = document['client_id']
        else:
            fields['reason'] = 'register_' + document['error']
        return self.respond(status, document)

    # --- the redirect relay: /oauth/authorize, /oauth/callback, /oauth/token ------------------------------------
    PAGE = (b'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            b'<title>Sign-in request refused</title><p>This sign-in request was refused. Close this window and start again '
            b'from the application.</p>')

    def relay_page(self, status, headers=None):
        """A fixed error page. Nothing from the request is reflected, and nothing is redirected to."""
        return web.Response(status=status, body=self.PAGE, content_type='text/html', headers={
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer',
            'Content-Security-Policy': "default-src 'none'", **(headers or {})})

    def relay_allowed(self, request):
        ip = self.client_ip(request)
        ok_ip, retry = self.relay_limit.allow(ip)
        ok_all, _ = self.global_relay_limit.allow('*')
        return ip, ok_ip and ok_all, str(int(retry) + 1 if not ok_ip else 30)

    async def handle_relay(self, request):
        """Audit wrapper: reason, status and ip only. Query strings (codes, states) and bodies are never recorded."""
        if self.facade is None:
            return self.http_error(404, 'Not found')
        ip, allowed, retry = self.relay_allowed(request)
        fields = {'ip': ip, 'mcp': None, 'http': request.method, 'auth': 'none', 'rpc': request.path.rsplit('/', 1)[-1]}
        started = time.monotonic()
        if self.relay is None:
            fields['reason'] = 'relay_unavailable'
            response = self.respond(503, {'error': 'temporarily_unavailable'}, {'Retry-After': '60'})
        elif not allowed:
            fields['reason'] = 'relay_rate'
            response = self.relay_page(429, {'Retry-After': retry}) if request.method == 'GET' \
                else self.respond(429, {'error': 'temporarily_unavailable'}, {'Retry-After': retry})
        else:
            response = await getattr(self, '_relay_' + fields['rpc'])(request, fields)
        fields.update(status=response.status, ms=int((time.monotonic() - started) * 1000))
        self.record(**fields)
        return response

    @staticmethod
    def redirect(url):
        return web.Response(status=302, headers={'Location': url, 'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                                                 'X-Content-Type-Options': 'nosniff'})

    async def _relay_authorize(self, request, fields):
        doc = await self.facade.upstream()
        if doc is None:
            fields['reason'] = 'relay_upstream'
            return self.relay_page(503, {'Retry-After': '10'})
        try:
            kind, target = self.relay.authorize(request.query, doc['authorization_endpoint'])
        except relay_module.RelayError as error:
            fields['reason'] = 'authorize_' + error.reason
            return self.relay_page(400)
        fields['client'] = request.query.get('client_id')
        return self.redirect(target)

    async def _relay_callback(self, request, fields):
        try:
            return self.redirect(self.relay.callback_redirect(request.query))
        except relay_module.RelayError as error:
            fields['reason'] = 'callback_' + error.reason
            return self.relay_page(400)

    async def _relay_token(self, request, fields):
        def refuse(status, error, description, reason, headers=None):
            fields['reason'] = reason
            return self.respond(status, {'error': error, 'error_description': description}, headers)
        if request.method != 'POST':
            return refuse(405, 'invalid_request', 'POST only', 'token_method', {'Allow': 'POST'})
        if request.query_string or not request.headers.get('Content-Type', '').lower().startswith('application/x-www-form-urlencoded'):
            return refuse(400, 'invalid_request', 'send a form-encoded body', 'token_format')
        raw = await self.read_capped(request, relay_module.MAX_FIELD * 4)
        if raw is None or raw is False:
            return refuse(413 if raw is None else 408, 'invalid_request', 'request too large or too slow', 'token_size')
        try:
            form = MultiDict(parse_qsl(raw.decode('utf-8'), keep_blank_values=True, max_num_fields=32))
            outgoing, error = self.relay.token_form(form)
        except (UnicodeDecodeError, ValueError, relay_module.RelayError):
            return refuse(400, 'invalid_request', 'malformed request', 'token_format')
        if error:
            return refuse(400, error[0], error[1], 'token_' + error[0])
        doc = await self.facade.upstream()
        if doc is None:
            return refuse(503, 'temporarily_unavailable', 'the sign-in service is unavailable', 'relay_upstream', {'Retry-After': '10'})
        fields['client'] = outgoing['client_id']
        status, body = await self.post_form(doc['token_endpoint'], outgoing)
        if body is None:
            return refuse(502, 'temporarily_unavailable', 'the sign-in service did not answer', 'token_upstream')
        if status >= 400:
            fields['reason'] = 'token_upstream_' + str(status)
        return web.Response(status=status, body=body, content_type='application/json',
                            headers={'Cache-Control': 'no-store', 'Pragma': 'no-cache', 'X-Content-Type-Options': 'nosniff'})

    async def post_form(self, url, form):
        """POST a form to the provider's token endpoint. (status, raw JSON body) or (0, None). Never follows redirects, never logs."""
        if self._http is None:
            self._http = ClientSession(timeout=ClientTimeout(total=8), headers={'User-Agent': 'malrunar-mcp-gateway/1.0'})
        try:
            async with self._http.post(url, data=form, allow_redirects=False, timeout=ClientTimeout(total=10),
                                       headers={'Accept': 'application/json'}) as response:
                raw = await self.read_body(response, 65536)
                if raw is None:
                    return 0, None
                json.loads(raw)                                   # only a JSON answer is relayed, byte for byte
                return response.status, raw
        except (OSError, asyncio.TimeoutError, ValueError, UnicodeDecodeError):
            return 0, None
        except Exception as error:                                # aiohttp client errors; the message may name the url, not the body
            LOG.warning('token relay failed: %s', type(error).__name__)
            return 0, None

    async def handle_resource_metadata(self, request):
        """RFC 9728 protected-resource metadata, per MCP: /.well-known/oauth-protected-resource/mcp/<name>."""
        name = request.match_info.get('name', '')
        if self.verifier is None or name not in self.mcps or request.query_string:
            return self.http_error(404, 'Not found')
        return self.respond(200, self.verifier.protected_resource(name), {'Cache-Control': 'public, max-age=300'})

    def fail_auth(self, ip):
        """Count a failed authentication. True when the caller should now be answered 429."""
        ok_ip, _ = self.fail_limit.allow(ip)
        ok_global, _ = self.global_fail_limit.allow('*')
        return not (ok_ip and ok_global)

    # --- HTTP ------------------------------------------------------------------------------------------------
    async def handle_mcp(self, request):
        started = time.monotonic()
        name = request.match_info['name']
        ip = self.client_ip(request)
        fields = {'ip': ip, 'mcp': name if name in self.mcps else None, 'http': request.method}
        try:
            response = await self._handle_mcp(request, name, ip, fields)
        except asyncio.CancelledError:
            # The server dropped the handler because the client went away: still leave a line in the audit log.
            fields.update(status=0, reason='client_gone', ms=int((time.monotonic() - started) * 1000))
            fields.pop('audited', None)
            self.record(**fields)
            raise
        fields['status'] = response.status if response is not None else 0
        fields.setdefault('ms', int((time.monotonic() - started) * 1000))
        if not fields.get('audited'):
            fields.pop('audited', None)
            self.record(**fields)
        return response

    async def _handle_mcp(self, request, name, ip, fields):
        allowed, retry = self.ip_limit.allow(ip)
        if not allowed:
            fields['reason'] = 'ip_rate'
            return self.limited(429, 'Too many requests from this address (per-IP rate limit)', 'ip_rate', retry + 1, code=-32000,
                                ratePerMinute=int(self.cfg.ip_rate_per_min))
        if request.query_string:
            fields['reason'] = 'query'
            return self.http_error(400, 'Query strings are not accepted; send the key in a header')
        if name not in self.mcps:
            fields['reason'] = 'unknown_mcp'
            return self.http_error(404, 'Unknown MCP')
        origin = request.headers.get('Origin')
        if origin is not None and origin not in self.cfg.allowed_origins:
            fields['reason'] = 'origin'
            return self.http_error(403, 'Origin not allowed')
        if not self.audit.ok and not self.audit.write(event='audit_recovered'):
            fields['reason'] = 'audit_unavailable'
            return self.http_error(503, 'Service unavailable', headers={'Retry-After': '10'})
        self.keys.refresh()
        if self.keys.error is not None:
            fields['reason'] = 'keystore_' + self.keys.error.split()[0]
            return self.http_error(503, 'Authentication is unavailable', headers={'Retry-After': '10'})
        token = self.extract_token(request)
        via_path = False
        if token is None and request.match_info.get('token'):
            token, via_path = request.match_info['token'], True
        key = None
        if self.verifier is not None and token and not via_path and oidc.looks_like_jwt(token, self.cfg.key_prefix):
            # An OAuth access token (a JWT from the owner's identity provider). API keys never look like this.
            fields['auth'] = 'oauth'
            try:
                key = await self.verifier.verify(token, name)
            except oidc.OidcError as problem:
                return self.oauth_failure(problem, name, ip, fields)
            fields['key'] = key.id
            fields['client'] = key.client
        else:
            fields['auth'] = 'path' if via_path else 'header'
            parsed = keystore.parse_token(token, self.cfg.key_prefix) if token else None
            key = self.keys.authenticate(token) if token else None
            if key is not None and via_path and not key.path_token:
                key = None                                        # a header-only key never works from a URL
            if parsed:
                fields['key'] = parsed[0]
            if key is None:
                fields['reason'] = 'auth'
                limited = self.fail_auth(ip)
                if limited:
                    return self.limited(429, 'Too many failed authentication attempts (per-address limit)', 'auth_failures', 60, code=-32000)
                return self.http_error(401, 'Unauthorized', headers={'WWW-Authenticate': self.challenge(name, 'invalid_token' if token else None)})
        if not key.allows(name):
            fields['reason'] = 'scope'
            return self.http_error(403, 'This key is not allowed to use this MCP')
        allowed, retry = self.key_limit.allow(key.id)
        if not allowed:
            fields['reason'] = 'key_rate'
            return self.limited(429, 'Too many requests for this key (per-key rate limit)', 'key_rate', retry + 1, code=-32000,
                                ratePerMinute=int(self.cfg.key_rate_per_min))
        if not getattr(key, 'oauth', False):
            self.last_used.touch(key.id)
        definition = self.mcps[name]
        if self.inflight_by_key.get(key.id, 0) >= self.cfg.max_inflight_per_key:
            fields['reason'] = 'key_concurrency'
            return self.limited(429, 'Too many concurrent requests for this key (per-key concurrency limit)', 'key_concurrency', 2,
                                code=-32000, max=self.cfg.max_inflight_per_key)
        self.inflight_by_key[key.id] = self.inflight_by_key.get(key.id, 0) + 1
        try:
            if request.method == 'POST':
                return await self.handle_post(request, key, definition, fields)
            if request.method == 'GET':
                return await self.handle_get(request, key, definition, fields)
            if request.method == 'DELETE':
                return await self.handle_delete(request, key, definition, fields)
            fields['reason'] = 'method'
            return self.http_error(405, 'Method not allowed', headers={'Allow': 'GET, POST, DELETE'})
        finally:
            self.inflight_by_key[key.id] -= 1
            if not self.inflight_by_key[key.id]:
                del self.inflight_by_key[key.id]

    def find_session(self, request, key, definition):
        sid = request.headers.get(SESSION_HEADER, '')
        session = self.sessions.get(sid) if sid else None
        if session is None or session.key_id != key.id or session.definition.name != definition.name or session.closed:
            return None
        return session

    async def handle_post(self, request, key, definition, fields):
        if not request.headers.get('Content-Type', '').lower().startswith('application/json'):
            fields['reason'] = 'content_type'
            return self.http_error(415, 'Content-Type must be application/json')
        if request.content_length is not None and request.content_length > self.cfg.max_body:
            fields['reason'] = 'too_large'
            return self.http_error(413, 'Request body too large')
        try:
            raw = await asyncio.wait_for(request.read(), 60)
        except web.HTTPRequestEntityTooLarge:
            fields['reason'] = 'too_large'
            return self.http_error(413, 'Request body too large')
        except asyncio.TimeoutError:
            fields['reason'] = 'body_timeout'
            return self.http_error(408, 'Request body timed out')
        if len(raw) > self.cfg.max_body:
            fields['reason'] = 'too_large'
            return self.http_error(413, 'Request body too large')
        try:
            body = json.loads(raw)
        except ValueError:
            fields['reason'] = 'parse'
            return self.respond(400, rpc_error(None, -32700, 'Parse error'))
        batch = isinstance(body, list)
        messages = body if batch else [body]
        if not messages or len(messages) > 32:
            fields['reason'] = 'batch'
            return self.respond(400, rpc_error(None, -32600, 'Invalid batch'))
        kinds = [classify(message) for message in messages]
        if None in kinds:
            fields['reason'] = 'invalid_request'
            return self.respond(400, rpc_error(None, -32600, 'Invalid Request'))
        fields['method'] = ','.join(sorted({str(m.get('method', 'response')) for m in messages}))[:120]
        names = [tool_name(m) for m in messages if tool_name(m)]
        if names:
            fields['tool'] = names[0] if len(set(names)) == 1 else ','.join(sorted(set(names)))[:120]

        if self.stateless_for(definition) and any(stateless.is_modern(m, request.headers) for m in messages):
            return await self.handle_stateless(request, key, definition, messages, kinds, batch, fields)

        initialize = any(m.get('method') == 'initialize' for m in messages)
        if initialize:
            if len(messages) != 1 or kinds[0] != 'request':
                fields['reason'] = 'initialize_batch'
                return self.respond(400, rpc_error(None, -32600, 'initialize must be sent alone'))
            if request.headers.get(SESSION_HEADER):
                fields['reason'] = 'initialize_with_session'
                return self.respond(400, rpc_error(messages[0]['id'], -32600, 'Already initialized'))
            return await self.open_session(request, key, definition, messages[0], fields)
        session = self.find_session(request, key, definition)
        if (not request.headers.get(SESSION_HEADER) and self.cfg.one_shot and request.headers.get(self.cfg.one_shot_header) == '1'):
            return await self.handle_one_shot(request, key, definition, messages, kinds, batch, fields)
        if not request.headers.get(SESSION_HEADER):
            fields['reason'] = 'no_session'
            if any(m.get('method') == 'server/discover' for m in messages):
                # Clients of the newest protocol revision try this first; a 400 sends them to `initialize`.
                return self.respond(400, rpc_error(messages[0].get('id'), -32601, 'No server/discover here; send initialize',
                                                   {'supported': list(enrich.SUPPORTED_VERSIONS)}))
            return self.respond(400, rpc_error(None, -32000, f'Mcp-Session-Id header required (or send {self.cfg.one_shot_header}: 1 with one request)'))
        if session is None:
            fields['reason'] = 'session_unknown'
            return self.respond(404, rpc_error(None, -32000, 'Session not found; send initialize again'))
        announced = request.headers.get(PROTOCOL_HEADER)
        if self.cfg.enrich and announced and announced not in enrich.SUPPORTED_VERSIONS:
            fields['reason'] = 'protocol_version'
            return self.respond(400, rpc_error(None, -32600, f'Unsupported {PROTOCOL_HEADER}',
                                               {'supported': list(enrich.SUPPORTED_VERSIONS)}))
        session.last_active = time.monotonic()
        session.used = True
        return await self.post_to_session(request, session, key, messages, kinds, batch, fields)

    def stateless_for(self, definition):
        """True when requests of the 2026-07-28 era are served without a session for this MCP (MALRUNAR_MCP_GATEWAY_STATELESS=1, optionally per MCP)."""
        cfg = self.cfg
        return cfg.stateless and (not cfg.stateless_mcps or definition.name in cfg.stateless_mcps)

    def modern_error(self, problem, ident):
        return self.respond(problem.status, rpc_error(ident, problem.code, problem.message, problem.data))

    async def handle_stateless(self, request, key, definition, messages, kinds, batch, fields):
        """One MCP 2026-07-28 request, no session: checked against its headers (stateless.py), then answered here (server/discover)
        or run on a short-lived child, the same path as the one-shot header (limits, tool policy, read-only keys, audit all apply)."""
        fields['stateless'] = True
        if batch or len(messages) != 1:
            fields['reason'] = 'stateless_batch'
            return self.respond(400, rpc_error(None, stateless.E_INVALID_REQUEST, 'A request of this protocol revision is exactly one JSON-RPC message'))
        message, kind = messages[0], kinds[0]
        ident = message.get('id')
        if kind == 'response':
            fields['reason'] = 'stateless_response'
            return self.respond(400, rpc_error(None, stateless.E_INVALID_REQUEST, 'This revision has no client responses; send a new request'))
        if kind == 'notification':
            fields['rpc'] = 'accepted'
            return self.respond(202)
        method = message.get('method')
        try:
            stateless.validate(message, request.headers, enrich.SUPPORTED_VERSIONS)
            stateless.check_method(method)
        except stateless.StatelessError as problem:
            fields['reason'] = problem.reason
            return self.modern_error(problem, ident)
        if method == 'server/discover':
            fields['rpc'] = 'ok'
            result = stateless.discover_result(definition, enrich.SUPPORTED_VERSIONS, self.cfg.widgets,
                                               instructions_template=self.cfg.instructions)
            return self.respond(200, {'jsonrpc': '2.0', 'id': ident, 'result': result})
        params = message.get('params') if isinstance(message.get('params'), dict) else {}
        cached = self.list_cache.get((definition.name, bool(key.readonly)))
        if method == 'tools/list' and not params.get('cursor') and cached and cached[0] > time.monotonic():
            fields['rpc'] = 'ok'
            fields['cache'] = 'hit'
            return self.respond(200, {'jsonrpc': '2.0', 'id': ident, 'result': cached[1]})
        legacy = stateless.to_legacy(message)
        refused = self.refuse_calls(definition, key.readonly, [legacy], ['request'], False, fields)    # before a child is started
        if refused is not None:
            return refused
        session = await self.begin_one_shot(key, definition, fields, ident)
        if not isinstance(session, Session):
            return session
        session.modern = True
        try:
            return await self.post_to_session(request, session, key, [legacy], ['request'], False, fields)
        finally:
            self.spawn(session.close('one_shot'))

    async def handle_one_shot(self, request, key, definition, messages, kinds, batch, fields):
        """POST without a session and the one-shot header (`: 1`): start a child, do the handshake, answer, and end the session."""
        fields['one_shot'] = True
        if any(kind != 'request' for kind in kinds) or any(m.get('method') in ('initialize', 'ping') for m in messages):
            fields['reason'] = 'one_shot_shape'
            return self.respond(400, rpc_error(None, -32600, f'{self.cfg.one_shot_header} takes requests only (no initialize, notifications or responses)'))
        refused = self.refuse_calls(definition, key.readonly, messages, kinds, batch, fields)    # before a child is started
        if refused is not None:
            return refused
        session = await self.begin_one_shot(key, definition, fields, messages[0].get('id'))
        if not isinstance(session, Session):
            return session
        try:
            return await self.post_to_session(request, session, key, messages, kinds, batch, fields)
        finally:
            self.spawn(session.close('one_shot'))

    async def post_to_session(self, request, session, key, messages, kinds, batch, fields):
        refused = self.refuse_calls(session.definition, key.readonly, messages, kinds, batch, fields)
        if refused is not None:
            return refused
        if not batch and kinds[0] == 'request':
            local = enrich.local_answer(messages[0], self.cfg.widgets, session.child_resources, self.cfg.widget_prefix)
            if local is not None:
                fields['rpc'] = 'ok'
                if session.modern:
                    local = stateless.modernize_result(messages[0].get('method'), local, int(self.cfg.list_cache_seconds * 1000))
                return self.respond(200, {'jsonrpc': '2.0', 'id': messages[0]['id'], 'result': local})
        if all(kind != 'request' for kind in kinds):
            try:
                for message in messages:
                    await session.send(message)
            except ConnectionError:
                fields['reason'] = 'session_closed'
                return self.respond(404, rpc_error(None, -32000, 'Session closed; send initialize again'))
            fields['rpc'] = 'accepted'
            return self.respond(202)
        return await self.run_requests(request, session, messages, kinds, batch, fields)

    async def spawn_session(self, key, definition, fields, ident):
        """A new session with its child started, or the refusal to send (a Response). Checks the capacity limits first."""
        cfg = self.cfg
        live = [s for s in self.sessions.values() if s.definition.name == definition.name]
        if len(live) >= definition.max_sessions:
            fields['reason'] = 'mcp_capacity'
            idle = self.idle_limit(definition)
            return self.limited(
                503, f'{definition.name} is at its session limit ({len(live)} of {definition.max_sessions} sessions in use by all keys); '
                     f'try again shortly. A session is freed when its client sends DELETE or after {int(idle)} s without a request.',
                'mcp_sessions', self.retry_after(live), ident=ident, mcp=definition.name, open=len(live), max=definition.max_sessions,
                idleTimeoutSeconds=int(idle))
        mine = [s for s in self.sessions.values() if s.key_id == key.id]
        if len(mine) >= cfg.max_sessions_per_key:
            fields['reason'] = 'key_sessions'
            idle = self.idle_limit(definition)
            return self.limited(
                429, f'Too many open sessions for this key ({len(mine)} of {cfg.max_sessions_per_key}). Each one holds a running MCP '
                     f'process: end finished sessions with DELETE (Mcp-Session-Id) or send single requests with {cfg.one_shot_header}: 1; '
                     f'idle sessions are closed after {int(idle)} s.',
                'key_sessions', self.retry_after(mine), ident=ident, open=len(mine), max=cfg.max_sessions_per_key,
                idleTimeoutSeconds=int(idle))
        problem = await self.readiness(definition)
        if problem:
            fields['reason'] = 'not_ready'
            return self.respond(503, rpc_error(ident, E_UNAVAILABLE, problem, {'limit': 'not_ready', 'retryAfterSeconds': 10}),
                                {'Retry-After': '10'})
        session = Session(self, secrets.token_urlsafe(32), key, definition, time.monotonic())
        session.readonly = key.readonly
        self.sessions[session.sid] = session               # reserve the slot before the first await
        try:
            await session.start({**self.child_env(), **definition.env})
        except OSError:
            self.sessions.pop(session.sid, None)
            fields['reason'] = 'spawn_failed'
            return self.respond(503, rpc_error(ident, E_UNAVAILABLE, f'{definition.name} could not be started'),
                                {'Retry-After': '10'})
        self.audit.write(event='session_open', mcp=definition.name, key=key.id, sid=session.sid_short, ip=fields['ip'])
        return session

    async def open_session(self, request, key, definition, message, fields):
        session = await self.spawn_session(key, definition, fields, message['id'])
        if not isinstance(session, Session):
            return session
        try:
            return await self.run_requests(request, session, [message], ['request'], False, fields, initialize=True)
        except asyncio.CancelledError:
            # The client went away before it ever saw the session id, so nobody can use or delete this session.
            self.spawn(session.close('client_gone'))
            raise

    async def begin_one_shot(self, key, definition, fields, ident):
        """A session for a single request: the gateway does the handshake itself. The Session, or a Response to send."""
        session = await self.spawn_session(key, definition, fields, ident)
        if not isinstance(session, Session):
            return session
        session.one_shot = session.used = True
        try:
            version = enrich.SUPPORTED_VERSIONS[0]
            hello = {'jsonrpc': '2.0', 'id': 'one-shot', 'method': 'initialize',
                     'params': {'protocolVersion': version, 'capabilities': {}, 'clientInfo': {'name': 'mcp-gateway-one-shot', 'version': '1'}}}
            ctx = RequestCtx(sse_ok=False)
            key_ = id_key(hello['id'])
            session.pending[key_] = ctx
            session.meta[key_] = ('initialize', None, version)
            await session.send(hello)
            item = await asyncio.wait_for(ctx.queue.get(), definition.request_timeout)
            if item[0] != 'response' or 'error' in item[2]:
                raise ConnectionError('initialize failed')
            await session.send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        except (ConnectionError, asyncio.TimeoutError):
            fields['reason'] = 'one_shot_init_failed'
            self.spawn(session.close('initialize_failed'))
            return self.respond(503, rpc_error(ident, E_UNAVAILABLE, self.exit_message(session) if session.closed else
                                               f'{definition.name} did not complete its handshake'), {'Retry-After': '10'})
        except asyncio.CancelledError:
            self.spawn(session.close('client_gone'))
            raise
        finally:
            session.pending.pop(id_key('one-shot'), None)
        return session

    async def readiness(self, definition):
        """None when the MCP may start a session, else the text of the 503 answer (the entry's readiness probe failed)."""
        spec = definition.readiness
        if not spec:
            return None
        hint = definition.hint
        failure = None
        if spec['type'] == 'file':
            if not os.path.isfile(spec['path']):
                notes = ''.join(' ' + note['say'] for note in spec.get('notes', []) if os.path.exists(note['if_exists']))
                failure = spec.get('message', 'A file this MCP needs is missing.') + notes
        elif spec['type'] == 'http':
            try:
                expect = spec.get('expect_list')
                async with ClientSession(timeout=ClientTimeout(total=spec.get('timeout', 3))) as http:
                    async with http.get(spec['url']) as answer:
                        if answer.status >= 400:
                            raise OSError('the probe URL answered with an error status')
                        data = await answer.json(content_type=None) if expect is not None else None
                if expect is not None:
                    records = data.get(expect['key'], []) if isinstance(data, dict) else []
                    if not any(isinstance(record, dict) and all(record.get(k) == v for k, v in expect['match'].items())
                               for record in (records if isinstance(records, list) else [])):
                        failure = spec.get('message', 'The service this MCP needs does not report it as ready.')
            except Exception:
                failure = spec.get('unreachable', spec.get('message', 'The service this MCP needs is not answering.'))
        elif spec['type'] == 'tcp':
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection(spec['host'], spec['port']), spec.get('timeout', 3))
                writer.close()
            except (OSError, asyncio.TimeoutError):
                failure = spec.get('message', 'The service this MCP needs is not reachable.')
        return (failure + ' ' + hint).strip() if failure else None

    def timeout_for(self, definition, message):
        return definition.tool_timeout if message.get('method') == 'tools/call' else definition.request_timeout

    async def run_requests(self, request, session, messages, kinds, batch, fields, initialize=False):
        """Forward the requests of one POST and answer with JSON or, when it takes long or streams, SSE."""
        cfg = self.cfg
        definition = session.definition
        accept = request.headers.get('Accept', '').lower()
        wants_sse = 'text/event-stream' in accept
        sse_only = wants_sse and not ('application/json' in accept or '*/*' in accept)
        if len(session.ctxs) >= cfg.max_inflight_per_session:
            fields['reason'] = 'session_concurrency'
            if initialize:
                await session.close('rejected')
            return self.limited(429, 'Too many concurrent requests in this session (per-session limit)', 'session_concurrency', 2,
                                max=cfg.max_inflight_per_session)
        ctx = RequestCtx(sse_ok=wants_sse)
        order = []
        timeout = 0.0
        for message, kind in zip(messages, kinds):
            if kind == 'request':
                key = id_key(message['id'])
                if key in session.pending:
                    fields['reason'] = 'duplicate_id'
                    for earlier in order:
                        session.pending.pop(earlier, None)
                        session.meta.pop(earlier, None)
                    return self.respond(400, rpc_error(message['id'], -32600, 'Request id already in flight'))
                session.pending[key] = ctx
                params = message.get('params')
                session.meta[key] = (message.get('method'),
                                     params.get('name') if isinstance(params, dict) and isinstance(params.get('name'), str) else None,
                                     enrich.requested_version(message) if message.get('method') == 'initialize' else None)
                order.append(key)
                timeout = max(timeout, self.timeout_for(definition, message))
                params = message.get('params')
                token = (params.get('_meta') or {}).get('progressToken') if isinstance(params, dict) and isinstance(params.get('_meta'), dict) else None
                if token is not None:
                    session.progress[json.dumps(token)] = ctx
        session.ctxs.append(ctx)
        results = {}
        sse = None
        client_gone = False
        started = time.monotonic()
        deadline = started + timeout
        extra_headers = {SESSION_HEADER: session.sid} if initialize else {}
        rpc_status = []

        async def start_sse():
            nonlocal sse
            sse = web.StreamResponse(status=200, headers={
                'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache, no-transform', 'Connection': 'keep-alive',
                'X-Accel-Buffering': 'no', 'X-Content-Type-Options': 'nosniff', **extra_headers})
            await sse.prepare(request)

        async def cancel_unanswered():
            # The stream the answer would travel on is gone; tell the child, so it can stop work nobody will read.
            for key in order:
                if key not in results:
                    try:
                        await session.send({'jsonrpc': '2.0', 'method': 'notifications/cancelled',
                                            'params': {'requestId': key[1], 'reason': 'client disconnected'}})
                    except ConnectionError:
                        return

        async def emit(payload):
            nonlocal client_gone
            if client_gone:
                return
            try:
                await sse.write(payload)
            except (ConnectionError, RuntimeError, asyncio.CancelledError):
                client_gone = True
                self.spawn(cancel_unanswered())

        try:
            for message, kind in zip(messages, kinds):
                try:
                    await session.send(message)
                except ConnectionError:
                    if kind == 'request':
                        results.setdefault(id_key(message['id']), rpc_error(
                            message['id'], E_EXITED, self.exit_message(session)))
                        session.pending.pop(id_key(message['id']), None)
            if sse_only:
                await start_sse()
            waiting = {key for key in order if key not in results}
            while waiting:
                now = time.monotonic()
                if now >= deadline:
                    break
                wait = deadline - now
                if sse is not None:
                    wait = min(wait, cfg.ping_interval)
                elif wants_sse:
                    wait = min(wait, max(0.0, started + cfg.sse_after - now))
                try:
                    item = await asyncio.wait_for(ctx.queue.get(), max(wait, 0.001))
                except asyncio.TimeoutError:
                    if time.monotonic() >= deadline:
                        break
                    if sse is None:
                        await start_sse()
                    await emit(b': ping\n\n')
                    continue
                if item[0] == 'response':
                    _, key, message = item
                    waiting.discard(key)
                    results[key] = message
                    if sse is not None:
                        await emit(sse_event(message))
                elif item[0] == 'event':
                    if wants_sse:
                        if sse is None:
                            await start_sse()
                        await emit(sse_event(item[1]))
                elif item[0] == 'dead':
                    break
            failed = None
            for key in order:
                if key in results:
                    continue
                ident = key[1]
                if session.closed:
                    results[key] = rpc_error(ident, E_EXITED, self.exit_message(session))
                else:
                    failed = 'timeout'
                    results[key] = rpc_error(ident, E_TIMEOUT, (
                        f'{definition.name} did not answer within {int(timeout)} s and was stopped. '
                        + definition.hint).strip())
                if sse is not None:
                    await emit(sse_event(results[key]))
            if failed:
                self.spawn(session.close('timeout'))
        except asyncio.CancelledError:
            self.spawn(cancel_unanswered())              # the server dropped this handler: its client is gone
            raise
        finally:
            for key in order:
                session.pending.pop(key, None)
                session.meta.pop(key, None)
            for token in [t for t, c in session.progress.items() if c is ctx]:
                del session.progress[token]
            if ctx in session.ctxs:
                session.ctxs.remove(ctx)
            session.last_active = time.monotonic()
        for key in order:
            outcome = results[key]
            if 'error' in outcome:
                rpc_status.append('error:%s' % outcome['error'].get('code'))
            elif isinstance(outcome.get('result'), dict) and outcome['result'].get('isError') is True:
                rpc_status.append('tool_error')
            else:
                rpc_status.append('ok')
        fields['rpc'] = ','.join(rpc_status)
        if initialize and 'error' in results[order[0]]:
            self.spawn(session.close('initialize_failed'))
            extra_headers = {}
        if sse is not None:
            fields['sse'] = True
            if not client_gone:
                try:
                    await sse.write_eof()
                except (ConnectionError, RuntimeError):
                    pass
            return sse
        ordered = [results[key] for key in order]
        return self.respond(200, ordered if batch else ordered[0], extra_headers)

    def exit_message(self, session):
        definition = session.definition
        base = f'{definition.name} stopped before it answered'
        if session.close_reason == 'message_too_large':
            return base + ' (a reply was larger than the gateway allows).'
        code = f' (exit status {session.exit_code})' if session.exit_code not in (None, 0) else ''
        return f'{base}{code}. Start a new session. {definition.hint}'.strip()

    async def handle_get(self, request, key, definition, fields):
        fields['method'] = 'stream'
        if 'text/event-stream' not in request.headers.get('Accept', '').lower():
            fields['reason'] = 'accept'
            return self.http_error(406, 'Accept: text/event-stream required')
        session = self.find_session(request, key, definition)
        if session is None:
            fields['reason'] = 'session_unknown'
            return self.respond(404, rpc_error(None, -32000, 'Session not found; send initialize again'))
        session.used = True
        if session.get_queue is not None:
            session.get_queue.put_nowait(None)          # the newer stream replaces the older one
        queue = asyncio.Queue()
        session.get_queue = queue
        while session.backlog:
            queue.put_nowait(session.backlog.popleft())
        response = web.StreamResponse(status=200, headers={
            'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache, no-transform', 'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no', 'X-Content-Type-Options': 'nosniff'})
        await response.prepare(request)
        fields['audited'] = True
        self.record(**{**{k: v for k, v in fields.items() if k != 'audited'}, 'status': 200, 'rpc': 'stream_open'})
        started = time.monotonic()
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), self.cfg.ping_interval)
                except asyncio.TimeoutError:
                    session.last_active = time.monotonic()
                    await response.write(b': ping\n\n')
                    continue
                if item is None:
                    break
                await response.write(sse_event(item))
        except (ConnectionError, RuntimeError, asyncio.CancelledError):
            pass
        finally:
            if session.get_queue is queue:
                session.get_queue = None
        fields['ms'] = int((time.monotonic() - started) * 1000)
        fields['audited'] = False
        fields['rpc'] = 'stream_closed'
        try:
            await response.write_eof()
        except (ConnectionError, RuntimeError):
            pass
        return response

    async def handle_delete(self, request, key, definition, fields):
        fields['method'] = 'session_delete'
        session = self.find_session(request, key, definition)
        if session is None:
            fields['reason'] = 'session_unknown'
            return self.respond(404, rpc_error(None, -32000, 'Session not found'))
        await session.close('client_delete')
        return self.respond(204)

    async def handle_health(self, request):
        self.keys.refresh()
        info = {
            'status': 'ok' if self.keys.error is None and self.audit.ok else 'degraded',
            'instance': self.cfg.instance,
            'uptime_s': int(time.time() - self.started),
            'keys': 'ok' if self.keys.error is None else 'unavailable',
            'audit': 'ok' if self.audit.ok else 'unavailable',
            'mcps': {name: {'sessions': sum(1 for s in self.sessions.values() if s.definition.name == name),
                            'max_sessions': d.max_sessions} for name, d in self.mcps.items()},
        }
        return self.respond(200, info)

    # --- lifecycle -------------------------------------------------------------------------------------------
    async def reap(self):
        while True:
            await asyncio.sleep(self.cfg.reap_interval)
            now = time.monotonic()
            self.keys.refresh()
            for session in list(self.sessions.values()):
                key = self.keys.get(session.key_id)
                if session.oauth is not None and self.deny.blocked(*session.oauth):
                    await session.close('key_revoked')
                elif session.oauth is None and (self.keys.error is not None or key is None or not key.active(time.time())
                                                or not key.allows(session.definition.name)):
                    await session.close('key_revoked')
                elif not session.ctxs and session.get_queue is None and now - session.last_active > self.idle_limit(session.definition):
                    await session.close('idle')
                elif (not session.used and not session.ctxs and session.get_queue is None and self.cfg.handshake_timeout
                      and now - session.created > self.cfg.handshake_timeout):
                    await session.close('never_used')
                elif now - session.created > self.cfg.max_session_age:
                    await session.close('max_age')
            self.last_used.flush()

    def app(self):
        application = web.Application(client_max_size=self.cfg.max_body + 4096)
        application.router.add_route('*', '/mcp/{name}', self.handle_mcp)
        application.router.add_route('*', '/mcp/{name}/{token}', self.handle_mcp)
        application.router.add_get('/.well-known/oauth-protected-resource/mcp/{name}', self.handle_resource_metadata)
        application.router.add_get('/.well-known/oauth-authorization-server', self.handle_as_metadata)
        application.router.add_get('/.well-known/openid-configuration', self.handle_as_metadata)
        application.router.add_post('/oauth/register', self.handle_register)
        application.router.add_get('/oauth/authorize', self.handle_relay)
        application.router.add_get('/oauth/callback', self.handle_relay)
        application.router.add_route('*', '/oauth/token', self.handle_relay)
        application.router.add_get('/health', self.handle_health)
        application.on_startup.append(self._on_startup)
        application.on_cleanup.append(self._on_cleanup)
        return application

    async def _on_startup(self, _app):
        self._reaper = asyncio.ensure_future(self.reap())

    async def _on_cleanup(self, _app):
        if self._reaper:
            self._reaper.cancel()
        await asyncio.gather(*(s.close('shutdown') for s in list(self.sessions.values())), *list(self.background),
                             return_exceptions=True)
        self.last_used.flush(force=True)
        if self._http is not None:
            await self._http.close()
        self.audit.close()


async def serve(cfg, gateway=None):
    gateway = gateway or Gateway(cfg)
    runner = web.AppRunner(gateway.app(), access_log=None, handler_cancellation=False)
    await runner.setup()
    site = web.TCPSite(runner, cfg.host, cfg.port, reuse_address=True)
    await site.start()
    gateway.audit.write(event='start', instance=cfg.instance, mcps=sorted(gateway.mcps), port=cfg.port)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await runner.cleanup()


async def run(cfg):
    """Build the gateway and serve until a signal. A setting or file that cannot work is EX_CONFIG, with the reason on stderr."""
    try:
        gateway = Gateway(cfg)
    except (ValueError, OSError) as problem:
        print(f'mcp-gateway: configuration error: {problem}', file=sys.stderr)
        return EX_CONFIG
    await serve(cfg, gateway)
    return 0


def main():
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    try:
        cfg = Config.from_env()
    except ValueError as problem:
        print(f'mcp-gateway: configuration error: {problem}', file=sys.stderr)
        return EX_CONFIG
    return asyncio.run(run(cfg))


if __name__ == '__main__':
    raise SystemExit(main())
