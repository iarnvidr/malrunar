"""The explicit tool policy of one MCP server: which tools exist for the gateway's clients, and what each one is.

A policy file (`mcp-policy/<mcp name>.json`, schema 1) lists every tool the MCP may offer:

    {"schema": 1, "server": "<mcp name>", "scopes": {"read": "<scope prefix><name>", "write": "<scope prefix>write"},
     "tools": {"<tool>": {"class": "read|write|destructive", "scope": "...", "confirm": false,
                          "idempotent": false, "open_world": true,
                          "widget": "screenshot|records", "output_items": false}}}

The gateway enforces it for every key: a tool that is not listed is hidden from tools/list and refused on tools/call,
and a read-only key sees and calls only the `read` tools. The annotations a client receives come from this file, not
from the child. Nothing here is a secret. Stdlib only; errors are ValueError, like catalog.load.

`confirm` is recorded for the clients and the humans who read the file; the gateway does not enforce it (a confirmation
step belongs to the tool, the gateway has no conversation with the user). The scope strings are documentation too: the
gateway checks OAuth scopes against its own scope prefix setting, not against these strings.

`widget` (optional) names the gateway's built-in presentation for the tool's result, linked from tools/list: `screenshot`
for a tool that returns an image, `records` for a tool that returns a list of records. `output_items` (optional) says the
tool's output is always a JSON array, so the gateway advertises an output schema for it.
"""
import json
import re

SCHEMA = 1
CLASSES = ('read', 'write', 'destructive')
# The same shape the gateway accepts as a tool name on tools/call (gateway.TOOL_NAME_RE; not imported, it would be circular).
TOOL_NAME_RE = re.compile(r'^[A-Za-z0-9_.:/-]{1,96}$')
TOP_KEYS = {'schema', 'server', 'transport', 'description', 'scopes', 'note', 'tools'}
TOOL_KEYS = {'class', 'scope', 'confirm', 'idempotent', 'open_world', 'widget', 'output_items'}
WIDGETS = ('screenshot', 'records')
BOOL_KEYS = ('confirm', 'idempotent', 'open_world', 'output_items')


class Policy:
    def __init__(self, server, scopes, tools, path=''):
        self.server = server
        self.scopes = dict(scopes)
        self.tools = {name: dict(entry) for name, entry in tools.items()}
        self.path = path

    def known(self, tool):
        """True when the policy lists the tool. Anything that is not a string is not listed."""
        return isinstance(tool, str) and tool in self.tools

    def is_read(self, tool):
        return self.known(tool) and self.tools[tool]['class'] == 'read'

    def annotations(self, tool):
        """The MCP tool annotations this policy dictates, or None for a tool it does not list.

        readOnlyHint and destructiveHint always; idempotentHint and openWorldHint only when the entry says so."""
        if not self.known(tool):
            return None
        entry = self.tools[tool]
        out = {'readOnlyHint': entry['class'] == 'read', 'destructiveHint': entry['class'] == 'destructive'}
        if 'idempotent' in entry:
            out['idempotentHint'] = entry['idempotent']
        if 'open_world' in entry:
            out['openWorldHint'] = entry['open_world']
        return out

    def widget(self, tool):
        """'screenshot', 'records' or None for the tool's presentation widget."""
        return self.tools[tool].get('widget') if self.known(tool) else None

    def output_items(self, tool):
        """True when the policy says the tool always answers with a JSON array."""
        return self.known(tool) and self.tools[tool].get('output_items') is True


def parse(data, server, path='<policy>'):
    """A Policy from decoded JSON, or ValueError naming `path` and the first problem found."""
    def bad(message):
        return ValueError(f'{path}: {message}')

    if not isinstance(data, dict):
        raise bad('the policy must be a JSON object')
    if data.get('schema') != SCHEMA or isinstance(data.get('schema'), bool):
        raise bad(f'schema must be {SCHEMA}')
    unknown = set(data) - TOP_KEYS
    if unknown:
        raise bad(f'unknown settings {sorted(unknown)}')
    if data.get('server') != server:
        raise bad(f'server is {data.get("server")!r}, expected {server!r}')
    scopes = data.get('scopes')
    if not (isinstance(scopes, dict) and set(scopes) == {'read', 'write'}
            and all(isinstance(value, str) and value for value in scopes.values())):
        raise bad('scopes must be {"read": <scope>, "write": <scope>} with non-empty strings')
    tools = data.get('tools')
    if not isinstance(tools, dict) or not tools:
        raise bad('tools must be a non-empty object')
    for name, entry in tools.items():
        if not TOOL_NAME_RE.fullmatch(name):
            raise bad(f'bad tool name {name!r}')
        if not isinstance(entry, dict):
            raise bad(f'{name}: the entry must be an object')
        extra = set(entry) - TOOL_KEYS
        if extra:
            raise bad(f'{name}: unknown settings {sorted(extra)}')
        if entry.get('class') not in CLASSES:
            raise bad(f'{name}: class must be one of {", ".join(CLASSES)}')
        if not (isinstance(entry.get('scope'), str) and entry['scope']):
            raise bad(f'{name}: scope must be a non-empty string')
        for flag in BOOL_KEYS:
            if flag in entry and not isinstance(entry[flag], bool):
                raise bad(f'{name}: {flag} must be true or false')
        if 'widget' in entry and entry['widget'] not in WIDGETS:
            raise bad(f'{name}: widget must be one of {", ".join(WIDGETS)}')
    return Policy(server, scopes, tools, path)


def load(path, server):
    """Read and validate one policy file. A missing, unreadable or invalid file is a ValueError naming it."""
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except FileNotFoundError:
        raise ValueError(f'{path}: tool policy file for {server} not found') from None
    except (OSError, ValueError) as error:         # json.JSONDecodeError and UnicodeDecodeError are ValueErrors
        raise ValueError(f'{path}: cannot read the tool policy for {server}: {error}') from None
    return parse(data, server, path)


def filter_tools(result, policy, readonly):
    """tools/list result: only the tools the policy lists (and, for a read-only key, classifies as read).

    Fails closed: a result without a tools list leaves no tools. Every page of a paged listing goes through here, and
    the other fields (nextCursor) are kept so the client can ask for the next page."""
    tools = result.get('tools') if isinstance(result, dict) else None
    if not isinstance(tools, list):
        return {'tools': []}
    keep = [tool for tool in tools if isinstance(tool, dict) and policy.known(tool.get('name'))
            and (policy.is_read(tool['name']) or not readonly)]
    return {**result, 'tools': keep}
