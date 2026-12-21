"""A deployment that already issued API keys, OAuth scopes and client ids under other names keeps them: the key prefix, the scope
prefix, the one-shot header name and the other wire names are settings, so the defaults never have to match what a deployment already uses.

The values below are the ones such a deployment sets; they are plain strings to the gateway, which knows no other names than its
generic defaults.
"""
import json
import re
import unittest

import support  # noqa: F401  (puts the component and the helpers on sys.path)

import facade  # noqa: E402
import gateway as gw  # noqa: E402
import keystore  # noqa: E402
import nginx_routes  # noqa: E402
import oidc  # noqa: E402
from test_gateway import ACCEPT_BOTH, INIT, REQUIRED_ENV, GatewayCase, call, rpc  # noqa: E402
from test_oauth import BASE, ISSUER, OWNER, Issuer, OAuthGatewayCase, verifier  # noqa: E402

CUSTOM = dict(key_prefix='legacy_', scope_prefix='legacy:', one_shot_header='X-Legacy-One-Shot', realm='legacy-realm', resource_name='Legacy {mcp}',
           widget_prefix='ui://legacy', oidc_client_chatgpt='legacy-chatgpt', oidc_client_claude='legacy-claude')
CUSTOM_ENV = {'MALRUNAR_MCP_GATEWAY_KEY_PREFIX': 'legacy_', 'MALRUNAR_MCP_GATEWAY_SCOPE_PREFIX': 'legacy:',
           'MALRUNAR_MCP_GATEWAY_ONE_SHOT_HEADER': 'X-Legacy-One-Shot', 'MALRUNAR_MCP_GATEWAY_REALM': 'legacy-realm',
           'MALRUNAR_MCP_GATEWAY_RESOURCE_NAME': 'Legacy {mcp}', 'MALRUNAR_MCP_GATEWAY_WIDGET_URI_PREFIX': 'ui://legacy',
           'MALRUNAR_MCP_GATEWAY_OIDC_CLIENT_CHATGPT': 'legacy-chatgpt', 'MALRUNAR_MCP_GATEWAY_OIDC_CLIENT_CLAUDE': 'legacy-claude'}


class SettingsCarryTheCustomValuesTests(unittest.TestCase):
    def test_the_environment_sets_every_custom_value(self):
        cfg = gw.Config.from_env({**REQUIRED_ENV, **CUSTOM_ENV})
        for name, value in CUSTOM.items():
            self.assertEqual(getattr(cfg, name), value, name)


