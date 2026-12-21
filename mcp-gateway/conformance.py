#!/usr/bin/env python3
"""MCP conformance runner for the gateway's endpoints: checks in six groups (inventory, lint, negotiation,
statelessness, golden, policy), stdlib only, over plain HTTP, against any URL.

    python3 conformance.py --url http://127.0.0.1:18800/mcp/<name> --key-env MCP_KEY \
        --policy <policy dir>/<name>.json --fixture <name>.tools.json \
        [--readonly-key-env MCP_RO_KEY] [--probe-tool <read tool>] [--third-party]

It is a small stand-in for a runner built on an MCP client SDK: the check names, the order and the pass/fail/warn/skip semantics are
fixed so such a runner can take over without changing what a result means.

Safe against a live gateway: it never calls a tool unless you name one with --probe-tool (use a read tool without required arguments),
and the read-only-key check calls a tool the gateway refuses before any child starts. It sends nothing but handshakes, listings and that
refusal. Keys come from environment variables (never argv, never printed).

Result statuses: pass, fail, warn (a known gap of a third-party server or a not-yet-supported feature; does not fail the run unless
--strict), skip (not applicable or not configured).
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

MODERN = '2026-07-28'
LEGACY = ('2025-11-25', '2025-06-18')
META_VERSION = 'io.modelcontextprotocol/protocolVersion'
META_CAPS = 'io.modelcontextprotocol/clientCapabilities'
SNAKE_RE = re.compile(r'^[a-z][a-z0-9]*(_[a-z0-9]+)*$')
ANNOTATION_KEYS = ('readOnlyHint', 'destructiveHint', 'idempotentHint', 'openWorldHint')
USER_AGENT = 'mcp-conformance/1'      # some reverse proxies refuse the default Python-urllib agent


class Result:
    def __init__(self, check, name, status, detail=''):
        self.check, self.name, self.status, self.detail = check, name, status, detail

    def __repr__(self):
        return f'{self.status.upper():5} {self.check}/{self.name}' + (f': {self.detail}' if self.detail else '')


class Client:
    """A minimal Streamable HTTP client: one POST per call, JSON or a single SSE frame back."""

    def __init__(self, url, key=None, timeout=30):
        self.url, self.key, self.timeout = url, key, timeout
        self.session = None

    def post(self, body, headers=None):
        """(status, headers, decoded JSON body or None)."""
        merged = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream', 'User-Agent': USER_AGENT}
        if self.key:
            merged['Authorization'] = f'Bearer {self.key}'
        if self.session:
            merged['Mcp-Session-Id'] = self.session
        merged.update(headers or {})
        request = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers=merged, method='POST')
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status, response_headers, raw = response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as problem:
            status, response_headers, raw = problem.code, dict(problem.headers), problem.read()
        return status, {k.lower(): v for k, v in response_headers.items()}, decode(raw)

    def delete(self):
        if not self.session:
            return
        headers = {'Mcp-Session-Id': self.session, 'User-Agent': USER_AGENT}
        if self.key:
            headers['Authorization'] = f'Bearer {self.key}'
        try:
            urllib.request.urlopen(urllib.request.Request(self.url, headers=headers, method='DELETE'), timeout=10).close()
        except (urllib.error.URLError, OSError):
            pass
        self.session = None


def decode(raw):
    text = raw.decode('utf-8', 'replace').strip()
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith('data:'):
            text = line[5:].strip()
            break
    try:
        return json.loads(text)
    except ValueError:
        return None


def rpc(method, ident=1, **params):
    message = {'jsonrpc': '2.0', 'id': ident, 'method': method}
    if params:
        message['params'] = params
    return message


def modern_headers(method, name=None):
    headers = {'MCP-Protocol-Version': MODERN, 'Mcp-Method': method}
    if name is not None:
        headers['Mcp-Name'] = name
    return headers


def modern_request(method, ident=1, name=None, **params):
    params['_meta'] = {META_VERSION: MODERN, META_CAPS: {}, 'io.modelcontextprotocol/clientInfo': {'name': 'mcp-conformance', 'version': '1'}}
    if name is not None:
        params['name'] = name
    return rpc(method, ident, **params), modern_headers(method, name)


def open_legacy(client, version='2025-06-18'):
    """initialize + notifications/initialized; (answer, error text)."""
    status, headers, body = client.post(rpc('initialize', 1, protocolVersion=version, capabilities={}, clientInfo={'name': 'mcp-conformance', 'version': '1'}))
    if status != 200 or not isinstance(body, dict) or 'result' not in body:
        return None, f'initialize with {version} gave HTTP {status}'
    client.session = headers.get('mcp-session-id')
    client.post({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
    return body['result'], ''


def legacy_tools(client):
    """All tools of a legacy session, following nextCursor; None when the listing fails."""
    tools, cursor = [], None
    for _ in range(20):
        params = {'cursor': cursor} if cursor else {}
        status, _, body = client.post(rpc('tools/list', 2, **params))
        if status != 200 or not isinstance(body, dict) or 'result' not in body:
            return None
        tools += body['result'].get('tools', [])
        cursor = body['result'].get('nextCursor')
        if not cursor:
            return tools
    return None


def load_json(path):
    with open(path, encoding='utf-8') as handle:
        return json.load(handle)


def run(url, key=None, policy_path=None, fixture_path=None, readonly_key=None, probe_tool=None, third_party=False, stateless=None, timeout=30):
    """All checks; a list of Result. `stateless`: True/False says whether the 2026-07-28 front must be on (None: detect, warn when off)."""
    results = []
    add = lambda check, name, status, detail='': results.append(Result(check, name, status, detail))     # noqa: E731
    policy = load_json(policy_path) if policy_path else None
    fixture = load_json(fixture_path) if fixture_path else None

    # --- 1. inventory -----------------------------------------------------------------------------------------------------
    client = Client(url, key, timeout)
    tools = None
    try:
        init, problem = open_legacy(client)
        if init is None:
            add('inventory', 'initialize', 'fail', problem)
        else:
            add('inventory', 'initialize', 'pass', f"protocol {init.get('protocolVersion')}")
            first = legacy_tools(client)
            second = legacy_tools(client)
            if first is None:
                add('inventory', 'tools/list', 'fail', 'the listing failed')
            else:
                tools = first
                add('inventory', 'tools/list', 'pass', f'{len(first)} tools')
                same = [t.get('name') for t in first] == [t.get('name') for t in (second or [])]
                add('inventory', 'deterministic order', 'pass' if same else 'fail', '' if same else 'two listings differ in order or content')
            caps = init.get('capabilities') or {}
            for method, cap in (('resources/list', 'resources'), ('prompts/list', 'prompts')):
                if cap in caps:
                    status, _, body = client.post(rpc(method, 3))
                    add('inventory', method, 'pass' if status == 200 and isinstance(body, dict) and 'result' in body else 'fail')
                else:
                    add('inventory', method, 'skip', f'no {cap} capability')
    finally:
        client.delete()

    # --- 2. lint ----------------------------------------------------------------------------------------------------------
    if tools is None:
        add('lint', 'all', 'skip', 'no tool list')
    else:
        soft = 'warn' if third_party else 'fail'          # a third-party server's own naming and schemas are not ours to fix
        bad_names = [t['name'] for t in tools if not SNAKE_RE.match(t.get('name', ''))]
        add('lint', 'names are snake_case', soft if bad_names else 'pass', ', '.join(bad_names[:6]) + (' ...' if len(bad_names) > 6 else ''))
        short = [t['name'] for t in tools if len(t.get('description') or '') <= 20]
        add('lint', 'descriptions longer than 20 characters', soft if short else 'pass', ', '.join(short[:6]))
        by_name = {t['name']: t for t in tools}
        if policy:
            wrong = []
            for name, tool in by_name.items():
                entry = (policy.get('tools') or {}).get(name)
                hints = tool.get('annotations') or {}
                if entry is None or any(hints.get(k) is None for k in ANNOTATION_KEYS):
                    wrong.append(name)
                    continue
                if hints.get('readOnlyHint') != (entry['class'] == 'read') or hints.get('destructiveHint') != (entry['class'] == 'destructive' if entry['class'] != 'read' else False):
                    wrong.append(name)
                    continue
                for hint, field in (('idempotentHint', 'idempotent'), ('openWorldHint', 'open_world')):
                    if field in entry and hints.get(hint) != entry[field]:
                        wrong.append(name)
                        break
            add('lint', 'annotations present and equal to the policy', 'fail' if wrong else 'pass', ', '.join(wrong[:6]))
        else:
            add('lint', 'annotations present and equal to the policy', 'skip', 'no --policy')
        loose = [n for n, t in by_name.items() if (t.get('inputSchema') or {}).get('additionalProperties') is not False]
        add('lint', 'inputSchema additionalProperties false', soft if loose else 'pass', f'{len(loose)} tools' if loose else '')
        reads = [n for n, t in by_name.items() if (t.get('annotations') or {}).get('readOnlyHint')]
        no_schema = [n for n in reads if not by_name[n].get('outputSchema')]
        add('lint', 'outputSchema on every read tool', 'warn' if no_schema else 'pass', f'{len(no_schema)} of {len(reads)} read tools' if no_schema else '')

    # --- 3. negotiation ---------------------------------------------------------------------------------------------------
    c = Client(url, key, timeout)
    body, headers = modern_request('server/discover')
    status, _, answer = c.post(body, headers)
    discover_ok = status == 200 and isinstance(answer, dict) and 'result' in answer
    if discover_ok:
        result = answer['result']
        ok = MODERN in (result.get('supportedVersions') or []) and isinstance(result.get('ttlMs'), int) and result.get('cacheScope') in ('public', 'private')
        add('negotiation', 'server/discover', 'pass' if ok else 'fail', '' if ok else 'supportedVersions, ttlMs or cacheScope missing')
    else:
        add('negotiation', 'server/discover', 'warn' if stateless is not True else 'fail', f'HTTP {status}: the 2026-07-28 front is off or broken')
    for version in LEGACY:
        c = Client(url, key, timeout)
        try:
            init, problem = open_legacy(c, version)
            add('negotiation', f'initialize {version}', 'pass' if init and init.get('protocolVersion') == version else 'fail', problem)
        finally:
            c.delete()
    if discover_ok:
        body, headers = modern_request('tools/list')
        body['params']['_meta'][META_VERSION] = '1900-01-01'
        headers['MCP-Protocol-Version'] = '1900-01-01'
        status, _, answer = Client(url, key, timeout).post(body, headers)
        error = (answer or {}).get('error') if isinstance(answer, dict) else None
        ok = status == 400 and isinstance(error, dict) and error.get('code') == -32022 and 'supported' in (error.get('data') or {})
        add('negotiation', 'unknown version -> -32022', 'pass' if ok else 'fail', '' if ok else f'HTTP {status}')
        body, headers = modern_request('tools/list')
        headers['Mcp-Method'] = 'tools/call'
        status, _, answer = Client(url, key, timeout).post(body, headers)
        error = (answer or {}).get('error') if isinstance(answer, dict) else None
        add('negotiation', 'header mismatch -> -32020', 'pass' if status == 400 and isinstance(error, dict) and error.get('code') == -32020 else 'fail', f'HTTP {status}')
    else:
        add('negotiation', 'unknown version -> -32022', 'skip', 'no modern front')
        add('negotiation', 'header mismatch -> -32020', 'skip', 'no modern front')

    # --- 4. statelessness ---------------------------------------------------------------------------------------------------
    if not discover_ok:
        add('statelessness', 'all', 'warn' if stateless is not True else 'fail', 'no modern front')
    else:
        outcomes = []
        for _ in range(2):
            c = Client(url, key, timeout)
            if probe_tool:
                body, headers = modern_request('tools/call', name=probe_tool, arguments={})
            else:
                body, headers = modern_request('tools/list')
            status, response_headers, answer = c.post(body, headers)
            outcomes.append((status, 'mcp-session-id' in response_headers, json.dumps((answer or {}).get('result'), sort_keys=True) if isinstance(answer, dict) else None))
        add('statelessness', 'succeeds without a session', 'pass' if all(o[0] == 200 and o[2] for o in outcomes) else 'fail', f'HTTP {[o[0] for o in outcomes]}')
        add('statelessness', 'no Mcp-Session-Id in the reply', 'pass' if not any(o[1] for o in outcomes) else 'fail')
        add('statelessness', 'identical calls give identical results', 'pass' if outcomes[0][2] == outcomes[1][2] else 'fail',
            '' if probe_tool else 'compared tools/list (no --probe-tool)')

    # --- 5. golden ----------------------------------------------------------------------------------------------------------
    if fixture is None or tools is None:
        add('golden', 'tool names equal the fixture', 'skip', 'no --fixture or no tool list')
    else:
        expected, actual = set(fixture.get('tools') or []), {t['name'] for t in tools}
        # The gateway hides tools that are not in its policy; the fixture is the child's own list, so the policy may list more.
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        add('golden', 'tool names equal the fixture', 'fail' if (missing or extra) else 'pass',
            (f'missing {missing[:5]} ' if missing else '') + (f'extra {extra[:5]}' if extra else ''))

    # --- 6. policy ----------------------------------------------------------------------------------------------------------
    if policy is None:
        add('policy', 'every tool is in the policy', 'skip', 'no --policy')
    else:
        entries = policy.get('tools') or {}
        if fixture is not None:
            missing = sorted(set(fixture.get('tools') or []) - set(entries))
            extra = sorted(set(entries) - set(fixture.get('tools') or []))
            add('policy', 'policy lists exactly the fixture tools', 'fail' if (missing or extra) else 'pass', f'unlisted {missing[:5]} unknown {extra[:5]}' if (missing or extra) else '')
        if tools is not None:
            unlisted = sorted({t['name'] for t in tools} - set(entries))
            add('policy', 'the gateway offers no tool outside the policy', 'fail' if unlisted else 'pass', ', '.join(unlisted[:6]))
        writes = sorted(n for n, e in entries.items() if e['class'] != 'read')
        if readonly_key and writes:
            c = Client(url, readonly_key, timeout)
            try:
                init, problem = open_legacy(c)
                if init is None:
                    add('policy', 'a read-only key is refused a write tool', 'fail', problem)
                else:
                    status, _, answer = c.post(rpc('tools/call', 5, name=writes[0], arguments={}))
                    refused = isinstance(answer, dict) and 'error' in answer
                    add('policy', 'a read-only key is refused a write tool', 'pass' if refused else 'fail', writes[0])
                    listed = legacy_tools(c) or []
                    leaked = sorted(t['name'] for t in listed if entries.get(t['name'], {}).get('class') != 'read')
                    add('policy', 'a read-only key is not offered a write tool', 'fail' if leaked else 'pass', ', '.join(leaked[:6]))
            finally:
                c.delete()
        else:
            add('policy', 'a read-only key is refused a write tool', 'skip', 'no --readonly-key-env or no write tool')
    return results


def summarize(results, strict=False):
    failed = [r for r in results if r.status == 'fail' or (strict and r.status == 'warn')]
    return not failed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--url', required=True)
    parser.add_argument('--key-env', help='environment variable that holds the API key')
    parser.add_argument('--readonly-key-env', help='environment variable that holds a read-only API key')
    parser.add_argument('--policy')
    parser.add_argument('--fixture')
    parser.add_argument('--probe-tool', help='a read tool without required arguments to call statelessly (default: only listings)')
    parser.add_argument('--third-party', action='store_true', help='naming and schema gaps are warnings (a server that is not ours)')
    parser.add_argument('--require-stateless', action='store_true', help='the 2026-07-28 front must be on')
    parser.add_argument('--strict', action='store_true', help='warnings fail the run')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    key = os.environ.get(args.key_env) if args.key_env else None
    readonly = os.environ.get(args.readonly_key_env) if args.readonly_key_env else None
    results = run(args.url, key, args.policy, args.fixture, readonly, args.probe_tool, args.third_party, True if args.require_stateless else None)
    ok = summarize(results, args.strict)
    if args.json:
        print(json.dumps([r.__dict__ for r in results], indent=1))
    else:
        for result in results:
            print(result)
        print('RESULT:', 'pass' if ok else 'FAIL', f"({sum(r.status == 'pass' for r in results)} pass, {sum(r.status == 'warn' for r in results)} warn, "
              f"{sum(r.status == 'fail' for r in results)} fail, {sum(r.status == 'skip' for r in results)} skip)")
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
