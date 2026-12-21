"""The 2026-07-28 front of the real gateway (MALRUNAR_MCP_GATEWAY_STATELESS=1) against the fake stdio MCP: no session, per-request headers,
the shapes the spec asks for, the same limits and policy as every other path, and the legacy path untouched."""
import json
import sys
import unittest
from pathlib import Path

import support  # noqa: E402,F401  (puts the component and the helpers on sys.path)

HERE = support.HERE
CODE = support.CODE

import stateless as st  # noqa: E402
from test_gateway import INIT, GatewayCase, parse_sse, rpc  # noqa: E402

META = {st.META_VERSION: st.MODERN_VERSION, st.META_CAPABILITIES: {}, st.META_CLIENT: {'name': 't', 'version': '1'}}


def modern(method, ident=1, name=None, arguments=None, **params):
    params['_meta'] = dict(META)
    if name is not None:
        params['name'] = name
        params['arguments'] = arguments or {}
    return {'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params}


def headers_for(message, **extra):
    headers = {'MCP-Protocol-Version': st.MODERN_VERSION, 'Mcp-Method': message['method']}
    name = message.get('params', {}).get('name')
    if name is not None and message['method'] in st.NAMED:
        headers['Mcp-Name'] = name
    headers.update(extra)
    return headers


class StatelessCase(GatewayCase):
    async def modern_post(self, token, message, name='fake', headers=None, body=None):
        extra = headers if headers is not None else headers_for(message)
        return await self.client.post(f'/mcp/{name}', data=json.dumps(message if body is None else body), headers=self.headers(token, **extra))


class FlagOffTests(StatelessCase):
    async def test_off_by_default_server_discover_is_still_a_400_that_sends_clients_to_initialize(self):
        await self.start()
        _, token = self.new_key()
        message = modern('server/discover')
        response = await self.modern_post(token, message)
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())['error']['code'], -32601)

    async def test_off_a_modern_tools_call_needs_a_session_as_before(self):
        await self.start()
        _, token = self.new_key()
        response = await self.modern_post(token, modern('tools/call', name='echo', arguments={'text': 'x'}))
        self.assertEqual(response.status, 400)
        self.assertEqual(len(self.gateway.sessions), 0)


