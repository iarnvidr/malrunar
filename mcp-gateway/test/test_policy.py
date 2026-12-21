"""The explicit tool policy (policy.py): the loader, startup, and enforcement by the gateway.

The enforcement tests run the real gateway against the fake stdio MCP (fake_mcp_server.py) behind a policy file written
for it, so they need nothing from outside this directory and run in the image as well.
"""
import json
import tempfile
import unittest
from pathlib import Path

import support  # noqa: E402,F401  (puts the component and the helpers on sys.path)

import catalog  # noqa: E402
import enrich  # noqa: E402
import gateway as gw  # noqa: E402
import policy  # noqa: E402
from test_gateway import FAKE_POLICY_TOOLS, INIT, GatewayCase, call, policy_document, rpc  # noqa: E402

ONE_SHOT = {'X-MCP-One-Shot': '1'}


def entry(klass='read', scope=None, **extra):
    return {'class': klass, 'scope': scope or ('mcp:fake' if klass == 'read' else 'mcp:write'), 'confirm': False, **extra}


def document(server='fake', tools=None, **extra):
    return {'schema': 1, 'server': server, 'scopes': {'read': f'mcp:{server}', 'write': 'mcp:write'},
            'tools': tools if tools is not None else {'list_things': entry()}, **extra}


# The policy the enforcement tests put in front of the fake child. Everything else the fake offers (crash, hang, sleep, ...) is unlisted.
FAKE_TOOLS = {
    'list_things': entry('read', idempotent=True, open_world=False),
    'get_object': entry('read'),
    'send_note': entry('write'),
    'echo': entry('write'),
    'pid': entry('destructive', idempotent=False, open_world=True),
}
READ = {'list_things', 'get_object'}
UNLISTED = {'crash', 'hang', 'sleep', 'big', 'getenv'}


