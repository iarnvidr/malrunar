"""OAuth 2.1 resource-server tests: a fake OpenID Connect issuer (real RSA / EC keys, signed JWTs, a rotating JWKS), the verifier
on its own, and the gateway end to end with OAuth bearer tokens next to API keys.

Needs aiohttp and cryptography (both are in the pinned Python runtime):
    python3 -m unittest discover -s mcp-gateway/test -p 'test_oauth.py'
"""
import asyncio
import base64
import contextlib
import io
import json
import os
import stat
import sys
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils

import support  # noqa: E402,F401  (puts the component and the helpers on sys.path)

HERE = support.HERE
CODE = support.CODE
import admin  # noqa: E402
import gateway as gw  # noqa: E402
import oauthdeny  # noqa: E402
import oidc  # noqa: E402
import relay  # noqa: E402
from test_gateway import REQUIRED_ENV, GatewayCase, policy_document, rpc, write_admin_catalog  # noqa: E402

ISSUER = 'https://auth.issuer.test'
BASE = 'https://mcp.example.test'
OWNER = 'sub-owner-0001'
CLIENT = 'mcp-chatgpt'


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def b64json(value):
    return b64(json.dumps(value, separators=(',', ':')).encode())


class Issuer:
    """A fake OpenID Connect provider: signs JWTs and serves a JWKS and a userinfo document."""

    def __init__(self):
        self.keys = {}                           # kid -> (private key, alg)
        self.add_rsa('rsa-1')
        self.fetches = 0
        self.down = False
        self.userinfo = {'sub': OWNER, 'preferred_username': 'owner', 'groups': ['mcp-owners']}
        self.userinfo_calls = 0
        self.meta_fetches = 0
        self.posts = []
        self.token_response = (200, b'{"access_token":"AT","token_type":"bearer","expires_in":3600,"refresh_token":"RT"}')
        self.meta = {
            'issuer': ISSUER, 'authorization_endpoint': ISSUER + '/api/oidc/authorization', 'token_endpoint': ISSUER + '/api/oidc/token',
            'jwks_uri': ISSUER + '/jwks.json', 'revocation_endpoint': ISSUER + '/api/oidc/revocation',
            'introspection_endpoint': ISSUER + '/api/oidc/introspection', 'userinfo_endpoint': ISSUER + '/api/oidc/userinfo',
            'registration_endpoint_NOT': None, 'scopes_supported': ['openid', 'profile', 'email', 'groups', 'offline_access', 'address'],
            'token_endpoint_auth_methods_supported': ['client_secret_basic', 'client_secret_post', 'none', 'private_key_jwt'],
            'subject_types_supported': ['public'], 'id_token_signing_alg_values_supported': ['RS256'],
            'authorization_response_iss_parameter_supported': True, 'code_challenge_methods_supported': ['S256', 'plain'],
        }

    async def post(self, url, form):
        self.posts.append((url, dict(form)))
        return self.token_response

    def add_rsa(self, kid):
        self.keys[kid] = (rsa.generate_private_key(65537, 2048), 'RS256')

    def add_ec(self, kid):
        self.keys[kid] = (ec.generate_private_key(ec.SECP256R1()), 'ES256')

    def drop(self, kid):
        del self.keys[kid]

    def jwks(self):
        keys = []
        for kid, (private, alg) in self.keys.items():
            numbers = private.public_key().public_numbers()
            if alg == 'RS256':
                keys.append({'kty': 'RSA', 'kid': kid, 'use': 'sig', 'alg': alg,
                             'n': b64(numbers.n.to_bytes(256, 'big')), 'e': b64(numbers.e.to_bytes(3, 'big'))})
            else:
                keys.append({'kty': 'EC', 'crv': 'P-256', 'kid': kid, 'use': 'sig', 'alg': alg,
                             'x': b64(numbers.x.to_bytes(32, 'big')), 'y': b64(numbers.y.to_bytes(32, 'big'))})
        return {'keys': keys}

    def sign(self, claims, kid='rsa-1', alg=None, key=None, typ='at+jwt'):
        private, own_alg = self.keys[kid] if key is None else (key, alg or 'RS256')
        alg = alg or own_alg
        header = {'alg': alg, 'kid': kid, 'typ': typ}
        signing_input = f'{b64json(header)}.{b64json(claims)}'.encode()
        if alg == 'RS256':
            signature = private.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        elif alg == 'ES256':
            r, s = utils.decode_dss_signature(private.sign(signing_input, ec.ECDSA(hashes.SHA256())))
            signature = r.to_bytes(32, 'big') + s.to_bytes(32, 'big')
        else:
            signature = b'x' * 32
        return f'{signing_input.decode()}.{b64(signature)}'

    def token(self, mcp='fake', scope='mcp:fake', **overrides):
        now = int(time.time())
        claims = {'iss': ISSUER, 'sub': OWNER, 'aud': [f'{BASE}/mcp/{mcp}'], 'exp': now + 3600, 'iat': now - 5, 'nbf': now - 5,
                  'jti': 'jti-' + str(now), 'client_id': CLIENT, 'scope': scope}
        claims.update(overrides)
        return self.sign({k: v for k, v in claims.items() if v is not None})

    async def get(self, url, headers):
        if self.down:
            raise OSError('issuer down')
        if url.endswith('/.well-known/openid-configuration'):
            self.meta_fetches += 1
            return 200, self.meta
        if url.endswith('/jwks.json'):
            self.fetches += 1
            return 200, self.jwks()
        if url.endswith('/userinfo'):
            self.userinfo_calls += 1
            return (200, self.userinfo) if headers.get('Authorization', '').startswith('Bearer ') else (401, None)
        return 404, None


def verifier(issuer, **overrides):
    values = dict(issuer=ISSUER, base_url=BASE, mcps=('fake', 'fake2'), http_get=issuer.get, owners=(OWNER,),
                  userinfo_url=ISSUER + '/api/oidc/userinfo')
    values.update(overrides)
    return oidc.Verifier(**values)


class VerifierTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.issuer = Issuer()

    async def reason(self, v, token, mcp='fake'):
        with self.assertRaises(oidc.OidcError) as caught:
            await v.verify(token, mcp)
        return caught.exception.reason, caught.exception.status

    async def test_a_good_token_gives_a_read_only_principal_for_that_mcp(self):
        v = verifier(self.issuer)
        principal = await v.verify(self.issuer.token(), 'fake')
        self.assertTrue(principal.allows('fake') and not principal.allows('fake2'))
        self.assertTrue(principal.readonly)
        self.assertEqual(principal.client, CLIENT)
        self.assertRegex(principal.id, r'^oauth_[0-9a-f]{16}$')
        self.assertEqual(principal.id, (await v.verify(self.issuer.token(), 'fake')).id)

    async def test_write_scope_and_all_scope(self):
        v = verifier(self.issuer)
        write = await v.verify(self.issuer.token(scope='mcp:fake mcp:write'), 'fake')
        self.assertFalse(write.readonly)
        everything = await v.verify(self.issuer.token(scope='mcp:* openid'), 'fake')
        self.assertTrue(everything.allows('fake') and everything.allows('fake2'))

    async def test_scope_may_be_the_scp_list(self):
        v = verifier(self.issuer)
        now = int(time.time())
        token = self.issuer.sign({'iss': ISSUER, 'sub': OWNER, 'aud': f'{BASE}/mcp/fake', 'exp': now + 60, 'scp': ['mcp:fake']})
        self.assertTrue((await v.verify(token, 'fake')).allows('fake'))

    async def test_wrong_issuer(self):
        self.assertEqual(await self.reason(verifier(self.issuer), self.issuer.token(iss='https://evil.test')), ('bad_issuer', 401))

    async def test_wrong_or_missing_audience(self):
        v = verifier(self.issuer)
        self.assertEqual(await self.reason(v, self.issuer.token(mcp='fake2', scope='mcp:fake mcp:fake2'), 'fake'), ('bad_audience', 401))
        self.assertEqual(await self.reason(v, self.issuer.token(aud=BASE), 'fake'), ('bad_audience', 401))
        self.assertEqual(await self.reason(v, self.issuer.token(aud=[CLIENT]), 'fake'), ('bad_audience', 401))
        self.assertEqual(await self.reason(v, self.issuer.token(aud=None), 'fake'), ('bad_audience', 401))
        self.assertEqual(await self.reason(v, self.issuer.token(aud=f'{BASE}/mcp/fake/'), 'fake'), ('bad_audience', 401))
        both = await v.verify(self.issuer.token(aud=[f'{BASE}/mcp/fake', f'{BASE}/mcp/fake2'], scope='mcp:fake'), 'fake')
        self.assertTrue(both.allows('fake'))

    async def test_expired_and_not_yet_valid(self):
        v = verifier(self.issuer)
        now = int(time.time())
        self.assertEqual(await self.reason(v, self.issuer.token(exp=now - 120)), ('expired', 401))
        self.assertEqual(await self.reason(v, self.issuer.token(exp=None)), ('expired', 401))
        self.assertEqual(await self.reason(v, self.issuer.token(exp='soon')), ('expired', 401))
        self.assertEqual(await self.reason(v, self.issuer.token(nbf=now + 600)), ('not_yet_valid', 401))
        await v.verify(self.issuer.token(exp=now - 10), 'fake')                      # inside the clock skew

    async def test_scope_mismatch_is_a_403(self):
        v = verifier(self.issuer)
        self.assertEqual(await self.reason(v, self.issuer.token(scope='openid profile')), ('insufficient_scope', 403))
        self.assertEqual(await self.reason(v, self.issuer.token(scope='mcp:fake2')), ('insufficient_scope', 403))
        self.assertEqual(await self.reason(v, self.issuer.token(scope='mcp:write')), ('insufficient_scope', 403))

    async def test_algorithms_and_signatures(self):
        v = verifier(self.issuer)
        good = self.issuer.token()
        head, body, sig = good.split('.')
        self.assertEqual((await self.reason(v, f'{b64json({"alg": "none", "kid": "rsa-1"})}.{body}.'))[0], 'bad_alg')
        self.assertEqual(await self.reason(v, f'{b64json({"alg": "none", "kid": "rsa-1"})}.{body}.{sig}'), ('bad_alg', 401))
        self.assertEqual(await self.reason(v, f'{b64json({"alg": "HS256", "kid": "rsa-1"})}.{body}.{sig}'), ('bad_alg', 401))
        self.assertEqual(await self.reason(v, f'{b64json({"alg": "RS256"})}.{body}.{sig}'), ('bad_alg', 401))
        tampered = b64json({**json.loads(base64.urlsafe_b64decode(body + '==')), 'sub': 'someone-else'})
        self.assertEqual(await self.reason(v, f'{head}.{tampered}.{sig}'), ('bad_signature', 401))
        stranger = rsa.generate_private_key(65537, 2048)
        forged = self.issuer.sign(json.loads(base64.urlsafe_b64decode(body + '==')), kid='rsa-1', key=stranger, alg='RS256')
        self.assertEqual(await self.reason(v, forged), ('bad_signature', 401))
        self.assertEqual(await self.reason(v, 'a.b'), ('malformed', 401))
        self.assertEqual(await self.reason(v, 'not-a-token'), ('malformed', 401))
        self.assertEqual(await self.reason(v, 'a.b.c'), ('malformed', 401))

    async def test_a_key_of_the_wrong_type_cannot_verify_the_other_algorithm(self):
        self.issuer.add_ec('ec-1')
        v = verifier(self.issuer)
        now = int(time.time())
        claims = {'iss': ISSUER, 'sub': OWNER, 'aud': [f'{BASE}/mcp/fake'], 'exp': now + 60, 'scope': 'mcp:fake'}
        self.assertTrue((await v.verify(self.issuer.sign(claims, kid='ec-1'), 'fake')).allows('fake'))
        confused = self.issuer.sign(claims, kid='ec-1', alg='RS256', key=self.issuer.keys['rsa-1'][0])
        self.assertEqual((await self.reason(v, confused))[0], 'unknown_key')

    async def test_a_small_rsa_key_is_not_accepted(self):
        small = rsa.generate_private_key(65537, 1024)
        self.issuer.keys['small'] = (small, 'RS256')
        v = verifier(self.issuer)
        token = self.issuer.sign({'iss': ISSUER, 'sub': OWNER, 'aud': [f'{BASE}/mcp/fake'], 'exp': int(time.time()) + 60,
                                  'scope': 'mcp:fake'}, kid='small')
        self.assertEqual((await self.reason(v, token))[0], 'unknown_key')

    async def test_key_rotation_is_picked_up_and_old_keys_stop_working(self):
        v = verifier(self.issuer, jwks_min_refresh=0.0)
        await v.verify(self.issuer.token(), 'fake')
        self.issuer.add_rsa('rsa-2')
        new = self.issuer.sign({'iss': ISSUER, 'sub': OWNER, 'aud': [f'{BASE}/mcp/fake'], 'exp': int(time.time()) + 60,
                                'scope': 'mcp:fake'}, kid='rsa-2')
        await v.verify(new, 'fake')                                      # unknown kid: one refresh, then accepted
        old = self.issuer.token()
        self.issuer.drop('rsa-1')
        v._fetched = 0                                                    # the cache is stale: the next check refetches
        self.assertEqual((await self.reason(v, old))[0], 'unknown_key')
        await v.verify(new, 'fake')

    async def test_unknown_key_ids_do_not_hammer_the_issuer(self):
        v = verifier(self.issuer)
        await v.verify(self.issuer.token(), 'fake')
        before = self.issuer.fetches
        _, body, _ = self.issuer.token().split('.')
        for index in range(20):
            header = b64json({'alg': 'RS256', 'kid': f'nope-{index}', 'typ': 'at+jwt'})
            self.assertEqual((await self.reason(v, f'{header}.{body}.{b64(b"x" * 256)}'))[0], 'unknown_key')
        self.assertEqual(self.issuer.fetches, before)                    # inside the minimum refresh interval: no new fetch

    async def test_the_issuer_being_down(self):
        v = verifier(self.issuer)
        self.issuer.down = True
        self.assertEqual(await self.reason(v, self.issuer.token()), ('issuer_unavailable', 503))
        self.issuer.down = False
        await v.verify(self.issuer.token(), 'fake')
        self.issuer.down = True
        v._fetched = time.time() - 700                                    # the cache has expired and the issuer is still down
        v._attempted = 0
        await v.verify(self.issuer.token(), 'fake')                      # known keys keep working for a while
        v._fetched = time.time() - 7 * 3600                              # ... but not for ever
        v._attempted = 0
        self.assertEqual(await self.reason(v, self.issuer.token()), ('issuer_unavailable', 503))

    async def test_client_allow_list(self):
        v = verifier(self.issuer, client_ids=(CLIENT,))
        await v.verify(self.issuer.token(), 'fake')
        self.assertEqual(await self.reason(v, self.issuer.token(client_id='other-client')), ('client_not_allowed', 403))

    async def test_owner_check_by_subject_username_and_group(self):
        v = verifier(self.issuer, owners=(), groups=('mcp-owners',))
        await v.verify(self.issuer.token(), 'fake')                      # group from userinfo
        self.issuer.userinfo = {'sub': OWNER, 'preferred_username': 'person-one', 'groups': ['other']}
        self.assertEqual((await self.reason(v, self.issuer.token(jti='x2'))), ('not_owner', 403))
        v2 = verifier(self.issuer, owners=('person-one',))
        await v2.verify(self.issuer.token(), 'fake')                     # username from userinfo
        self.issuer.userinfo = {'sub': 'someone-else', 'preferred_username': 'person-one'}
        self.assertEqual((await self.reason(v2, self.issuer.token(jti='x3')))[0], 'not_owner')   # userinfo is for another subject
        v3 = verifier(self.issuer, owners=(OWNER,))
        calls = self.issuer.userinfo_calls
        await v3.verify(self.issuer.token(), 'fake')                     # the subject itself: no userinfo call
        self.assertEqual(self.issuer.userinfo_calls, calls)
        self.assertEqual((await self.reason(v3, self.issuer.token(sub='intruder')))[0], 'not_owner')

    async def test_deny_callback(self):
        v = verifier(self.issuer, deny=lambda subject, client, jti: client == CLIENT)
        self.assertEqual(await self.reason(v, self.issuer.token()), ('revoked', 401))

    async def test_metadata_documents(self):
        v = verifier(self.issuer)
        doc = v.protected_resource('fake')
        self.assertEqual(doc['resource'], f'{BASE}/mcp/fake')
        self.assertEqual(doc['authorization_servers'], [ISSUER])
        self.assertEqual(doc['scopes_supported'], ['mcp:fake', 'openid', 'profile'])
        self.assertEqual(verifier(self.issuer, request_write=True, groups=('g',)).scope_for('fake'),
                         'mcp:fake mcp:write openid profile groups')
        self.assertEqual(v.metadata_url('fake'), f'{BASE}/.well-known/oauth-protected-resource/mcp/fake')


