"""API keys for the MCP gateway. Stdlib only.

A key looks like `<prefix><id>.<secret>` (the prefix is a setting, `mcpgw_` by default): <id> is 8 random bytes in hex (public: it names the key in the key
file, the audit log and the admin CLI), <secret> is 32 random bytes in base64url (256 bits). Only
HMAC-SHA256(salt, secret) and the per-key random salt are stored, in a 0600 file owned by the user the
gateway runs as. The plaintext exists once, in the output of `create`/`rotate`; it is never written to a file or a log.

The gateway only reads the key file (it re-reads when the file changes, so a revoke is live at once). The admin
CLI is the only writer, under an exclusive flock, and replaces the file atomically. Last-used times are kept by
the gateway in a separate file so the two never write the same file.
"""
import fcntl
import functools
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
import time
from base64 import urlsafe_b64encode
from dataclasses import dataclass

DEFAULT_PREFIX = 'mcpgw_'
PREFIX_RE = re.compile(r'^[a-z][a-z0-9]{1,15}_$')
LABEL_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 ._:@/+-]{0,63}$')
KEYS_FILE = 'keys.json'
LAST_USED_FILE = 'last-used.json'
LOCK_FILE = 'keys.lock'
# Used to spend the same time on an unknown key id as on a known one.
_DUMMY_SALT = bytes(16)


@dataclass(frozen=True)
class Key:
    id: str
    label: str
    scopes: tuple            # MCP names, or ('*',)
    salt: str
    digest: str
    created: int
    expires: int | None = None
    revoked: int | None = None
    rotated_from: str | None = None
    readonly: bool = False       # may only see and call tools classified as read-only (enrich.is_read_only)
    path_token: bool = False     # may also be sent inside the URL path (for clients that cannot send a header)

    def active(self, now):
        return self.revoked is None and (self.expires is None or now < self.expires)

    def allows(self, mcp):
        return '*' in self.scopes or mcp in self.scopes

    def public(self):
        return {'id': self.id, 'label': self.label, 'scopes': list(self.scopes), 'created': self.created,
                'expires': self.expires, 'revoked': self.revoked, 'rotated_from': self.rotated_from,
                'readonly': self.readonly, 'path_token': self.path_token}


def _digest(salt, secret):
    return hmac.new(salt, secret.encode('ascii'), hashlib.sha256).hexdigest()


def check_prefix(prefix):
    """The key prefix, or ValueError: a lower-case letter, then letters and digits, ending in an underscore (3 to 17 characters)."""
    if not (isinstance(prefix, str) and PREFIX_RE.fullmatch(prefix)):
        raise ValueError('the key prefix must be a lower-case letter, then 1 to 15 lower-case letters or digits, then an underscore')
    return prefix


@functools.lru_cache(maxsize=16)
def token_re(prefix=DEFAULT_PREFIX):
    return re.compile('^' + re.escape(check_prefix(prefix)) + r'([0-9a-f]{16})\.([A-Za-z0-9_-]{43})$')


def new_token(prefix=DEFAULT_PREFIX):
    key_id = secrets.token_hex(8)
    secret = urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode('ascii')
    return key_id, secret, f'{check_prefix(prefix)}{key_id}.{secret}'


def parse_token(token, prefix=DEFAULT_PREFIX):
    """(id, secret) for a well-formed token, else None. Never raises on hostile input."""
    if not isinstance(token, str) or len(token) > 80:
        return None
    match = token_re(prefix).fullmatch(token)
    return (match.group(1), match.group(2)) if match else None


def _key_from_json(raw):
    return Key(id=raw['id'], label=raw['label'], scopes=tuple(raw['scopes']), salt=raw['salt'],
               digest=raw['hash'], created=int(raw['created']),
               expires=None if raw.get('expires') is None else int(raw['expires']),
               revoked=None if raw.get('revoked') is None else int(raw['revoked']),
               rotated_from=raw.get('rotated_from'),
               readonly=bool(raw.get('readonly', False)), path_token=bool(raw.get('path_token', False)))


def _key_to_json(key):
    return {'id': key.id, 'label': key.label, 'scopes': list(key.scopes), 'salt': key.salt, 'hash': key.digest,
            'created': key.created, 'expires': key.expires, 'revoked': key.revoked,
            'rotated_from': key.rotated_from, 'readonly': key.readonly, 'path_token': key.path_token}