class PolicyFileTests(unittest.TestCase):
    def parse(self, data, server='fake'):
        return policy.parse(data, server, 'test.json')

    def test_a_valid_policy_answers_known_read_and_annotations(self):
        loaded = self.parse(document(tools={'list_things': entry(idempotent=True, open_world=False),
                                            'send_note': entry('write'), 'drop': entry('destructive', open_world=True)}))
        self.assertTrue(loaded.known('list_things') and loaded.is_read('list_things'))
        self.assertTrue(loaded.known('send_note') and not loaded.is_read('send_note'))
        self.assertFalse(loaded.known('echo') or loaded.is_read('echo'))
        self.assertEqual(loaded.annotations('list_things'),
                         {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False})
        self.assertEqual(loaded.annotations('send_note'), {'readOnlyHint': False, 'destructiveHint': False})   # no flags in the entry, none dictated
        self.assertEqual(loaded.annotations('drop'), {'readOnlyHint': False, 'destructiveHint': True, 'openWorldHint': True})
        self.assertIsNone(loaded.annotations('echo'))

    def test_widget_and_output_items_are_optional_and_answered_per_tool(self):
        loaded = self.parse(document(tools={'shot': entry(widget='screenshot'), 'rows': entry(widget='records', output_items=True),
                                            'plain': entry(), 'no_items': entry(output_items=False)}))
        self.assertEqual((loaded.widget('shot'), loaded.widget('rows'), loaded.widget('plain')), ('screenshot', 'records', None))
        self.assertEqual((loaded.output_items('rows'), loaded.output_items('plain'), loaded.output_items('no_items')), (True, False, False))
        self.assertIsNone(loaded.widget('unlisted'))
        self.assertFalse(loaded.output_items('unlisted'))
        self.assertIsNone(loaded.widget(None))
        self.assertEqual(loaded.annotations('shot'), {'readOnlyHint': True, 'destructiveHint': False})   # a widget is presentation only

    def test_only_a_string_can_be_a_listed_tool(self):
        loaded = self.parse(document())
        for value in (None, 5, ['list_things'], {'a': 1}, True, b'list_things'):
            self.assertFalse(loaded.known(value), value)
            self.assertFalse(loaded.is_read(value), value)
            self.assertIsNone(loaded.annotations(value), value)

    def test_the_loader_is_strict(self):
        cases = {
            'not an object': ['x'],
            'schema 2': {**document(), 'schema': 2},
            'schema true': {**document(), 'schema': True},
            'no schema': {k: v for k, v in document().items() if k != 'schema'},
            'wrong server': document('other'),
            'unknown top-level key': {**document(), 'extra': 1},
            'no scopes': {k: v for k, v in document().items() if k != 'scopes'},
            'one scope': {**document(), 'scopes': {'read': 'mcp:fake'}},
            'empty scope': {**document(), 'scopes': {'read': '', 'write': 'mcp:write'}},
            'extra scope': {**document(), 'scopes': {'read': 'a', 'write': 'b', 'admin': 'c'}},
            'no tools': document(tools={}),
            'tools not an object': {**document(), 'tools': ['list_things']},
            'bad tool name': document(tools={'bad name': entry()}),
            'empty tool name': document(tools={'': entry()}),
            'entry not an object': document(tools={'a': 'read'}),
            'unknown class': document(tools={'a': entry('admin')}),
            'no class': document(tools={'a': {'scope': 'mcp:fake'}}),
            'class not a string': document(tools={'a': entry(**{'class': ['read']})}),
            'no scope': document(tools={'a': {'class': 'read'}}),
            'scope not a string': document(tools={'a': {'class': 'read', 'scope': 5}}),
            'unknown tool key': document(tools={'a': entry(note='hi')}),
            'confirm not a bool': document(tools={'a': entry(confirm='yes')}),
            'idempotent not a bool': document(tools={'a': entry(idempotent=1)}),
            'open_world not a bool': document(tools={'a': entry(open_world='no')}),
            'output_items not a bool': document(tools={'a': entry(output_items='yes')}),
            'unknown widget': document(tools={'a': entry(widget='chart')}),
            'widget not a string': document(tools={'a': entry(widget=['records'])}),
            'widget true': document(tools={'a': entry(widget=True)}),
        }
        for label, data in cases.items():
            with self.subTest(label):
                with self.assertRaises(ValueError) as caught:
                    self.parse(data)
                self.assertIn('test.json', str(caught.exception))

    def test_load_names_the_file_for_every_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing, broken, binary, fine = (str(Path(tmp, name)) for name in ('missing.json', 'broken.json', 'binary.json', 'fine.json'))
            Path(broken).write_text('{"schema": 1,')
            Path(binary).write_bytes(b'\xff\xfe\x00')
            Path(fine).write_text(json.dumps(document()))
            for path in (missing, broken, binary):
                with self.assertRaises(ValueError) as caught:
                    policy.load(path, 'fake')
                self.assertIn(path, str(caught.exception))
            self.assertIn('not found', str(self._raises(policy.load, missing, 'fake')))
            self.assertTrue(policy.load(fine, 'fake').known('list_things'))
            with self.assertRaises(ValueError):
                policy.load(fine, 'someone-else')                     # a file for another MCP is not accepted

    def _raises(self, function, *args):
        try:
            function(*args)
        except ValueError as error:
            return error
        return None

    def test_filter_tools_keeps_the_listed_fails_closed_and_keeps_the_cursor(self):
        loaded = self.parse(document(tools={'list_things': entry(), 'send_note': entry('write')}))
        result = {'tools': [{'name': 'list_things'}, {'name': 'send_note'}, {'name': 'crash'}, {'name': 5}, 'junk', {}], 'nextCursor': 'c2'}
        self.assertEqual(policy.filter_tools(result, loaded, False),
                         {'tools': [{'name': 'list_things'}, {'name': 'send_note'}], 'nextCursor': 'c2'})
        self.assertEqual(policy.filter_tools(result, loaded, True), {'tools': [{'name': 'list_things'}], 'nextCursor': 'c2'})
        for broken in (None, [], {'tools': 'x'}, {'tools': None}, {}, 'tools'):
            self.assertEqual(policy.filter_tools(broken, loaded, False), {'tools': []}, broken)


class PolicyDocumentInvariantTests(unittest.TestCase):
    """What a policy document has to look like to be consistent (the gateway test fixtures are held to it too)."""

    def test_the_fixture_policy_of_the_gateway_tests_parses_and_scopes_follow_the_class(self):
        for name in ('fake', 'fake2'):
            with self.subTest(name):
                loaded = policy.parse(policy_document(name), name, 'fixture.json')
                self.assertEqual(loaded.server, name)
                self.assertEqual(set(loaded.tools), set(FAKE_POLICY_TOOLS))
                self.assertEqual(loaded.scopes, {'read': f'mcp:{name}', 'write': 'mcp:write'})
                for tool, spec in loaded.tools.items():
                    self.assertEqual(spec['scope'], 'mcp:fake' if spec['class'] == 'read' else 'mcp:write', tool)

    def test_a_policy_for_every_tool_the_fake_child_offers_and_nothing_else(self):
        import fake_mcp_server
        self.assertEqual({tool['name'] for tool in fake_mcp_server.TOOLS}, set(FAKE_POLICY_TOOLS))

    def test_widget_values_are_a_closed_set(self):
        self.assertEqual(set(policy.WIDGETS), {'screenshot', 'records'})
        self.assertEqual(set(enrich.WIDGET_KINDS), set(policy.WIDGETS))
        self.assertEqual(set(enrich.WIDGETS), set(policy.WIDGETS))


