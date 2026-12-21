"""Local kill switch for OAuth access: subjects, OAuth clients or single tokens (jti) the gateway refuses at once.

The issuer (Authelia) stays the authority; this is for "stop it now" without waiting for the access token to expire or
for a change in the issuer's configuration. The file sits next to keys.json (0600, owner = the gateway user) and is
re-read when it changes. A file that cannot be trusted denies *every* OAuth token (API keys are unaffected).
"""
import json
import os
import re
import stat

import keystore

DENY_FILE = 'oauth-deny.json'
KINDS = ('subjects', 'clients', 'jtis')
VALUE_RE = re.compile(r'^[\x21-\x7e]{1,256}$')


class DenyList:
    def __init__(self, directory):
        self.directory = directory
        self.path = os.path.join(directory, DENY_FILE)
        self._signature = None
        self.sets = {kind: frozenset() for kind in KINDS}
        self.error = None

    def refresh(self):
        try:
            info = os.stat(self.path, follow_symlinks=False)
        except FileNotFoundError:
            self._signature, self.sets, self.error = None, {kind: frozenset() for kind in KINDS}, None
            return
        except OSError:
            self._signature, self.error = None, 'unreadable'
            return
        signature = (info.st_ino, info.st_mtime_ns, info.st_size, info.st_mode, info.st_uid)
        if signature == self._signature:
            return
        self._signature = signature
        try:
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError('untrusted file')
            with open(self.path, encoding='utf-8') as handle:
                data = json.load(handle)
            if data.get('version') != 1:
                raise ValueError('version')
            self.sets = {kind: frozenset(v for v in data.get(kind, []) if isinstance(v, str) and VALUE_RE.match(v))
                         for kind in KINDS}
            self.error = None
        except (OSError, ValueError, AttributeError, TypeError):
            self.error = 'corrupt'

    def blocked(self, subject='', client='', jti=''):
        self.refresh()
        if self.error is not None:
            return True
        return (subject in self.sets['subjects'] or (bool(client) and client in self.sets['clients'])
                or (bool(jti) and jti in self.sets['jtis']))


class DenyAdmin:
    def __init__(self, directory):
        self.reader = DenyList(directory)
        self.directory = directory

    def _load(self):
        try:
            with open(self.reader.path, encoding='utf-8') as handle:
                data = json.load(handle)
            return {kind: list(data.get(kind, [])) for kind in KINDS}
        except FileNotFoundError:
            return {kind: [] for kind in KINDS}

    def _save(self, sets):
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        keystore.atomic_write(self.directory, DENY_FILE, json.dumps({'version': 1, **{k: sorted(set(v)) for k, v in sets.items()}},
                                                                    indent=2))

    def change(self, kind, value, deny):
        if kind not in KINDS or not VALUE_RE.match(value):
            raise ValueError('not a valid subject, client id or token id')
        sets = self._load()
        values = set(sets[kind])
        changed = (value not in values) if deny else (value in values)
        values.add(value) if deny else values.discard(value)
        sets[kind] = sorted(values)
        self._save(sets)
        return changed

    def listing(self):
        return self._load()