def atomic_write(directory, name, text):
    """Write 0600, fsync, rename, fsync the directory."""
    fd, temporary = tempfile.mkstemp(prefix='.' + name + '.', dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, os.path.join(directory, name))
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class StoreUnavailable(Exception):
    """The key file exists but cannot be trusted (permissions, owner, corrupt). Everything is denied."""


class KeyReader:
    """Read side, used by the gateway. `refresh()` is cheap (one stat) and called per request."""

    def __init__(self, directory, prefix=DEFAULT_PREFIX):
        self.directory = directory
        self.prefix = check_prefix(prefix)
        self.path = os.path.join(directory, KEYS_FILE)
        self._signature = None
        self.keys = {}
        self.error = None        # None = usable; otherwise a short reason, never a secret

    def refresh(self):
        try:
            info = os.stat(self.path, follow_symlinks=False)
        except FileNotFoundError:
            self._signature, self.keys, self.error = None, {}, None
            return
        except OSError:
            self._signature, self.keys, self.error = None, {}, 'unreadable'
            return
        signature = (info.st_ino, info.st_mtime_ns, info.st_size, info.st_mode, info.st_uid)
        if signature == self._signature:
            return
        self._signature = signature
        try:
            if not stat.S_ISREG(info.st_mode):
                raise StoreUnavailable('not a regular file')
            if info.st_uid != os.geteuid():
                raise StoreUnavailable('owner is not the gateway user')
            if info.st_mode & 0o077:
                raise StoreUnavailable('key file is accessible to other users')
            dir_info = os.stat(self.directory)
            if dir_info.st_mode & 0o022:
                raise StoreUnavailable('key directory is writable by other users')
            with open(self.path, encoding='utf-8') as handle:
                data = json.load(handle)
            if data.get('version') != 1:
                raise StoreUnavailable('unknown version')
            keys = {}
            for raw in data['keys']:
                key = _key_from_json(raw)
                if key.id in keys or not re.fullmatch(r'[0-9a-f]{16}', key.id):
                    raise StoreUnavailable('bad key id')
                if not re.fullmatch(r'[0-9a-f]{32}', key.salt) or not re.fullmatch(r'[0-9a-f]{64}', key.digest):
                    raise StoreUnavailable('bad key record')
                keys[key.id] = key
            self.keys, self.error = keys, None
        except StoreUnavailable as problem:
            self.keys, self.error = {}, str(problem)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.keys, self.error = {}, 'corrupt'

    def authenticate(self, token, now=None):
        """The active Key for a valid token, else None. Constant-time in the secret; unknown ids cost the same."""
        now = time.time() if now is None else now
        parsed = parse_token(token, self.prefix)
        if parsed is None or self.error is not None:
            hmac.compare_digest(_digest(_DUMMY_SALT, 'x' * 43), 'x' * 64)
            return None
        key_id, secret = parsed
        key = self.keys.get(key_id)
        salt = bytes.fromhex(key.salt) if key else _DUMMY_SALT
        expected = key.digest if key else '0' * 64
        good = hmac.compare_digest(_digest(salt, secret), expected)
        return key if (good and key is not None and key.active(now)) else None

    def get(self, key_id):
        return self.keys.get(key_id)


class LastUsed:
    """Last-used times, flushed by the gateway at most every `interval` seconds."""

    def __init__(self, directory, interval=30.0, clock=time.time):
        self.directory = directory
        self.interval = interval
        self.clock = clock
        self.times = {}
        self._dirty = False
        self._flushed = 0.0

    def touch(self, key_id):
        self.times[key_id] = int(self.clock())
        self._dirty = True

    def flush(self, force=False):
        now = self.clock()
        if not self._dirty or (not force and now - self._flushed < self.interval):
            return
        self._flushed = now
        try:
            atomic_write(self.directory, LAST_USED_FILE, json.dumps(self.times, sort_keys=True))
            self._dirty = False
        except OSError:
            pass            # statistics only; never worth failing a request over


def read_last_used(directory):
    try:
        with open(os.path.join(directory, LAST_USED_FILE), encoding='utf-8') as handle:
            data = json.load(handle)
        return {str(key): int(value) for key, value in data.items()}
    except (OSError, ValueError, AttributeError):
        return {}


