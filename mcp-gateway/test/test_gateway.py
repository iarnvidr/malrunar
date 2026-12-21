"""Gateway tests: a real aiohttp server, real stdio children (fake_mcp_server.py), real key files in temp dirs.

Run with any Python 3.11+ that has aiohttp and cryptography, from the component directory:
    python3 -m unittest discover -s test -p 'test_*.py'
"""
import asyncio
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import support  # noqa: E402,F401  (puts the component and the helpers on sys.path)

HERE = support.HERE
CODE = support.CODE
import enrich  # noqa: E402
import fake_mcp_server  # noqa: E402
import gateway as gw  # noqa: E402
import keystore  # noqa: E402

FAKE = str(HERE / 'fake_mcp_server.py')
HINT = 'HINT-RENEW-SIGNIN'


def _tool(klass, **extra):
    return {'class': klass, 'scope': 'mcp:write' if klass != 'read' else 'mcp:fake', 'confirm': False, **extra}


# The tool policy every fake MCP gets in GatewayCase: every tool the fake child offers is listed, classified the way a careful
# reviewer would (a tool that is not clearly a read is a write or destructive).
FAKE_POLICY_TOOLS = {
    'list_things': _tool('read', idempotent=True, open_world=False, widget='records'),
    'get_object': _tool('read'),
    'get_cancel': _tool('read'),
    'capture_image': _tool('read', idempotent=True, open_world=False, widget='screenshot'),
    'list_windows': _tool('read', idempotent=True, open_world=False, widget='records', output_items=True),
    'send_note': _tool('write'),
    **{name: _tool('destructive', idempotent=False, open_world=True) for name in (
        'echo', 'sleep', 'progress', 'notify', 'big', 'crash', 'hang', 'noise', 'getenv', 'pid', 'ask_client', 'fail', 'wait_cancel')},
}


REQUIRED_ENV = {'MALRUNAR_MCP_GATEWAY_STATE_DIR': '/nonexistent/state', 'MALRUNAR_MCP_GATEWAY_SECRETS_DIR': '/nonexistent/secrets',
                'MALRUNAR_MCP_GATEWAY_CATALOG': '/nonexistent/catalog.json'}


def fake_policy(server='fake'):
    import policy as policy_module
    return policy_module.parse(policy_document(server), server, 'fake-policy')


RECORDS_URI = 'ui://mcp-gateway/records'
SCREENSHOT_URI = 'ui://mcp-gateway/screenshot'


def policy_document(server, tools=None):
    return {'schema': 1, 'server': server, 'scopes': {'read': f'mcp:{server}', 'write': 'mcp:write'},
            'tools': dict(FAKE_POLICY_TOOLS if tools is None else tools)}
ACCEPT_BOTH = {'Accept': 'application/json, text/event-stream'}
PAYLOAD_CANARY = 'PAYLOAD-CANARY-8f31'
FAKE_PNG = fake_mcp_server.PNG


def rpc(method, ident=1, **params):
    message = {'jsonrpc': '2.0', 'method': method}
    if ident is not None:
        message['id'] = ident
    if params:
        message['params'] = params
    return message


def call(name, ident=2, meta=None, **arguments):
    params = {'name': name, 'arguments': arguments}
    if meta:
        params['_meta'] = meta
    return {'jsonrpc': '2.0', 'id': ident, 'method': 'tools/call', 'params': params}


INIT = rpc('initialize', 1, protocolVersion='2025-06-18', capabilities={}, clientInfo={'name': 't', 'version': '1'})


def parse_sse(body):
    events = []
    for block in body.split('\n\n'):
        data = [line[6:] for line in block.split('\n') if line.startswith('data: ')]
        if data:
            events.append(json.loads('\n'.join(data)))
    return events


class GatewayCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.secrets, self.state = str(root / 'secrets'), str(root / 'state')
        self.catalog = str(root / 'catalog.json')
        self.policy_dir = root / 'policy'
        self.write_policy()
        self.set_catalog()
        self.admin = keystore.KeyAdmin(self.secrets, {'fake', 'fake2'}, path_token_mcps={'fake', 'fake2'})
        self.clients = []

    def write_policy(self, tools=None, names=('fake', 'fake2')):
        """The policy files of the fake MCPs (default: FAKE_POLICY_TOOLS)."""
        self.policy_dir.mkdir(exist_ok=True)
        for name in names:
            (self.policy_dir / f'{name}.json').write_text(json.dumps(policy_document(name, tools)))

    def set_catalog(self, **fake):
        spec = {'argv': [sys.executable, FAKE], 'max_sessions': 2, 'request_timeout': 5, 'tool_timeout': 5,
                'hint': HINT, **fake}
        Path(self.catalog).write_text(json.dumps({'fake': spec, 'fake2': {**spec, 'max_sessions': 2}}))

    def config(self, **overrides):
        values = dict(secrets_dir=self.secrets, state_dir=self.state, catalog_file=self.catalog, policy_dir=str(self.policy_dir), port=0,
                      mcps=('fake', 'fake2'), reap_interval=0.05, stop_grace=1.0, audit_stderr=False, sse_after=0.3,
                      ping_interval=0.2, key_rate_per_min=6000, key_burst=1000, ip_rate_per_min=6000, ip_burst=1000)
        values.update(overrides)
        return gw.Config(**values)

    async def start(self, **overrides):
        self.gateway = gw.Gateway(self.config(**overrides))
        client = TestClient(TestServer(self.gateway.app()))
        await client.start_server()
        self.clients.append(client)
        self.addAsyncCleanup(client.close)
        self.client = client
        return client

    def new_key(self, scopes=('*',), label='test', expires=None):
        key, token = self.admin.create(label, scopes, expires)
        return key, token

    def headers(self, token, **extra):
        return {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', **ACCEPT_BOTH, **extra}

    async def post(self, name, token, body, session=None, **extra):
        headers = self.headers(token, **extra)
        if session:
            headers['Mcp-Session-Id'] = session
        return await self.client.post(f'/mcp/{name}', data=json.dumps(body), headers=headers)

    async def open(self, token, name='fake', **extra):
        response = await self.post(name, token, INIT, **extra)
        self.assertEqual(response.status, 200, await response.text())
        sid = response.headers['Mcp-Session-Id']
        await self.post(name, token, rpc('notifications/initialized', None), sid)
        return sid

    async def tool(self, token, sid, name, ident=2, accept=None, **arguments):
        extra = {'Accept': accept} if accept else {}
        return await self.post('fake', token, call(name, ident, **arguments), sid, **extra)

    async def wait_for(self, predicate, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return True
            await asyncio.sleep(0.02)
        return predicate()


class AuthTests(GatewayCase):
    async def test_bearer_and_x_api_key_both_work(self):
        await self.start()
        _, token = self.new_key()
        response = await self.post('fake', token, INIT)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['result']['serverInfo']['name'], 'fake')
        response = await self.client.post('/mcp/fake', data=json.dumps(INIT), headers={
            'X-API-Key': token, 'Content-Type': 'application/json', **ACCEPT_BOTH})
        self.assertEqual(response.status, 200)

    async def test_missing_wrong_malformed_unknown_and_conflicting_keys_are_all_the_same_401(self):
        await self.start()
        key, token = self.new_key()
        wrong_secret = f'mcpgw_{key.id}.' + 'A' * 43
        unknown_id = 'mcpgw_' + '0' * 16 + '.' + 'A' * 43
        bodies = set()
        for headers in ({}, {'Authorization': 'Bearer nonsense'}, {'Authorization': f'Bearer {wrong_secret}'},
                        {'Authorization': f'Bearer {unknown_id}'}, {'Authorization': 'Basic ' + 'QQ=='},
                        {'Authorization': f'Bearer {token}', 'X-API-Key': wrong_secret}):
            response = await self.client.post('/mcp/fake', data=json.dumps(INIT), headers={
                'Content-Type': 'application/json', **ACCEPT_BOTH, **headers})
            self.assertEqual(response.status, 401, headers)
            self.assertIn('Bearer', response.headers['WWW-Authenticate'])
            bodies.add(await response.text())
        self.assertEqual(len(bodies), 1)            # no oracle: unknown, wrong and malformed look alike
        self.assertEqual(self.gateway.sessions, {})

    async def test_basic_auth_header_does_not_block_x_api_key(self):
        await self.start()
        _, token = self.new_key()
        response = await self.client.post('/mcp/fake', data=json.dumps(INIT), headers={
            'Authorization': 'Basic QQ==', 'X-API-Key': token, 'Content-Type': 'application/json', **ACCEPT_BOTH})
        self.assertEqual(response.status, 200)

    async def test_key_in_url_is_refused_even_when_valid(self):
        await self.start()
        _, token = self.new_key()
        for query in (f'?api_key={token}', '?x=1'):
            response = await self.client.post('/mcp/fake' + query, data=json.dumps(INIT), headers=self.headers(token))
            self.assertEqual(response.status, 400)

    async def test_scope_limits_which_mcp_a_key_can_use(self):
        await self.start()
        _, only_fake = self.new_key(('fake',), 'scoped')
        _, everything = self.new_key()
        self.assertEqual((await self.post('fake', only_fake, INIT)).status, 200)
        self.assertEqual((await self.post('fake2', only_fake, INIT)).status, 403)
        self.assertEqual((await self.post('fake2', everything, INIT)).status, 200)
        self.assertEqual((await self.client.post('/mcp/nope', data='{}', headers=self.headers(everything))).status, 404)

    async def test_a_session_belongs_to_its_key(self):
        await self.start()
        _, first = self.new_key(label='first')
        _, second = self.new_key(label='second')
        sid = await self.open(first)
        response = await self.tool(second, sid, 'echo', text='hi')
        self.assertEqual(response.status, 404)
        self.assertEqual((await self.client.delete('/mcp/fake', headers={**self.headers(second), 'Mcp-Session-Id': sid})).status, 404)
        self.assertEqual((await self.tool(first, sid, 'echo', text='hi')).status, 200)

    async def test_revoke_is_immediate_and_ends_open_sessions(self):
        await self.start()
        key, token = self.new_key()
        sid = await self.open(token)
        pid = int(json.loads((await (await self.tool(token, sid, 'pid')).json())['result']['content'][0]['text']))
        self.admin.revoke(key.id)
        self.assertEqual((await self.post('fake', token, INIT)).status, 401)
        self.assertEqual((await self.tool(token, sid, 'echo', text='x')).status, 401)
        self.assertTrue(await self.wait_for(lambda: not self.gateway.sessions))
        self.assertTrue(await self.wait_for(lambda: not pid_alive(pid)))

    async def test_expired_key_is_refused(self):
        await self.start()
        _, token = self.new_key(expires=int(time.time()) - 5)
        self.assertEqual((await self.post('fake', token, INIT)).status, 401)

    async def test_rotate_with_and_without_grace(self):
        self.set_catalog(max_sessions=20)
        await self.start()
        old_key, old = self.new_key(label='laptop')
        new_key, new = self.admin.rotate(old_key.id, grace_seconds=60)
        self.assertEqual((await self.post('fake', old, INIT)).status, 200)
        self.assertEqual((await self.post('fake', new, INIT)).status, 200)
        self.assertEqual((new_key.label, new_key.scopes, new_key.rotated_from), ('laptop', ('*',), old_key.id))
        _, third = self.admin.rotate(new_key.id)
        self.assertEqual((await self.post('fake', new, INIT)).status, 401)
        self.assertEqual((await self.post('fake', third, INIT)).status, 200)

    async def test_key_file_problems_fail_closed(self):
        await self.start()
        key, token = self.new_key()
        path = Path(self.secrets) / 'keys.json'
        self.assertEqual((await self.post('fake', token, INIT)).status, 200)
        os.chmod(path, 0o644)
        self.assertEqual((await self.post('fake', token, INIT)).status, 503)
        self.assertEqual((await (await self.client.get('/health')).json())['keys'], 'unavailable')
        os.chmod(path, 0o600)
        self.assertEqual((await self.post('fake', token, INIT)).status, 200)
        path.write_text('{not json')
        os.chmod(path, 0o600)
        self.assertEqual((await self.post('fake', token, INIT)).status, 503)
        path.unlink()
        self.assertEqual((await self.post('fake', token, INIT)).status, 401)     # no keys at all: nobody gets in

    async def test_key_file_is_private_and_holds_no_plaintext(self):
        _, token = self.new_key()
        path = Path(self.secrets) / 'keys.json'
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(Path(self.secrets).stat().st_mode), 0o700)
        text = path.read_text()
        self.assertNotIn(token.split('.')[1], text)
        self.assertNotIn(token, text)
        record = json.loads(text)['keys'][0]
        self.assertEqual(len(record['salt']), 32)
        self.assertEqual(len(record['hash']), 64)
        _, other = self.new_key(label='other')
        salts = {k['salt'] for k in json.loads(path.read_text())['keys']}
        self.assertEqual(len(salts), 2)             # every key has its own salt
        self.assertNotEqual(token, other)


