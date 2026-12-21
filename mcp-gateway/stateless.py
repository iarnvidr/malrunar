"""The MCP 2026-07-28 (stateless) front of the gateway: pure functions, stdlib only.

A request of the newest revision carries everything it needs: the protocol version, the client's capabilities and the
method and tool name in headers, so it needs no session. This module only checks and translates; the gateway runs the
request on a short-lived child (the same path as `the one-shot header (X-MCP-One-Shot: 1 by default)`). Nothing here starts a process or touches a key.

Facts used (modelcontextprotocol.io/specification/2026-07-28, read 2026-12-15; see README.md, section "Stateless front"):
  * every request has params._meta["io.modelcontextprotocol/protocolVersion"] and ".../clientCapabilities"
  * HTTP: MCP-Protocol-Version equals the _meta value; Mcp-Method equals the body method; Mcp-Name equals params.name
    (tools/call, prompts/get) or params.uri (resources/read); a mismatch is HTTP 400 and error -32020
  * an unsupported version is HTTP 400, error -32022 with data {supported, requested}
  * no Mcp-Session-Id (ignored, never issued), no initialize, no ping; a notification that is accepted gets 202
  * server/discover is a JSON-RPC POST answered with supportedVersions, capabilities, _meta serverInfo, instructions, ttlMs, cacheScope
  * results carry resultType; tools/list and the other list/read methods carry top-level ttlMs and cacheScope
Every 4xx of this era carries a JSON-RPC error body, because a bare 4xx makes a modern client conclude the server is legacy.
"""
import base64
import binascii
import re

MODERN_VERSION = '2026-07-28'
MODERN_VERSIONS = (MODERN_VERSION,)
META_VERSION = 'io.modelcontextprotocol/protocolVersion'
META_CAPABILITIES = 'io.modelcontextprotocol/clientCapabilities'
META_CLIENT = 'io.modelcontextprotocol/clientInfo'
META_SERVER = 'io.modelcontextprotocol/serverInfo'
META_PREFIX = 'io.modelcontextprotocol/'

E_HEADER_MISMATCH = -32020
E_UNSUPPORTED_VERSION = -32022
E_INVALID_PARAMS = -32602
E_INVALID_REQUEST = -32600
E_METHOD_NOT_FOUND = -32601

DATE_RE = re.compile(r'\d{4}-\d{2}-\d{2}')
PROTOCOL_HEADER = 'MCP-Protocol-Version'
METHOD_HEADER = 'Mcp-Method'
NAME_HEADER = 'Mcp-Name'

# What a stateless request may ask the gateway for. Everything else is -32601 (HTTP 404), as the spec says for unknown methods.
FORWARDED = frozenset({'tools/list', 'tools/call', 'prompts/list', 'prompts/get', 'resources/list', 'resources/templates/list',
                       'resources/read', 'completion/complete'})
LOCAL = frozenset({'server/discover'})
# Methods that must carry Mcp-Name, and the params field it mirrors.
NAMED = {'tools/call': 'name', 'prompts/get': 'name', 'resources/read': 'uri'}
# Results of these methods carry ttlMs and cacheScope (the caching page of the spec).
CACHEABLE = frozenset({'server/discover', 'tools/list', 'prompts/list', 'resources/list', 'resources/templates/list', 'resources/read'})


class StatelessError(Exception):
    """A refusal to send as HTTP `status` with a JSON-RPC error body."""

    def __init__(self, status, code, message, data=None, reason='stateless'):
        super().__init__(message)
        self.status, self.code, self.message, self.data, self.reason = status, code, message, data, reason


def meta_of(message):
    params = message.get('params') if isinstance(message, dict) else None
    meta = params.get('_meta') if isinstance(params, dict) else None
    return meta if isinstance(meta, dict) else {}


def is_modern(message, headers):
    """True when the request is of the stateless era: it says so in _meta, in the protocol header, or it is `server/discover`.

    A legacy request after `initialize` carries MCP-Protocol-Version 2025-11-25 or older and no modern _meta."""
    if not isinstance(message, dict):
        return False
    if message.get('method') == 'server/discover' or META_VERSION in meta_of(message):
        return True
    announced = headers.get(PROTOCOL_HEADER)
    return (isinstance(announced, str) and DATE_RE.fullmatch(announced) is not None and announced >= MODERN_VERSION
            and message.get('method') != 'initialize')


def decode_header_value(value):
    """The spec's `=?base64?...?=` wrapper for values that are not plain visible ASCII; anything else is returned as it is."""
    if isinstance(value, str) and value.startswith('=?base64?') and value.endswith('?='):
        try:
            return base64.b64decode(value[len('=?base64?'):-2], validate=True).decode('utf-8')
        except (binascii.Error, UnicodeDecodeError):
            raise StatelessError(400, E_HEADER_MISMATCH, 'Header mismatch: a header value is not valid base64 UTF-8', reason='header_mismatch')
    return value