class KeyAdmin:
    """Write side, used by the admin CLI."""

    def __init__(self, directory, known_mcps, clock=time.time, prefix=DEFAULT_PREFIX, path_token_mcps=()):
        self.directory = directory
        self.known = set(known_mcps)
        self.prefix = check_prefix(prefix)
        self.path_token_mcps = set(path_token_mcps)      # the MCPs whose catalog entry has allow_path_token
        self.clock = clock

    def _ensure_directory(self):
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        info = os.stat(self.directory)
        if info.st_uid != os.geteuid():
            raise PermissionError('the key directory belongs to another user; run the admin command as the gateway user')
        os.chmod(self.directory, 0o700)

    def _locked(self):
        self._ensure_directory()
        lock = open(os.path.join(self.directory, LOCK_FILE), 'a+')
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        return lock

    def _load(self):
        path = os.path.join(self.directory, KEYS_FILE)
        if not os.path.exists(path):
            return []
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
        if data.get('version') != 1:
            raise ValueError('unknown key file version')
        return [_key_from_json(raw) for raw in data['keys']]

    def _save(self, keys):
        atomic_write(self.directory, KEYS_FILE,
                     json.dumps({'version': 1, 'keys': [_key_to_json(key) for key in keys]}, indent=2) + '\n')

    def _scopes(self, scopes):
        scopes = tuple(dict.fromkeys(scopes)) or ('*',)
        if '*' in scopes:
            return ('*',)
        unknown = [scope for scope in scopes if scope not in self.known]
        if unknown:
            raise ValueError(f'unknown MCP in scope: {", ".join(unknown)}; known: {", ".join(sorted(self.known))}')
        return scopes

    def _issue(self, keys, label, scopes, expires, rotated_from=None, readonly=False, path_token=False):
        key_id, secret, token = new_token(self.prefix)
        salt = secrets.token_bytes(16)
        # A key that may travel in a URL is always read-only: URLs end up in logs that headers do not.
        key = Key(id=key_id, label=label, scopes=scopes, salt=salt.hex(), digest=_digest(salt, secret),
                  created=int(self.clock()), expires=expires, rotated_from=rotated_from,
                  readonly=bool(readonly or path_token), path_token=bool(path_token))
        keys.append(key)
        return key, token

    def create(self, label, scopes=('*',), expires=None, readonly=False, path_token=False):
        if not LABEL_RE.fullmatch(label or ''):
            raise ValueError('label: 1-64 characters, letters, digits and . _ : @ / + - and spaces')
        scopes = self._scopes(scopes)
        if path_token:
            refused = [scope for scope in scopes if scope == '*' or scope not in self.path_token_mcps]
            if refused:
                allowed = ', '.join(sorted(self.path_token_mcps)) or 'none'
                raise ValueError('a key that may travel in a URL can only cover MCPs whose catalog entry sets allow_path_token, '
                                 f'and never all MCPs: name them with --scope (allowed: {allowed})')
        with self._locked():
            keys = self._load()
            key, token = self._issue(keys, label, scopes, expires, readonly=readonly, path_token=path_token)
            self._save(keys)
        return key, token

    def revoke(self, key_id):
        with self._locked():
            keys = self._load()
            for index, key in enumerate(keys):
                if key.id == key_id:
                    if key.revoked is None:
                        keys[index] = Key(**{**key.__dict__, 'revoked': int(self.clock())})
                        self._save(keys)
                    return keys[index]
        raise KeyError(key_id)

    def rotate(self, key_id, grace_seconds=0):
        """A new key with the same label and scope; the old one stops working after `grace_seconds`."""
        with self._locked():
            keys = self._load()
            old = next((key for key in keys if key.id == key_id), None)
            if old is None or not old.active(self.clock()):
                raise KeyError(key_id)
            new, token = self._issue(keys, old.label, old.scopes, old.expires, rotated_from=old.id,
                                     readonly=old.readonly, path_token=old.path_token)
            now = int(self.clock())
            index = keys.index(old)
            if grace_seconds > 0:
                end = now + int(grace_seconds)
                end = min(end, old.expires) if old.expires is not None else end
                keys[index] = Key(**{**old.__dict__, 'expires': end})
            else:
                keys[index] = Key(**{**old.__dict__, 'revoked': now})
            self._save(keys)
        return new, token

    def list(self):
        with self._locked():
            keys = self._load()
        used = read_last_used(self.directory)
        return [(key, used.get(key.id)) for key in keys]