class OAuthGatewayCase(GatewayCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.issuer = Issuer()

    async def start(self, **overrides):
        values = dict(oidc_issuer=ISSUER, oidc_base_url=BASE, oidc_owners=(OWNER,))
        values.update(overrides)
        client = await super().start(**values)
        if self.gateway.verifier is not None:
            self.gateway.verifier.http_get = self.issuer.get
        if self.gateway.facade is not None:
            self.gateway.facade.http_get = self.issuer.get
            self.gateway.post_form = self.issuer.post
        return client

    def audit_text(self):
        return (Path(self.state) / 'audit.jsonl').read_text()


class OAuthEndToEndTests(OAuthGatewayCase):
    async def test_challenge_points_at_the_protected_resource_metadata(self):
        await self.start()
        response = await self.client.post('/mcp/fake', data='{}', headers={'Content-Type': 'application/json'})
        self.assertEqual(response.status, 401)
        challenge = response.headers['WWW-Authenticate']
        self.assertTrue(challenge.startswith('Bearer '))
        self.assertIn(f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp/fake"', challenge)
        self.assertIn('scope="mcp:fake openid profile"', challenge)
        self.assertNotIn('error=', challenge)

    async def test_protected_resource_metadata_endpoint(self):
        await self.start()
        response = await self.client.get('/.well-known/oauth-protected-resource/mcp/fake')
        self.assertEqual(response.status, 200)
        doc = await response.json()
        self.assertEqual(doc['resource'], f'{BASE}/mcp/fake')
        self.assertEqual(doc['authorization_servers'], [ISSUER])
        self.assertEqual(doc['bearer_methods_supported'], ['header'])
        for path in ('/.well-known/oauth-protected-resource/mcp/nope', '/.well-known/oauth-protected-resource/mcp/fake?x=1'):
            self.assertEqual((await self.client.get(path)).status, 404)

    async def test_metadata_is_absent_when_oauth_is_off(self):
        await self.start(oidc_issuer='', oidc_base_url='', oidc_owners=())
        self.assertEqual((await self.client.get('/.well-known/oauth-protected-resource/mcp/fake')).status, 404)
        response = await self.client.post('/mcp/fake', data='{}', headers={'Content-Type': 'application/json'})
        self.assertEqual(response.headers['WWW-Authenticate'], 'Bearer realm="mcp-gateway"')

    async def test_an_oauth_token_opens_a_session_and_calls_a_read_tool(self):
        await self.start()
        token = self.issuer.token()
        sid = await self.open(token)
        listing = await (await self.post('fake', token, rpc('tools/list', 3), sid)).json()
        names = {tool['name'] for tool in listing['result']['tools']}
        self.assertIn('list_things', names)
        self.assertNotIn('send_note', names)                              # read-only unless the token carries mcp:write
        answer = await (await self.tool(token, sid, 'list_things')).json()
        self.assertNotIn('error', answer)

    async def test_without_the_write_scope_a_write_tool_is_refused(self):
        await self.start()
        token = self.issuer.token()
        sid = await self.open(token)
        response = await self.tool(token, sid, 'send_note', text='x')
        self.assertEqual((await response.json())['error']['code'], gw.E_FORBIDDEN)

    async def test_with_the_write_scope_a_write_tool_runs(self):
        await self.start()
        token = self.issuer.token(scope='mcp:fake mcp:write')
        sid = await self.open(token)
        answer = await (await self.tool(token, sid, 'send_note', text='x')).json()
        self.assertNotIn('error', answer)

    async def test_a_token_for_one_mcp_is_refused_on_another(self):
        await self.start()
        token = self.issuer.token(mcp='fake')
        response = await self.post('fake2', token, rpc('initialize', 1))
        self.assertEqual(response.status, 401)
        self.assertIn('error="invalid_token"', response.headers['WWW-Authenticate'])
        self.assertIn('/.well-known/oauth-protected-resource/mcp/fake2', response.headers['WWW-Authenticate'])

    async def test_scope_failure_is_403_with_insufficient_scope(self):
        await self.start()
        response = await self.post('fake', self.issuer.token(scope='openid'), rpc('initialize', 1))
        self.assertEqual(response.status, 403)
        self.assertIn('error="insufficient_scope"', response.headers['WWW-Authenticate'])

    async def test_not_the_owner_is_403_without_a_challenge_loop(self):
        await self.start()
        response = await self.post('fake', self.issuer.token(sub='intruder'), rpc('initialize', 1))
        self.assertEqual(response.status, 403)
        self.assertNotIn('WWW-Authenticate', response.headers)

    async def test_expired_token_is_401_invalid_token(self):
        await self.start()
        response = await self.post('fake', self.issuer.token(exp=int(time.time()) - 3600), rpc('initialize', 1))
        self.assertEqual(response.status, 401)
        self.assertIn('error="invalid_token"', response.headers['WWW-Authenticate'])

    async def test_api_keys_still_work_beside_oauth(self):
        await self.start()
        _, key = self.new_key()
        sid = await self.open(key)
        answer = await (await self.tool(key, sid, 'send_note', text='x')).json()
        self.assertNotIn('error', answer)
        bad = await self.post('fake', 'mcpgw_0000000000000000.' + 'A' * 43, rpc('initialize', 1))
        self.assertEqual(bad.status, 401)

    async def test_an_oauth_token_is_never_accepted_in_the_url(self):
        await self.start()
        token = self.issuer.token()
        response = await self.client.post(f'/mcp/fake/{token}', data=json.dumps(rpc('initialize', 1)),
                                          headers={'Content-Type': 'application/json', **{'Accept': 'application/json'}})
        self.assertEqual(response.status, 401)

    async def test_an_oauth_session_cannot_be_used_by_another_principal(self):
        await self.start()
        sid = await self.open(self.issuer.token())
        other = self.issuer.token(sub=OWNER, client_id='another-client')
        response = await self.post('fake', other, rpc('tools/list', 3), sid)
        self.assertEqual(response.status, 404)

    async def test_oauth_tokens_are_rate_limited_per_principal(self):
        await self.start(key_rate_per_min=60, key_burst=3)
        token = self.issuer.token()
        statuses = []
        for _ in range(8):
            statuses.append((await self.post('fake', token, rpc('ping', 9))).status)
        self.assertIn(429, statuses)

    async def test_repeated_bad_tokens_are_throttled(self):
        await self.start(fail_rate_per_min=60, fail_burst=3, global_fail_burst=1000)
        bad = self.issuer.token(iss='https://evil.test')
        statuses = [(await self.post('fake', bad, rpc('initialize', 1))).status for _ in range(8)]
        self.assertEqual(statuses[0], 401)
        self.assertEqual(statuses[-1], 429)

    async def test_audit_and_logs_carry_no_token(self):
        await self.start()
        token = self.issuer.token()
        sid = await self.open(token)
        await self.tool(token, sid, 'list_things')
        await self.post('fake', self.issuer.token(iss='https://evil.test'), rpc('initialize', 1))
        text = self.audit_text()
        for piece in (token, token.split('.')[1], token.split('.')[2], OWNER):
            self.assertNotIn(piece, text)
        records = [json.loads(line) for line in text.splitlines()]
        oauth = [r for r in records if r.get('auth') == 'oauth']
        self.assertTrue(oauth)
        self.assertTrue(all(r.get('key', '').startswith('oauth_') for r in oauth if r.get('key')))
        self.assertTrue(any(r.get('client') == CLIENT for r in oauth))
        self.assertTrue(any(r.get('reason') == 'oidc_bad_issuer' for r in oauth))

    async def test_issuer_down_means_503_not_a_pass(self):
        await self.start()
        self.issuer.down = True
        response = await self.post('fake', self.issuer.token(), rpc('initialize', 1))
        self.assertEqual(response.status, 503)


CHATGPT = 'https://chatgpt.com/connector_platform_oauth_redirect'
CLAUDE = 'https://claude.ai/api/mcp/auth_callback'


class FacadeTests(OAuthGatewayCase):
    async def start(self, **overrides):
        return await super().start(**{'oidc_facade': True, 'register_rate_per_min': 6000, 'register_burst': 1000, **overrides})

    async def register(self, body, **extra):
        headers = {'Content-Type': 'application/json', **extra}
        data = body if isinstance(body, (str, bytes)) else json.dumps(body)
        return await self.client.post('/oauth/register', data=data, headers=headers)

    async def test_metadata_points_at_the_relay_and_the_providers_keys(self):
        await self.start()
        response = await self.client.get('/.well-known/oauth-authorization-server')
        self.assertEqual(response.status, 200)
        doc = await response.json()
        self.assertEqual(doc['issuer'], BASE)
        self.assertEqual(doc['registration_endpoint'], BASE + '/oauth/register')
        self.assertEqual(doc['authorization_endpoint'], BASE + '/oauth/authorize')      # the relay, not the provider
        self.assertEqual(doc['token_endpoint'], BASE + '/oauth/token')
        self.assertEqual(doc['jwks_uri'], ISSUER + '/jwks.json')
        self.assertEqual(doc['revocation_endpoint'], ISSUER + '/api/oidc/revocation')
        self.assertEqual(doc['code_challenge_methods_supported'], ['S256'])
        self.assertEqual(doc['token_endpoint_auth_methods_supported'], ['none'])
        self.assertEqual(doc['grant_types_supported'], ['authorization_code', 'refresh_token'])
        self.assertEqual(doc['response_types_supported'], ['code'])
        self.assertEqual(doc['scopes_supported'], ['openid', 'profile', 'email', 'groups', 'offline_access'])
        self.assertNotIn('authorization_response_iss_parameter_supported', doc)      # the provider's responses carry its own iss
        self.assertNotIn('introspection_endpoint', doc)
        self.assertNotIn('userinfo_endpoint', doc)

    async def test_openid_configuration_variant_has_the_oidc_fields(self):
        await self.start()
        doc = await (await self.client.get('/.well-known/openid-configuration')).json()
        self.assertEqual(doc['issuer'], BASE)
        self.assertEqual(doc['registration_endpoint'], BASE + '/oauth/register')
        self.assertEqual(doc['userinfo_endpoint'], ISSUER + '/api/oidc/userinfo')
        self.assertEqual(doc['id_token_signing_alg_values_supported'], ['RS256'])

    async def test_protected_resource_metadata_names_the_gateway_as_the_authorization_server(self):
        await self.start()
        prm = await (await self.client.get('/.well-known/oauth-protected-resource/mcp/fake')).json()
        self.assertEqual(prm['authorization_servers'], [BASE])
        self.assertEqual(prm['resource'], f'{BASE}/mcp/fake')
        challenge = (await self.client.post('/mcp/fake', data='{}', headers={'Content-Type': 'application/json'})).headers['WWW-Authenticate']
        self.assertIn(f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp/fake"', challenge)     # unchanged

    async def test_without_the_facade_nothing_is_served_and_the_provider_stays_named(self):
        await self.start(oidc_facade=False)
        for path in ('/.well-known/oauth-authorization-server', '/.well-known/openid-configuration'):
            self.assertEqual((await self.client.get(path)).status, 404)
        self.assertEqual((await self.register({'redirect_uris': [CHATGPT]})).status, 404)
        prm = await (await self.client.get('/.well-known/oauth-protected-resource/mcp/fake')).json()
        self.assertEqual(prm['authorization_servers'], [ISSUER])

    async def test_the_facade_needs_oauth(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            base = base_config(tmp)
            with self.assertRaises(ValueError):
                gw.Gateway(gw.Config(**base, oidc_facade=True))
            with self.assertRaises(ValueError):
                gw.Gateway(gw.Config(**base, oidc_issuer=ISSUER, oidc_base_url=BASE, oidc_owners=('x',), oidc_facade=True,
                                     oidc_redirects='http://x.test/cb=c'))

    async def test_metadata_is_cached_stale_tolerant_and_fails_closed(self):
        await self.start()
        await self.client.get('/.well-known/oauth-authorization-server')
        await self.client.get('/.well-known/openid-configuration')
        self.assertEqual(self.issuer.meta_fetches, 1)
        self.issuer.down = True
        self.gateway.facade._fetched = time.time() - 700                             # expired, provider down: the old copy is served
        self.gateway.facade._attempted = 0
        self.assertEqual((await self.client.get('/.well-known/oauth-authorization-server')).status, 200)
        self.gateway.facade._fetched = time.time() - 7 * 3600
        self.gateway.facade._attempted = 0
        response = await self.client.get('/.well-known/oauth-authorization-server')
        self.assertEqual(response.status, 503)
        self.assertEqual((await response.json())['error'], 'temporarily_unavailable')

    async def test_metadata_of_a_different_issuer_or_with_plain_http_endpoints_is_refused(self):
        await self.start()
        self.issuer.meta = {**self.issuer.meta, 'issuer': 'https://evil.test'}
        self.assertEqual((await self.client.get('/.well-known/oauth-authorization-server')).status, 503)
        self.issuer.meta = {**self.issuer.meta, 'issuer': ISSUER, 'token_endpoint': 'http://auth.issuer.test/token'}
        self.gateway.facade._attempted = 0
        self.assertEqual((await self.client.get('/.well-known/oauth-authorization-server')).status, 503)

    async def test_registration_returns_the_preregistered_clients(self):
        await self.start()
        chatgpt = await self.register({'client_name': 'ChatGPT', 'redirect_uris': [CHATGPT], 'grant_types': ['authorization_code', 'refresh_token'],
                                       'response_types': ['code'], 'token_endpoint_auth_method': 'none', 'scope': 'x y', 'extra': 1})
        self.assertEqual(chatgpt.status, 201)
        doc = await chatgpt.json()
        self.assertEqual(doc, {'client_id': 'mcp-chatgpt', 'redirect_uris': [CHATGPT], 'token_endpoint_auth_method': 'none',
                               'grant_types': ['authorization_code', 'refresh_token'], 'response_types': ['code'], 'client_name': 'ChatGPT'})
        self.assertEqual(chatgpt.headers['Cache-Control'], 'no-store')
        claude = await (await self.register({'redirect_uris': [CLAUDE]})).json()
        self.assertEqual((claude['client_id'], claude['redirect_uris']), ('mcp-claude', [CLAUDE]))
        self.assertEqual(claude['grant_types'], ['authorization_code', 'refresh_token'])
        self.assertNotIn('client_secret', json.dumps(doc) + json.dumps(claude))
        self.assertNotIn('registration_access_token', doc)

    async def test_other_redirect_uris_are_refused(self):
        await self.start()
        bad = ['https://evil.test/cb', CHATGPT + '/', CHATGPT + '?x=1', CHATGPT + '#f', CHATGPT.replace('https', 'http'),
               CHATGPT.upper(), 'https://chatgpt.com:443@evil.test/connector_platform_oauth_redirect',
               'https://chatgpt.com/connector/oauth/', 'https://chatgpt.com/connector/oauth/a/b', 'https://chatgpt.com/connector/oauth/a?x=1',
               'https://chatgpt.com/connector/oauth/a%2Fb', 'https://chatgpt.com/connector/oauth/' + 'a' * 129, 'https://chatgpt.com.evil.test/connector/oauth/abc',
               'https://evil.test/connector/oauth/abc', 'http://chatgpt.com/connector/oauth/abc', 'https://chatgpt.com/connector/oauth/abc\n',
               'https://claude.ai/api/mcp/auth_callback/', 'https://claude.ai.evil.test/api/mcp/auth_callback',
               'http://localhost:8080/callback', ' ' + CHATGPT, '']
        for uri in bad:
            response = await self.register({'redirect_uris': [uri]})
            self.assertEqual(response.status, 400, uri)
            self.assertEqual((await response.json())['error'], 'invalid_redirect_uri', uri)
        for body in ({}, {'redirect_uris': []}, {'redirect_uris': 'x'}, {'redirect_uris': [1]}, {'redirect_uris': [[CHATGPT]]},
                     {'redirect_uris': [CHATGPT, 'https://evil.test/cb']}, {'redirect_uris': [CHATGPT, CLAUDE]},
                     {'redirect_uris': [CHATGPT] * 9}):
            response = await self.register(body)
            self.assertEqual((response.status, (await response.json())['error']), (400, 'invalid_redirect_uri'), body)

    async def test_every_chatgpt_and_claude_callback_is_registered_to_its_client(self):
        await self.start()
        for uri, client in [(CHATGPT, 'mcp-chatgpt'), ('https://chatgpt.com/connector/oauth/Ab_9-xYz', 'mcp-chatgpt'),
                            ('https://chatgpt.com/connector_platform/oauth/callback', 'mcp-chatgpt'),
                            ('https://chatgpt.com/aip/oauth/callback', 'mcp-chatgpt'), (CLAUDE, 'mcp-claude'),
                            ('https://claude.com/api/mcp/auth_callback', 'mcp-claude')]:
            response = await self.register({'redirect_uris': [uri]})
            self.assertEqual(response.status, 201, uri)
            doc = await response.json()
            self.assertEqual((doc['client_id'], doc['redirect_uris']), (client, [uri]))
        mixed = await self.register({'redirect_uris': ['https://chatgpt.com/connector/oauth/abc', CLAUDE]})
        self.assertEqual(mixed.status, 400)

    async def test_extra_redirects_come_from_the_environment(self):
        extra = 'https://example.test/mcp/callback'
        await self.start(oidc_redirects=f'{extra}=custom-cli')
        doc = await (await self.register({'redirect_uris': [extra]})).json()
        self.assertEqual(doc['client_id'], 'custom-cli')
        self.assertEqual((await self.register({'redirect_uris': [CHATGPT]})).status, 201)             # the defaults stay
        self.assertEqual((await self.register({'redirect_uris': [CHATGPT, extra]})).status, 400)     # but clients are never mixed

    async def test_registration_always_answers_with_the_public_client_whatever_is_asked(self):
        await self.start()
        for body in ({'token_endpoint_auth_method': 'client_secret_basic'}, {'token_endpoint_auth_method': 'client_secret_post'},
                     {'grant_types': ['client_credentials']}, {'grant_types': []}, {'response_types': ['token']}, {'scope': 'a b', 'x': {'y': 1}}, {}):
            response = await self.register({'redirect_uris': [CHATGPT], **body})
            doc = await response.json()
            self.assertEqual(response.status, 201, body)
            self.assertEqual((doc['token_endpoint_auth_method'], doc['grant_types'], doc['response_types']),
                             ('none', ['authorization_code', 'refresh_token'], ['code']), body)
            self.assertNotIn('client_secret', doc)
        many = ['https://chatgpt.com/connector/oauth/a%d' % i for i in range(5)] + [CHATGPT, 'https://chatgpt.com/aip/oauth/callback']
        self.assertEqual((await self.register({'redirect_uris': many})).status, 201)       # ChatGPT may send several at once
        self.assertEqual((await self.register({'redirect_uris': many * 2})).status, 400)

    async def test_malformed_requests(self):
        await self.start()
        self.assertEqual((await self.register('{not json')).status, 400)
        self.assertEqual((await self.register('[]')).status, 400)
        self.assertEqual((await self.register('null')).status, 400)
        self.assertEqual((await self.register(b'\xff\xfe')).status, 400)
        self.assertEqual((await self.client.post('/oauth/register', data='x=1', headers={'Content-Type': 'text/plain'})).status, 400)
        self.assertEqual((await self.client.post('/oauth/register?x=1', data=json.dumps({'redirect_uris': [CHATGPT]}),
                                                 headers={'Content-Type': 'application/json'})).status, 400)
        big = await self.register(json.dumps({'redirect_uris': [CHATGPT], 'pad': 'x' * 10000}))
        self.assertEqual(big.status, 413)
        self.assertEqual((await self.client.get('/oauth/register')).status, 405)


        async def pieces(total):                                      # a chunked body with no Content-Length
            for _ in range(total // 1000):
                yield b'x' * 1000
        self.assertEqual((await self.client.post('/oauth/register', data=pieces(20000), headers={'Content-Type': 'application/json'})).status, 413)

        async def small():
            body = json.dumps({'redirect_uris': [CHATGPT]}).encode()
            yield body[:10]
            yield body[10:]
        self.assertEqual((await self.client.post('/oauth/register', data=small(), headers={'Content-Type': 'application/json'})).status, 201)

    async def test_registration_is_rate_limited_and_stores_nothing(self):
        await self.start(register_rate_per_min=60, register_burst=3)
        before = {p.name for p in Path(self.secrets).glob('*')} if Path(self.secrets).exists() else set()
        statuses = [(await self.register({'redirect_uris': [CHATGPT]})).status for _ in range(8)]
        self.assertEqual(statuses[:3], [201, 201, 201])
        self.assertIn(429, statuses)
        after = {p.name for p in Path(self.secrets).glob('*')} if Path(self.secrets).exists() else set()
        self.assertEqual(before, after)                                                           # no client, secret or key written
        limited = await self.register({'redirect_uris': [CHATGPT]})
        self.assertEqual(limited.status, 429)
        self.assertIn('Retry-After', limited.headers)

    async def test_registration_is_audited_without_the_body(self):
        await self.start()
        await self.register({'client_name': 'SECRET-NAME-123', 'redirect_uris': [CHATGPT]})
        await self.register({'redirect_uris': ['https://evil.test/cb']})
        text = self.audit_text()
        self.assertNotIn('SECRET-NAME-123', text)
        records = [json.loads(line) for line in text.splitlines()]
        reg = [r for r in records if r.get('rpc') == 'register']
        self.assertEqual([r['status'] for r in reg], [201, 400])
        self.assertEqual(reg[0]['client'], 'mcp-chatgpt')
        self.assertEqual(reg[1]['reason'], 'register_invalid_redirect_uri')

    async def test_oauth_and_api_keys_work_as_before_with_the_facade_on(self):
        await self.start()
        sid = await self.open(self.issuer.token())
        self.assertTrue((await self.tool(self.issuer.token(), sid, 'list_things')).status == 200)
        _, key = self.new_key()
        await self.open(key)


CONNECTION = 'https://chatgpt.com/connector/oauth/abc_123-XYZ'
RESOURCE = f'{BASE}/mcp/fake'
CHALLENGE = 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM'


class RelayTests(OAuthGatewayCase):
    async def start(self, **overrides):
        return await super().start(**{'oidc_facade': True, 'register_rate_per_min': 6000, 'register_burst': 1000,
                                      'relay_rate_per_min': 6000, 'relay_burst': 1000, **overrides})

    def params(self, **over):
        params = {'response_type': 'code', 'client_id': 'mcp-chatgpt', 'redirect_uri': CONNECTION, 'state': 'orig-state-1',
                  'code_challenge': CHALLENGE, 'code_challenge_method': 'S256', 'resource': RESOURCE, 'scope': 'mcp:fake openid profile'}
        params.update(over)
        return {k: v for k, v in params.items() if v is not None}

    async def authorize(self, **over):
        return await self.client.get('/oauth/authorize', params=self.params(**over), allow_redirects=False)

    @staticmethod
    def query(response):
        return {k: v[0] for k, v in parse_qs(urlsplit(response.headers['Location']).query).items()}

    async def run_flow(self, redirect_uri=CONNECTION, client='mcp-chatgpt'):
        response = await self.authorize(redirect_uri=redirect_uri, client_id=client)
        self.assertEqual(response.status, 302)
        location = urlsplit(response.headers['Location'])
        self.assertEqual(f'{location.scheme}://{location.netloc}{location.path}', ISSUER + '/api/oidc/authorization')
        return self.query(response)

    async def test_authorize_sends_the_browser_to_the_provider_with_the_relay_callback_and_a_sealed_state(self):
        await self.start()
        response = await self.authorize()
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        sent = self.query(response)
        self.assertEqual(sent['redirect_uri'], BASE + '/oauth/callback')
        self.assertEqual({k: sent[k] for k in ('response_type', 'client_id', 'code_challenge', 'code_challenge_method', 'resource', 'scope')},
                         {'response_type': 'code', 'client_id': 'mcp-chatgpt', 'code_challenge': CHALLENGE,
                          'code_challenge_method': 'S256', 'resource': RESOURCE, 'scope': 'mcp:fake openid profile'})
        self.assertNotIn('orig-state-1', sent['state'])                             # sealed, not passed through
        self.assertNotIn(CONNECTION, response.headers['Location'])
        self.assertEqual(sent['state'].count('.'), 1)

    async def test_full_round_trip_returns_the_code_and_the_original_state_without_iss(self):
        await self.start()
        sent = await self.run_flow()
        back = await self.client.get('/oauth/callback', params={'code': 'CODE-1', 'state': sent['state'], 'iss': ISSUER, 'scope': 'x'},
                                     allow_redirects=False)
        self.assertEqual(back.status, 302)
        location = urlsplit(back.headers['Location'])
        self.assertEqual(f'{location.scheme}://{location.netloc}{location.path}', CONNECTION)
        self.assertEqual(self.query(back), {'code': 'CODE-1', 'state': 'orig-state-1'})        # no iss, no scope
        self.assertEqual(back.headers['Referrer-Policy'], 'no-referrer')

    async def test_every_registered_callback_works_and_goes_back_to_where_it_came_from(self):
        await self.start()
        for uri, client in [(CHATGPT, 'mcp-chatgpt'), (CLAUDE, 'mcp-claude'), ('https://claude.com/api/mcp/auth_callback', 'mcp-claude')]:
            sent = await self.run_flow(uri, client)
            back = await self.client.get('/oauth/callback', params={'code': 'C', 'state': sent['state']}, allow_redirects=False)
            self.assertTrue(back.headers['Location'].startswith(uri + '?'), uri)

    async def test_provider_errors_pass_through_to_the_original_callback(self):
        await self.start()
        sent = await self.run_flow()
        back = await self.client.get('/oauth/callback', params={'error': 'access_denied', 'error_description': 'no', 'state': sent['state'],
                                                                'iss': ISSUER}, allow_redirects=False)
        self.assertEqual(self.query(back), {'error': 'access_denied', 'error_description': 'no', 'state': 'orig-state-1'})

    async def test_an_unknown_callback_is_never_redirected_to(self):
        await self.start()
        for uri in ('https://evil.test/cb', CHATGPT + '/', 'http://chatgpt.com/connector/oauth/abc', 'https://chatgpt.com/connector/oauth/a/b',
                    'https://chatgpt.com.evil.test/connector/oauth/abc', '', 'javascript:alert(1)', CLAUDE):
            response = await self.authorize(redirect_uri=uri)                         # CLAUDE with the chatgpt client id: mismatch
            self.assertEqual(response.status, 400, uri)
            self.assertNotIn('Location', response.headers)
            self.assertIn(b'refused', await response.read())
        self.assertEqual((await self.authorize(redirect_uri=None)).status, 400)
        self.assertEqual((await self.authorize(client_id='someone-else')).status, 400)
        self.assertEqual((await self.authorize(client_id=None)).status, 400)
        twice = await self.client.get('/oauth/authorize?' + urlencode(self.params()) + '&redirect_uri=https://evil.test/cb', allow_redirects=False)
        self.assertEqual(twice.status, 400)                                          # a repeated parameter is ambiguous

    async def test_other_request_errors_go_back_to_the_valid_callback_with_the_state(self):
        await self.start()
        for over in ({'code_challenge_method': 'plain'}, {'code_challenge_method': None}, {'code_challenge': None}, {'code_challenge': 'short'},
                     {'resource': 'https://evil.test/mcp/fake'}, {'resource': None}, {'resource': BASE + '/mcp/nonexistent'},
                     {'response_type': 'token'}):
            response = await self.authorize(**over)
            self.assertEqual(response.status, 302, over)
            location = response.headers['Location']
            self.assertTrue(location.startswith(CONNECTION + '?'), over)
            query = self.query(response)
            self.assertIn(query['error'], ('invalid_request', 'invalid_target', 'unsupported_response_type'))
            self.assertEqual(query['state'], 'orig-state-1')

    async def test_tampered_foreign_and_expired_states_are_refused(self):
        await self.start()
        sent = await self.run_flow()
        state = sent['state']
        payload, mac = state.split('.')
        forged = relay.b64(json.dumps({'r': 'https://evil.test/cb', 's': 'x', 'c': 'mcp-chatgpt', 'e': int(time.time()) + 600}).encode())
        other = relay.Relay(facade=self.gateway.facade, key=b'k' * 32, resources=[RESOURCE]).seal(CONNECTION, 's', 'mcp-chatgpt')
        for bad in (payload + '.' + mac[:-2] + 'AA', payload + 'A.' + mac, forged + '.' + mac, '.', 'x', '', payload, state + '.x', other,
                    'A' * 5000):
            response = await self.client.get('/oauth/callback', params={'code': 'C', 'state': bad}, allow_redirects=False)
            self.assertEqual(response.status, 400, bad[:30])
            self.assertNotIn('Location', response.headers)
        self.assertEqual((await self.client.get('/oauth/callback', params={'code': 'C'}, allow_redirects=False)).status, 400)
        self.assertEqual((await self.client.get('/oauth/callback', params={'state': state}, allow_redirects=False)).status, 400)   # no code
        real = self.gateway.relay.clock
        self.gateway.relay.clock = lambda: time.time() + 601
        expired = await self.client.get('/oauth/callback', params={'code': 'C', 'state': state}, allow_redirects=False)
        self.gateway.relay.clock = real
        self.assertEqual(expired.status, 400)
        self.assertEqual((await self.client.get('/oauth/callback', params={'code': 'C', 'state': state}, allow_redirects=False)).status, 302)

    async def test_a_state_for_a_callback_that_is_no_longer_allowed_is_refused(self):
        await self.start()
        sealed = self.gateway.relay.seal('https://chatgpt.com/connector/oauth/abc', 's', 'mcp-claude')       # wrong client for the url
        self.assertEqual((await self.client.get('/oauth/callback', params={'code': 'C', 'state': sealed}, allow_redirects=False)).status, 400)

    async def test_token_exchange_swaps_the_redirect_uri_and_passes_the_verifier(self):
        await self.start()
        response = await self.token({'grant_type': 'authorization_code', 'code': 'CODE-1', 'redirect_uri': CONNECTION,
                                     'code_verifier': 'v' * 50, 'client_id': 'mcp-chatgpt', 'resource': RESOURCE})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['access_token'], 'AT')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        url, form = self.issuer.posts[0]
        self.assertEqual(url, ISSUER + '/api/oidc/token')
        self.assertEqual(form, {'grant_type': 'authorization_code', 'client_id': 'mcp-chatgpt', 'code': 'CODE-1', 'code_verifier': 'v' * 50,
                                'redirect_uri': BASE + '/oauth/callback', 'resource': RESOURCE})

    async def token(self, form, **headers):
        return await self.client.post('/oauth/token', data=urlencode(form), headers={'Content-Type': 'application/x-www-form-urlencoded', **headers})

    async def test_refresh_passes_through(self):
        await self.start()
        response = await self.token({'grant_type': 'refresh_token', 'refresh_token': 'RT-0', 'client_id': 'mcp-claude', 'resource': RESOURCE,
                                     'client_secret': 'ignored', 'redirect_uri': 'https://evil.test/x'})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.issuer.posts[0][1], {'grant_type': 'refresh_token', 'client_id': 'mcp-claude', 'refresh_token': 'RT-0',
                                                   'resource': RESOURCE})

    async def test_the_providers_answer_and_status_are_returned_unchanged(self):
        await self.start()
        self.issuer.token_response = (400, b'{"error":"invalid_grant","error_description":"The authorization code is invalid."}')
        response = await self.token({'grant_type': 'authorization_code', 'code': 'bad', 'code_verifier': 'v' * 50, 'client_id': 'mcp-chatgpt'})
        self.assertEqual((response.status, await response.read()), (400, self.issuer.token_response[1]))

    async def test_token_requests_that_are_not_relayed(self):
        await self.start()
        good = {'grant_type': 'authorization_code', 'code': 'C', 'code_verifier': 'v' * 50, 'client_id': 'mcp-chatgpt'}
        for over, error in (({'client_id': 'other'}, 'invalid_client'), ({'client_id': None}, 'invalid_client'),
                            ({'grant_type': 'client_credentials'}, 'unsupported_grant_type'), ({'grant_type': 'password'}, 'unsupported_grant_type'),
                            ({'code_verifier': 'short'}, 'invalid_request'), ({'code_verifier': None}, 'invalid_request'), ({'code': None}, 'invalid_request'),
                            ({'resource': 'https://evil.test/mcp/fake'}, 'invalid_target'),
                            ({'redirect_uri': CLAUDE}, 'invalid_grant'), ({'redirect_uri': 'https://evil.test/cb'}, 'invalid_grant')):
            form = {**good, **over}
            response = await self.token({k: v for k, v in form.items() if v is not None})
            self.assertEqual((response.status, (await response.json())['error']), (400, error), over)
        self.assertEqual((await self.token({'grant_type': 'refresh_token', 'client_id': 'mcp-claude'})).status, 400)
        self.assertEqual((await self.client.post('/oauth/token', data='{}', headers={'Content-Type': 'application/json'})).status, 400)
        self.assertEqual((await self.client.get('/oauth/token')).status, 405)
        self.assertEqual((await self.client.post('/oauth/token', data='x=' + 'y' * 20000,
                                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})).status, 413)
        double = await self.client.post('/oauth/token', data=urlencode(good) + '&code=other',
                                        headers={'Content-Type': 'application/x-www-form-urlencoded'})
        self.assertEqual(double.status, 400)                                         # a repeated field is ambiguous
        self.assertEqual(self.issuer.posts, [])

    async def test_an_unreachable_or_non_json_provider_is_a_502_and_an_outage_a_503(self):
        await self.start()
        good = {'grant_type': 'refresh_token', 'refresh_token': 'R', 'client_id': 'mcp-claude'}
        self.issuer.token_response = (0, None)
        self.assertEqual((await self.token(good)).status, 502)
        self.issuer.down = True
        self.gateway.facade._upstream = None
        self.assertEqual((await self.token(good)).status, 503)
        self.assertEqual((await self.authorize()).status, 503)

    async def test_the_real_upstream_clients_read_chunked_bodies_whole_and_follow_no_redirects(self):
        from aiohttp import web as aioweb
        from aiohttp.test_utils import TestServer
        body = json.dumps({'access_token': 'x' * 30000, 'refresh_token': 'y' * 3000}).encode()

        async def chunked(request):
            response = aioweb.StreamResponse(headers={'Content-Type': 'application/json'})
            await response.prepare(request)
            for i in range(0, len(body), 5000):
                await response.write(body[i:i + 5000])
                await asyncio.sleep(0.01)
            return response

        async def big(request):
            return aioweb.Response(body=b'[' + b'1,' * 40000 + b'1]', content_type='application/json')

        async def page(request):
            return aioweb.Response(text='<html>', content_type='text/html')

        async def moved(request):
            raise aioweb.HTTPFound('/chunked')
        app = aioweb.Application()
        app.router.add_post('/chunked', chunked)
        app.router.add_get('/chunked', chunked)
        app.router.add_post('/big', big)
        app.router.add_post('/page', page)
        app.router.add_post('/moved', moved)
        server = TestServer(app)
        await server.start_server()
        try:
            await self.start()
            real_post, real_get = gw.Gateway.post_form, gw.Gateway.fetch_json
            status, raw = await real_post(self.gateway, str(server.make_url('/chunked')), {'a': 'b'})
            self.assertEqual((status, raw), (200, body))
            self.assertEqual(await real_post(self.gateway, str(server.make_url('/big')), {}), (0, None))           # over 64 KiB
            self.assertEqual(await real_post(self.gateway, str(server.make_url('/page')), {}), (0, None))          # not JSON
            self.assertEqual(await real_post(self.gateway, str(server.make_url('/moved')), {}), (0, None))                # a redirect is not followed
            status, doc = await real_get(self.gateway, str(server.make_url('/chunked')), {})
            self.assertEqual((status, doc['refresh_token']), (200, 'y' * 3000))
        finally:
            await server.close()

    async def test_relay_endpoints_are_rate_limited(self):
        await self.start(relay_rate_per_min=60, relay_burst=3)
        statuses = [(await self.authorize()).status for _ in range(8)]
        self.assertEqual(statuses[:3], [302, 302, 302])
        self.assertIn(429, statuses)
        self.assertEqual((await self.token({'grant_type': 'refresh_token', 'refresh_token': 'R', 'client_id': 'mcp-claude'})).status, 429)

    async def test_off_without_the_facade_and_the_key_is_private_and_stable(self):
        await self.start(oidc_facade=False)
        for path in ('/oauth/authorize', '/oauth/callback', '/oauth/token'):
            self.assertEqual((await self.client.get(path)).status, 404)
        await self.client.close()
        await self.start()
        path = os.path.join(self.secrets, relay.KEY_FILE)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        first = open(path).read()
        self.assertEqual(relay.load_or_create_key(self.secrets), bytes.fromhex(first))
        self.assertEqual(open(path).read(), first)
        os.chmod(path, 0o644)
        self.assertIsNone(relay.load_or_create_key(self.secrets))                     # a readable key is not trusted

    async def test_the_audit_log_has_no_codes_states_tokens_or_urls(self):
        await self.start()
        sent = await self.run_flow()
        await self.client.get('/oauth/callback', params={'code': 'SECRET-CODE-77', 'state': sent['state']}, allow_redirects=False)
        await self.token({'grant_type': 'authorization_code', 'code': 'SECRET-CODE-77', 'code_verifier': 'SECRET-VERIFIER' + 'v' * 40,
                          'client_id': 'mcp-chatgpt', 'redirect_uri': CONNECTION})
        await self.authorize(redirect_uri='https://evil.test/cb')
        text = self.audit_text()
        for secret in ('SECRET-CODE-77', 'SECRET-VERIFIER', sent['state'], CONNECTION, 'orig-state-1', CHALLENGE, '"AT"', 'RT'):
            self.assertNotIn(secret, text)
        records = [json.loads(line) for line in text.splitlines()]
        rpcs = [(r['rpc'], r['status']) for r in records if r.get('rpc') in ('authorize', 'callback', 'token')]
        self.assertEqual(rpcs, [('authorize', 302), ('callback', 302), ('token', 200), ('authorize', 400)])
        self.assertEqual([r.get('reason') for r in records if r.get('rpc') == 'authorize'][-1], 'authorize_redirect_uri')

    async def test_the_tokens_the_relay_returns_are_the_providers_and_validate_as_before(self):
        await self.start()
        sid = await self.open(self.issuer.token())                                    # a provider-issued JWT, as returned by /oauth/token
        self.assertTrue((await self.tool(self.issuer.token(), sid, 'list_things')).status == 200)


class OAuthRevocationTests(OAuthGatewayCase):
    def deny(self, **which):
        (kind, value), = which.items()
        oauthdeny.DenyAdmin(self.secrets).change({'client': 'clients', 'subject': 'subjects', 'jti': 'jtis'}[kind], value, True)

    async def test_deny_by_client_subject_and_jti(self):
        self.set_catalog(max_sessions=10)
        await self.start()
        kinds = {'client': ('clients', CLIENT), 'subject': ('subjects', OWNER), 'jti': ('jtis', 'jti-fixed')}
        for label, (kind, value) in kinds.items():
            oauthdeny.DenyAdmin(self.secrets).change(kind, value, True)
            denied = await self.post('fake', self.issuer.token(jti='jti-fixed'), rpc('initialize', 1))
            self.assertEqual(denied.status, 401, label)
            oauthdeny.DenyAdmin(self.secrets).change(kind, value, False)
            allowed = await self.post('fake', self.issuer.token(jti='jti-fixed'), rpc('initialize', 1))
            self.assertEqual(allowed.status, 200, label)

    async def test_a_denied_client_loses_its_open_sessions(self):
        await self.start()
        token = self.issuer.token()
        sid = await self.open(token)
        self.assertIn(sid, self.gateway.sessions)
        self.deny(client=CLIENT)
        self.assertTrue(await self.wait_for(lambda: sid not in self.gateway.sessions))

    async def test_oauth_sessions_still_expire_when_idle(self):
        await self.start(idle_timeout=0.2)
        token = self.issuer.token()
        sid = await self.open(token)
        self.assertIn(sid, self.gateway.sessions)
        self.assertTrue(await self.wait_for(lambda: sid not in self.gateway.sessions))

    async def test_oauth_sessions_end_at_max_age(self):
        await self.start(max_session_age=0.3)
        sid = await self.open(self.issuer.token())
        self.assertTrue(await self.wait_for(lambda: sid not in self.gateway.sessions))

    async def test_a_corrupt_deny_file_denies_oauth_but_not_keys(self):
        await self.start()
        Path(self.secrets).mkdir(parents=True, exist_ok=True)
        path = Path(self.secrets) / oauthdeny.DENY_FILE
        path.write_text('{not json')
        path.chmod(0o600)
        self.assertEqual((await self.post('fake', self.issuer.token(), rpc('initialize', 1))).status, 401)
        _, key = self.new_key()
        self.assertEqual((await self.post('fake', key, rpc('initialize', 1))).status, 200)

    async def test_admin_cli(self):
        out = io.StringIO()
        common = ['--secrets-dir', self.secrets, '--state-dir', self.state, '--catalog', self.catalog]
        with contextlib.redirect_stdout(out):
            code = admin.main([*common, 'oauth-deny', '--client', CLIENT])
            code2 = admin.main([*common, 'oauth-list'])
        self.assertEqual((code, code2), (0, 0))
        self.assertIn(CLIENT, out.getvalue())
        self.assertTrue(oauthdeny.DenyList(self.secrets).blocked('', CLIENT, ''))
        self.assertEqual((Path(self.secrets) / oauthdeny.DENY_FILE).stat().st_mode & 0o777, 0o600)
        with contextlib.redirect_stdout(io.StringIO()):
            admin.main([*common, 'oauth-allow', '--client', CLIENT])
        self.assertFalse(oauthdeny.DenyList(self.secrets).blocked('', CLIENT, ''))


def base_config(tmp, **overrides):
    """Config values for a gateway over one fake MCP that has a catalog entry and a policy file, all inside `tmp`."""
    root = Path(tmp)
    (root / 'policy').mkdir(exist_ok=True)
    (root / 'policy' / 'fake.json').write_text(json.dumps(policy_document('fake')))
    (root / 'catalog.json').write_text(json.dumps({'fake': {'argv': ['x']}}))
    return dict(secrets_dir=str(root / 's'), state_dir=str(root / 'st'), catalog_file=str(root / 'catalog.json'),
                policy_dir=str(root / 'policy'), mcps=('fake',), audit_stderr=False, **overrides)


class OAuthConfigTests(unittest.TestCase):
    def test_from_env(self):
        cfg = gw.Config.from_env({**REQUIRED_ENV, 'MALRUNAR_MCP_GATEWAY_OIDC_ISSUER': ISSUER + '/', 'MALRUNAR_MCP_GATEWAY_OIDC_BASE_URL': BASE + '/',
                                  'MALRUNAR_MCP_GATEWAY_OIDC_OWNERS': 'owner-one, owner-two', 'MALRUNAR_MCP_GATEWAY_OIDC_GROUPS': 'mcp-owners',
                                  'MALRUNAR_MCP_GATEWAY_OIDC_CLIENTS': 'a,b'})
        self.assertEqual((cfg.oidc_issuer, cfg.oidc_base_url), (ISSUER, BASE))
        self.assertEqual((cfg.oidc_owners, cfg.oidc_groups, cfg.oidc_clients), (('owner-one', 'owner-two'), ('mcp-owners',), ('a', 'b')))

    def test_refuses_unsafe_settings(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            base = base_config(tmp)
            with self.assertRaises(ValueError):
                gw.Gateway(gw.Config(**base, oidc_issuer=ISSUER, oidc_base_url=BASE))                    # no owner
            with self.assertRaises(ValueError):
                gw.Gateway(gw.Config(**base, oidc_issuer=ISSUER, oidc_base_url='http://mcp.test', oidc_owners=('x',)))
            with self.assertRaises(ValueError):
                gw.Gateway(gw.Config(**base, oidc_issuer='http://auth.test', oidc_base_url=BASE, oidc_owners=('x',)))
            with self.assertRaises(ValueError):
                gw.Gateway(gw.Config(**base, oidc_issuer=ISSUER, oidc_base_url=BASE + '/mcp', oidc_owners=('x',)))
            gw.Gateway(gw.Config(**base, oidc_issuer=ISSUER, oidc_base_url=BASE, oidc_owners=('x',)))


if __name__ == '__main__':
    unittest.main()