class RateLimitTests(GatewayCase):
    async def test_per_key_limit_returns_429_with_retry_after(self):
        await self.start(key_rate_per_min=60, key_burst=3)
        _, token = self.new_key()
        statuses = [(await self.client.get('/mcp/fake', headers=self.headers(token))).status for _ in range(5)]
        self.assertEqual(statuses[:3], [404, 404, 404])           # authenticated, but there is no such session
        self.assertEqual(statuses[3:], [429, 429])
        response = await self.client.get('/mcp/fake', headers=self.headers(token))
        self.assertIn('Retry-After', response.headers)
        _, other = self.new_key(label='other')
        self.assertEqual((await self.client.get('/mcp/fake', headers=self.headers(other))).status, 404)

    async def test_per_ip_limit_applies_before_authentication(self):
        await self.start(ip_rate_per_min=60, ip_burst=3)
        for _ in range(3):
            self.assertEqual((await self.client.post('/mcp/fake', data='{}', headers={'X-Forwarded-For': '203.0.113.9'})).status, 401)
        self.assertEqual((await self.client.post('/mcp/fake', data='{}', headers={'X-Forwarded-For': '203.0.113.9'})).status, 429)
        self.assertEqual((await self.client.post('/mcp/fake', data='{}', headers={'X-Forwarded-For': '203.0.113.10'})).status, 401)

    async def test_repeated_bad_keys_lock_that_ip_but_not_valid_clients(self):
        await self.start(fail_rate_per_min=60, fail_burst=3)
        _, token = self.new_key()
        bad = {'Authorization': 'Bearer mcpgw_' + '1' * 16 + '.' + 'B' * 43, 'X-Forwarded-For': '198.51.100.7'}
        statuses = [(await self.client.post('/mcp/fake', data='{}', headers=bad)).status for _ in range(5)]
        self.assertEqual(statuses, [401, 401, 401, 429, 429])
        good = await self.client.post('/mcp/fake', data=json.dumps(INIT), headers={
            **self.headers(token), 'X-Forwarded-For': '198.51.100.7'})
        self.assertEqual(good.status, 200)

    async def test_global_failure_limit_throttles_rotating_ips(self):
        await self.start(global_fail_rate_per_min=60, global_fail_burst=3)
        statuses = []
        for index in range(5):
            response = await self.client.post('/mcp/fake', data='{}', headers={'X-Forwarded-For': f'192.0.2.{index + 1}'})
            statuses.append(response.status)
        self.assertEqual(statuses, [401, 401, 401, 429, 429])


