"""The MCP servers the gateway can expose, and the settings that belong to each.

The catalog is operator data, a JSON file named by MALRUNAR_MCP_GATEWAY_CATALOG. The gateway has no built-in entries:
nothing is served that the file does not define. Each entry is the stdio command the gateway starts, one child per session:

    {"<mcp name>": {"argv": ["/usr/bin/some-mcp-server", "--stdio"], "description": "...", "max_sessions": 4,
                    "tool_timeout": 300, "request_timeout": 60, "idle_timeout": 0, "hint": "...",
                    "policy": "/etc/mcp/policy/<name>.json", "env": {"NAME": "value"},
                    "allow_path_token": false, "readiness": {"type": "tcp", "host": "127.0.0.1", "port": 9000}}}

`readiness` is an optional probe run before a session starts (a closed set, no code): a file that must exist, an HTTP
URL whose JSON answer must contain a matching record, or a TCP port that must accept a connection. A failed probe is
answered with 503 and the entry's `hint`. See README.md for every field.

Every served MCP needs a tool policy file (see policy.py): `policy` names it, else <policy dir>/<name>.json is used. An
MCP without a readable, valid policy file is refused: the gateway does not start (and names the MCP and the path).
Nothing here is a secret. Stdlib only; errors are ValueError.
"""
import json
import re
from dataclasses import dataclass, field

NAME_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,31}$')
READINESS_TYPES = ('file', 'http', 'tcp')
# Keys of one readiness spec, by type; `message` and `hint` text are shown to the client, so keep them free of secrets.
READINESS_KEYS = {
    'file': {'type', 'path', 'message', 'notes'},
    'http': {'type', 'url', 'message', 'unreachable', 'expect_list', 'timeout'},
    'tcp': {'type', 'host', 'port', 'message', 'timeout'},
}


@dataclass(frozen=True)
class McpDef:
    name: str
    argv: tuple
    description: str = ''
    # Seconds a request may stay unanswered before the session is closed and the client gets an error.
    # tools/call is long because some tools legitimately wait for a human (a phone approval, for example).
    tool_timeout: float = 300.0
    request_timeout: float = 60.0
    max_sessions: int = 4
    idle_timeout: float = 0.0    # seconds a session may sit with nothing in flight before it is closed; 0 = the gateway's default
    readiness: dict = field(default_factory=dict)   # {} or one spec ({file|http|tcp}, below): checked before a session starts
    hint: str = ''               # appended to errors that look like an expired sign-in, and to a failed readiness probe
    policy: str = ''             # path of the tool policy file; '' = <policy dir>/<name>.json (see policy.py)
    env: dict = field(default_factory=dict)
    allow_path_token: bool = False   # a key created with --path-token (the key travels in the URL) may cover this MCP


def _check_readiness(name, spec):
    """The readiness spec, validated and copied; ValueError names the MCP and the problem."""
    def bad(message):
        return ValueError(f'{name}: readiness: {message}')

    if not isinstance(spec, dict) or spec.get('type') not in READINESS_TYPES:
        raise bad(f'must be an object with "type" one of {", ".join(READINESS_TYPES)}')
    kind = spec['type']
    extra = set(spec) - READINESS_KEYS[kind]
    if extra:
        raise bad(f'unknown settings {sorted(extra)} for type {kind}')
    for text in ('message', 'unreachable'):
        if text in spec and not isinstance(spec[text], str):
            raise bad(f'{text} must be a string')
    if kind == 'file':
        if not (isinstance(spec.get('path'), str) and spec['path']):
            raise bad('"path" must be a non-empty string')
        notes = spec.get('notes', [])
        if not (isinstance(notes, list) and all(isinstance(n, dict) and set(n) == {'if_exists', 'say'}
                                                and isinstance(n['if_exists'], str) and isinstance(n['say'], str) for n in notes)):
            raise bad('"notes" must be a list of {"if_exists": <path>, "say": <text>}')
    elif kind == 'http':
        url = spec.get('url')
        if not (isinstance(url, str) and re.match(r'^https?://[^\s]+$', url)):
            raise bad('"url" must be an http or https URL')
        expect = spec.get('expect_list')
        if expect is not None and not (isinstance(expect, dict) and set(expect) == {'key', 'match'}
                                       and isinstance(expect['key'], str) and isinstance(expect['match'], dict) and expect['match']):
            raise bad('"expect_list" must be {"key": <field of the JSON answer holding a list>, "match": {<field>: <value>, ...}}')
    else:
        port = spec.get('port')
        if not (isinstance(spec.get('host'), str) and spec['host'] and isinstance(port, int) and not isinstance(port, bool)
                and 0 < port < 65536):
            raise bad('"host" must be a string and "port" a port number')
    if 'timeout' in spec and not (isinstance(spec['timeout'], (int, float)) and not isinstance(spec['timeout'], bool)
                                  and 0 < spec['timeout'] <= 30):
        raise bad('"timeout" must be a number of seconds, 30 at most')
    return json.loads(json.dumps(spec))


def parse(data):
    """The catalog dict (name -> McpDef) from decoded JSON. ValueError names the entry and the first problem."""
    if not isinstance(data, dict):
        raise ValueError('catalog must be an object')
    catalog = {}
    known = {'argv', 'description', 'tool_timeout', 'request_timeout', 'max_sessions', 'idle_timeout', 'readiness', 'hint',
             'policy', 'env', 'allow_path_token'}
    for name, spec in data.items():
        if not NAME_RE.fullmatch(name):
            raise ValueError(f'bad MCP name {name!r}')
        if not isinstance(spec, dict):
            raise ValueError(f'{name}: the entry must be an object')
        argv = spec.get('argv')
        if not (isinstance(argv, list) and argv and all(isinstance(part, str) for part in argv)):
            raise ValueError(f'{name}: argv must be a non-empty list of strings')
        if set(spec) - known:
            raise ValueError(f'{name}: unknown settings {sorted(set(spec) - known)}')
        values = {key: spec[key] for key in spec if key != 'argv'}
        values['argv'] = tuple(argv)
        if 'readiness' in values:
            values['readiness'] = _check_readiness(name, values['readiness']) if values['readiness'] else {}
        if 'allow_path_token' in values and not isinstance(values['allow_path_token'], bool):
            raise ValueError(f'{name}: allow_path_token must be true or false')
        env = values.get('env', {})
        if not (isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())):
            raise ValueError(f'{name}: env must be an object of strings')
        catalog[name] = McpDef(name=name, **values)
    return catalog


def load(path=None):
    """The operator's catalog file as {name: McpDef}; no file means an empty catalog. A bad file is an error, never ignored."""
    if not path:
        return {}
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except FileNotFoundError:
        raise ValueError(f'{path}: catalog file not found') from None
    except (OSError, ValueError) as error:
        raise ValueError(f'{path}: cannot read the catalog: {error}') from None
    try:
        return parse(data)
    except ValueError as error:
        raise ValueError(f'{path}: {error}') from None
