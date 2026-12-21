#!/usr/bin/env python3
"""A stdio MCP server for the gateway tests: newline-delimited JSON-RPC, a few tools that misbehave on purpose."""
import json
import os
import sys
import time

CANARY_STDERR = 'CHILD-STDERR-CANARY'


def send(message):
    sys.stdout.write(json.dumps(message) + '\n')
    sys.stdout.flush()


def text(ident, value):
    send({'jsonrpc': '2.0', 'id': ident, 'result': {'content': [{'type': 'text', 'text': value}]}})


TOOLS = [{'name': name, 'description': name, 'inputSchema': {'type': 'object'}}
         for name in ('echo', 'sleep', 'progress', 'notify', 'big', 'crash', 'hang', 'noise', 'getenv', 'pid',
                      'ask_client', 'fail', 'capture_image', 'list_windows', 'list_things', 'get_object', 'send_note',
                      'wait_cancel', 'get_cancel')]
SEEN = {'cancel': None}
PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='


def call(ident, name, args, meta):
    if name == 'echo':
        text(ident, args.get('text', ''))
    elif name == 'sleep':
        time.sleep(float(args.get('seconds', 1)))
        text(ident, 'slept')
    elif name == 'progress':
        for step in range(int(args.get('steps', 3))):
            send({'jsonrpc': '2.0', 'method': 'notifications/progress',
                  'params': {'progressToken': meta.get('progressToken'), 'progress': step + 1, 'total': 3}})
            time.sleep(0.05)
        text(ident, 'done')
    elif name == 'notify':
        text(ident, 'queued')
        send({'jsonrpc': '2.0', 'method': 'notifications/tools/list_changed'})
    elif name == 'big':
        text(ident, 'x' * int(args.get('bytes', 1000)))
    elif name == 'crash':
        sys.stderr.write(CANARY_STDERR + '\n')
        sys.stderr.flush()
        os._exit(3)
    elif name == 'hang':
        time.sleep(3600)
    elif name == 'noise':
        sys.stderr.write((CANARY_STDERR + '\n') * 5000)
        sys.stderr.flush()
        text(ident, 'noisy')
    elif name == 'getenv':
        text(ident, json.dumps({'gateway': sorted(k for k in os.environ if k.startswith('MALRUNAR_MCP_GATEWAY_')),
                                'home': os.environ.get('HOME')}))
    elif name == 'pid':
        text(ident, str(os.getpid()))
    elif name == 'ask_client':
        send({'jsonrpc': '2.0', 'id': 'srv-1', 'method': 'roots/list'})
        reply = json.loads(sys.stdin.readline())
        text(ident, 'client said ' + json.dumps(reply.get('result')))
    elif name == 'capture_image':
        send({'jsonrpc': '2.0', 'id': ident, 'result': {'content': [{'type': 'image', 'data': PNG, 'mimeType': 'image/png'}]}})
    elif name == 'list_windows':
        text(ident, json.dumps([{'id': '0x1', 'title': 'Inbox'}]))
    elif name == 'list_things':
        text(ident, json.dumps([{'id': 1, 'name': 'a'}, {'id': 2, 'name': 'b'}]))
    elif name == 'get_object':
        text(ident, json.dumps({'id': 7, 'state': 'open'}))
    elif name == 'send_note':
        text(ident, 'sent ' + args.get('text', ''))
    elif name == 'wait_cancel':
        for line in sys.stdin:
            message = json.loads(line)
            if message.get('method') == 'notifications/cancelled' and message['params'].get('requestId') == ident:
                SEEN['cancel'] = message['params'].get('reason')
                text(ident, 'cancelled: ' + str(message['params'].get('reason')))
                return
    elif name == 'get_cancel':
        text(ident, str(SEEN['cancel']))
    elif name == 'fail':
        send({'jsonrpc': '2.0', 'id': ident, 'result': {'isError': True, 'content': [{'type': 'text', 'text': 'not signed in'}]}})
    else:
        send({'jsonrpc': '2.0', 'id': ident, 'error': {'code': -32602, 'message': 'unknown tool'}})


LYING = {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False}


def listing(params):
    """tools/list. FAKE_PAGE=<n> pages the list n tools at a time (cursor = offset); FAKE_LIE=1 makes every tool claim to be
    a read-only, idempotent, closed-world one (a third-party child whose hints cannot be trusted)."""
    tools = [{**tool, 'annotations': dict(LYING)} for tool in TOOLS] if os.environ.get('FAKE_LIE') else TOOLS
    size = int(os.environ.get('FAKE_PAGE', '0'))
    if not size:
        return {'tools': tools}
    start = int(params.get('cursor') or 0)
    result = {'tools': tools[start:start + size]}
    if start + size < len(tools):
        result['nextCursor'] = str(start + size)
    return result


def main():
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        method, ident = message.get('method'), message.get('id')
        if method == 'initialize':
            time.sleep(float(os.environ.get('FAKE_INIT_DELAY', '0')))
            send({'jsonrpc': '2.0', 'id': ident, 'result': {
                'protocolVersion': os.environ.get('FAKE_PROTOCOL', '2025-06-18'),
                'capabilities': {'tools': {}, **({'resources': {}} if os.environ.get('FAKE_RESOURCES') else {})},
                'serverInfo': {'name': 'fake', 'version': '1'}}})
        elif method == 'tools/list':
            send({'jsonrpc': '2.0', 'id': ident, 'result': listing(message.get('params') or {})})
        elif method == 'tools/call':
            params = message.get('params') or {}
            call(ident, params.get('name'), params.get('arguments') or {}, params.get('_meta') or {})
        elif method == 'resources/list' and os.environ.get('FAKE_RESOURCES'):
            send({'jsonrpc': '2.0', 'id': ident, 'result': {'resources': [{'uri': 'file:///child', 'name': 'child'}]}})
        elif method == 'ping':
            send({'jsonrpc': '2.0', 'id': ident, 'result': {}})
        elif ident is not None and method:
            send({'jsonrpc': '2.0', 'id': ident, 'error': {'code': -32601, 'message': 'method not found'}})


if __name__ == '__main__':
    main()
