"""What the gateway adds to the answers of the stdio MCP servers, so current MCP clients can use them fully.

The children (and so the SSH-based agents) are unchanged; this module only rewrites what goes to HTTP clients,
and only by adding fields. Tool names, arguments and results keep their meaning. Pure functions, stdlib only,
and every one of them is called inside a try/except by the gateway: if anything here fails, the client gets the
child's answer untouched.

  protocol version   the gateway answers `initialize` with a version it can serve (newest first, 2024-11-05 last)
  annotations        title, readOnlyHint, destructiveHint, idempotentHint, openWorldHint on every tool (2025-03-26+); with a
                     tool policy (policy.py) the policy decides them and the child's own hints are overridden
  title              human tool titles (2025-06-18+)
  structuredContent  added next to the text when a tool returned JSON as text (2025-06-18+); outputSchema only for
                     the tools whose policy entry says `output_items` (their output is always a JSON array)
  images             a result that holds only an image gets a short text description too (ChatGPT may not show images)
  widgets            `<widget uri prefix>/screenshot` and `/records` HTML templates (MCP Apps, `text/html;profile=mcp-app`),
                     linked from the tools whose policy entry has a `widget` field with `_meta.ui.resourceUri` (+ the
                     `openai/outputTemplate` alias)
  read-only keys     a key marked read-only only sees, and can only call, the tools its MCP's tool policy classifies as
                     read (enforced in gateway.py, not here)
"""
import json
import re

SUPPORTED_VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
LEGACY_VERSION = '2024-11-05'
UI_MIME = 'text/html;profile=mcp-app'
DEFAULT_WIDGET_PREFIX = 'ui://mcp-gateway'     # a widget's URI is <prefix>/<kind>, kind one of WIDGET_KINDS
DEFAULT_INSTRUCTIONS = '{description}.'          # the `instructions` of an MCP whose server sent none; {description} = the catalog text
MAX_INSTRUCTIONS = 480
MAX_PARSE = 2 * 1024 * 1024          # a text block larger than this is never parsed for structuredContent


def at_least(version, minimum):
    return SUPPORTED_VERSIONS.index(version) <= SUPPORTED_VERSIONS.index(minimum) if (
        version in SUPPORTED_VERSIONS and minimum in SUPPORTED_VERSIONS) else False


def negotiate(requested):
    """The client's version when the gateway can serve it, else the newest it can (the client then decides)."""
    return requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]


# --- tool titles ------------------------------------------------------------------------------------------------
# What a tool is (read, write, destructive) comes from the MCP's tool policy file (policy.py), never from its name.
# Without a policy entry the annotations are the cautious defaults: not read-only, destructive, open-world.
UNKNOWN_TOOL = (False, True, False, True)         # (readOnly, destructive, idempotent, openWorld)


def tokens(name):
    """`teams_get_me` -> [teams, get, me]; `searchMessages` -> [search, messages]; `list-projects` -> [list, projects]."""
    spaced = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', name)
    return [part for part in re.split(r'[^A-Za-z0-9]+', spaced.lower()) if part]


def humanize(name):
    parts = tokens(name)
    return ' '.join(part.capitalize() for part in parts) if parts else name


ITEMS_SCHEMA = {'type': 'object', 'properties': {'items': {'type': 'array', 'items': {'type': 'object'}}}, 'required': ['items']}
WIDGET_KINDS = ('screenshot', 'records')


def widget_uri(prefix, kind):
    return f'{prefix.rstrip("/")}/{kind}' if kind in WIDGET_KINDS else None


# --- initialize -------------------------------------------------------------------------------------------------
def requested_version(message):
    params = message.get('params')
    version = params.get('protocolVersion') if isinstance(params, dict) else None
    return version if isinstance(version, str) else None


def decorate_initialize(result, requested, definition, widgets, template=DEFAULT_INSTRUCTIONS):
    """Returns (result, negotiated version). `template` is the fallback `instructions` text, `{description}` the catalog text."""
    version = negotiate(requested)
    out = dict(result)
    out['protocolVersion'] = version
    capabilities = dict(out.get('capabilities') or {})
    if widgets and 'resources' not in capabilities:
        capabilities['resources'] = {'subscribe': False, 'listChanged': False}
    out['capabilities'] = capabilities
    if not out.get('instructions') and definition.description:
        out['instructions'] = instructions(template, definition.description)
    return out, version


def instructions(template, description):
    """The fallback instructions text: the template with {description} filled in, at most MAX_INSTRUCTIONS characters."""
    return (template or DEFAULT_INSTRUCTIONS).replace('{description}', description)[:MAX_INSTRUCTIONS]