class CustomKeysTests(unittest.TestCase):
    def test_keys_with_the_custom_prefix_verify_and_only_under_that_prefix(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            admin = keystore.KeyAdmin(tmp, {'fake'}, prefix='legacy_')
            key, token = admin.create('laptop', ('fake',))
            self.assertRegex(token, r'^legacy_[0-9a-f]{16}\.[A-Za-z0-9_-]{43}$')
            custom_reader, default_reader = keystore.KeyReader(tmp, 'legacy_'), keystore.KeyReader(tmp)
            for reader in (custom_reader, default_reader):
                reader.refresh()
            self.assertEqual(custom_reader.authenticate(token).id, key.id)
            self.assertIsNone(default_reader.authenticate(token))                # the default reader does not know the other shape
            swapped = 'mcpgw_' + token[len('legacy_'):]
            self.assertIsNone(custom_reader.authenticate(swapped))
            self.assertEqual(default_reader.authenticate(swapped).id, key.id)    # the record itself does not depend on the prefix
            self.assertEqual(keystore.parse_token(token, 'legacy_')[0], key.id)
            self.assertIsNone(keystore.parse_token(token))

    def test_the_nginx_route_for_a_key_in_the_path_is_generated_from_the_prefix(self):
        token = keystore.new_token('legacy_')[2]
        text = nginx_routes.render('legacy_')
        self.assertIn(r'/legacy_[0-9a-f]{16}\.[A-Za-z0-9_-]{43}', text)
        self.assertNotIn('mcpgw_', text)
        match = re.search(r'location ~ "(\^/mcp/[^"]+)"', text)
        pattern = re.compile(match.group(1))
        self.assertTrue(pattern.fullmatch('/mcp/fake'))
        self.assertTrue(pattern.fullmatch('/mcp/fake/' + token))
        self.assertFalse(pattern.fullmatch('/mcp/fake/' + token.replace('legacy_', 'mcpgw_', 1)))


class CustomWireNamesTests(GatewayCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.admin = keystore.KeyAdmin(self.secrets, {'fake', 'fake2'}, prefix='legacy_', path_token_mcps={'fake', 'fake2'})

    async def start(self, **overrides):
        return await super().start(**{**CUSTOM, **overrides})

    async def test_a_custom_key_opens_sessions_and_the_custom_one_shot_header_works(self):
        await self.start()
        _, token = self.new_key()
        self.assertTrue(token.startswith('legacy_'))
        sid = await self.open(token)
        self.assertTrue(sid)
        once = await self.post('fake', token, call('echo', 4, text='once'), **{'X-Legacy-One-Shot': '1'})
        self.assertEqual(once.status, 200)
        self.assertEqual((await once.json())['result']['content'][0]['text'], 'once')
        self.assertEqual(self.gateway.sessions.keys() - {sid}, set())          # one-shot left nothing behind
        generic = await self.post('fake', token, call('echo', 5, text='x'), **{'X-MCP-One-Shot': '1'})
        self.assertEqual(generic.status, 400)                                  # the generic header name is not a second spelling

    async def test_a_key_with_the_default_prefix_is_not_accepted_and_the_challenge_uses_the_custom_realm(self):
        await self.start()
        _, token = self.new_key()
        response = await self.client.post('/mcp/fake', data=json.dumps(INIT), headers={
            'Authorization': 'Bearer mcpgw_' + token[len('legacy_'):], 'Content-Type': 'application/json', **ACCEPT_BOTH})
        self.assertEqual(response.status, 401)
        self.assertTrue(response.headers['WWW-Authenticate'].startswith('Bearer realm="legacy-realm"'))

    async def test_a_key_in_the_path_uses_the_custom_prefix_too(self):
        await self.start()
        _, url_token = self.new_key(label='connector')                        # created below with the flag
        key, url_token = self.admin.create('connector', ('fake',), path_token=True)
        plain = {'Content-Type': 'application/json', **ACCEPT_BOTH}
        response = await self.client.post(f'/mcp/fake/{url_token}', data=json.dumps(INIT), headers=plain)
        self.assertEqual(response.status, 200)
        self.assertTrue(key.path_token and url_token.startswith('legacy_'))

    async def test_widgets_use_the_custom_uri_prefix(self):
        await self.start()
        _, token = self.new_key()
        sid = await self.open(token)
        listing = (await (await self.post('fake', token, rpc('resources/list', 3), sid)).json())['result']
        self.assertEqual({r['uri'] for r in listing['resources']}, {'ui://legacy/screenshot', 'ui://legacy/records'})
        tools = {t['name']: t for t in (await (await self.post('fake', token, rpc('tools/list', 4), sid)).json())['result']['tools']}
        self.assertEqual(tools['capture_image']['_meta']['ui']['resourceUri'], 'ui://legacy/screenshot')


class CustomScopesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.issuer = Issuer()

    async def reason(self, v, token, mcp='fake'):
        try:
            await v.verify(token, mcp)
        except oidc.OidcError as problem:
            return problem.reason, problem.status
        return None

    async def test_the_scope_check_uses_the_custom_prefix(self):
        v = verifier(self.issuer, scope_prefix='legacy:')
        read = await v.verify(self.issuer.token(scope='legacy:fake openid'), 'fake')
        self.assertEqual((read.readonly, set(read.mcps)), (True, {'fake'}))
        write = await v.verify(self.issuer.token(scope='legacy:fake legacy:write'), 'fake')
        self.assertFalse(write.readonly)
        everything = await v.verify(self.issuer.token(scope='legacy:* openid'), 'fake')
        self.assertEqual(set(everything.mcps), {'fake', 'fake2'})
        self.assertEqual(await self.reason(v, self.issuer.token(scope='mcp:fake')), ('insufficient_scope', 403))     # the default is not accepted
        self.assertEqual(await self.reason(v, self.issuer.token(scope='legacy:fake2')), ('insufficient_scope', 403))
        self.assertEqual((v.scope_all, v.scope_write), ('legacy:*', 'legacy:write'))

    async def test_what_clients_are_told_to_ask_for_carries_the_custom_names(self):
        v = verifier(self.issuer, scope_prefix='legacy:', request_write=True, resource_name='Legacy {mcp}', groups=('g',))
        self.assertEqual(v.scope_for('fake'), 'legacy:fake legacy:write openid profile groups')
        self.assertEqual(v.protected_resource('fake')['resource_name'], 'Legacy fake')
        self.assertEqual(v.protected_resource('fake')['scopes_supported'], ['legacy:fake', 'legacy:write', 'openid', 'profile', 'groups'])

    async def test_an_api_key_with_the_custom_prefix_is_never_taken_for_a_jwt(self):
        self.assertFalse(oidc.looks_like_jwt('legacy_' + 'a' * 16 + '.' + 'b' * 43 + '.c', 'legacy_'))
        self.assertTrue(oidc.looks_like_jwt('a.b.c', 'legacy_'))

    def test_the_scope_prefix_is_validated(self):
        for prefix in ('', 'plain', 'UPPER:', ':', 'a b:'):
            with self.assertRaises(ValueError):
                oidc.check_scope_prefix(prefix)
        self.assertEqual(oidc.check_scope_prefix('legacy:'), 'legacy:')


class CustomOAuthGatewayTests(OAuthGatewayCase):
    async def start(self, **overrides):
        return await super().start(**{**CUSTOM, **overrides})

    async def test_an_access_token_with_custom_scopes_opens_a_session(self):
        await self.start()
        token = self.issuer.token(scope='legacy:fake')
        sid = await self.open(token)
        answer = await (await self.tool(token, sid, 'list_things')).json()
        self.assertNotIn('error', answer)
        denied = await (await self.tool(token, sid, 'send_note', text='x')).json()
        self.assertEqual(denied['error']['code'], gw.E_FORBIDDEN)             # no legacy:write
        refused = await self.client.post('/mcp/fake', data=json.dumps(INIT), headers=self.headers(self.issuer.token(scope='mcp:fake')))
        self.assertEqual(refused.status, 403)

    async def test_the_challenge_and_metadata_carry_the_custom_names(self):
        await self.start()
        response = await self.client.post('/mcp/fake', data='{}', headers={'Content-Type': 'application/json'})
        challenge = response.headers['WWW-Authenticate']
        self.assertIn('realm="legacy-realm"', challenge)
        self.assertIn('scope="legacy:fake openid profile"', challenge)
        doc = await (await self.client.get('/.well-known/oauth-protected-resource/mcp/fake')).json()
        self.assertEqual((doc['resource_name'], doc['scopes_supported']), ('Legacy fake', ['legacy:fake', 'openid', 'profile']))


class CustomClientIdsTests(unittest.TestCase):
    def test_the_two_connectors_map_to_the_registered_client_ids(self):
        redirects = facade.default_redirects('legacy-chatgpt', 'legacy-claude')
        patterns = facade.default_patterns('legacy-chatgpt')
        made = facade.Facade(issuer=ISSUER, base_url=BASE, http_get=None, redirects=redirects, patterns=patterns)
        self.assertEqual(made.client_for('https://chatgpt.com/aip/oauth/callback'), 'legacy-chatgpt')
        self.assertEqual(made.client_for('https://chatgpt.com/connector/oauth/abc123'), 'legacy-chatgpt')
        self.assertEqual(made.client_for('https://claude.ai/api/mcp/auth_callback'), 'legacy-claude')
        self.assertEqual(made.clients, {'legacy-chatgpt', 'legacy-claude'})
        defaults = facade.Facade(issuer=ISSUER, base_url=BASE, http_get=None)
        self.assertEqual(defaults.clients, {'mcp-chatgpt', 'mcp-claude'})


if __name__ == '__main__':
    unittest.main()
