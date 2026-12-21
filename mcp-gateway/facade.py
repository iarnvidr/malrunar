"""The thinnest possible registration and redirect relay in front of the owner's OpenID Connect provider (for example Authelia).

Authelia has no dynamic client registration and matches redirect URIs exactly, while ChatGPT registers a per-connection callback
(`https://chatgpt.com/connector/oauth/<id>`). So that a connector needs nothing but a login, this module (with relay.py) provides:

* RFC 8414 / OIDC discovery documents on the gateway's origin, copied from the provider's own `openid-configuration`. The
  authorization and token endpoints are the gateway's relay endpoints (relay.py); `jwks_uri` and `revocation_endpoint` stay the
  provider's. Added: a `registration_endpoint`;
* RFC 7591 `POST /oauth/register`, which only ever answers with a client that is **already registered at the provider**: the
  redirect URIs must match an allow-list (exact URIs, plus ChatGPT's per-connection pattern), and each maps to a fixed client id.
  No secret is created, nothing is stored.

The provider stays the authorization server and the token issuer. Tokens keep `iss` = the provider; the gateway keeps validating
exactly that (oidc.py). `iss` is never forwarded to a client and RFC 9207 is not advertised, so the issuer in the metadata (the
gateway's origin, as RFC 8414 section 3.3 requires) cannot disagree with anything a client sees.
"""
import asyncio
import re
import time
from urllib.parse import urlsplit

# The client ids the two well-known connectors are mapped to: clients that are already registered at the provider (settings).
CHATGPT, CLAUDE = 'mcp-chatgpt', 'mcp-claude'
CLIENT_ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,128}$')
CHATGPT_REDIRECTS = ('https://chatgpt.com/connector_platform_oauth_redirect', 'https://chatgpt.com/connector_platform/oauth/callback',
                     'https://chatgpt.com/aip/oauth/callback', 'https://chat.openai.com/aip/oauth/callback')
CLAUDE_REDIRECTS = ('https://claude.ai/api/mcp/auth_callback', 'https://claude.com/api/mcp/auth_callback')
# ChatGPT's connection-specific callback: exactly this host and path shape, one URL-safe opaque id, no query, fragment or encoding.
CHATGPT_PATTERN = re.compile(r'https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]{1,128}')


def default_redirects(chatgpt=CHATGPT, claude=CLAUDE):
    """The built-in allow-list of callback URLs, each mapped to the client id registered for that connector."""
    return {**{uri: chatgpt for uri in CHATGPT_REDIRECTS}, **{uri: claude for uri in CLAUDE_REDIRECTS}}


def default_patterns(chatgpt=CHATGPT):
    return ((CHATGPT_PATTERN, chatgpt),)


DEFAULT_REDIRECTS = default_redirects()
DEFAULT_PATTERNS = default_patterns()
GRANTS = ('authorization_code', 'refresh_token')
SCOPES = ('openid', 'profile', 'email', 'groups', 'offline_access')
COPY = ('authorization_endpoint', 'token_endpoint', 'jwks_uri', 'revocation_endpoint')
OIDC_COPY = ('userinfo_endpoint', 'subject_types_supported', 'id_token_signing_alg_values_supported', 'claims_supported')
MAX_BODY = 8 * 1024
MAX_REDIRECTS = 8


def parse_redirects(text):
    """`uri=client_id,uri=client_id` -> dict. Raises ValueError for anything that is not an exact https URI and a client id."""
    result = {}
    for part in (text or '').split(','):
        part = part.strip()
        if not part:
            continue
        uri, separator, client = part.rpartition('=')
        if not separator or not client or not valid_redirect(uri):
            raise ValueError(f'MALRUNAR_MCP_GATEWAY_OIDC_REDIRECTS needs https-uri=client_id entries, got {part[:60]!r}')
        result[uri] = client
    return result


def valid_redirect(uri):
    if not isinstance(uri, str):
        return False
    parts = urlsplit(uri)
    return (parts.scheme == 'https' and bool(parts.netloc) and not parts.fragment and not parts.query
            and not parts.username and uri == uri.strip() and len(uri) <= 512 and parts.path not in ('', '/'))


