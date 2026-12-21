"""Stateless OAuth redirect relay between ChatGPT / claude.ai and the owner's provider (Authelia).

The provider matches redirect URIs exactly, but ChatGPT's callback is different for every connection. The relay stands in as the
provider's only redirect URI (`<gateway>/oauth/callback`) and sends the browser on to the client's own callback afterwards:

    client --/oauth/authorize--> relay --302--> provider (redirect_uri = relay callback, state = sealed original)
    provider --302 /oauth/callback?code&state--> relay --302--> client callback (original state, no `iss`)
    client --POST /oauth/token--> relay --> provider token endpoint (redirect_uri swapped), answer returned unchanged

Nothing is stored. The state that carries the client's callback and state is an HMAC-sealed blob (10 minutes); the key is one random
file in the gateway's secrets directory. The relay never issues, mints or inspects a token: the provider's answers pass through,
tokens keep `iss` = the provider and `aud` = the requested resource, and oidc.py validates them as before. Open-redirect safe: a
callback URL is only ever used after it matched the allow-list (facade.Facade.client_for), and the callback endpoint only redirects to a URL
found inside a state this gateway sealed.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import stat
import time
from urllib.parse import urlencode, urlsplit

STATE_TTL = 600.0
KEY_FILE = 'oauth-relay.key'
MAX_STATE = 2048
MAX_SEALED = 6000
MAX_FIELD = 2048
# Query parameters of the client's authorization request that are passed on to the provider, in this order.
PASS_ON = ('response_type', 'client_id', 'scope', 'code_challenge', 'code_challenge_method', 'resource', 'nonce', 'prompt')


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def load_or_create_key(directory):
    """The relay's HMAC key (32 random bytes, 0600, owner = this user), created on first use. None when it cannot be trusted."""
    path = os.path.join(directory, KEY_FILE)
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, 'w', encoding='ascii') as handle:
                handle.write(secrets.token_hex(32))
        info = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            return None
        with open(path, encoding='ascii') as handle:
            key = bytes.fromhex(handle.read().strip())
        return key if len(key) >= 32 else None
    except (OSError, ValueError):
        return None