def validate(message, headers, supported_legacy=()):
    """Check one modern request against its headers. Returns the protocol version; raises StatelessError.

    The checks, in the order a client can act on them: the version first (a client with an old version retries), then the
    required _meta, then the headers."""
    method = message.get('method')
    meta = meta_of(message)
    version = meta.get(META_VERSION)
    if not isinstance(version, str) or not version:
        announced = headers.get(PROTOCOL_HEADER)
        if isinstance(announced, str) and announced not in MODERN_VERSIONS:
            raise StatelessError(400, E_UNSUPPORTED_VERSION, 'Unsupported protocol version',
                                 {'supported': list(MODERN_VERSIONS) + list(supported_legacy), 'requested': announced}, 'protocol_version')
        raise StatelessError(400, E_INVALID_PARAMS, f'params._meta["{META_VERSION}"] is required', reason='meta_missing')
    if version not in MODERN_VERSIONS:
        raise StatelessError(400, E_UNSUPPORTED_VERSION, 'Unsupported protocol version',
                             {'supported': list(MODERN_VERSIONS) + list(supported_legacy), 'requested': version}, 'protocol_version')
    if not isinstance(meta.get(META_CAPABILITIES), dict):
        raise StatelessError(400, E_INVALID_PARAMS, f'params._meta["{META_CAPABILITIES}"] is required (an object, {{}} when the client has none)',
                             reason='meta_missing')
    announced = headers.get(PROTOCOL_HEADER)
    if announced != version:
        raise StatelessError(400, E_HEADER_MISMATCH,
                             f'Header mismatch: {PROTOCOL_HEADER} header {"missing" if announced is None else repr(announced)} does not match body value {version!r}',
                             reason='header_mismatch')
    announced_method = headers.get(METHOD_HEADER)
    if announced_method != method:
        raise StatelessError(400, E_HEADER_MISMATCH,
                             f'Header mismatch: {METHOD_HEADER} header {"missing" if announced_method is None else repr(announced_method)} does not match body value {method!r}',
                             reason='header_mismatch')
    field = NAMED.get(method)
    if field:
        params = message.get('params')
        body_value = params.get(field) if isinstance(params, dict) else None
        if not isinstance(body_value, str):
            raise StatelessError(400, E_INVALID_PARAMS, f'params.{field} is required', reason='params')
        header_value = headers.get(NAME_HEADER)
        if header_value is None:
            raise StatelessError(400, E_HEADER_MISMATCH, f'Header mismatch: {NAME_HEADER} header is required for {method}', reason='header_mismatch')
        if decode_header_value(header_value) != body_value:
            raise StatelessError(400, E_HEADER_MISMATCH, f'Header mismatch: {NAME_HEADER} header does not match params.{field}', reason='header_mismatch')
    return version


def check_method(method):
    """A modern request for a method the gateway neither answers nor forwards: HTTP 404 with -32601, as the spec says."""
    if method in LOCAL or method in FORWARDED:
        return
    raise StatelessError(404, E_METHOD_NOT_FOUND, f'Method not found: {method}', reason='method_not_found')


def discover_result(definition, legacy_versions, widgets, ttl_ms=300000, instructions_template='{description}.'):
    """The gateway's own answer to `server/discover`. Static per MCP, so it is `public` and needs no child.

    `capabilities` says tools (and resources when the gateway serves its ui:// widgets); `listChanged` is false because a stateless
    endpoint has no stream to announce changes on."""
    capabilities = {'tools': {'listChanged': False}}
    if widgets:
        capabilities['resources'] = {'subscribe': False, 'listChanged': False}
    result = {
        'resultType': 'complete',
        'supportedVersions': list(MODERN_VERSIONS) + list(legacy_versions),
        'capabilities': capabilities,
        '_meta': {META_SERVER: {'name': definition.name, 'version': '1'}},
        'ttlMs': ttl_ms,
        'cacheScope': 'public',
    }
    if definition.description:
        result['instructions'] = (instructions_template or '{description}.').replace('{description}', definition.description)[:480]
    return result


def to_legacy(message):
    """The request as the legacy stdio child understands it: the protocol's own _meta keys removed (anything else, such as a
    progressToken, stays)."""
    params = message.get('params')
    if not isinstance(params, dict) or not isinstance(params.get('_meta'), dict):
        return message
    meta = {key: value for key, value in params['_meta'].items() if not key.startswith(META_PREFIX)}
    params = {key: value for key, value in params.items() if key != '_meta'}
    if meta:
        params['_meta'] = meta
    return {**message, 'params': params}


def modernize_result(method, result, ttl_ms=300000, scope='private'):
    """A child's result in the shape of the newest revision: resultType everywhere, ttlMs and cacheScope where the spec requires them.

    Lists the gateway filters per key are `private` (the spec: a list that varies by authorization must not be shared)."""
    if not isinstance(result, dict):
        return result
    out = dict(result)
    out.setdefault('resultType', 'complete')
    if method in CACHEABLE:
        out.setdefault('ttlMs', ttl_ms)
        out.setdefault('cacheScope', scope)
    return out
