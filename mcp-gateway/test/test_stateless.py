"""Unit tests of stateless.py: the checks and translations of the 2026-07-28 front (no gateway, no process)."""
import base64
import sys
import unittest
from pathlib import Path

import support  # noqa: E402,F401  (puts the component and the helpers on sys.path)

HERE = support.HERE
CODE = support.CODE
import catalog  # noqa: E402
import stateless as st  # noqa: E402

META = {st.META_VERSION: st.MODERN_VERSION, st.META_CAPABILITIES: {}, st.META_CLIENT: {'name': 't', 'version': '1'}}
HEADERS = {'MCP-Protocol-Version': st.MODERN_VERSION, 'Mcp-Method': 'tools/call', 'Mcp-Name': 'echo'}


def request(method='tools/call', meta=META, **params):
    return {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': {'_meta': dict(meta), **params}}


class ValidateTests(unittest.TestCase):
    def fails(self, message, headers, status, code):
        with self.assertRaises(st.StatelessError) as caught:
            st.validate(message, headers, ('2025-11-25',))
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))
        return caught.exception

    def test_a_complete_request_passes(self):
        self.assertEqual(st.validate(request(name='echo'), HEADERS), st.MODERN_VERSION)

    def test_unsupported_version_names_what_is_supported(self):
        meta = {**META, st.META_VERSION: '1900-01-01'}
        error = self.fails(request(meta=meta, name='echo'), {**HEADERS, 'MCP-Protocol-Version': '1900-01-01'}, 400, -32022)
        self.assertEqual(error.data, {'supported': ['2026-07-28', '2025-11-25'], 'requested': '1900-01-01'})

    def test_missing_meta_is_invalid_params(self):
        self.fails(request(meta={}, name='echo'), HEADERS, 400, -32602)
        self.fails(request(meta={st.META_VERSION: st.MODERN_VERSION}, name='echo'), HEADERS, 400, -32602)

    def test_header_mismatches_are_32020(self):
        message = request(name='echo')
        self.fails(message, {**HEADERS, 'MCP-Protocol-Version': '2025-11-25'}, 400, -32020)
        self.fails(message, {k: v for k, v in HEADERS.items() if k != 'MCP-Protocol-Version'}, 400, -32020)
        self.fails(message, {**HEADERS, 'Mcp-Method': 'tools/list'}, 400, -32020)
        self.fails(message, {k: v for k, v in HEADERS.items() if k != 'Mcp-Method'}, 400, -32020)
        self.fails(message, {**HEADERS, 'Mcp-Name': 'other'}, 400, -32020)
        self.fails(message, {k: v for k, v in HEADERS.items() if k != 'Mcp-Name'}, 400, -32020)

    def test_mcp_name_is_only_required_where_the_spec_says(self):
        headers = {'MCP-Protocol-Version': st.MODERN_VERSION, 'Mcp-Method': 'tools/list'}
        self.assertEqual(st.validate(request('tools/list'), headers), st.MODERN_VERSION)

    def test_base64_wrapped_names_are_decoded_before_comparing(self):
        wrapped = '=?base64?' + base64.b64encode('æble'.encode()).decode() + '?='
        message = request(name='æble')
        self.assertEqual(st.validate(message, {**HEADERS, 'Mcp-Name': wrapped}), st.MODERN_VERSION)
        self.fails(message, {**HEADERS, 'Mcp-Name': '=?base64?!!!?='}, 400, -32020)

    def test_resources_read_mirrors_the_uri(self):
        headers = {'MCP-Protocol-Version': st.MODERN_VERSION, 'Mcp-Method': 'resources/read', 'Mcp-Name': 'ui://app/records'}
        self.assertEqual(st.validate(request('resources/read', uri='ui://app/records'), headers), st.MODERN_VERSION)
        self.fails(request('resources/read', uri='ui://app/screenshot'), headers, 400, -32020)


class ShapeTests(unittest.TestCase):
    def test_modern_detection(self):
        self.assertTrue(st.is_modern(request(name='echo'), {}))
        self.assertTrue(st.is_modern({'jsonrpc': '2.0', 'id': 1, 'method': 'server/discover'}, {}))
        self.assertTrue(st.is_modern({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}, {'MCP-Protocol-Version': '2026-07-28'}))
        self.assertFalse(st.is_modern({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}, {'MCP-Protocol-Version': '2025-11-25'}))
        self.assertFalse(st.is_modern({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}, {'MCP-Protocol-Version': 'zzz'}))
        self.assertFalse(st.is_modern({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}}, {}))

    def test_unknown_methods_are_404_with_a_json_rpc_error(self):
        for method in ('ping', 'initialize', 'logging/setLevel', 'subscriptions/listen', 'nope/nope'):
            with self.assertRaises(st.StatelessError) as caught:
                st.check_method(method)
            self.assertEqual((caught.exception.status, caught.exception.code), (404, -32601))
        for method in ('tools/list', 'tools/call', 'server/discover', 'resources/read'):
            st.check_method(method)

    def test_discover_result_has_what_the_spec_requires(self):
        result = st.discover_result(catalog.McpDef('fake', ('x',), description='Things and notes'), ('2025-11-25', '2025-06-18'), widgets=True)
        self.assertEqual(result['resultType'], 'complete')
        self.assertEqual(result['supportedVersions'], ['2026-07-28', '2025-11-25', '2025-06-18'])
        self.assertIn('tools', result['capabilities'])
        self.assertEqual(result['_meta'][st.META_SERVER]['name'], 'fake')
        self.assertEqual(result['instructions'], 'Things and notes.')
        custom = st.discover_result(catalog.McpDef('fake', ('x',), description='Things'), ('2025-11-25',), True, instructions_template='Local: {description}!')
        self.assertEqual(custom['instructions'], 'Local: Things!')
        self.assertIsInstance(result['ttlMs'], int)
        self.assertEqual(result['cacheScope'], 'public')
        self.assertLessEqual(len(result['instructions']), 480)

    def test_to_legacy_removes_only_the_protocol_keys(self):
        message = request(name='echo', arguments={'a': 1})
        message['params']['_meta']['progressToken'] = 'p1'
        legacy = st.to_legacy(message)
        self.assertEqual(legacy['params']['_meta'], {'progressToken': 'p1'})
        self.assertEqual(legacy['params']['arguments'], {'a': 1})
        self.assertIn(st.META_VERSION, message['params']['_meta'])          # the original is not changed
        self.assertNotIn('_meta', st.to_legacy(request(name='echo'))['params'])

    def test_modernize_result(self):
        listed = st.modernize_result('tools/list', {'tools': []})
        self.assertEqual((listed['resultType'], listed['ttlMs'], listed['cacheScope']), ('complete', 300000, 'private'))
        called = st.modernize_result('tools/call', {'content': []})
        self.assertEqual(called['resultType'], 'complete')
        self.assertNotIn('ttlMs', called)
        self.assertEqual(st.modernize_result('tools/call', {'resultType': 'task'})['resultType'], 'task')


if __name__ == '__main__':
    unittest.main()
