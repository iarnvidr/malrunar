"""The conformance runner (conformance.py) against the real gateway with the fake stdio MCP behind it,
once with the 2026-07-28 front and a tool policy on, once without (the gaps must show as warnings, not pass)."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

import support  # noqa: E402,F401  (puts the component and the helpers on sys.path)

HERE = support.HERE
CODE = support.CODE

import fake_mcp_server  # noqa: E402
import conformance  # noqa: E402
from test_gateway import GatewayCase  # noqa: E402

READS = {'list_things', 'get_object', 'list_windows', 'get_cancel'}


def fake_policy():
    tools = {}
    for tool in fake_mcp_server.TOOLS:
        name = tool['name']
        klass = 'read' if name in READS else ('destructive' if name in ('crash', 'hang') else 'write')
        tools[name] = {'class': klass, 'scope': 'mcp:fake' if klass == 'read' else 'mcp:write', 'confirm': False,
                       'idempotent': klass == 'read', 'open_world': False}
    return {'schema': 1, 'server': 'fake', 'scopes': {'read': 'mcp:fake', 'write': 'mcp:write'}, 'tools': tools}


class ConformanceTests(GatewayCase):
    async def run_checks(self, **kwargs):
        url = str(self.client.make_url('/mcp/fake'))
        return await asyncio.get_running_loop().run_in_executor(None, lambda: conformance.run(url, **kwargs))

    def files(self):
        root = Path(self.tmp.name)
        (root / 'policy').mkdir(exist_ok=True)
        policy = fake_policy()
        (root / 'policy' / 'fake.json').write_text(json.dumps(policy))
        fixture = root / 'fake.tools.json'
        fixture.write_text(json.dumps({'server': 'fake', 'tools': sorted(policy['tools'])}))
        return str(root / 'policy'), str(root / 'policy' / 'fake.json'), str(fixture)

    def by_name(self, results):
        return {f'{r.check}/{r.name}': r for r in results}

    async def test_a_gateway_with_the_front_and_a_policy_passes_every_check(self):
        policy_dir, policy, fixture = self.files()
        await self.start(stateless=True, policy_dir=policy_dir)
        _, key = self.new_key()
        _, readonly = self.admin.create('ro', ('*',), None, readonly=True)
        results = await self.run_checks(key=key, policy_path=policy, fixture_path=fixture, readonly_key=readonly, probe_tool='list_things',
                                        third_party=True, stateless=True)
        named = self.by_name(results)
        failed = [r for r in results if r.status == 'fail']
        self.assertEqual(failed, [], failed)
        for check in ('inventory/initialize', 'inventory/tools/list', 'inventory/deterministic order', 'negotiation/server/discover',
                      'negotiation/initialize 2025-11-25', 'negotiation/initialize 2025-06-18', 'negotiation/unknown version -> -32022',
                      'negotiation/header mismatch -> -32020', 'statelessness/succeeds without a session',
                      'statelessness/no Mcp-Session-Id in the reply', 'statelessness/identical calls give identical results',
                      'golden/tool names equal the fixture', 'policy/a read-only key is refused a write tool',
                      'policy/a read-only key is not offered a write tool', 'lint/annotations present and equal to the policy',
                      'policy/the gateway offers no tool outside the policy'):
            self.assertEqual(named[check].status, 'pass', named[check])
        self.assertTrue(conformance.summarize(results))
        self.assertTrue(await self.wait_for(lambda: not self.gateway.sessions))      # the runner closed what it opened

    async def test_without_the_front_the_gaps_are_warnings_and_a_required_front_fails(self):
        policy_dir, policy, fixture = self.files()
        await self.start(policy_dir=policy_dir)
        _, key = self.new_key()
        results = await self.run_checks(key=key, policy_path=policy, fixture_path=fixture, third_party=True)
        named = self.by_name(results)
        self.assertEqual(named['negotiation/server/discover'].status, 'warn')
        self.assertEqual(named['statelessness/all'].status, 'warn')
        self.assertEqual([r for r in results if r.status == 'fail'], [])
        self.assertFalse(conformance.summarize(results, strict=True))
        required = await self.run_checks(key=key, policy_path=policy, fixture_path=fixture, third_party=True, stateless=True)
        self.assertFalse(conformance.summarize(required))

    async def test_a_policy_that_disagrees_with_the_fixture_fails(self):
        policy_dir, policy, fixture = self.files()
        await self.start(stateless=True, policy_dir=policy_dir)
        _, key = self.new_key()
        Path(fixture).write_text(json.dumps({'server': 'fake', 'tools': ['echo', 'a_tool_the_child_no_longer_has']}))
        results = await self.run_checks(key=key, policy_path=policy, fixture_path=fixture, third_party=True)
        named = self.by_name(results)
        self.assertEqual(named['golden/tool names equal the fixture'].status, 'fail')
        self.assertEqual(named['policy/policy lists exactly the fixture tools'].status, 'fail')


if __name__ == '__main__':
    unittest.main()