# --- tools/list -------------------------------------------------------------------------------------------------
def decorate_tools(result, version, widgets, policy=None, widget_prefix=DEFAULT_WIDGET_PREFIX):
    """Titles, annotations and widget links; `policy` (a policy.Policy) overrides the hints of the tools it lists."""
    tools = result.get('tools')
    if not isinstance(tools, list):
        return result
    out = []
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get('name'), str):
            out.append(tool)
            continue
        name = tool['name']
        read_only, destructive, idempotent, open_world = UNKNOWN_TOOL
        forced = policy.annotations(name) if policy is not None else None
        if forced is not None:
            read_only = forced['readOnlyHint']
        tool = dict(tool)
        title = tool.get('title') or (tool.get('annotations') or {}).get('title') or humanize(name)
        if at_least(version, '2025-03-26'):
            annotations = dict(tool.get('annotations') or {})
            annotations.setdefault('title', title)
            if forced is not None:
                annotations.update(forced)            # the policy wins over whatever the child says
            annotations.setdefault('readOnlyHint', read_only)
            if not annotations['readOnlyHint']:
                annotations.setdefault('destructiveHint', destructive)
                annotations.setdefault('idempotentHint', idempotent)
            else:
                annotations.setdefault('destructiveHint', False)
                annotations.setdefault('idempotentHint', True)
            annotations.setdefault('openWorldHint', open_world)
            tool['annotations'] = annotations
        if at_least(version, '2025-06-18'):
            tool.setdefault('title', title)
            if policy is not None and policy.output_items(name):
                tool.setdefault('outputSchema', ITEMS_SCHEMA)
        uri = widget_uri(widget_prefix, policy.widget(name)) if widgets and policy is not None else None
        if uri:
            meta = dict(tool.get('_meta') or {})
            ui = dict(meta.get('ui') or {})
            ui.setdefault('resourceUri', uri)
            meta['ui'] = ui
            meta.setdefault('openai/outputTemplate', uri)
            tool['_meta'] = meta
        out.append(tool)
    return {**result, 'tools': out}


