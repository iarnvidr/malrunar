"""OAuth 2.1 resource-server side of the gateway: validate access tokens issued by the owner's OpenID Connect provider.

The gateway is only a *resource server* (MCP authorization spec): it never issues tokens, never sees the user's password
and never forwards a client's token anywhere (no token passthrough). It trusts exactly one issuer, fetches that issuer's
signing keys, and checks every request's bearer token:

* the signature (RS256 or ES256 only; `none` and every HMAC algorithm are refused, the key comes from the issuer's JWKS and
  is picked by `kid`; an unknown `kid` makes one rate-limited refresh, which is how key rotation is picked up),
* `iss` equals the configured issuer, `exp` / `nbf` / `iat` within a small clock skew,
* `aud` contains the *exact* URL of the MCP being called (RFC 8707 audience binding: a token for one MCP is useless on another),
* the scope list, for per-MCP access (`<prefix><mcp>`, `<prefix>*`) and for the write permission (`<prefix>write`), where the
  prefix is a setting (`mcp:` by default),
* optionally the subject (or its username / groups, from the issuer's userinfo) against the owner allow-list.

Nothing here logs or returns a token. A token is checked on every request; an open SSE stream is not cut when its token
expires (it ends with the session's idle or maximum age), so a revoked principal is stopped with `oauth-deny`, which ends sessions.
"""
import asyncio
import base64
import binascii
import hashlib
import json
import re
import time

ALGORITHMS = ('RS256', 'ES256')
DEFAULT_SCOPE_PREFIX = 'mcp:'
SCOPE_PREFIX_RE = re.compile(r'^[a-z][a-z0-9._-]{0,31}:$')
MAX_TOKEN = 8192


class OidcError(Exception):
    """A token that is not acceptable. `reason` is a short fixed code (safe to audit); `status` 401, 403 or 503."""

    def __init__(self, reason, status=401):
        super().__init__(reason)
        self.reason = reason
        self.status = status


def b64url_decode(text):
    try:
        return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise OidcError('malformed') from None


def check_scope_prefix(prefix):
    """The scope prefix, or ValueError: a lower-case letter, then up to 31 of letters, digits, dot, dash, underscore, then a colon."""
    if not (isinstance(prefix, str) and SCOPE_PREFIX_RE.fullmatch(prefix)):
        raise ValueError('the scope prefix must start with a lower-case letter and end with a colon, for example "mcp:"')
    return prefix


def looks_like_jwt(token, key_prefix='mcpgw_'):
    """True for something shaped like a JWT. An API key of this gateway (it starts with the key prefix) never is."""
    return (isinstance(token, str) and token.count('.') == 2 and not token.startswith(key_prefix)
            and len(token) <= MAX_TOKEN)


def _int(value):
    return int.from_bytes(b64url_decode(value), 'big')


def public_key(jwk):
    """A cryptography public key from a JWK, or None for a key this gateway does not accept."""
    if jwk.get('use') not in (None, 'sig'):
        return None
    from cryptography.hazmat.primitives.asymmetric import ec, rsa      # imported late: API keys work without the library
    try:
        if jwk.get('kty') == 'RSA':
            key = rsa.RSAPublicNumbers(_int(jwk['e']), _int(jwk['n'])).public_key()
            return key if key.key_size >= 2048 else None
        if jwk.get('kty') == 'EC' and jwk.get('crv') == 'P-256':
            return ec.EllipticCurvePublicNumbers(_int(jwk['x']), _int(jwk['y']), ec.SECP256R1()).public_key()
    except (KeyError, ValueError, TypeError, OidcError):
        return None
    return None


def verify_signature(alg, key, signing_input, signature):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils
    try:
        if alg == 'RS256' and isinstance(key, rsa.RSAPublicKey):
            key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
            return True
        if alg == 'ES256' and isinstance(key, ec.EllipticCurvePublicKey):
            if len(signature) != 64:
                return False
            r, s = int.from_bytes(signature[:32], 'big'), int.from_bytes(signature[32:], 'big')
            key.verify(utils.encode_dss_signature(r, s), signing_input, ec.ECDSA(hashes.SHA256()))
            return True
    except (InvalidSignature, ValueError):
        return False
    return False


class Principal:
    """Who a valid token stands for. Duck-types keystore.Key so the gateway's limits, sessions and audit work unchanged."""
    path_token = False
    expires = None

    def __init__(self, ident, subject, client, scopes, mcps, readonly, label):
        self.id = ident
        self.subject = subject
        self.client = client
        self.scopes = scopes
        self.mcps = mcps                    # frozenset of MCP names, or {'*'}
        self.readonly = readonly
        self.label = label
        self.oauth = True

    def allows(self, mcp):
        return '*' in self.mcps or mcp in self.mcps