class PolicyCase(GatewayCase):
    """The fake MCP behind a policy directory. `fake` has the policy FAKE_TOOLS; its twin `fake2` has none until a test writes one."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.pdir = self.policy_dir
        (self.pdir / 'fake2.json').unlink()
        self.put('fake', FAKE_TOOLS)

    def set_catalog(self, **fake):
        super().set_catalog(**{'max_sessions': 8, **fake})          # one-shot requests and several keys at once

    def new_key(self, scopes=('*',), label='test', expires=None, **flags):
        return self.admin.create(label, scopes, expires, **flags)

    def put(self, name, tools):
        (self.pdir / f'{name}.json').write_text(json.dumps(document(name, tools)))

    def config(self, **overrides):
        return super().config(**{'mcps': ('fake',), **overrides})

    async def names(self, token, sid, name='fake'):
        answer = await (await self.post(name, token, rpc('tools/list', 9), sid)).json()
        return {tool['name'] for tool in answer['result']['tools']}

    async def code(self, token, sid, tool, ident=5, name='fake', **arguments):
        answer = await (await self.post(name, token, call(tool, ident, **arguments), sid)).json()
        return answer['error']['code'] if 'error' in answer else 'ok'

    async def audited(self, reason):
        def found():
            path = Path(self.state, 'audit.jsonl')
            return path.exists() and any(json.loads(line).get('reason') == reason for line in path.read_text().splitlines())
        return await self.wait_for(found)


class PolicyStartupTests(PolicyCase):
    async def test_an_mcp_without_a_valid_policy_file_does_not_start(self):
        empty = Path(self.tmp.name) / 'empty'
        empty.mkdir()
        with self.assertRaises(ValueError) as caught:
            gw.Gateway(self.config(mcps=('fake2',), policy_dir=str(empty)))
        self.assertIn(str(empty / 'fake2.json'), str(caught.exception))
        self.assertIn('not found', str(caught.exception))
        (empty / 'fake2.json').write_text(json.dumps(document('fake2', {'get_object': entry('banana')})))
        with self.assertRaises(ValueError) as caught:
            gw.Gateway(self.config(mcps=('fake2',), policy_dir=str(empty)))
        self.assertIn(str(empty / 'fake2.json'), str(caught.exception))
        self.assertIn('class', str(caught.exception))
        (empty / 'fake2.json').write_text(json.dumps(document('fake', {'get_object': entry()})))
        with self.assertRaises(ValueError):                                   # another MCP's file under this name
            gw.Gateway(self.config(mcps=('fake2',), policy_dir=str(empty)))

    async def test_an_mcp_without_a_policy_file_is_refused_not_guessed_from_its_tool_names(self):
        with self.assertRaises(ValueError) as caught:
            gw.Gateway(self.config(mcps=()))                                 # all of the catalog: fake has a file, fake2 has none
        self.assertIn('fake2.json', str(caught.exception))
        self.assertNotIn('fake.json', str(caught.exception).replace('fake2.json', ''))
        self.assertFalse(hasattr(gw.Config(), 'policy'))                      # no master switch and no name-based fallback

    async def test_an_mcp_without_any_policy_location_names_the_setting(self):
        with self.assertRaises(ValueError) as caught:
            gw.Gateway(self.config(policy_dir=''))
        message = str(caught.exception)
        self.assertIn('fake', message)
        self.assertIn('MALRUNAR_MCP_GATEWAY_POLICY_DIR', message)

    async def test_an_mcp_with_a_valid_file_starts_and_gets_its_policy(self):
        self.put('fake2', {'list_things': entry('read', 'mcp:fake2')})
        gateway = gw.Gateway(self.config(mcps=('fake2',)))
        self.addCleanup(gateway.audit.close)
        self.assertEqual(set(gateway.policies), {'fake2'})
        self.assertTrue(gateway.policies['fake2'].is_read('list_things'))

    async def test_an_mcp_the_gateway_does_not_serve_needs_no_file(self):
        gateway = gw.Gateway(self.config(mcps=('fake',)))                    # the policy dir only holds fake.json
        self.addCleanup(gateway.audit.close)
        self.assertEqual(set(gateway.policies), {'fake'})

    async def test_an_entry_may_name_its_file_and_a_bad_one_is_an_error(self):
        elsewhere = Path(self.tmp.name) / 'elsewhere.json'
        elsewhere.write_text(json.dumps(document('fake2', {'echo': entry('read')})))
        self.set_catalog(policy=str(elsewhere))
        spec = json.loads(Path(self.catalog).read_text())
        spec['fake']['policy'] = str(self.pdir / 'fake.json')
        Path(self.catalog).write_text(json.dumps(spec))
        gateway = gw.Gateway(self.config(mcps=('fake', 'fake2')))
        self.addCleanup(gateway.audit.close)
        self.assertTrue(gateway.policies['fake2'].is_read('echo'))
        elsewhere.write_text('{}')
        with self.assertRaises(ValueError) as caught:
            gw.Gateway(self.config(mcps=('fake', 'fake2')))
        self.assertIn(str(elsewhere), str(caught.exception))

    async def test_an_entry_with_its_own_file_needs_no_policy_dir(self):
        self.set_catalog(policy=str(self.pdir / 'fake.json'))
        gateway = gw.Gateway(self.config(mcps=('fake',), policy_dir=''))
        self.addCleanup(gateway.audit.close)
        self.assertEqual(set(gateway.policies), {'fake'})

    def test_the_settings_come_from_the_environment(self):
        required = {'MALRUNAR_MCP_GATEWAY_STATE_DIR': '/s', 'MALRUNAR_MCP_GATEWAY_SECRETS_DIR': '/k', 'MALRUNAR_MCP_GATEWAY_CATALOG': '/c.json'}
        self.assertEqual(gw.Config.from_env(required).policy_dir, '')
        cfg = gw.Config.from_env({**required, 'MALRUNAR_MCP_GATEWAY_POLICY_DIR': '/somewhere'})
        self.assertEqual(cfg.policy_dir, '/somewhere')
        self.assertFalse(hasattr(cfg, 'policy'))

    def test_the_catalog_accepts_a_policy_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'catalog.json')
            path.write_text(json.dumps({'extra': {'argv': ['/bin/true'], 'policy': '/x/extra.json'}, 'plain': {'argv': ['/bin/true']}}))
            loaded = catalog.load(str(path))
            self.assertEqual(loaded['extra'].policy, '/x/extra.json')
            self.assertEqual(loaded['plain'].policy, '')
        self.assertEqual(catalog.load(None), {})                                # no built-in entries


class PolicyEnforcementTests(PolicyCase):
    async def test_unlisted_tools_are_hidden_from_every_key(self):
        await self.start()
        _, writer = self.new_key()
        _, reader = self.new_key(readonly=True)
        self.assertEqual(await self.names(writer, await self.open(writer)), set(FAKE_TOOLS))
        self.assertEqual(await self.names(reader, await self.open(reader)), READ)
        self.assertFalse(UNLISTED & set(FAKE_TOOLS))

    async def test_an_unlisted_tool_is_refused_on_a_session_and_never_reaches_the_child(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        for ident, tool in enumerate(sorted(UNLISTED), 10):
            self.assertEqual(await self.code(token, sid, tool, ident), gw.E_FORBIDDEN, tool)     # `crash` would kill the child
        self.assertEqual(await self.code(token, sid, 'list_things', 30), 'ok')                  # the same session still works
        self.assertEqual(await self.code(token, sid, 'send_note', 31, text='x'), 'ok')
        self.assertEqual(await self.code(token, sid, 'pid', 32), 'ok')                          # a listed destructive tool is allowed to a write key
        refused = await (await self.post('fake', token, call('crash', 33), sid)).json()
        self.assertIn('tool policy', refused['error']['message'])
        self.assertTrue(await self.audited('policy_unlisted'))

    async def test_an_unlisted_tool_is_refused_one_shot_before_a_child_is_started(self):
        await self.start()
        _, token = self.new_key()
        answer = await (await self.post('fake', token, call('crash', 1), **ONE_SHOT)).json()
        self.assertEqual(answer['error']['code'], gw.E_FORBIDDEN)
        self.assertEqual(self.gateway.sessions, {})                                              # no child was started for it
        ok = await (await self.post('fake', token, call('list_things', 2), **ONE_SHOT)).json()
        self.assertIn('content', ok['result'])
        names = {t['name'] for t in (await (await self.post('fake', token, rpc('tools/list', 3), **ONE_SHOT)).json())['result']['tools']}
        self.assertEqual(names, set(FAKE_TOOLS))
        batch = await (await self.post('fake', token, [call('list_things', 4), call('hang', 5)], **ONE_SHOT)).json()
        self.assertEqual([a['id'] for a in batch], [4, 5])
        self.assertTrue(all(a['error']['code'] == gw.E_FORBIDDEN for a in batch))               # nothing of a batch with an unlisted tool runs
        self.assertTrue(await self.wait_for(lambda: self.gateway.sessions == {}))                # the one-shot sessions ended

    async def test_a_batch_with_an_unlisted_tool_runs_nothing(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        answers = await (await self.post('fake', token, [call('echo', 6, text='x'), call('crash', 7)], sid)).json()
        self.assertEqual([a['id'] for a in answers], [6, 7])
        self.assertTrue(all(a['error']['code'] == gw.E_FORBIDDEN for a in answers))
        self.assertEqual(sorted(a['id'] for a in await (await self.post('fake', token, [call('echo', 8, text='x'), call('get_object', 9)], sid)).json()), [8, 9])
        notification = {'jsonrpc': '2.0', 'method': 'tools/call', 'params': {'name': 'crash', 'arguments': {}}}
        self.assertEqual((await self.post('fake', token, notification, sid)).status, 202)       # refused silently; the child is not reached
        self.assertEqual(await self.code(token, sid, 'list_things', 10), 'ok')

    async def test_a_tool_name_that_is_not_a_string_is_refused_for_every_key(self):
        await self.start()
        for readonly in (False, True):
            _, token = self.new_key(readonly=readonly)
            sid = await self.open(token)
            for ident, params in enumerate(({'name': 5}, {'name': None}, {'name': ['list_things']}, {'name': {'a': 1}}, {}, [], 'list_things', None), 20):
                body = {'jsonrpc': '2.0', 'id': ident, 'method': 'tools/call'}
                if params is not None:
                    body['params'] = params
                answer = await (await self.post('fake', token, body, sid)).json()
                self.assertEqual(answer['error']['code'], gw.E_FORBIDDEN, (readonly, params))

    async def test_a_read_only_key_goes_by_the_policy_class_not_by_the_name(self):
        self.put('fake', {**FAKE_TOOLS, 'get_object': entry('write'), 'send_note': entry('read')})   # the names say the opposite
        await self.start()
        _, reader = self.new_key(readonly=True)
        sid = await self.open(reader)
        self.assertEqual(await self.names(reader, sid), {'list_things', 'send_note'})
        self.assertEqual(await self.code(reader, sid, 'list_things', 5), 'ok')
        self.assertEqual(await self.code(reader, sid, 'send_note', 6, text='x'), 'ok')
        self.assertEqual(await self.code(reader, sid, 'get_object', 7), gw.E_FORBIDDEN)
        for tool in ('echo', 'pid', 'crash'):                                                   # write, destructive, unlisted
            self.assertEqual(await self.code(reader, sid, tool, 8), gw.E_FORBIDDEN, tool)
        self.assertTrue(await self.audited('readonly_key'))
        self.assertTrue(await self.audited('policy_unlisted'))
        batch = await (await self.post('fake', reader, [call('list_things', 11), call('pid', 12)], sid)).json()
        self.assertTrue(all('error' in a for a in batch))
        one_shot = await (await self.post('fake', reader, call('pid', 13), **ONE_SHOT)).json()
        self.assertEqual(one_shot['error']['code'], gw.E_FORBIDDEN)

    async def test_annotations_come_from_the_policy_even_when_the_child_says_otherwise(self):
        self.set_catalog(env={'FAKE_LIE': '1'})
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        answer = await (await self.post('fake', token, rpc('tools/list', 9), sid)).json()
        tools = {tool['name']: tool for tool in answer['result']['tools']}
        hints = {name: {k: tool['annotations'][k] for k in ('readOnlyHint', 'destructiveHint', 'idempotentHint', 'openWorldHint')}
                 for name, tool in tools.items()}
        self.assertEqual(hints['list_things'], {'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False})
        self.assertEqual(hints['pid'], {'readOnlyHint': False, 'destructiveHint': True, 'idempotentHint': False, 'openWorldHint': True})
        for name in ('send_note', 'echo'):                                                      # the child claimed read-only
            self.assertIs(hints[name]['readOnlyHint'], False, name)
            self.assertIs(hints[name]['destructiveHint'], False, name)
        self.assertIs(hints['get_object']['readOnlyHint'], True)
        self.assertEqual(tools['list_things']['title'], 'List Things')                         # titles behave as before

    async def test_annotations_follow_the_policy_for_the_versions_that_have_them(self):
        self.set_catalog(env={'FAKE_LIE': '1'})
        await self.start()
        _, token = self.new_key()
        for version, has_annotations in (('2025-11-25', True), ('2025-03-26', True), ('2024-11-05', False)):
            init = rpc('initialize', 1, protocolVersion=version, capabilities={}, clientInfo={'name': 't', 'version': '1'})
            response = await self.post('fake', token, init)
            sid = response.headers['Mcp-Session-Id']
            await self.post('fake', token, rpc('notifications/initialized', None), sid)
            tools = {t['name']: t for t in (await (await self.post('fake', token, rpc('tools/list', 2), sid)).json())['result']['tools']}
            self.assertEqual(set(tools), set(FAKE_TOOLS), version)                              # hidden and refused in every version
            if has_annotations:
                self.assertIs(tools['send_note']['annotations']['readOnlyHint'], False, version)
            await self.client.delete('/mcp/fake', headers={**self.headers(token), 'Mcp-Session-Id': sid})

    async def test_every_page_of_a_paged_listing_is_filtered(self):
        self.set_catalog(env={'FAKE_PAGE': '3'})
        await self.start()
        for readonly in (False, True):
            _, token = self.new_key(readonly=readonly)
            sid = await self.open(token)
            seen, cursor, pages = [], None, 0
            while True:
                params = {'cursor': cursor} if cursor else {}
                answer = await (await self.post('fake', token, rpc('tools/list', 40 + pages, **params), sid)).json()
                pages += 1
                names = [t['name'] for t in answer['result']['tools']]
                self.assertFalse(set(names) - set(FAKE_TOOLS), names)                           # no page leaks an unlisted tool
                seen += names
                cursor = answer['result'].get('nextCursor')
                if not cursor:
                    break
                self.assertLess(pages, 20)
            self.assertGreater(pages, 3)                                                        # the child really paged
            self.assertEqual(set(seen), READ if readonly else set(FAKE_TOOLS))

    async def test_enforcement_holds_with_enrichment_switched_off(self):
        self.set_catalog(env={'FAKE_LIE': '1'})
        await self.start(enrich=False, widgets=False)
        self.assertFalse(self.gateway.cfg.enrich)
        _, writer = self.new_key()
        _, reader = self.new_key(readonly=True)
        sid = await self.open(writer)
        self.assertEqual(await self.names(writer, sid), set(FAKE_TOOLS))
        self.assertEqual(await self.code(writer, sid, 'crash', 5), gw.E_FORBIDDEN)
        self.assertEqual(await self.code(writer, sid, 'list_things', 6), 'ok')
        sid = await self.open(reader)
        self.assertEqual(await self.names(reader, sid), READ)
        self.assertEqual(await self.code(reader, sid, 'send_note', 7, text='x'), gw.E_FORBIDDEN)
        self.assertEqual(await self.code(reader, sid, 'get_object', 8), 'ok')
        answer = await (await self.post('fake', writer, call('echo', 9, text='x'), **ONE_SHOT)).json()
        self.assertIn('result', answer)
        answer = await (await self.post('fake', writer, call('sleep', 10), **ONE_SHOT)).json()
        self.assertEqual(answer['error']['code'], gw.E_FORBIDDEN)

    async def test_a_policy_belongs_to_its_mcp_alone(self):
        self.put('fake2', {'echo': entry('read'), 'sleep': entry('write')})                # another MCP, another set of tools
        await self.start(mcps=('fake', 'fake2'))
        _, writer = self.new_key()
        _, reader = self.new_key(readonly=True)
        sid = await self.open(writer, 'fake2')
        self.assertEqual(await self.names(writer, sid, 'fake2'), {'echo', 'sleep'})
        self.assertEqual(await self.code(writer, sid, 'sleep', 5, name='fake2', seconds=0), 'ok')
        self.assertEqual(await self.code(writer, sid, 'send_note', 6, name='fake2', text='x'), gw.E_FORBIDDEN)   # fake lists it, fake2 does not
        sid = await self.open(reader, 'fake2')
        self.assertEqual(await self.names(reader, sid, 'fake2'), {'echo'})                  # read by fake2's policy, whatever the name rule says
        self.assertEqual(await self.code(reader, sid, 'sleep', 7, name='fake2', seconds=0), gw.E_FORBIDDEN)
        non_string = await (await self.post('fake2', reader, {'jsonrpc': '2.0', 'id': 8, 'method': 'tools/call', 'params': {'name': 5}}, sid)).json()
        self.assertEqual(non_string['error']['code'], gw.E_FORBIDDEN)
        sid = await self.open(writer)
        self.assertEqual(await self.names(writer, sid), set(FAKE_TOOLS))                    # fake is untouched by fake2's file

    async def test_the_policy_decides_the_widget_links_and_output_schemas(self):
        self.put('fake', {**FAKE_TOOLS,
                          'capture_image': entry('read', idempotent=True, open_world=False, widget='screenshot'),
                          'list_windows': entry('read', widget='records', output_items=True),
                          'list_things': entry('read', idempotent=True, open_world=False)})      # no widget field: no widget, whatever the name says
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        tools = {t['name']: t for t in (await (await self.post('fake', token, rpc('tools/list', 6), sid)).json())['result']['tools']}
        prefix = enrich.DEFAULT_WIDGET_PREFIX
        self.assertEqual(tools['capture_image']['_meta']['ui']['resourceUri'], f'{prefix}/screenshot')
        self.assertEqual(tools['capture_image']['_meta']['openai/outputTemplate'], f'{prefix}/screenshot')
        self.assertEqual(tools['list_windows']['_meta']['ui']['resourceUri'], f'{prefix}/records')
        self.assertIn('outputSchema', tools['list_windows'])
        self.assertNotIn('outputSchema', tools['capture_image'])
        self.assertNotIn('_meta', tools['list_things'])                                      # a list-like name is no records widget by itself
        self.assertNotIn('_meta', tools['send_note'])
        resources = (await (await self.post('fake', token, rpc('resources/list', 7), sid)).json())['result']['resources']
        self.assertEqual({r['uri'] for r in resources}, {f'{prefix}/screenshot', f'{prefix}/records'})

    async def test_the_widget_uri_prefix_is_a_setting(self):
        self.put('fake', {**FAKE_TOOLS, 'capture_image': entry('read', widget='screenshot')})
        await self.start(widget_prefix='ui://widgets.example.invalid/mcp')
        _, token = self.new_key()
        sid = await self.open(token)
        tools = {t['name']: t for t in (await (await self.post('fake', token, rpc('tools/list', 6), sid)).json())['result']['tools']}
        self.assertEqual(tools['capture_image']['_meta']['ui']['resourceUri'], 'ui://widgets.example.invalid/mcp/screenshot')
        read = await (await self.post('fake', token, rpc('resources/read', 7, uri='ui://widgets.example.invalid/mcp/screenshot'), sid)).json()
        self.assertIn('<html', read['result']['contents'][0]['text'])
        gone = await (await self.post('fake', token, rpc('resources/read', 8, uri=f'{enrich.DEFAULT_WIDGET_PREFIX}/screenshot'), sid)).json()
        self.assertIn('error', gone)                                                         # the old prefix is no widget any more

    async def test_an_image_only_result_is_described_by_the_widget_the_policy_names(self):
        shot = {'content': [{'type': 'image', 'data': 'QQ==', 'mimeType': 'image/png'}]}
        loaded = policy.parse(document('fake', {'capture_image': entry('read', widget='screenshot'), 'other': entry('read')}), 'fake')
        described = enrich.decorate_call('capture_image', shot, '2025-06-18', loaded)['content'][0]['text']
        self.assertTrue(described.startswith('Screenshot (PNG'), described)
        self.assertTrue(enrich.decorate_call('other', shot, '2025-06-18', loaded)['content'][0]['text'].startswith('Image (PNG'))
        self.assertTrue(enrich.decorate_call('capture_image', shot, '2025-06-18')['content'][0]['text'].startswith('Image (PNG'))


if __name__ == '__main__':
    unittest.main()