class RelayError(Exception):
    """A request that must not be answered with a redirect. `reason` is a fixed audit code."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Relay:
    def __init__(self, *, facade, key, resources, clock=time.time):
        self.facade = facade
        self.key = key
        self.resources = frozenset(resources)             # the /mcp/<name> URLs a token may be requested for
        self.clock = clock

    @property
    def callback(self):
        return self.facade.base_url + '/oauth/callback'

    # --- sealed state --------------------------------------------------------------------------------------
    def seal(self, redirect_uri, state, client):
        payload = b64(json.dumps({'r': redirect_uri, 's': state, 'c': client, 'e': int(self.clock() + STATE_TTL)},
                                 separators=(',', ':')).encode())
        return payload + '.' + b64(hmac.new(self.key, payload.encode(), hashlib.sha256).digest())

    def unseal(self, sealed):
        """The dict inside a state this gateway sealed and that has not expired, else None."""
        if not isinstance(sealed, str) or len(sealed) > MAX_SEALED or sealed.count('.') != 1:
            return None
        payload, mac = sealed.split('.')
        try:
            good = hmac.compare_digest(unb64(mac), hmac.new(self.key, payload.encode(), hashlib.sha256).digest())
            data = json.loads(unb64(payload)) if good else None
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get('e'), (int, float)) or data['e'] < self.clock():
            return None
        if not all(isinstance(data.get(k), str) for k in ('r', 's', 'c')) or self.facade.client_for(data['r']) != data['c']:
            return None
        return data

    # --- /oauth/authorize ----------------------------------------------------------------------------------
    @staticmethod
    def single(params, name, limit=MAX_FIELD):
        """The one value of a parameter ('' when absent). A repeated or oversized parameter is refused."""
        values = params.getall(name, []) if hasattr(params, 'getall') else ([params[name]] if name in params else [])
        if len(values) > 1 or any(len(v) > limit for v in values):
            raise RelayError('param_' + name)
        return values[0] if values else ''

    def authorize(self, params, authorization_endpoint):
        """('redirect', url) for the browser. Raises RelayError when the request cannot be trusted to carry a redirect."""
        client, redirect_uri = self.single(params, 'client_id'), self.single(params, 'redirect_uri')
        state = self.single(params, 'state', MAX_STATE)
        if self.facade.client_for(redirect_uri) is None or client not in self.facade.clients \
                or self.facade.client_for(redirect_uri) != client:
            raise RelayError('redirect_uri')                        # never redirect to an unknown or mismatched callback
        fields = {name: self.single(params, name) for name in PASS_ON}

        def refuse(error, description):
            query = {'error': error, 'error_description': description}
            if state:
                query['state'] = state
            return 'redirect', redirect_uri + '?' + urlencode(query)
        if fields['response_type'] != 'code':
            return refuse('unsupported_response_type', 'only the authorization code flow is supported')
        if fields['code_challenge_method'] != 'S256' or not (43 <= len(fields['code_challenge']) <= 128):
            return refuse('invalid_request', 'PKCE with code_challenge_method S256 is required')
        if fields['resource'] not in self.resources:
            return refuse('invalid_target', 'resource must be one of this server\'s MCP URLs')
        query = {'redirect_uri': self.callback, 'state': self.seal(redirect_uri, state, client)}
        for name in PASS_ON:
            if fields[name]:
                query[name] = fields[name]
        return 'redirect', authorization_endpoint + ('&' if urlsplit(authorization_endpoint).query else '?') + urlencode(query)

    # --- /oauth/callback -----------------------------------------------------------------------------------
    def callback_redirect(self, params):
        """The client's own callback URL with the provider's code (or error) and the client's original state. No `iss`."""
        data = self.unseal(self.single(params, 'state', MAX_SEALED))
        if data is None:
            raise RelayError('state')
        query = {}
        code, error = self.single(params, 'code'), self.single(params, 'error', 256)
        if error:
            query['error'] = error
            description = self.single(params, 'error_description', 512)
            if description:
                query['error_description'] = description
        elif code:
            query['code'] = code
        else:
            raise RelayError('callback_empty')
        if data['s']:
            query['state'] = data['s']
        return data['r'] + '?' + urlencode(query)

    # --- /oauth/token --------------------------------------------------------------------------------------
    def token_form(self, form):
        """The form to send to the provider's token endpoint, or (error, description) when the request is not relayed."""
        grant = self.single(form, 'grant_type')
        client = self.single(form, 'client_id')
        if client not in self.facade.clients:
            return None, ('invalid_client', 'unknown client')
        resource = self.single(form, 'resource')
        if resource and resource not in self.resources:
            return None, ('invalid_target', 'unknown resource')
        out = {'grant_type': grant, 'client_id': client}
        if grant == 'authorization_code':
            code, verifier, redirect_uri = (self.single(form, name) for name in ('code', 'code_verifier', 'redirect_uri'))
            if not code or not 43 <= len(verifier) <= 128:
                return None, ('invalid_request', 'code and a code_verifier are required')
            if redirect_uri and self.facade.client_for(redirect_uri) != client:
                return None, ('invalid_grant', 'redirect_uri does not belong to this client')
            out.update(code=code, code_verifier=verifier, redirect_uri=self.callback)
        elif grant == 'refresh_token':
            token = self.single(form, 'refresh_token', 4096)
            if not token:
                return None, ('invalid_request', 'refresh_token is required')
            out['refresh_token'] = token
            scope = self.single(form, 'scope')
            if scope:
                out['scope'] = scope
        else:
            return None, ('unsupported_grant_type', 'authorization_code and refresh_token only')
        if resource:
            out['resource'] = resource
        return out, None