# --- tools/call -------------------------------------------------------------------------------------------------
def decorate_call(name, result, version, policy=None):
    if not isinstance(result, dict) or not isinstance(result.get('content'), list):
        return result
    content = result['content']
    out = dict(result)
    kinds = [block.get('type') for block in content if isinstance(block, dict)]
    if 'image' in kinds and 'text' not in kinds:
        images = [block for block in content if isinstance(block, dict) and block.get('type') == 'image']
        size = sum(len(block.get('data') or '') * 3 // 4 for block in images)
        label = 'Screenshot' if policy is not None and policy.widget(name) == 'screenshot' else 'Image'
        kind = (images[0].get('mimeType') or 'image').split('/')[-1].upper()
        out['content'] = [{'type': 'text', 'text': f'{label} ({kind}, {max(size // 1024, 1)} KiB) is attached as an image.'},
                          *content]
    if (at_least(version, '2025-06-18') and 'structuredContent' not in out and not out.get('isError')
            and len(content) == 1 and isinstance(content[0], dict) and content[0].get('type') == 'text'):
        text = content[0].get('text')
        if isinstance(text, str) and len(text) <= MAX_PARSE and text[:1] in '{[':
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                out['structuredContent'] = parsed
            elif isinstance(parsed, list):
                out['structuredContent'] = {'items': parsed}
    return out


# --- gateway-served resources (the widgets) ---------------------------------------------------------------------
_COMMON_JS = r"""
const root = document.getElementById('root');
let seq = 0;
const pending = new Map();
function rpc(method, params) {
  const id = ++seq;
  return new Promise((resolve) => { pending.set(id, resolve); window.parent.postMessage({jsonrpc: '2.0', id, method, params}, '*'); });
}
function notify(method, params) { window.parent.postMessage({jsonrpc: '2.0', method, params}, '*'); }
function resize() { notify('ui/notifications/size-changed', {width: document.documentElement.scrollWidth, height: document.documentElement.scrollHeight}); }
function el(tag, text, cls) { const node = document.createElement(tag); if (text !== undefined) node.textContent = String(text); if (cls) node.className = cls; return node; }
window.addEventListener('message', (event) => {
  const data = event.data;
  if (!data || data.jsonrpc !== '2.0') return;
  if (data.id !== undefined && !data.method && pending.has(data.id)) { pending.get(data.id)(data.result); pending.delete(data.id); return; }
  if (data.method === 'ui/notifications/tool-result') show(data.params);
});
function start() {
  const legacy = window.openai && (window.openai.toolOutput || window.openai.toolResponseMetadata);
  if (legacy && window.openai.toolOutput) show({structuredContent: window.openai.toolOutput, content: []});
  rpc('ui/initialize', {protocolVersion: '2026-01-26', appInfo: {name: 'mcp-gateway', version: '1'}, appCapabilities: {}})
    .then(() => notify('ui/notifications/initialized', {}));
}
function textOf(result) { return (result.content || []).filter((b) => b.type === 'text').map((b) => b.text).join('\n'); }
"""

_SCREENSHOT_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<style>body{margin:0;font:13px system-ui,sans-serif;color:CanvasText;background:Canvas}img{display:block;max-width:100%;height:auto}p{margin:6px 8px}</style></head>
<body><div id="root"><p>Waiting for the screenshot&hellip;</p></div><script>""" + _COMMON_JS + r"""
function show(result) {
  const images = (result.content || []).filter((b) => b.type === 'image' && b.data);
  root.replaceChildren();
  if (!images.length) { root.append(el('p', textOf(result) || 'No image in this result.')); resize(); return; }
  for (const block of images) {
    const img = el('img'); img.alt = 'Screenshot';
    img.src = 'data:' + (block.mimeType || 'image/png') + ';base64,' + block.data;
    img.addEventListener('load', resize); root.append(img);
  }
  resize();
}
start();
</script></body></html>"""

_RECORDS_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<style>body{margin:0;font:13px system-ui,sans-serif;color:CanvasText;background:Canvas}table{border-collapse:collapse;width:100%}
th,td{border-bottom:1px solid #8884;padding:4px 8px;text-align:left;vertical-align:top;max-width:36ch;overflow-wrap:anywhere}th{position:sticky;top:0;background:Canvas}
pre{margin:8px;white-space:pre-wrap;overflow-wrap:anywhere}p{margin:6px 8px;opacity:.7}</style></head>
<body><div id="root"><p>Waiting for the result&hellip;</p></div><script>""" + _COMMON_JS + r"""
const MAX_ROWS = 200, MAX_COLS = 12;
function cell(value) { return value === null || value === undefined ? '' : (typeof value === 'object' ? JSON.stringify(value) : value); }
function table(rows) {
  const columns = [];
  for (const row of rows) for (const key of Object.keys(row)) if (!columns.includes(key) && columns.length < MAX_COLS) columns.push(key);
  const node = el('table'), head = el('tr');
  for (const column of columns) head.append(el('th', column));
  node.append(head);
  for (const row of rows.slice(0, MAX_ROWS)) { const tr = el('tr'); for (const column of columns) tr.append(el('td', cell(row[column]))); node.append(tr); }
  return node;
}
function parse(result) {
  const data = result.structuredContent;
  if (data !== undefined && data !== null) return data;
  const text = textOf(result);
  try { return JSON.parse(text); } catch (ignored) { return text; }
}
function show(result) {
  root.replaceChildren();
  let data = parse(result);
  if (data && !Array.isArray(data) && typeof data === 'object' && Array.isArray(data.items)) data = data.items;
  if (Array.isArray(data) && data.length && data.every((row) => row && typeof row === 'object' && !Array.isArray(row))) {
    root.append(table(data));
    if (data.length > MAX_ROWS) root.append(el('p', 'Showing ' + MAX_ROWS + ' of ' + data.length + ' rows.'));
  } else if (data && typeof data === 'object') {
    root.append(table(Object.entries(data).map(([key, value]) => ({field: key, value}))));
  } else {
    root.append(el('pre', typeof data === 'string' ? data : JSON.stringify(data, null, 2)));
  }
  resize();
}
start();
</script></body></html>"""

WIDGETS = {
    'screenshot': ('Screenshot', 'A screenshot a tool returned.', _SCREENSHOT_HTML),
    'records': ('Records', 'A table of the records a tool returned.', _RECORDS_HTML),
}
UI_META = {'ui': {'prefersBorder': True, 'csp': {'connectDomains': [], 'resourceDomains': [], 'frameDomains': [],
                                                 'baseUriDomains': []}}}


def resource_list(prefix=DEFAULT_WIDGET_PREFIX):
    return {'resources': [{'uri': widget_uri(prefix, kind), 'name': title, 'title': title, 'description': description,
                           'mimeType': UI_MIME, '_meta': UI_META} for kind, (title, description, _html) in WIDGETS.items()]}


def read_resource(uri, prefix=DEFAULT_WIDGET_PREFIX):
    """The resources/read result for a gateway widget, or None when the uri is not one of them."""
    kind = next((k for k in WIDGETS if uri == widget_uri(prefix, k)), None)
    widget = WIDGETS.get(kind)
    if widget is None:
        return None
    return {'contents': [{'uri': uri, 'mimeType': UI_MIME, 'text': widget[2], '_meta': UI_META}]}


LOCAL_METHODS = ('resources/list', 'resources/templates/list', 'resources/read')


def local_answer(message, widgets, child_resources=False, prefix=DEFAULT_WIDGET_PREFIX):
    """The result for a request the gateway answers itself (the widget resources), or None to forward it.

    The lists are answered here only when the child has no resources of its own; reads of the gateway's own ui:// URIs always are."""
    if not widgets:
        return None
    method = message.get('method')
    if method == 'resources/list' and not child_resources:
        return resource_list(prefix)
    if method == 'resources/templates/list' and not child_resources:
        return {'resourceTemplates': []}
    if method == 'resources/read':
        params = message.get('params')
        uri = params.get('uri') if isinstance(params, dict) else None
        return read_resource(uri, prefix) if isinstance(uri, str) else None
    return None