class StatelessFrontTests(StatelessCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start(stateless=True)
        _, self.token = self.new_key()

    async def test_discover_is_answered_without_a_child_or_a_session(self):
        response = await self.modern_post(self.token, modern('server/discover'))
        self.assertEqual(response.status, 200)
        self.assertNotIn('Mcp-Session-Id', response.headers)
        result = (await response.json())['result']
        self.assertEqual(result['resultType'], 'complete')
        self.assertEqual(result['supportedVersions'][0], st.MODERN_VERSION)
        self.assertIn('2025-11-25', result['supportedVersions'])
        self.assertEqual(result['cacheScope'], 'public')
        self.assertIsInstance(result['ttlMs'], int)
        self.assertEqual(result['_meta'][st.META_SERVER]['name'], 'fake')
        self.assertEqual(self.gateway.sessions, {})

    async def test_tools_list_has_the_new_shape_and_leaves_no_session(self):
        response = await self.modern_post(self.token, modern('tools/list'))
        self.assertEqual(response.status, 200)
        self.assertNotIn('Mcp-Session-Id', response.headers)
        result = (await response.json())['result']
        self.assertEqual((result['resultType'], result['cacheScope']), ('complete', 'private'))
        self.assertGreater(result['ttlMs'], 0)
        self.assertIn('echo', [tool['name'] for tool in result['tools']])
        self.assertTrue(all('annotations' in tool for tool in result['tools']))
        self.assertTrue(await self.wait_for(lambda: not self.gateway.sessions))

    async def test_a_second_tools_list_comes_from_the_cache(self):
        await self.modern_post(self.token, modern('tools/list', 1))
        self.assertTrue(await self.wait_for(lambda: not self.gateway.sessions))
        self.assertIn(('fake', False), self.gateway.list_cache)
        self.gateway.list_cache[('fake', False)] = (self.gateway.list_cache[('fake', False)][0],
                                                    {**self.gateway.list_cache[('fake', False)][1], 'tools': [{'name': 'only_cached'}]})
        response = await self.modern_post(self.token, modern('tools/list', 2))
        self.assertEqual([tool['name'] for tool in (await response.json())['result']['tools']], ['only_cached'])
        self.assertEqual(self.gateway.sessions, {})

    async def test_tools_call_runs_on_a_short_lived_child(self):
        response = await self.modern_post(self.token, modern('tools/call', 5, name='echo', arguments={'text': 'hello'}))
        self.assertEqual(response.status, 200)
        self.assertNotIn('Mcp-Session-Id', response.headers)
        body = await response.json()
        self.assertEqual(body['id'], 5)
        self.assertEqual(body['result']['resultType'], 'complete')
        self.assertEqual(body['result']['content'][0]['text'], 'hello')
        self.assertTrue(await self.wait_for(lambda: not self.gateway.sessions))

    async def test_a_session_header_is_ignored_and_never_issued(self):
        message = modern('tools/call', 6, name='echo', arguments={'text': 'x'})
        response = await self.modern_post(self.token, message, headers=headers_for(message, **{'Mcp-Session-Id': 'bogus'}))
        self.assertEqual(response.status, 200)
        self.assertNotIn('Mcp-Session-Id', response.headers)

    async def test_the_protocol_keys_do_not_reach_the_child_but_a_progress_token_does(self):
        message = modern('tools/call', 7, name='progress', arguments={'steps': 1})
        message['params']['_meta']['progressToken'] = 'tok'
        response = await self.modern_post(self.token, message)
        self.assertEqual(response.status, 200)
        events = parse_sse(await response.text())                     # progress notifications make it a stream
        self.assertEqual(events[-1]['result']['content'][0]['text'], 'done')
        self.assertEqual(events[-1]['result']['resultType'], 'complete')
        self.assertTrue(any(event.get('method') == 'notifications/progress' for event in events))

    async def test_header_and_body_must_agree(self):
        message = modern('tools/call', 8, name='echo', arguments={'text': 'x'})
        for headers in ({**headers_for(message), 'Mcp-Method': 'tools/list'},
                        {**headers_for(message), 'Mcp-Name': 'other'},
                        {**headers_for(message), 'MCP-Protocol-Version': '2025-11-25'},
                        {k: v for k, v in headers_for(message).items() if k != 'Mcp-Name'}):
            response = await self.modern_post(self.token, message, headers=headers)
            self.assertEqual(response.status, 400, headers)
            self.assertEqual((await response.json())['error']['code'], -32020)
        self.assertEqual(self.gateway.sessions, {})

    async def test_an_unsupported_version_is_32022_with_what_is_supported(self):
        message = modern('tools/list', 9)
        message['params']['_meta'][st.META_VERSION] = '1900-01-01'
        response = await self.modern_post(self.token, message, headers={'MCP-Protocol-Version': '1900-01-01', 'Mcp-Method': 'tools/list'})
        self.assertEqual(response.status, 400)
        error = (await response.json())['error']
        self.assertEqual(error['code'], -32022)
        self.assertEqual(error['data']['requested'], '1900-01-01')
        self.assertEqual(error['data']['supported'][0], st.MODERN_VERSION)

    async def test_missing_meta_is_invalid_params(self):
        message = {'jsonrpc': '2.0', 'id': 10, 'method': 'tools/list', 'params': {}}
        response = await self.modern_post(self.token, message, headers={'MCP-Protocol-Version': st.MODERN_VERSION, 'Mcp-Method': 'tools/list'})
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())['error']['code'], -32602)

    async def test_removed_and_unknown_methods_are_404_with_a_json_rpc_body(self):
        for method in ('ping', 'subscriptions/listen', 'nope/nope'):
            message = modern(method, 11)
            response = await self.modern_post(self.token, message)
            self.assertEqual(response.status, 404, method)
            self.assertEqual((await response.json())['error']['code'], -32601)

    async def test_a_batch_and_a_notification(self):
        batch = [modern('tools/list', 1), modern('tools/list', 2)]
        response = await self.modern_post(self.token, None, headers=headers_for(batch[0]), body=batch)
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())['error']['code'], -32600)
        notification = {'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'_meta': dict(META), 'requestId': 1}}
        response = await self.modern_post(self.token, notification, headers={'MCP-Protocol-Version': st.MODERN_VERSION, 'Mcp-Method': notification['method']})
        self.assertEqual(response.status, 202)

    async def test_a_tool_error_is_a_result_with_is_error(self):
        response = await self.modern_post(self.token, modern('tools/call', 12, name='fail'))
        body = await response.json()
        self.assertEqual(response.status, 200)
        self.assertTrue(body['result']['isError'])
        self.assertEqual(body['result']['resultType'], 'complete')

    async def test_a_read_only_key_cannot_run_a_write_tool_and_sees_only_reads(self):
        _, readonly = self.admin.create('ro', ('*',), None, readonly=True)
        response = await self.modern_post(readonly, modern('tools/call', 13, name='send_note', arguments={'text': 'x'}))
        body = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(body['error']['code'], -32005)
        self.assertEqual(self.gateway.sessions, {})            # refused before a child was started
        listed = await self.modern_post(readonly, modern('tools/list', 14))
        names = [tool['name'] for tool in (await listed.json())['result']['tools']]
        self.assertIn('list_things', names)
        self.assertNotIn('send_note', names)
        allowed = await self.modern_post(readonly, modern('tools/call', 15, name='list_things'))
        self.assertEqual(allowed.status, 200)
        self.assertNotIn('error', await allowed.json())
        full = await self.modern_post(self.token, modern('tools/list', 16))
        self.assertIn('send_note', [tool['name'] for tool in (await full.json())['result']['tools']])    # the cache is per read-only status


class LegacyUnchangedTests(StatelessCase):
    async def test_initialize_sessions_still_work_with_the_flag_on(self):
        await self.start(stateless=True)
        _, token = self.new_key()
        sid = await self.open(token)
        response = await self.tool(token, sid, 'echo', text='legacy')
        self.assertEqual((await response.json())['result']['content'][0]['text'], 'legacy')
        self.assertNotIn('resultType', (await (await self.post('fake', token, rpc('tools/list', 3), sid)).json())['result'])

    async def test_the_stateless_front_can_be_limited_to_some_mcps(self):
        await self.start(stateless=True, stateless_mcps=('fake',))
        _, token = self.new_key()
        on = await self.modern_post(token, modern('server/discover'), name='fake')
        off = await self.modern_post(token, modern('server/discover'), name='fake2')
        self.assertEqual((on.status, off.status), (200, 400))


if __name__ == '__main__':
    unittest.main()