class SessionTests(GatewayCase):
    async def test_full_lifecycle(self):
        await self.start()
        _, token = self.new_key()
        init = await self.post('fake', token, INIT)
        sid = init.headers['Mcp-Session-Id']
        self.assertGreaterEqual(len(sid), 32)
        self.assertEqual((await self.post('fake', token, rpc('notifications/initialized', None), sid)).status, 202)
        listing = await (await self.post('fake', token, rpc('tools/list', 2), sid)).json()
        self.assertIn('echo', [t['name'] for t in listing['result']['tools']])
        answer = await (await self.tool(token, sid, 'echo', text='hello')).json()
        self.assertEqual(answer['result']['content'][0]['text'], 'hello')
        pid = int(json.loads((await (await self.tool(token, sid, 'pid', 3)).json())['result']['content'][0]['text']))
        self.assertTrue(pid_alive(pid))
        self.assertEqual((await self.client.delete('/mcp/fake', headers={**self.headers(token), 'Mcp-Session-Id': sid})).status, 204)
        self.assertEqual((await self.tool(token, sid, 'echo', text='again')).status, 404)
        self.assertTrue(await self.wait_for(lambda: not pid_alive(pid)))

    async def test_session_header_rules(self):
        await self.start()
        _, token = self.new_key()
        response = await self.post('fake', token, rpc('tools/list', 2))
        self.assertEqual(response.status, 400)
        response = await self.post('fake', token, rpc('tools/list', 2), 'no-such-session')
        self.assertEqual(response.status, 404)
        sid = await self.open(token)
        response = await self.post('fake', token, INIT, sid)
        self.assertEqual(response.status, 400)

    async def test_request_validation(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        for data, status in (('{broken', 400), ('[]', 400), ('"text"', 400), ('{"jsonrpc":"1.0","id":1,"method":"x"}', 400),
                             ('{"jsonrpc":"2.0","id":true,"method":"x"}', 400)):
            response = await self.client.post('/mcp/fake', data=data, headers={**self.headers(token), 'Mcp-Session-Id': sid})
            self.assertEqual(response.status, status, data)
        response = await self.client.post('/mcp/fake', data='{}', headers={
            'Authorization': f'Bearer {token}', 'Content-Type': 'text/plain', 'Mcp-Session-Id': sid})
        self.assertEqual(response.status, 415)
        self.assertEqual((await self.client.put('/mcp/fake', headers=self.headers(token))).status, 405)

    async def test_batch_returns_an_array(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        body = [call('echo', 10, text='a'), call('echo', 11, text='b')]
        answers = await (await self.post('fake', token, body, sid)).json()
        self.assertEqual([a['id'] for a in answers], [10, 11])
        self.assertEqual([a['result']['content'][0]['text'] for a in answers], ['a', 'b'])

    async def test_duplicate_in_flight_id_is_refused(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        slow = asyncio.ensure_future(self.tool(token, sid, 'sleep', ident=7, accept='application/json', seconds=0.6))
        await asyncio.sleep(0.2)
        second = await self.tool(token, sid, 'echo', ident=7, text='x')
        self.assertEqual(second.status, 400)
        self.assertEqual((await slow).status, 200)

    async def test_requests_run_concurrently_in_one_session(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        started = time.monotonic()
        # The fake server is single-threaded, so this checks routing of two answers, not parallel execution.
        first, second = await asyncio.gather(
            self.tool(token, sid, 'echo', ident=20, text='one'), self.tool(token, sid, 'echo', ident=21, text='two'))
        self.assertEqual((await first.json())['result']['content'][0]['text'], 'one')
        self.assertEqual((await second.json())['result']['content'][0]['text'], 'two')
        self.assertLess(time.monotonic() - started, 4)

    async def test_idle_sessions_are_closed_and_their_child_ends(self):
        await self.start(idle_timeout=0.4)
        _, token = self.new_key()
        sid = await self.open(token)
        pid = int(json.loads((await (await self.tool(token, sid, 'pid')).json())['result']['content'][0]['text']))
        self.assertTrue(await self.wait_for(lambda: not self.gateway.sessions, 5))
        self.assertTrue(await self.wait_for(lambda: not pid_alive(pid)))
        self.assertEqual((await self.tool(token, sid, 'echo', text='x')).status, 404)

    async def test_busy_session_is_not_reaped_while_a_call_runs(self):
        await self.start(idle_timeout=0.3)
        _, token = self.new_key()
        sid = await self.open(token)
        response = await self.tool(token, sid, 'sleep', accept='application/json', seconds=1.0)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['result']['content'][0]['text'], 'slept')

    async def test_concurrency_cap_per_mcp_and_per_key(self):
        await self.start(max_sessions_per_key=2)
        _, first = self.new_key(label='a')
        _, second = self.new_key(label='b')
        sid_a = await self.open(first)
        await self.open(first)
        refused = await self.post('fake', second, INIT)
        self.assertEqual(refused.status, 503)
        self.assertIn('session limit', (await refused.json())['error']['message'])
        await self.client.delete('/mcp/fake', headers={**self.headers(first), 'Mcp-Session-Id': sid_a})
        self.assertEqual((await self.post('fake', second, INIT)).status, 200)
        self.assertEqual((await self.post('fake2', first, INIT)).status, 200)       # another MCP has its own cap
        self.assertEqual((await self.post('fake2', first, INIT)).status, 429)      # the key's own limit (2) is now reached

    async def test_child_crash_is_a_clear_error_and_frees_the_slot(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        response = await self.tool(token, sid, 'crash')
        self.assertEqual(response.status, 200)
        error = (await response.json())['error']
        self.assertEqual(error['code'], gw.E_EXITED)
        self.assertIn('exit status 3', error['message'])
        self.assertIn(HINT, error['message'])
        self.assertEqual((await self.tool(token, sid, 'echo', text='x')).status, 404)
        self.assertEqual(self.gateway.sessions, {})
        again = await self.open(token)
        answer = await (await self.tool(token, again, 'echo', text='back')).json()
        self.assertEqual(answer['result']['content'][0]['text'], 'back')

    async def test_unresponsive_child_times_out_with_a_hint_and_is_killed(self):
        self.set_catalog(tool_timeout=0.6)
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        pid = int(json.loads((await (await self.tool(token, sid, 'pid')).json())['result']['content'][0]['text']))
        started = time.monotonic()
        response = await self.tool(token, sid, 'hang', accept='application/json')
        self.assertLess(time.monotonic() - started, 4)
        error = (await response.json())['error']
        self.assertEqual(error['code'], gw.E_TIMEOUT)
        self.assertIn(HINT, error['message'])
        self.assertTrue(await self.wait_for(lambda: not pid_alive(pid), 8))
        self.assertEqual((await self.tool(token, sid, 'echo', text='x')).status, 404)

    async def test_tool_errors_pass_through_unchanged(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        answer = await (await self.tool(token, sid, 'fail')).json()
        self.assertTrue(answer['result']['isError'])
        self.assertEqual(answer['result']['content'][0]['text'], 'not signed in')
        unknown = await (await self.tool(token, sid, 'nothing')).json()
        self.assertEqual(unknown['error']['code'], gw.E_FORBIDDEN)     # not in the policy: refused by the gateway, never asked of the child

    async def test_failed_initialize_leaves_no_session(self):
        self.set_catalog(argv=[sys.executable, '-c', 'import sys; sys.exit(78)'])
        await self.start()
        _, token = self.new_key()
        response = await self.post('fake', token, INIT)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['error']['code'], gw.E_EXITED)
        self.assertNotIn('Mcp-Session-Id', response.headers)
        self.assertTrue(await self.wait_for(lambda: not self.gateway.sessions))

    async def test_missing_program_is_a_503_not_a_hang(self):
        self.set_catalog(argv=['/nonexistent/mcp-server'])
        await self.start()
        _, token = self.new_key()
        response = await self.post('fake', token, INIT)
        self.assertEqual(response.status, 503)
        self.assertEqual(self.gateway.sessions, {})

    async def test_origin_is_checked_when_present(self):
        await self.start(allowed_origins=('https://ok.example',))
        _, token = self.new_key()
        self.assertEqual((await self.post('fake', token, INIT, Origin='https://evil.example')).status, 403)
        self.assertEqual((await self.post('fake', token, INIT, Origin='https://ok.example')).status, 200)

    async def test_child_environment_hides_gateway_settings(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        env = json.loads((await (await self.tool(token, sid, 'getenv')).json())['result']['content'][0]['text'])
        self.assertEqual(env['gateway'], [])
        self.assertTrue(env['home'])

    async def test_children_that_write_a_lot_to_stderr_do_not_block(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        answer = await (await self.tool(token, sid, 'noise')).json()
        self.assertEqual(answer['result']['content'][0]['text'], 'noisy')


class ProcessGroupTests(GatewayCase):
    GROUP_FAKE = str(HERE / 'group_mcp_server.py')

    async def session_with_helper(self, **overrides):
        pid_file = Path(self.tmp.name) / 'helper.pid'
        self.set_catalog(argv=[sys.executable, self.GROUP_FAKE], env={'GRANDCHILD_PID_FILE': str(pid_file)})
        await self.start(**overrides)
        _, token = self.new_key()
        sid = await self.open(token)
        self.assertTrue(await self.wait_for(pid_file.exists))
        helper = int(pid_file.read_text())
        self.assertTrue(pid_alive(helper))
        return token, sid, helper

    async def test_helpers_started_by_a_child_end_with_its_session(self):
        token, sid, helper = await self.session_with_helper()
        self.assertEqual((await self.client.delete('/mcp/fake', headers={**self.headers(token), 'Mcp-Session-Id': sid})).status, 204)
        self.assertTrue(await self.wait_for(lambda: not pid_alive(helper), 8))

    async def test_a_protected_process_is_never_signalled(self):
        protected_pid_file = Path(self.tmp.name) / 'protected.pid'
        token, sid, helper = await self.session_with_helper(protected_pid_files=(str(protected_pid_file),))
        protected_pid_file.write_text(str(helper))            # pretend the helper is a long-lived process something else started
        try:
            self.assertEqual((await self.client.delete('/mcp/fake', headers={**self.headers(token), 'Mcp-Session-Id': sid})).status, 204)
            await asyncio.sleep(2.5)
            self.assertTrue(pid_alive(helper))
        finally:
            os.kill(helper, 9)


class StreamingTests(GatewayCase):
    async def test_progress_notifications_make_the_answer_an_sse_stream(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        response = await self.post('fake', token, call('progress', 5, meta={'progressToken': 'tok-1'}, steps=3), sid)
        self.assertEqual(response.status, 200)
        self.assertTrue(response.headers['Content-Type'].startswith('text/event-stream'))
        events = parse_sse(await response.text())
        methods = [e.get('method') for e in events]
        self.assertEqual(methods[:3], ['notifications/progress'] * 3)
        self.assertEqual(events[-1]['id'], 5)
        self.assertEqual(events[-1]['result']['content'][0]['text'], 'done')

    async def test_without_sse_in_accept_progress_is_dropped_and_json_returned(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        response = await self.post('fake', token, call('progress', 5, meta={'progressToken': 1}), sid, Accept='application/json')
        self.assertTrue(response.headers['Content-Type'].startswith('application/json'))
        self.assertEqual((await response.json())['result']['content'][0]['text'], 'done')

    async def test_slow_call_switches_to_sse_with_keepalive_pings(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        response = await self.tool(token, sid, 'sleep', seconds=1.0)
        self.assertTrue(response.headers['Content-Type'].startswith('text/event-stream'))
        body = await response.text()
        self.assertIn(': ping', body)
        self.assertEqual(parse_sse(body)[-1]['result']['content'][0]['text'], 'slept')

    async def test_sse_only_clients_always_get_sse(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        response = await self.tool(token, sid, 'echo', accept='text/event-stream', text='quick')
        self.assertTrue(response.headers['Content-Type'].startswith('text/event-stream'))
        self.assertEqual(parse_sse(await response.text())[-1]['result']['content'][0]['text'], 'quick')

    async def test_fast_call_is_plain_json(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        response = await self.tool(token, sid, 'echo', text='quick')
        self.assertTrue(response.headers['Content-Type'].startswith('application/json'))

    async def test_get_stream_delivers_server_initiated_messages(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        stream = await self.client.get('/mcp/fake', headers={**self.headers(token), 'Mcp-Session-Id': sid, 'Accept': 'text/event-stream'})
        self.assertEqual(stream.status, 200)
        await asyncio.sleep(0.1)
        await self.tool(token, sid, 'notify')
        line = b''
        end = time.monotonic() + 5
        while b'list_changed' not in line and time.monotonic() < end:
            line += await asyncio.wait_for(stream.content.readline(), 5)
        self.assertIn(b'notifications/tools/list_changed', line)
        stream.close()

    async def test_get_requires_event_stream_and_a_session(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        self.assertEqual((await self.client.get('/mcp/fake', headers={**self.headers(token), 'Mcp-Session-Id': sid, 'Accept': 'application/json'})).status, 406)
        self.assertEqual((await self.client.get('/mcp/fake', headers={**self.headers(token), 'Accept': 'text/event-stream'})).status, 404)

    async def test_notifications_before_a_stream_is_open_wait_for_it(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        await self.tool(token, sid, 'notify', accept='application/json')
        await asyncio.sleep(0.1)
        stream = await self.client.get('/mcp/fake', headers={**self.headers(token), 'Mcp-Session-Id': sid, 'Accept': 'text/event-stream'})
        chunk = await asyncio.wait_for(stream.content.readline(), 5)
        self.assertIn(b'message', chunk)
        stream.close()

    async def test_server_request_round_trip(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        response = await self.tool(token, sid, 'ask_client', ident=30)      # headers arrive with the question
        self.assertTrue(response.headers['Content-Type'].startswith('text/event-stream'))
        buffer = b''
        answered = False
        end = time.monotonic() + 10
        while time.monotonic() < end and b'client said' not in buffer:
            chunk = await asyncio.wait_for(response.content.readline(), 5)
            if not chunk:
                break
            buffer += chunk
            if not answered and b'roots/list' in buffer:
                answer = await self.post('fake', token, {'jsonrpc': '2.0', 'id': 'srv-1', 'result': {'roots': []}}, sid)
                self.assertEqual(answer.status, 202)
                answered = True
        self.assertTrue(answered)
        self.assertEqual(parse_sse(buffer.decode())[-1]['result']['content'][0]['text'], 'client said {"roots": []}')


class PayloadTests(GatewayCase):
    async def test_large_request_and_response_round_trip(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        text = 'x' * (6 * 1024 * 1024)
        response = await self.tool(token, sid, 'echo', text=text)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['result']['content'][0]['text'], text)
        big = await (await self.tool(token, sid, 'big', ident=3, bytes=5 * 1024 * 1024)).json()
        self.assertEqual(len(big['result']['content'][0]['text']), 5 * 1024 * 1024)

    async def test_body_over_the_limit_is_413(self):
        await self.start(max_body=100_000)
        _, token = self.new_key()
        sid = await self.open(token)
        response = await self.tool(token, sid, 'echo', text='x' * 200_000)
        self.assertEqual(response.status, 413)
        self.assertEqual((await self.tool(token, sid, 'echo', text='still fine')).status, 200)

    async def test_reply_over_the_limit_ends_the_session_with_a_clear_error(self):
        await self.start(max_message=200_000)
        _, token = self.new_key()
        sid = await self.open(token)
        response = await self.tool(token, sid, 'big', bytes=500_000)
        error = (await response.json())['error']
        self.assertEqual(error['code'], gw.E_EXITED)
        self.assertIn('larger than the gateway allows', error['message'])


class ReadinessTests(GatewayCase):
    """The readiness probe of a catalog entry ({file|http|tcp}): checked before a child is started; a failure is a 503 with the entry's hint."""

    async def test_a_file_probe_needs_its_file_and_adds_the_notes_that_apply(self):
        connection = Path(self.tmp.name) / 'connection.json'
        flag = Path(self.tmp.name) / 'signed-out'
        self.set_catalog(readiness={'type': 'file', 'path': str(connection), 'message': 'The helper is not running (no connection file).',
                                    'notes': [{'if_exists': str(flag), 'say': 'It is signed out.'}]})
        await self.start()
        _, token = self.new_key()
        response = await self.post('fake', token, INIT)
        self.assertEqual(response.status, 503)
        error = (await response.json())['error']
        self.assertEqual(error['code'], gw.E_UNAVAILABLE)
        self.assertEqual(error['data']['limit'], 'not_ready')
        self.assertIn('no connection file', error['message'])
        self.assertNotIn('signed out', error['message'])
        self.assertTrue(error['message'].endswith(HINT))
        flag.write_text('')
        self.assertIn('It is signed out.', (await (await self.post('fake', token, INIT)).json())['error']['message'])
        connection.write_text('{}')
        self.assertEqual((await self.post('fake', token, INIT)).status, 200)
        self.assertEqual(len(self.gateway.sessions), 1)

    async def test_an_http_probe_needs_a_matching_record_and_tells_an_outage_apart(self):
        state = {'items': []}

        async def health(_request):
            return web.json_response(state)

        app = web.Application()
        app.router.add_get('/health', health)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.set_catalog(readiness={'type': 'http', 'url': str(server.make_url('/health')), 'timeout': 2,
                                    'expect_list': {'key': 'items', 'match': {'id': 'unit-1', 'connected': True}},
                                    'message': 'The unit is not connected.', 'unreachable': 'The unit service is not answering.'})
        await self.start()
        _, token = self.new_key()
        response = await self.post('fake', token, INIT)
        self.assertEqual(response.status, 503)
        self.assertIn('not connected', (await response.json())['error']['message'])
        state['items'] = [{'id': 'unit-2', 'connected': True}, {'id': 'unit-1', 'connected': False}]      # no record matches both fields
        self.assertEqual((await self.post('fake', token, INIT)).status, 503)
        state['items'] = [{'id': 'unit-1', 'connected': True}]
        self.assertEqual((await self.post('fake', token, INIT)).status, 200)
        await server.close()
        response = await self.post('fake', token, INIT)
        self.assertEqual(response.status, 503)
        message = (await response.json())['error']['message']
        self.assertIn('not answering', message)
        self.assertIn(HINT, message)

    async def test_an_http_probe_without_expectations_only_needs_an_answer(self):
        async def health(_request):
            return web.Response(text='not json')

        app = web.Application()
        app.router.add_get('/health', health)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.set_catalog(readiness={'type': 'http', 'url': str(server.make_url('/health'))})
        await self.start()
        _, token = self.new_key()
        self.assertEqual((await self.post('fake', token, INIT)).status, 200)

    async def test_a_tcp_probe_needs_a_listener(self):
        import socket
        free = socket.socket()
        free.bind(('127.0.0.1', 0))
        port = free.getsockname()[1]
        free.close()
        self.set_catalog(readiness={'type': 'tcp', 'host': '127.0.0.1', 'port': port, 'message': 'The service is not reachable.'})
        await self.start()
        _, token = self.new_key()
        response = await self.post('fake', token, INIT)
        self.assertEqual(response.status, 503)
        body = await response.json()
        self.assertEqual(body['error']['code'], gw.E_UNAVAILABLE)
        self.assertIn('not reachable', body['error']['message'])
        self.assertIn(HINT, body['error']['message'])
        server = await asyncio.start_server(lambda reader, writer: writer.close(), '127.0.0.1', port)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        self.assertEqual((await self.post('fake', token, INIT)).status, 200)

    async def test_no_probe_means_no_check(self):
        await self.start()
        _, token = self.new_key()
        self.assertEqual((await self.post('fake', token, INIT)).status, 200)

    def test_the_catalog_checks_every_readiness_spec(self):
        import catalog
        good = {'type': 'file', 'path': '/x'}
        self.assertEqual(catalog.parse({'a': {'argv': ['x'], 'readiness': good}})['a'].readiness, good)
        self.assertEqual(catalog.parse({'a': {'argv': ['x']}})['a'].readiness, {})
        bad = {
            'unknown type': {'type': 'udp'}, 'not an object': 'file', 'file without path': {'type': 'file'},
            'file with a url': {'type': 'file', 'path': '/x', 'url': 'http://h/'}, 'bad notes': {'type': 'file', 'path': '/x', 'notes': [{'say': 'x'}]},
            'http without url': {'type': 'http'}, 'url not http': {'type': 'http', 'url': 'file:///etc/passwd'},
            'bad expectation': {'type': 'http', 'url': 'http://h/', 'expect_list': {'key': 'k'}},
            'tcp without port': {'type': 'tcp', 'host': 'h'}, 'port 0': {'type': 'tcp', 'host': 'h', 'port': 0},
            'port as text': {'type': 'tcp', 'host': 'h', 'port': '80'}, 'timeout too long': {'type': 'tcp', 'host': 'h', 'port': 80, 'timeout': 99},
            'message not text': {'type': 'tcp', 'host': 'h', 'port': 80, 'message': 5},
        }
        for label, spec in bad.items():
            with self.subTest(label):
                with self.assertRaises(ValueError) as caught:
                    catalog.parse({'a': {'argv': ['x'], 'readiness': spec}})
                self.assertIn('a: readiness', str(caught.exception))


class HealthTests(GatewayCase):
    async def test_health_needs_no_key_and_shows_no_secret(self):
        await self.start()
        _, token = self.new_key()
        await self.open(token)
        response = await self.client.get('/health')
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['mcps']['fake']['sessions'], 1)
        self.assertNotIn(token.split('.')[1], json.dumps(data))
        self.assertEqual((await self.client.get('/nothing')).status, 404)

    async def test_unknown_paths_under_mcp_are_404(self):
        await self.start()
        _, token = self.new_key()
        for path in ('/mcp/', '/mcp/fake/extra/more', '/mcp/..%2fhealth', '/mcp'):
            response = await self.client.post(path, data='{}', headers=self.headers(token))
            self.assertIn(response.status, (404, 405), path)

    async def test_audit_failure_fails_closed(self):
        if os.geteuid() == 0:
            self.skipTest('root can write anywhere')
        self.set_catalog(max_sessions=20)
        await self.start()
        _, token = self.new_key()
        self.assertEqual((await self.post('fake', token, INIT)).status, 200)
        self.gateway.audit._handle.close()
        self.gateway.audit._handle = None
        os.unlink(self.gateway.audit.path)
        os.chmod(self.state, 0o500)
        try:
            await self.post('fake', token, INIT)                                  # served, but its record cannot be written
            self.assertEqual((await self.post('fake', token, INIT)).status, 503)  # from now on nothing runs unrecorded
            self.assertEqual((await self.client.get('/health')).status, 200)
            self.assertEqual((await (await self.client.get('/health')).json())['status'], 'degraded')
        finally:
            os.chmod(self.state, 0o700)
        self.assertEqual((await self.post('fake', token, INIT)).status, 200)


class LogHygieneTests(GatewayCase):
    async def test_no_key_payload_or_child_output_reaches_the_logs(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            await self.start(audit_stderr=True)
            key, token = self.new_key(label='hygiene')
            secret = token.split('.')[1]
            sid = await self.open(token)
            await self.tool(token, sid, 'echo', text=PAYLOAD_CANARY)
            await self.tool(token, sid, 'crash', ident=9)
            bad = f'mcpgw_{key.id}.' + 'Z' * 43
            await self.client.post('/mcp/fake', data=json.dumps(INIT), headers={'Authorization': f'Bearer {bad}'})
            await self.client.post('/mcp/fake', data='{}', headers={'X-API-Key': 'secret-looking-value'})
            sid2 = await self.open(token)
            await self.client.delete('/mcp/fake', headers={**self.headers(token), 'Mcp-Session-Id': sid2})
            await self.gateway._on_cleanup(None)
        audit = Path(self.state, 'audit.jsonl').read_text()
        everything = audit + errors.getvalue()
        for forbidden in (token, secret, 'Z' * 43, 'secret-looking-value', PAYLOAD_CANARY, 'CHILD-STDERR-CANARY', sid, sid2):
            self.assertNotIn(forbidden, everything)
        records = [json.loads(line) for line in audit.splitlines()]
        requests = [r for r in records if r['event'] == 'request']
        calls = [r for r in requests if r.get('tool') == 'echo']
        self.assertEqual(len(calls), 1)
        self.assertEqual((calls[0]['key'], calls[0]['mcp'], calls[0]['method'], calls[0]['status'], calls[0]['rpc']),
                         (key.id, 'fake', 'tools/call', 200, 'ok'))
        self.assertTrue(any(r.get('reason') == 'auth' and r['status'] == 401 for r in requests))
        self.assertTrue(any(r['event'] == 'session_close' and r['exit'] == 3 for r in records))
        for record in requests:
            self.assertTrue(set(record) <= {'ts', 'event', 'ip', 'mcp', 'http', 'status', 'ms', 'key', 'method', 'tool', 'rpc', 'reason', 'sse', 'auth'})


class EnrichUnitTests(unittest.TestCase):
    def test_there_is_no_name_based_classification_left(self):
        for name in ('classify_tool', 'is_read_only', 'filter_read_only', 'KNOWN', 'READ_VERBS', 'WRITE_VERBS', 'OUTPUT_SCHEMAS'):
            self.assertFalse(hasattr(enrich, name), name)

    def test_a_tool_the_policy_does_not_list_gets_the_cautious_annotations(self):
        tool = enrich.decorate_tools({'tools': [{'name': 'list_x'}]}, '2025-11-25', True)['tools'][0]
        self.assertEqual({k: tool['annotations'][k] for k in ('readOnlyHint', 'destructiveHint', 'idempotentHint', 'openWorldHint')},
                         {'readOnlyHint': False, 'destructiveHint': True, 'idempotentHint': False, 'openWorldHint': True})
        self.assertNotIn('_meta', tool)                               # no policy entry, no widget (the name says nothing)

    def test_widget_uris_follow_the_prefix_and_only_two_kinds_exist(self):
        self.assertEqual(enrich.widget_uri('ui://x/', 'records'), 'ui://x/records')
        self.assertEqual(enrich.widget_uri(enrich.DEFAULT_WIDGET_PREFIX, 'screenshot'), SCREENSHOT_URI)
        for kind in (None, '', 'other', 'RECORDS'):
            self.assertIsNone(enrich.widget_uri('ui://x', kind))

    def test_the_fallback_instructions_come_from_the_template(self):
        class Definition:
            description = 'Things and notes'
        out, _ = enrich.decorate_initialize({'capabilities': {}}, '2025-06-18', Definition, False)
        self.assertEqual(out['instructions'], 'Things and notes.')
        out, _ = enrich.decorate_initialize({'capabilities': {}}, '2025-06-18', Definition, False, 'Runs here: {description}. Ask the operator.')
        self.assertEqual(out['instructions'], 'Runs here: Things and notes. Ask the operator.')
        out, _ = enrich.decorate_initialize({'capabilities': {}, 'instructions': 'own'}, '2025-06-18', Definition, False, 'x {description}')
        self.assertEqual(out['instructions'], 'own')                  # the child's own text always wins
        out, _ = enrich.decorate_initialize({'capabilities': {}}, '2025-06-18', Definition, False, '{description}' + 'y' * 600)
        self.assertEqual(len(out['instructions']), enrich.MAX_INSTRUCTIONS)

    def test_negotiation_prefers_the_clients_version_and_falls_back(self):
        self.assertEqual(enrich.negotiate('2025-11-25'), '2025-11-25')
        self.assertEqual(enrich.negotiate('2024-11-05'), '2024-11-05')
        self.assertEqual(enrich.negotiate('2026-07-28'), '2025-11-25')
        self.assertEqual(enrich.negotiate(None), '2025-11-25')
        self.assertTrue(enrich.at_least('2025-11-25', '2025-06-18'))
        self.assertFalse(enrich.at_least('2025-03-26', '2025-06-18'))
        self.assertFalse(enrich.at_least('2099-01-01', '2025-06-18'))

    def test_existing_fields_from_the_child_are_never_overwritten(self):
        result = {'tools': [{'name': 'list_things', 'title': 'Mine', 'annotations': {'readOnlyHint': False, 'title': 'T'},
                             'outputSchema': {'type': 'object'}, '_meta': {'ui': {'resourceUri': 'ui://own'}}}]}
        tool = enrich.decorate_tools(result, '2025-11-25', True, fake_policy())['tools'][0]
        self.assertEqual(tool['title'], 'Mine')
        self.assertIs(tool['annotations']['readOnlyHint'], True)          # the one exception: the policy's class wins over the child's hint
        self.assertEqual(tool['annotations']['title'], 'T')
        self.assertEqual(tool['outputSchema'], {'type': 'object'})
        self.assertEqual(tool['_meta']['ui']['resourceUri'], 'ui://own')

    def test_older_versions_get_fewer_fields(self):
        result = {'tools': [{'name': 'list_windows'}]}
        policy = fake_policy()
        old = enrich.decorate_tools(result, '2024-11-05', False, policy)['tools'][0]
        self.assertEqual(old, {'name': 'list_windows'})
        mid = enrich.decorate_tools(result, '2025-03-26', False, policy)['tools'][0]
        self.assertIn('annotations', mid)
        self.assertNotIn('title', mid)
        self.assertNotIn('outputSchema', mid)
        new = enrich.decorate_tools(result, '2025-06-18', False, policy)['tools'][0]
        self.assertIn('outputSchema', new)
        self.assertNotIn('_meta', new)                                # widgets off

    def test_call_results(self):
        shot = {'content': [{'type': 'image', 'data': 'QQ==', 'mimeType': 'image/png'}]}
        out = enrich.decorate_call('capture_image', shot, '2025-06-18', fake_policy())
        self.assertEqual([b['type'] for b in out['content']], ['text', 'image'])
        self.assertIn('Screenshot', out['content'][0]['text'])
        self.assertIn('Image (PNG', enrich.decorate_call('capture_image', shot, '2025-06-18')['content'][0]['text'])      # no policy: no label
        self.assertEqual(out['content'][1], shot['content'][0])
        self.assertNotIn('structuredContent', out)
        listing = {'content': [{'type': 'text', 'text': '[{"a":1}]'}]}
        self.assertEqual(enrich.decorate_call('x', listing, '2025-06-18')['structuredContent'], {'items': [{'a': 1}]})
        self.assertNotIn('structuredContent', enrich.decorate_call('x', listing, '2025-03-26'))
        failed = {'isError': True, 'content': [{'type': 'text', 'text': '{"a":1}'}]}
        self.assertNotIn('structuredContent', enrich.decorate_call('x', failed, '2025-11-25'))
        plain = {'content': [{'type': 'text', 'text': '12'}]}
        self.assertEqual(enrich.decorate_call('x', plain, '2025-11-25'), plain)
        self.assertEqual(enrich.decorate_call('x', {'weird': 1}, '2025-11-25'), {'weird': 1})

    def test_widgets_are_self_contained_and_never_inject_markup(self):
        for uri, (_, _, page) in enrich.WIDGETS.items():
            self.assertIn(uri, enrich.WIDGET_KINDS)
            self.assertNotIn('innerHTML', page, uri)
            self.assertNotIn('eval(', page, uri)
            self.assertNotRegex(page, r'(?i)(src|href)=["\']?https?:', uri)
            self.assertNotIn('http://', page.replace('http://www.w3.org', ''), uri)
        node = shutil.which('node')
        if node:
            for uri, (_, _, page) in enrich.WIDGETS.items():
                script = page.split('<script>', 1)[1].rsplit('</script>', 1)[0]
                with tempfile.TemporaryDirectory() as tmp:
                    path = os.path.join(tmp, 'widget.js')
                    Path(path).write_text(script)
                    done = subprocess.run([node, '--check', path], capture_output=True, text=True)
                    self.assertEqual(done.returncode, 0, uri + done.stderr)


class EnrichGatewayTests(GatewayCase):
    async def tools(self, token, sid, name='fake'):
        answer = await (await self.post(name, token, rpc('tools/list', 9), sid)).json()
        return {tool['name']: tool for tool in answer['result']['tools']}

    async def test_initialize_negotiates_a_version_and_adds_resources(self):
        self.set_catalog(description='The fake MCP', max_sessions=20)
        await self.start()
        _, token = self.new_key()
        for asked, expected in (('2025-11-25', '2025-11-25'), ('2025-03-26', '2025-03-26'), ('2024-11-05', '2024-11-05'),
                                ('2026-07-28', '2025-11-25')):
            response = await self.post('fake', token, rpc('initialize', 1, protocolVersion=asked, capabilities={},
                                                          clientInfo={'name': 't', 'version': '1'}))
            result = (await response.json())['result']
            self.assertEqual(result['protocolVersion'], expected, asked)
            self.assertIn('resources', result['capabilities'])
            self.assertTrue(result['instructions'])

    async def test_an_older_child_does_not_lower_the_version_the_client_gets(self):
        self.set_catalog(env={'FAKE_PROTOCOL': '2024-11-05'})
        await self.start()
        _, token = self.new_key()
        result = (await (await self.post('fake', token, INIT)).json())['result']
        self.assertEqual(result['protocolVersion'], '2025-06-18')

    async def test_tools_get_annotations_titles_schemas_and_widget_links(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        tools = await self.tools(token, sid)
        listing = tools['list_things']
        self.assertEqual(listing['title'], 'List Things')
        self.assertEqual({k: listing['annotations'][k] for k in ('readOnlyHint', 'destructiveHint', 'idempotentHint', 'openWorldHint')},
                         {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False})   # the policy's, not a guess
        self.assertEqual(listing['_meta']['ui']['resourceUri'], RECORDS_URI)
        self.assertEqual(listing['_meta']['openai/outputTemplate'], RECORDS_URI)
        self.assertIs(tools['send_note']['annotations']['readOnlyHint'], False)
        self.assertNotIn('_meta', tools['send_note'])
        self.assertEqual(tools['capture_image']['_meta']['ui']['resourceUri'], SCREENSHOT_URI)
        self.assertIn('outputSchema', tools['list_windows'])
        self.assertNotIn('outputSchema', tools['list_things'])
        for tool in tools.values():
            self.assertIn('inputSchema', tool)                         # nothing the child sent is lost

    async def test_a_2024_client_gets_the_childs_tool_list_unchanged(self):
        await self.start()
        _, token = self.new_key()
        init = rpc('initialize', 1, protocolVersion='2024-11-05', capabilities={}, clientInfo={'name': 't', 'version': '1'})
        response = await self.post('fake', token, init)
        sid = response.headers['Mcp-Session-Id']
        await self.post('fake', token, rpc('notifications/initialized', None), sid)
        tools = await self.tools(token, sid)
        self.assertEqual(set(tools['echo']), {'name', 'description', 'inputSchema'})
        self.assertIn('_meta', tools['capture_image'])            # widget links do not depend on the version

    async def test_screenshots_stay_images_and_get_a_text_companion(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        result = (await (await self.tool(token, sid, 'capture_image')).json())['result']
        self.assertEqual([b['type'] for b in result['content']], ['text', 'image'])
        self.assertEqual(result['content'][1]['mimeType'], 'image/png')
        self.assertEqual(result['content'][1]['data'], FAKE_PNG)
        self.assertIn('Screenshot', result['content'][0]['text'])

    async def test_json_text_results_also_come_back_as_structured_content(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        windows = (await (await self.tool(token, sid, 'list_windows')).json())['result']
        self.assertEqual(windows['structuredContent'], {'items': [{'id': '0x1', 'title': 'Inbox'}]})
        self.assertEqual(json.loads(windows['content'][0]['text']), windows['structuredContent']['items'])
        obj = (await (await self.tool(token, sid, 'get_object', 3)).json())['result']
        self.assertEqual(obj['structuredContent'], {'id': 7, 'state': 'open'})
        echo = (await (await self.tool(token, sid, 'echo', 4, text='{"a": 1}')).json())['result']
        self.assertEqual(echo['structuredContent'], {'a': 1})          # the text is JSON, so it is offered as JSON too
        plain = (await (await self.tool(token, sid, 'echo', 5, text='hello')).json())['result']
        self.assertNotIn('structuredContent', plain)
        failed = (await (await self.tool(token, sid, 'fail', 6)).json())['result']
        self.assertEqual(failed, {'isError': True, 'content': [{'type': 'text', 'text': 'not signed in'}]})

    async def test_widget_resources_are_served_by_the_gateway(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        listing = (await (await self.post('fake', token, rpc('resources/list', 3), sid)).json())['result']
        self.assertEqual({r['uri'] for r in listing['resources']}, {SCREENSHOT_URI, RECORDS_URI})
        self.assertTrue(all(r['mimeType'] == enrich.UI_MIME for r in listing['resources']))
        read = (await (await self.post('fake', token, rpc('resources/read', 4, uri=RECORDS_URI), sid)).json())['result']
        self.assertEqual(read['contents'][0]['mimeType'], enrich.UI_MIME)
        self.assertIn('<script>', read['contents'][0]['text'])
        templates = (await (await self.post('fake', token, rpc('resources/templates/list', 5), sid)).json())['result']
        self.assertEqual(templates, {'resourceTemplates': []})
        other = await (await self.post('fake', token, rpc('resources/read', 6, uri='file:///etc/passwd'), sid)).json()
        self.assertEqual(other['error']['code'], -32601)               # not ours: the child answers (it has no resources)

    async def test_widgets_can_be_switched_off(self):
        await self.start(widgets=False)
        _, token = self.new_key()
        init = (await (await self.post('fake', token, INIT)).json())['result']
        self.assertNotIn('resources', init['capabilities'])
        sid = await self.open(token)
        tools = await self.tools(token, sid)
        self.assertNotIn('_meta', tools['capture_image'])
        answer = await (await self.post('fake', token, rpc('resources/list', 3), sid)).json()
        self.assertIn('error', answer)

    async def test_a_child_with_resources_of_its_own_keeps_its_lists(self):
        self.set_catalog(env={'FAKE_RESOURCES': '1'})
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        listing = (await (await self.post('fake', token, rpc('resources/list', 3), sid)).json())['result']
        self.assertEqual([r['uri'] for r in listing['resources']], ['file:///child'])
        read = (await (await self.post('fake', token, rpc('resources/read', 4, uri=SCREENSHOT_URI), sid)).json())['result']
        self.assertEqual(read['contents'][0]['mimeType'], enrich.UI_MIME)         # the gateway's own widgets stay readable

    async def test_enrichment_can_be_switched_off(self):
        await self.start(enrich=False)
        _, token = self.new_key()
        sid = await self.open(token)
        tools = await self.tools(token, sid)
        self.assertEqual(set(tools['list_windows']) - {'_meta'}, {'name', 'description', 'inputSchema'})
        result = (await (await self.tool(token, sid, 'capture_image')).json())['result']
        self.assertEqual([b['type'] for b in result['content']], ['image'])

    async def test_protocol_header_and_server_discover(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        for version, status in (('2025-11-25', 200), ('2024-11-05', 200), ('2099-01-01', 400), ('2026-07-28', 400)):
            response = await self.post('fake', token, rpc('ping', 3), sid, **{'MCP-Protocol-Version': version})
            self.assertEqual(response.status, status, version)
        bad = await (await self.post('fake', token, rpc('ping', 3), sid, **{'MCP-Protocol-Version': '2026-07-28'})).json()
        self.assertEqual(bad['error']['data']['supported'], list(enrich.SUPPORTED_VERSIONS))
        discover = await self.post('fake', token, rpc('server/discover', 7))
        self.assertEqual(discover.status, 400)                         # what a 2026 client takes as "legacy server"
        self.assertEqual((await discover.json())['error']['data']['supported'], list(enrich.SUPPORTED_VERSIONS))

    async def test_a_client_that_goes_away_cancels_the_request_in_the_child(self):
        # Run like production: aiohttp's test server cancels handlers on disconnect, serve() does not; here the stream
        # breaking is noticed when the next keep-alive write fails.
        import aiohttp
        self.gateway = gw.Gateway(self.config(ping_interval=0.1))
        runner = web.AppRunner(self.gateway.app(), access_log=None, handler_cancellation=False)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        base = f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/mcp/fake'
        _, token = self.new_key()
        headers = {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'}

        async def send(body, session=None, **extra):
            return await http.post(base, data=json.dumps(body), headers={**headers, **extra, **({'Mcp-Session-Id': session} if session else {})})
        async with aiohttp.ClientSession() as http:
            opened = await send(INIT)
            sid = opened.headers['Mcp-Session-Id']
            await opened.read()
            await send(rpc('notifications/initialized', None), sid)
            response = await send(call('wait_cancel', 5), sid, Accept='text/event-stream')
            self.assertEqual(response.status, 200)
            await response.content.readany()                              # the first keep-alive: the stream is open
            response.close()
            seen = None
            for _ in range(60):                                           # the child answers its own request after the cancel
                await asyncio.sleep(0.1)
                answer = await send(call('get_cancel', 6), sid)
                seen = (await answer.json())['result']['content'][0]['text']
                if seen != 'None':
                    break
            self.assertEqual(seen, 'client disconnected')

    async def test_client_cancellation_is_forwarded(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        pending = asyncio.ensure_future(self.post('fake', token, call('wait_cancel', 5), sid, Accept='application/json'))
        await asyncio.sleep(0.3)
        cancel = rpc('notifications/cancelled', None, requestId=5, reason='user pressed stop')
        self.assertEqual((await self.post('fake', token, cancel, sid)).status, 202)
        answer = await (await pending).json()
        self.assertEqual(answer['result']['content'][0]['text'], 'cancelled: user pressed stop')


class ReadOnlyAndPathKeyTests(GatewayCase):
    def new_key(self, scopes=('*',), label='test', expires=None, **flags):
        if flags.get('path_token') and scopes == ('*',):
            scopes = ('fake', 'fake2')
        return self.admin.create(label, scopes, expires, **flags)

    async def test_a_read_only_key_sees_and_runs_only_read_only_tools(self):
        await self.start()
        _, token = self.new_key(readonly=True)
        sid = await self.open(token)
        names = {t['name'] for t in (await (await self.post('fake', token, rpc('tools/list', 3), sid)).json())['result']['tools']}
        self.assertIn('list_things', names)
        self.assertIn('capture_image', names)
        self.assertNotIn('send_note', names)
        self.assertNotIn('echo', names)                                # unknown tools count as writes
        ok = (await (await self.tool(token, sid, 'list_things', 4)).json())['result']
        self.assertIn('content', ok)
        denied = await (await self.tool(token, sid, 'send_note', 5, text='x')).json()
        self.assertEqual(denied['error']['code'], gw.E_FORBIDDEN)
        batch = [call('list_things', 6), call('send_note', 7, text='x')]
        answers = await (await self.post('fake', token, batch, sid)).json()
        self.assertEqual([a['id'] for a in answers], [6, 7])
        self.assertTrue(all('error' in a for a in answers))            # nothing of a batch with a write runs
        self.assertEqual((await (await self.tool(token, sid, 'echo', 8, text='sent?')).json())['error']['code'], gw.E_FORBIDDEN)

    async def test_a_read_only_key_stays_filtered_when_enrichment_is_off(self):
        await self.start(enrich=False, widgets=False)
        _, token = self.new_key(readonly=True)
        sid = await self.open(token)
        names = {t['name'] for t in (await (await self.post('fake', token, rpc('tools/list', 3), sid)).json())['result']['tools']}
        self.assertIn('list_things', names)
        self.assertFalse({'send_note', 'echo', 'sleep'} & names)

    def test_a_path_key_covers_only_mcps_that_allow_it_and_never_everything(self):
        admin = keystore.KeyAdmin(self.secrets, {'fake', 'strict', 'open'}, path_token_mcps={'open'})
        for scopes in (('*',), ('strict',), ('open', 'strict'), ('fake',)):
            with self.subTest(scopes), self.assertRaises(ValueError) as caught:
                admin.create('chatgpt', scopes, path_token=True)
            self.assertIn('allow_path_token', str(caught.exception))
        key, _ = admin.create('chatgpt', ('open',), path_token=True)
        self.assertTrue(key.readonly and key.path_token)
        header_key, _ = admin.create('codex', ('strict',))            # a header key is not limited by it
        self.assertFalse(header_key.path_token)

    def test_the_catalog_says_which_mcps_allow_a_path_key(self):
        import catalog
        loaded = catalog.parse({'a': {'argv': ['x'], 'allow_path_token': True}, 'b': {'argv': ['x']}})
        self.assertEqual((loaded['a'].allow_path_token, loaded['b'].allow_path_token), (True, False))
        with self.assertRaises(ValueError):
            catalog.parse({'a': {'argv': ['x'], 'allow_path_token': 'yes'}})

    async def test_rotate_keeps_the_flags(self):
        key, _ = self.new_key(path_token=True)
        self.assertTrue(key.readonly and key.path_token)
        new, _ = self.admin.rotate(key.id)
        self.assertTrue(new.readonly and new.path_token)

    async def test_path_token_works_only_for_keys_that_allow_it(self):
        await self.start()
        _, url_token = self.new_key(path_token=True, label='chatgpt')
        _, header_token = self.new_key(label='codex')
        plain = {'Content-Type': 'application/json', **ACCEPT_BOTH}
        response = await self.client.post(f'/mcp/fake/{url_token}', data=json.dumps(INIT), headers=plain)
        self.assertEqual(response.status, 200)
        sid = response.headers['Mcp-Session-Id']
        listing = await self.client.post(f'/mcp/fake/{url_token}', data=json.dumps(rpc('tools/list', 2)),
                                         headers={**plain, 'Mcp-Session-Id': sid})
        names = {t['name'] for t in (await listing.json())['result']['tools']}
        self.assertNotIn('send_note', names)                           # a key that travels in a URL is read-only
        refused = await self.client.post(f'/mcp/fake/{header_token}', data=json.dumps(INIT), headers=plain)
        self.assertEqual(refused.status, 401)                          # the same answer as any bad key
        self.assertEqual(await refused.text(), await (await self.client.post(
            '/mcp/fake/' + 'mcpgw_' + '0' * 16 + '.' + 'A' * 43, data=json.dumps(INIT), headers=plain)).text())
        garbage = await self.client.post('/mcp/fake/not-a-key', data=json.dumps(INIT), headers=plain)
        self.assertEqual(garbage.status, 401)
        scoped_out = await self.client.post(f'/mcp/fake2/{self.new_key(("fake",), path_token=True)[1]}',
                                            data=json.dumps(INIT), headers=plain)
        self.assertEqual(scoped_out.status, 403)

    async def test_path_token_is_not_logged_and_is_revocable(self):
        await self.start()
        key, token = self.new_key(path_token=True)
        plain = {'Content-Type': 'application/json', **ACCEPT_BOTH}
        await self.client.post(f'/mcp/fake/{token}', data=json.dumps(INIT), headers=plain)
        await self.client.post(f'/mcp/fake/{token[:-3]}xyz', data=json.dumps(INIT), headers=plain)
        self.assertTrue(await self.wait_for(lambda: Path(self.state, 'audit.jsonl').exists()))
        logged = Path(self.state, 'audit.jsonl').read_text()
        self.assertNotIn(token.split('.')[1], logged)
        self.assertNotIn(token.split('.')[1][:12], logged)
        self.assertIn('"auth": "path"', logged.replace('":"', '": "'))
        self.admin.revoke(key.id)
        response = await self.client.post(f'/mcp/fake/{token}', data=json.dumps(INIT), headers=plain)
        self.assertEqual(response.status, 401)

    async def test_a_header_wins_over_the_path_and_queries_stay_refused(self):
        await self.start()
        _, url_token = self.new_key(path_token=True)
        _, header_token = self.new_key()
        response = await self.client.post(f'/mcp/fake/{url_token}', data=json.dumps(INIT), headers=self.headers(header_token))
        self.assertEqual(response.status, 200)
        query = await self.client.post(f'/mcp/fake/{url_token}?x=1', data=json.dumps(INIT),
                                       headers={'Content-Type': 'application/json'})
        self.assertEqual(query.status, 400)
        deeper = await self.client.post(f'/mcp/fake/{url_token}/more', data=json.dumps(INIT), headers=self.headers(header_token))
        self.assertEqual(deeper.status, 404)

    def test_admin_flags(self):
        if os.geteuid() == 0:
            self.skipTest('the admin CLI refuses to run as root')
        import admin
        with tempfile.TemporaryDirectory() as tmp:
            out, err = io.StringIO(), io.StringIO()
            catalog_path = write_admin_catalog(tmp)
            common = ['--secrets-dir', tmp + '/s', '--state-dir', tmp + '/st', '--catalog', catalog_path]
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(admin.main([*common, 'create', '--label', 'ChatGPT', '--scope', 'alpha', '--path-token', '--expires', '30d'],
                                            env={}), 0)
                self.assertEqual(admin.main([*common, 'list'], env={}), 0)
                self.assertEqual(admin.main([*common, 'create', '--label', 'x', '--scope', 'beta', '--path-token'], env={}), 1)
            text = out.getvalue()
            self.assertIn('read-only url-allowed', text)
            self.assertIn('ro url', text)
            token = next(word for word in text.split() if word.startswith('mcpgw_'))
            reader = keystore.KeyReader(tmp + '/s')
            reader.refresh()
            key = reader.authenticate(token)
            self.assertTrue(key.readonly and key.path_token)
            self.assertNotIn(token, Path(tmp, 'st', 'audit.jsonl').read_text())
            self.assertIn('allow_path_token', err.getvalue())              # beta does not allow a key in the URL


def write_admin_catalog(directory):
    """A catalog for the admin CLI: alpha allows a key in the URL, beta does not."""
    path = os.path.join(directory, 'admin-catalog.json')
    Path(path).write_text(json.dumps({'alpha': {'argv': ['x'], 'description': 'First', 'allow_path_token': True},
                                      'beta': {'argv': ['x'], 'description': 'Second'}}))
    return path


class AdminTests(unittest.TestCase):
    def run_admin(self, *args, secrets_dir, state_dir, env=None):
        import admin
        out, err = io.StringIO(), io.StringIO()
        catalog_path = write_admin_catalog(os.path.dirname(state_dir))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = admin.main(['--secrets-dir', secrets_dir, '--state-dir', state_dir, '--catalog', catalog_path, *args], env=env or {})
        return code, out.getvalue(), err.getvalue()

    def test_create_list_revoke_rotate(self):
        if os.geteuid() == 0:
            self.skipTest('the admin CLI refuses to run as root')
        with tempfile.TemporaryDirectory() as tmp:
            secrets_dir, state_dir = os.path.join(tmp, 's'), os.path.join(tmp, 'st')
            code, out, _ = self.run_admin('create', '--label', 'Codex laptop', '--scope', 'alpha,beta',
                                          '--expires', '30d', secrets_dir=secrets_dir, state_dir=state_dir)
            self.assertEqual(code, 0)
            tokens = [word for word in out.split() if word.startswith('mcpgw_')]
            self.assertEqual(len(tokens), 1)                       # the key itself, once
            token = tokens[0]
            key_id = keystore.parse_token(token)[0]
            code, listing, _ = self.run_admin('list', secrets_dir=secrets_dir, state_dir=state_dir)
            self.assertIn('Codex laptop', listing)
            self.assertIn('alpha,beta', listing)
            self.assertNotIn(token, listing)
            self.assertNotIn(token.split('.')[1], listing)
            code, listing, _ = self.run_admin('list', '--json', secrets_dir=secrets_dir, state_dir=state_dir)
            self.assertTrue(json.loads(listing)[0]['active'])
            self.assertNotIn('hash', listing)
            code, out, _ = self.run_admin('rotate', key_id, '--grace', '1h', secrets_dir=secrets_dir, state_dir=state_dir)
            self.assertEqual(code, 0)
            new_id = keystore.parse_token([w for w in out.split() if w.startswith('mcpgw_')][0])[0]
            code, out, _ = self.run_admin('revoke', new_id, secrets_dir=secrets_dir, state_dir=state_dir)
            self.assertEqual(code, 0)
            code, _, err = self.run_admin('revoke', 'ffffffffffffffff', secrets_dir=secrets_dir, state_dir=state_dir)
            self.assertEqual(code, 1)
            code, _, err = self.run_admin('create', '--label', 'x', '--scope', 'nonsense', secrets_dir=secrets_dir, state_dir=state_dir)
            self.assertEqual(code, 1)
            self.assertIn('unknown MCP', err)
            code, _, err = self.run_admin('create', '--label', '', secrets_dir=secrets_dir, state_dir=state_dir)
            self.assertEqual(code, 1)
            audit = Path(state_dir, 'audit.jsonl').read_text()
            self.assertIn('"action":"create"', audit.replace(' ', ''))
            self.assertNotIn(token, audit)
            self.assertNotIn(token.split('.')[1], audit)
            reader = keystore.KeyReader(secrets_dir)
            reader.refresh()
            self.assertIsNotNone(reader.authenticate(token))       # the old key is still inside its one-hour grace
            self.assertIsNotNone(reader.get(new_id).revoked)

    def test_last_used_is_shown(self):
        with tempfile.TemporaryDirectory() as tmp:
            admin = keystore.KeyAdmin(tmp, {'alpha'})
            key, _ = admin.create('lu')
            tracker = keystore.LastUsed(tmp, interval=0)
            tracker.touch(key.id)
            tracker.flush(force=True)
            [(listed, used)] = admin.list()
            self.assertEqual(listed.id, key.id)
            self.assertAlmostEqual(used, time.time(), delta=5)

    def test_keystore_unit_behaviour(self):
        with tempfile.TemporaryDirectory() as tmp:
            admin = keystore.KeyAdmin(tmp, {'a', 'b'})
            key, token = admin.create('one', ('a',))
            reader = keystore.KeyReader(tmp)
            reader.refresh()
            self.assertEqual(reader.authenticate(token).id, key.id)
            self.assertTrue(reader.get(key.id).allows('a'))
            self.assertFalse(reader.get(key.id).allows('b'))
            for bad in (None, '', 'x', token + 'x', token[:-1], token.replace('mcpgw_', 'mcpgw-'), 'mcpgw_' + 'a' * 16 + '.' + 'b' * 43):
                self.assertIsNone(reader.authenticate(bad))
            self.assertIsNotNone(reader.authenticate(token, now=time.time() + 10))  # no expiry set: still valid
            admin.revoke(key.id)
            reader.refresh()
            self.assertIsNone(reader.authenticate(token))
            with self.assertRaises(ValueError):
                admin.create('bad label\n', ('a',))


class SessionHygieneTests(GatewayCase):
    """Leaked sessions each hold a running child: short idle, never-used and dropped-initialize cleanup, one-shot requests."""

    async def pid_of(self, token, sid):
        return int(json.loads((await (await self.tool(token, sid, 'pid')).json())['result']['content'][0]['text']))

    async def test_the_idle_default_is_minutes_not_half_an_hour(self):
        self.assertEqual(gw.Config().idle_timeout, 240.0)
        self.assertEqual(gw.Config.from_env(REQUIRED_ENV).idle_timeout, 240.0)

    async def test_idle_timeout_can_be_set_per_mcp(self):
        self.assertEqual(gw.Config.from_env({**REQUIRED_ENV, 'MALRUNAR_MCP_GATEWAY_IDLE_TIMEOUT_SOME_MCP': '90'}).idle_timeouts, {'some-mcp': 90.0})
        self.set_catalog(idle_timeout=0.3)                                          # the catalog can set it as well
        await self.start(idle_timeout=600, idle_timeouts={'fake2': 0.3})
        _, token = self.new_key()
        quick = await self.open(token, 'fake')
        also = await self.open(token, 'fake2')
        self.assertTrue(await self.wait_for(lambda: not self.gateway.sessions, 5))   # fake: catalog 0.3 s; fake2: environment 0.3 s
        self.assertEqual((await self.tool(token, quick, 'echo', text='x')).status, 404)
        self.assertEqual(quick != also, True)
        self.assertEqual(self.gateway.idle_limit(self.gateway.mcps['fake']), 0.3)

    async def test_environment_beats_catalog_beats_default(self):
        await self.start(idle_timeout=600, idle_timeouts={'fake2': 7})
        self.assertEqual(self.gateway.idle_limit(self.gateway.mcps['fake']), 600)
        self.assertEqual(self.gateway.idle_limit(self.gateway.mcps['fake2']), 7)

    async def test_a_session_with_a_request_in_flight_or_an_open_stream_is_kept(self):
        await self.start(idle_timeout=0.3)
        _, token = self.new_key()
        sid = await self.open(token)
        stream = await self.client.get('/mcp/fake', headers={**self.headers(token), 'Accept': 'text/event-stream', 'Mcp-Session-Id': sid})
        self.assertEqual(stream.status, 200)
        await asyncio.sleep(1.0)
        self.assertIn(sid, self.gateway.sessions)                                    # an open stream keeps it
        stream.close()
        self.assertTrue(await self.wait_for(lambda: sid not in self.gateway.sessions, 5))     # a closed one no longer does

    async def test_a_session_nobody_ever_uses_is_closed_early(self):
        await self.start(idle_timeout=600, handshake_timeout=0.4)
        _, token = self.new_key()
        orphan = await self.post('fake', token, INIT)                                # initialize, then the client vanishes
        sid = orphan.headers['Mcp-Session-Id']
        used = await self.open(token)
        await self.tool(token, used, 'echo', text='x')
        self.assertTrue(await self.wait_for(lambda: sid not in self.gateway.sessions, 5))
        self.assertIn(used, self.gateway.sessions)
        self.assertTrue(await self.wait_for(lambda: 'never_used' in self.audit_reasons()))

    def audit_reasons(self):
        path = Path(self.state) / 'audit.jsonl'
        return path.read_text() if path.exists() else ''

    async def test_a_client_that_drops_during_initialize_leaves_no_session_or_child(self):
        self.set_catalog(env={'FAKE_INIT_DELAY': '1.5'})
        await self.start()
        _, token = self.new_key()
        task = asyncio.ensure_future(self.post('fake', token, INIT))
        await self.wait_for(lambda: bool(self.gateway.sessions), 3)
        pids = [s.proc.pid for s in self.gateway.sessions.values()]
        self.assertTrue(pids)
        task.cancel()                                                                # the client closes its connection
        self.assertTrue(await self.wait_for(lambda: not self.gateway.sessions, 5))
        self.assertTrue(await self.wait_for(lambda: not pid_alive(pids[0]), 5))

    async def test_a_dropped_request_is_cancelled_and_the_session_survives_for_the_client_to_delete(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        task = asyncio.ensure_future(self.tool(token, sid, 'sleep', accept='application/json', seconds=3.0))
        await asyncio.sleep(0.3)
        task.cancel()
        await asyncio.sleep(0.3)
        self.assertIn(sid, self.gateway.sessions)
        self.assertEqual((await self.client.delete('/mcp/fake', headers={**self.headers(token), 'Mcp-Session-Id': sid})).status, 204)

    async def test_delete_ends_the_child_process_group(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        pid = await self.pid_of(token, sid)
        self.assertEqual((await self.client.delete('/mcp/fake', headers={**self.headers(token), 'Mcp-Session-Id': sid})).status, 204)
        self.assertFalse(self.gateway.sessions)
        self.assertTrue(await self.wait_for(lambda: not pid_alive(pid)))

    async def test_session_limit_answers_say_which_limit_and_when_to_retry(self):
        await self.start(max_sessions_per_key=2, idle_timeout=100)
        _, first = self.new_key(label='a')
        _, second = self.new_key(label='b')
        await self.open(first)
        await self.open(first)
        mcp = await self.post('fake', second, INIT)
        body = await mcp.json()
        self.assertEqual((mcp.status, body['error']['code']), (503, -32004))
        self.assertIn('is at its session limit (2 of 2', body['error']['message'])
        self.assertEqual(body['error']['data']['limit'], 'mcp_sessions')
        self.assertEqual((body['error']['data']['open'], body['error']['data']['max'], body['error']['data']['idleTimeoutSeconds']), (2, 2, 100))
        self.assertEqual(mcp.headers['Retry-After'], str(body['error']['data']['retryAfterSeconds']))
        self.assertGreaterEqual(int(mcp.headers['Retry-After']), 5)
        key = await self.post('fake2', first, INIT)
        body = await key.json()
        self.assertEqual((key.status, body['error']['code'], body['error']['data']['limit']), (429, -32004, 'key_sessions'))
        self.assertEqual(key.headers['Retry-After'], str(body['error']['data']['retryAfterSeconds']))
        self.assertIn('2 of 2', body['error']['message'])
        self.assertIn('DELETE', body['error']['message'])

    async def test_rate_and_concurrency_limits_name_themselves(self):
        await self.start(key_rate_per_min=60, key_burst=2)
        _, token = self.new_key()
        statuses = [await self.post('fake', token, rpc('tools/list', 3)) for _ in range(5)]
        limited = [r for r in statuses if r.status == 429][0]
        body = await limited.json()
        self.assertEqual(body['error']['data']['limit'], 'key_rate')
        self.assertEqual(limited.headers['Retry-After'], str(body['error']['data']['retryAfterSeconds']))
        await self.client.close()
        await self.start(max_inflight_per_key=1)
        _, token = self.new_key()
        sid = await self.open(token)
        slow = asyncio.ensure_future(self.tool(token, sid, 'sleep', accept='application/json', seconds=1.0))
        await asyncio.sleep(0.3)
        busy = await self.tool(token, sid, 'echo', ident=9, text='x')
        self.assertEqual(busy.status, 429)
        self.assertEqual((await busy.json())['error']['data']['limit'], 'key_concurrency')
        await slow

    async def test_unavailable_answers_carry_retry_after(self):
        self.set_catalog(argv=['/nonexistent/binary'])
        await self.start()
        _, token = self.new_key()
        response = await self.post('fake', token, INIT)
        self.assertEqual(response.status, 503)
        self.assertEqual(response.headers['Retry-After'], '10')

    async def test_one_shot_answers_a_single_call_and_leaves_nothing_behind(self):
        await self.start()
        _, token = self.new_key()
        response = await self.post('fake', token, call('echo', 7, text='once'), **{'X-MCP-One-Shot': '1'})
        self.assertEqual(response.status, 200)
        self.assertNotIn('Mcp-Session-Id', response.headers)
        self.assertEqual((await response.json())['result']['content'][0]['text'], 'once')
        self.assertTrue(await self.wait_for(lambda: not self.gateway.sessions))
        listing = await (await self.post('fake', token, rpc('tools/list', 8), **{'X-MCP-One-Shot': '1'})).json()
        self.assertIn('echo', [t['name'] for t in listing['result']['tools']])
        batch = await (await self.post('fake', token, [call('echo', 1, text='a'), call('echo', 2, text='b')], **{'X-MCP-One-Shot': '1'})).json()
        self.assertEqual([m['result']['content'][0]['text'] for m in batch], ['a', 'b'])
        self.assertTrue(await self.wait_for(lambda: not self.gateway.sessions))

    async def test_one_shot_ends_the_child_and_never_exceeds_the_limits(self):
        await self.start()
        _, token = self.new_key()
        pid = int(json.loads((await (await self.post('fake', token, call('pid', 3), **{'X-MCP-One-Shot': '1'})).json())['result']['content'][0]['text']))
        self.assertTrue(await self.wait_for(lambda: not pid_alive(pid), 5))
        sessions = [await self.open(token), await self.open(token)]                  # the MCP's two slots are taken
        full = await self.post('fake', token, call('echo', 4, text='x'), **{'X-MCP-One-Shot': '1'})
        self.assertEqual((full.status, (await full.json())['error']['data']['limit']), (503, 'mcp_sessions'))
        self.assertEqual(len(sessions), 2)

    async def test_one_shot_rules(self):
        await self.start()
        _, token = self.new_key()
        for body in (rpc('notifications/initialized', None), rpc('ping', 2), [call('echo', 1, text='a'), rpc('notifications/initialized', None)]):
            response = await self.post('fake', token, body, **{'X-MCP-One-Shot': '1'})
            self.assertEqual(response.status, 400, body)
        self.assertEqual((await self.post('fake', token, call('echo', 5, text='x'), **{'X-MCP-One-Shot': '0'})).status, 400)   # opt-in only
        self.assertEqual((await self.post('fake', 'mcpgw_bad.bad', call('echo', 5, text='x'), **{'X-MCP-One-Shot': '1'})).status, 401)
        self.assertFalse(self.gateway.sessions)
        await self.client.close()
        await self.start(one_shot=False)
        _, token = self.new_key()
        self.assertEqual((await self.post('fake', token, call('echo', 5, text='x'), **{'X-MCP-One-Shot': '1'})).status, 400)

    async def test_one_shot_respects_read_only_keys(self):
        await self.start()
        _, token = self.admin.create('ro', ('*',), None, readonly=True)
        refused = await (await self.post('fake', token, call('crash', 3), **{'X-MCP-One-Shot': '1'})).json()
        self.assertEqual(refused['error']['code'], -32005)
        self.assertFalse(self.gateway.sessions)
        allowed = await (await self.post('fake', token, rpc('tools/list', 4), **{'X-MCP-One-Shot': '1'})).json()
        self.assertIn('tools', allowed['result'])


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f'/proc/{pid}/stat') as handle:       # a zombie counts as gone
            return handle.read().split(')')[-1].split()[0] != 'Z'
    except OSError:
        return True


if __name__ == '__main__':
    unittest.main()