class Facade:
    def __init__(self, *, issuer, base_url, http_get, redirects=None, patterns=None, ttl=600.0, stale=6 * 3600.0,
                 min_refresh=15.0, clock=time.time):
        self.issuer = issuer.rstrip('/')
        self.base_url = base_url.rstrip('/')
        self.http_get = http_get
        self.redirects = dict(DEFAULT_REDIRECTS if redirects is None else redirects)
        self.patterns = tuple(DEFAULT_PATTERNS if patterns is None else patterns)
        self.ttl, self.stale, self.min_refresh = ttl, stale, min_refresh
        self.clock = clock
        self._upstream = None
        self._fetched = None
        self._attempted = None
        self._lock = asyncio.Lock()

    @property
    def advertised_issuer(self):
        return self.base_url

    def client_for(self, uri):
        """The pre-registered client id a callback URL belongs to, or None. Exact matches and the ChatGPT pattern only."""
        if not isinstance(uri, str) or len(uri) > 512:
            return None
        if uri in self.redirects:
            return self.redirects[uri]
        for pattern, client in self.patterns:
            if pattern.fullmatch(uri):
                return client
        return None

    @property
    def clients(self):
        return frozenset(self.redirects.values()) | {client for _, client in self.patterns}

    @property
    def authorization_endpoint(self):
        return self.base_url + '/oauth/authorize'

    @property
    def token_endpoint(self):
        return self.base_url + '/oauth/token'

    @property
    def registration_endpoint(self):
        return self.base_url + '/oauth/register'

    # --- the provider's own discovery document -------------------------------------------------------------
    @staticmethod
    def usable(doc, issuer):
        if not isinstance(doc, dict) or str(doc.get('issuer', '')).rstrip('/') != issuer:
            return False
        for name in COPY:
            if name in doc and not (isinstance(doc[name], str) and urlsplit(doc[name]).scheme == 'https'):
                return False
        return all(isinstance(doc.get(name), str) for name in ('authorization_endpoint', 'token_endpoint', 'jwks_uri'))

    async def upstream(self):
        """The provider's discovery document, cached; None when it cannot be had (and nothing usable is cached)."""
        now = self.clock()
        async with self._lock:
            if self._upstream is not None and now - self._fetched < self.ttl:
                return self._upstream
            if self._attempted is not None and now - self._attempted < self.min_refresh:
                return self._upstream if self._upstream is not None and now - self._fetched < self.stale else None
            self._attempted = now
            try:
                status, doc = await self.http_get(self.issuer + '/.well-known/openid-configuration', {'Accept': 'application/json'})
            except Exception:
                status, doc = 0, None
            if status == 200 and self.usable(doc, self.issuer):
                self._upstream, self._fetched = doc, now
                return doc
            if self._upstream is not None and now - self._fetched < self.stale:
                return self._upstream
            return None

    async def metadata(self, openid=False):
        doc = await self.upstream()
        if doc is None:
            return None
        out = {'issuer': self.advertised_issuer, 'authorization_endpoint': self.authorization_endpoint,
               'token_endpoint': self.token_endpoint}
        for name in ('jwks_uri', 'revocation_endpoint'):
            if name in doc:
                out[name] = doc[name]
        out['registration_endpoint'] = self.registration_endpoint
        out['response_types_supported'] = ['code']
        out['grant_types_supported'] = list(GRANTS)
        out['code_challenge_methods_supported'] = ['S256']
        out['token_endpoint_auth_methods_supported'] = ['none']
        upstream_scopes = doc.get('scopes_supported')
        out['scopes_supported'] = [s for s in SCOPES if not isinstance(upstream_scopes, list) or s in upstream_scopes]
        if 'revocation_endpoint' in out:
            out['revocation_endpoint_auth_methods_supported'] = ['none']
        if openid:
            for name in OIDC_COPY:
                if name in doc:
                    out[name] = doc[name]
        return out

    # --- RFC 7591 ------------------------------------------------------------------------------------------
    def register(self, body):
        """(status, document) for a registration request body (already parsed JSON). Pure: nothing is stored."""
        if not isinstance(body, dict):
            return 400, {'error': 'invalid_client_metadata', 'error_description': 'the request body must be a JSON object'}
        uris = body.get('redirect_uris')
        if (not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECTS or not all(isinstance(u, str) for u in uris)
                or any(self.client_for(u) is None for u in uris)):
            return 400, {'error': 'invalid_redirect_uri', 'error_description': 'redirect_uris must be exact, known callback URLs'}
        clients = {self.client_for(u) for u in uris}
        if len(clients) != 1:
            return 400, {'error': 'invalid_redirect_uri', 'error_description': 'redirect_uris of different clients cannot be mixed'}
        # The client is pre-registered and public, so whatever else the request asks for (an auth method, grants, scope) is answered with
        # what the client really is (RFC 7591 section 3.2.1 lets the server replace requested values). Refusing would only break
        # connectors that ask for a client secret by default.
        out = {'client_id': clients.pop(), 'redirect_uris': list(dict.fromkeys(uris)), 'token_endpoint_auth_method': 'none',
               'grant_types': list(GRANTS), 'response_types': ['code']}
        name = body.get('client_name')
        if isinstance(name, str) and 0 < len(name) <= 120 and name.isprintable():
            out['client_name'] = name
        return 201, out