def principal_id(issuer, subject, client):
    digest = hashlib.sha256(f'{issuer}\0{subject}\0{client}'.encode()).hexdigest()
    return 'oauth_' + digest[:16]


class Verifier:
    """Validates bearer tokens of one issuer for the MCPs under one public base URL."""

    def __init__(self, *, issuer, base_url, mcps, http_get, jwks_url=None, userinfo_url=None, owners=(), groups=(),
                 client_ids=(), request_write=False, skew=30.0, jwks_ttl=600.0, jwks_min_refresh=30.0, jwks_stale=6 * 3600.0,
                 userinfo_ttl=60.0, clock=time.time, deny=None, scope_prefix=DEFAULT_SCOPE_PREFIX, key_prefix='mcpgw_',
                 resource_name='MCP {mcp}'):
        self.issuer = issuer.rstrip('/')
        self.base_url = base_url.rstrip('/')
        self.scope_prefix = check_scope_prefix(scope_prefix)
        self.scope_all = self.scope_prefix + '*'
        self.scope_write = self.scope_prefix + 'write'
        self.key_prefix = key_prefix
        self.resource_name = resource_name                    # `{mcp}` is replaced by the MCP name
        self.mcps = tuple(mcps)
        self.http_get = http_get                              # async (url, headers) -> (status, parsed JSON or None)
        self.jwks_url = jwks_url or self.issuer + '/jwks.json'
        self.userinfo_url = userinfo_url
        self.owners = frozenset(owners)                       # subjects or usernames allowed; empty = anyone the issuer lets in
        self.groups = frozenset(groups)
        self.client_ids = frozenset(client_ids)
        self.request_write = request_write                   # ask clients for <prefix>write too (default: read-only tokens)
        self.authorization_server = self.issuer              # what the protected-resource metadata names (the facade may change it)
        self.skew = skew
        self.jwks_ttl = jwks_ttl
        self.jwks_min_refresh = jwks_min_refresh
        self.jwks_stale = jwks_stale
        self.userinfo_ttl = userinfo_ttl
        self.clock = clock
        self.deny = deny                                      # callable (subject, client, jti) -> bool, the local kill switch
        self._keys = {}
        self._fetched = None
        self._attempted = None
        self._lock = asyncio.Lock()
        self._userinfo = {}

    # --- resource URLs -------------------------------------------------------------------------------------
    def resource(self, mcp):
        return f'{self.base_url}/mcp/{mcp}'

    def metadata_url(self, mcp=None):
        return f'{self.base_url}/.well-known/oauth-protected-resource' + (f'/mcp/{mcp}' if mcp else '')

    def scope_for(self, mcp):
        """The scope a client is told to request for this MCP."""
        wanted = [self.scope_prefix + mcp] + ([self.scope_write] if self.request_write else []) + ['openid', 'profile']
        if self.groups:
            wanted.append('groups')                           # the owner check by group reads it from the issuer's userinfo
        return ' '.join(wanted)

    def protected_resource(self, mcp):
        return {'resource': self.resource(mcp), 'authorization_servers': [self.authorization_server],
                'scopes_supported': self.scope_for(mcp).split(), 'bearer_methods_supported': ['header'],
                'resource_name': self.resource_name.replace('{mcp}', mcp)}

    # --- signing keys --------------------------------------------------------------------------------------
    async def _refresh(self, force):
        now = self.clock()
        async with self._lock:
            fresh = self._fetched is not None and now - self._fetched < self.jwks_ttl
            if fresh and not force:
                return
            if self._attempted is not None and now - self._attempted < self.jwks_min_refresh and self._keys:
                return                                        # never hammer the issuer, whatever the tokens say
            self._attempted = now
            try:
                status, body = await self.http_get(self.jwks_url, {'Accept': 'application/json'})
            except Exception:
                status, body = 0, None
            keys = {}
            if status == 200 and isinstance(body, dict) and isinstance(body.get('keys'), list):
                for jwk in body['keys']:
                    key = public_key(jwk) if isinstance(jwk, dict) else None
                    if key is not None and isinstance(jwk.get('kid'), str):
                        keys[jwk['kid']] = (key, jwk.get('alg'))
                if keys:
                    self._keys, self._fetched = keys, now
                    return
            if not self._keys or (self._fetched is not None and now - self._fetched > self.jwks_stale):
                self._keys = {}
                raise OidcError('issuer_unavailable', 503)

    async def _key_for(self, kid, alg):
        await self._refresh(force=False)
        entry = self._keys.get(kid)
        if entry is None:                                     # a rotated key: one refresh, rate limited
            await self._refresh(force=True)
            entry = self._keys.get(kid)
        if entry is None or (entry[1] not in (None, alg)):
            raise OidcError('unknown_key')
        return entry[0]

    # --- the token -----------------------------------------------------------------------------------------
    def parse(self, token):
        if not looks_like_jwt(token, self.key_prefix):
            raise OidcError('malformed')
        head, body, sig = token.split('.')
        try:
            header, claims = json.loads(b64url_decode(head)), json.loads(b64url_decode(body))
        except (ValueError, UnicodeDecodeError):
            raise OidcError('malformed') from None
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise OidcError('malformed')
        return header, claims, f'{head}.{body}'.encode(), b64url_decode(sig)

    @staticmethod
    def scopes_of(claims):
        raw = claims.get('scope', claims.get('scp'))
        if isinstance(raw, str):
            return frozenset(raw.split())
        if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
            return frozenset(raw)
        return frozenset()

    def audiences(self, claims):
        aud = claims.get('aud')
        return [aud] if isinstance(aud, str) else [a for a in aud if isinstance(a, str)] if isinstance(aud, list) else []

    async def verify(self, token, mcp):
        """The Principal for `token` on the MCP `mcp`; raises OidcError otherwise."""
        header, claims, signing_input, signature = self.parse(token)
        alg = header.get('alg')
        if alg not in ALGORITHMS or not isinstance(header.get('kid'), str):
            raise OidcError('bad_alg')
        if header.get('typ') not in (None, 'JWT', 'at+jwt', 'application/at+jwt'):
            raise OidcError('bad_typ')
        key = await self._key_for(header['kid'], alg)
        if not verify_signature(alg, key, signing_input, signature):
            raise OidcError('bad_signature')
        now = self.clock()
        if claims.get('iss') != self.issuer:
            raise OidcError('bad_issuer')
        exp = claims.get('exp')
        if not isinstance(exp, (int, float)) or isinstance(exp, bool) or exp + self.skew < now:
            raise OidcError('expired')
        for name in ('nbf', 'iat'):
            value = claims.get(name)
            if value is not None and (not isinstance(value, (int, float)) or isinstance(value, bool) or value - self.skew > now):
                raise OidcError('not_yet_valid')
        if self.resource(mcp) not in self.audiences(claims):
            raise OidcError('bad_audience')
        subject = claims.get('sub')
        if not isinstance(subject, str) or not subject or len(subject) > 256:
            raise OidcError('no_subject')
        client = claims.get('client_id', claims.get('azp'))
        client = client if isinstance(client, str) and len(client) <= 256 else ''
        if self.client_ids and client not in self.client_ids:
            raise OidcError('client_not_allowed', 403)
        jti = claims.get('jti') if isinstance(claims.get('jti'), str) else ''
        if self.deny is not None and self.deny(subject, client, jti):
            raise OidcError('revoked')
        scopes = self.scopes_of(claims)
        wanted = {self.scope_prefix + mcp, self.scope_all}
        if not (scopes & wanted):
            raise OidcError('insufficient_scope', 403)
        if self.owners or self.groups:
            await self._owner(token, subject)
        mcps = frozenset(self.mcps) if self.scope_all in scopes else frozenset(
            name for name in self.mcps if self.scope_prefix + name in scopes)
        label = f'oauth {client or "client"}'
        return Principal(principal_id(self.issuer, subject, client), subject, client, scopes, mcps,
                         self.scope_write not in scopes, label)

    async def _owner(self, token, subject):
        """The owner allow-list: the subject itself, or the username / groups the issuer's userinfo gives for this token."""
        if subject in self.owners:
            return
        if not self.userinfo_url:
            raise OidcError('not_owner', 403)
        cache_key = hashlib.sha256(token.encode()).hexdigest()
        now = self.clock()
        cached = self._userinfo.get(cache_key)
        if cached is None or now - cached[0] > self.userinfo_ttl:
            try:
                status, body = await self.http_get(self.userinfo_url, {'Authorization': 'Bearer ' + token, 'Accept': 'application/json'})
            except Exception:
                status, body = 0, None
            if status != 200 or not isinstance(body, dict):
                raise OidcError('issuer_unavailable' if status in (0, 500, 502, 503, 504) else 'not_owner',
                                503 if status in (0, 500, 502, 503, 504) else 403)
            if len(self._userinfo) > 256:
                self._userinfo.clear()
            cached = self._userinfo[cache_key] = (now, body)
        info = cached[1]
        if info.get('sub') != subject:
            raise OidcError('not_owner', 403)
        names = {info.get('preferred_username'), info.get('email')} - {None}
        groups = info.get('groups') if isinstance(info.get('groups'), list) else []
        if not (names & self.owners or set(groups) & self.groups):
            raise OidcError('not_owner', 403)
