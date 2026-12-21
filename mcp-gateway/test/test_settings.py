"""Settings: what is required, what is validated, what reaches the children, and what is exit status 78."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401  (puts the component and the helpers on sys.path)

import catalog  # noqa: E402
import gateway as gw  # noqa: E402
import keystore  # noqa: E402
from test_gateway import REQUIRED_ENV, write_admin_catalog  # noqa: E402

P = 'MALRUNAR_MCP_GATEWAY_'


class RequiredSettingsTests(unittest.TestCase):
    def test_each_required_setting_is_named_when_it_is_missing(self):
        for name in ('STATE_DIR', 'SECRETS_DIR', 'CATALOG'):
            env = {k: v for k, v in REQUIRED_ENV.items() if k != P + name}
            with self.subTest(name), self.assertRaises(gw.SettingError) as caught:
                gw.Config.from_env(env)
            self.assertIn(P + name, str(caught.exception))
            with self.assertRaises(gw.SettingError):
                gw.Config.from_env({**env, P + name: '   '})              # blank is missing

    def test_the_defaults_are_generic(self):
        cfg = gw.Config.from_env(REQUIRED_ENV)
        self.assertEqual((cfg.key_prefix, cfg.scope_prefix, cfg.one_shot_header), ('mcpgw_', 'mcp:', 'X-MCP-One-Shot'))
        self.assertEqual((cfg.instance, cfg.realm, cfg.resource_name), ('default', 'mcp-gateway', 'MCP {mcp}'))
        self.assertEqual((cfg.widget_prefix, cfg.instructions), ('ui://mcp-gateway', '{description}.'))
        self.assertEqual((cfg.oidc_client_chatgpt, cfg.oidc_client_claude), ('mcp-chatgpt', 'mcp-claude'))
        self.assertEqual((cfg.child_env, cfg.protected_pid_files, cfg.policy_dir, cfg.mcps), ({}, (), '', ()))
        self.assertFalse(hasattr(cfg, 'policy'))                            # there is no switch that turns the tool policy off

    def test_every_setting_can_be_set(self):
        env = {**REQUIRED_ENV, P + 'POLICY_DIR': '/p', P + 'KEY_PREFIX': 'abc_', P + 'SCOPE_PREFIX': 'org.x:', P + 'ONE_SHOT_HEADER': 'X-One',
               P + 'WIDGET_URI_PREFIX': 'ui://w/', P + 'REALM': 'r', P + 'RESOURCE_NAME': 'N {mcp}', P + 'INSTRUCTIONS': 'I {description}',
               P + 'CHILD_ENV': '{"A": "1", "B": "two"}', P + 'PROTECTED_PID_FILES': '/a.pid, /b.pid', P + 'MCPS': 'x,y',
               P + 'OIDC_CLIENT_CHATGPT': 'c-1', P + 'OIDC_CLIENT_CLAUDE': 'c-2', P + 'INSTANCE': 'one', P + 'PORT': '1234'}
        cfg = gw.Config.from_env(env)
        self.assertEqual((cfg.policy_dir, cfg.key_prefix, cfg.scope_prefix, cfg.one_shot_header), ('/p', 'abc_', 'org.x:', 'X-One'))
        self.assertEqual((cfg.widget_prefix, cfg.realm, cfg.resource_name, cfg.instructions), ('ui://w', 'r', 'N {mcp}', 'I {description}'))
        self.assertEqual((cfg.child_env, cfg.protected_pid_files, cfg.mcps), ({'A': '1', 'B': 'two'}, ('/a.pid', '/b.pid'), ('x', 'y')))
        self.assertEqual((cfg.oidc_client_chatgpt, cfg.oidc_client_claude, cfg.instance, cfg.port), ('c-1', 'c-2', 'one', 1234))

    def test_invalid_values_name_the_setting(self):
        bad = {
            'KEY_PREFIX': ['', 'Abc_', 'abc', 'a_', 'abcdefghijklmnopq_', 'a-b_', '1abc_'],
            'SCOPE_PREFIX': ['', 'MCP:', 'mcp', ':', '9x:', 'a b:'],
            'ONE_SHOT_HEADER': ['', 'X One', 'X-One:', '1-One', 'X' * 70],
            'CHILD_ENV': ['not json', '[]', '{"A": 1}', '{"": "x"}', '{"A=B": "x"}', '"text"'],
            'PORT': ['x', '1.5'], 'IDLE_TIMEOUT': ['soon'], 'OIDC_CLIENT_CHATGPT': ['bad client'], 'OIDC_CLIENT_CLAUDE': ['']}
        for name, values in bad.items():
            for value in values:
                with self.subTest(name=name, value=value), self.assertRaises(gw.SettingError) as caught:
                    gw.Config.from_env({**REQUIRED_ENV, P + name: value})
                self.assertIn(P + name, str(caught.exception))

    def test_a_missing_setting_is_exit_status_78_and_the_message_names_it(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(P)}
        done = subprocess.run([sys.executable, str(support.CODE / 'gateway.py')], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 78)
        self.assertIn(P + 'STATE_DIR', done.stderr)
        self.assertIn('configuration error', done.stderr)

    def test_a_catalog_that_cannot_work_is_exit_status_78_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if not k.startswith(P)}
            env.update({P + 'STATE_DIR': tmp + '/state', P + 'SECRETS_DIR': tmp + '/secrets', P + 'CATALOG': tmp + '/catalog.json'})
            Path(tmp, 'catalog.json').write_text(json.dumps({'a': {'argv': ['x']}}))
            done = subprocess.run([sys.executable, str(support.CODE / 'gateway.py')], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(done.returncode, 78)
            self.assertIn('MCP a has no tool policy', done.stderr)
            Path(tmp, 'catalog.json').write_text(json.dumps({'a': {'argv': ['x'], 'policy': tmp + '/missing.json'}}))
            done = subprocess.run([sys.executable, str(support.CODE / 'gateway.py')], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(done.returncode, 78)
            self.assertIn(tmp + '/missing.json', done.stderr)

    def test_the_admin_cli_reports_missing_settings_as_78(self):
        if os.geteuid() == 0:
            self.skipTest('the admin CLI refuses to run as root')
        import admin
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(admin.main(['mcps'], env={}), 78)
        self.assertIn(P + 'CATALOG', err.getvalue())


class CatalogTests(unittest.TestCase):
    def test_there_are_no_built_in_mcps(self):
        self.assertEqual(catalog.load(None), {})
        self.assertEqual(catalog.load(''), {})
        self.assertFalse(hasattr(catalog, 'BUILTIN'))

    def test_a_bad_catalog_is_an_error_that_names_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            for label, text in {'broken': '{', 'list': '[]', 'bad name': json.dumps({'Bad Name': {'argv': ['x']}}),
                                'no argv': json.dumps({'a': {}}), 'unknown key': json.dumps({'a': {'argv': ['x'], 'color': 1}}),
                                'env not strings': json.dumps({'a': {'argv': ['x'], 'env': {'A': 1}}}),
                                'entry not an object': json.dumps({'a': 'x'})}.items():
                path = Path(tmp, 'c.json')
                path.write_text(text)
                with self.subTest(label), self.assertRaises(ValueError) as caught:
                    catalog.load(str(path))
                self.assertIn(str(path), str(caught.exception))
            with self.assertRaises(ValueError) as caught:
                catalog.load(tmp + '/nope.json')
            self.assertIn('not found', str(caught.exception))

    def test_the_examples_are_valid(self):
        loaded = catalog.load(str(support.CODE / 'examples' / 'catalog.example.json'))
        self.assertEqual(set(loaded), {'notes', 'screens'})
        import policy
        for name in loaded:
            data = json.loads((support.CODE / 'examples' / 'policy' / f'{name}.example.json').read_text())
            self.assertTrue(policy.parse(data, name, name).tools)
        self.assertEqual(loaded['screens'].readiness['type'], 'http')


class ChildEnvironmentTests(unittest.TestCase):
    """The children get the gateway's environment minus its settings, plus the configured defaults: nothing is built in."""

    def gateway(self, **config):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'policy').mkdir()
            (root / 'policy' / 'a.json').write_text(json.dumps({'schema': 1, 'server': 'a', 'scopes': {'read': 'r', 'write': 'w'},
                                                                'tools': {'t': {'class': 'read', 'scope': 'r'}}}))
            (root / 'catalog.json').write_text(json.dumps({'a': {'argv': ['x']}}))
            cfg = gw.Config(secrets_dir=str(root / 's'), state_dir=str(root / 'st'), catalog_file=str(root / 'catalog.json'),
                            policy_dir=str(root / 'policy'), audit_stderr=False, **config)
            return gw.Gateway(cfg)

    def with_environ(self, environ, function):
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(environ)
        try:
            return function()
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_nothing_is_injected_by_default(self):
        gateway = self.gateway()
        env = self.with_environ({'PATH': '/bin', P + 'STATE_DIR': '/x'}, gateway.child_env)
        self.assertEqual(env, {'PATH': '/bin'})                       # no user, home, display or runtime directory appears from nowhere

    def test_the_configured_defaults_are_added_but_never_override_the_gateways_own(self):
        gateway = self.gateway(child_env={'HOME': '/home/example', 'DISPLAY': ':1', 'EXTRA': 'yes'})
        env = self.with_environ({'PATH': '/bin', 'DISPLAY': ':7', P + 'PORT': '1'}, gateway.child_env)
        self.assertEqual(env, {'PATH': '/bin', 'DISPLAY': ':7', 'HOME': '/home/example', 'EXTRA': 'yes'})

    def test_the_catalog_entry_env_is_applied_on_top_by_the_session_start(self):
        gateway = self.gateway(child_env={'HOME': '/home/example'})
        definition = catalog.McpDef('a', ('x',), env={'HOME': '/srv/a'})
        merged = {**self.with_environ({'PATH': '/bin'}, gateway.child_env), **definition.env}
        self.assertEqual(merged, {'PATH': '/bin', 'HOME': '/srv/a'})


class ScriptTests(unittest.TestCase):
    """The shell scripts of the component: syntax, and the status 78 they promise."""

    def run_script(self, name, env, *args):
        base = {'PATH': os.environ.get('PATH', '/usr/bin:/bin')}
        return subprocess.run([str(support.CODE / 'bin' / name), *args], env={**base, **env}, capture_output=True, text=True, timeout=30)

    def test_the_scripts_parse(self):
        for name in ('malrunar-mcp-gateway', 'malrunar-mcp-gateway-admin'):
            self.assertEqual(subprocess.run(['bash', '-n', str(support.CODE / 'bin' / name)]).returncode, 0, name)

    def test_the_disable_switch_exits_zero(self):
        done = self.run_script('malrunar-mcp-gateway', {P + 'ENABLED': '0'})
        self.assertEqual(done.returncode, 0)

    def test_every_missing_setting_is_named_with_status_78(self):
        for name in ('STATE_DIR', 'SECRETS_DIR', 'CATALOG'):
            env = {k: v for k, v in {P + 'STATE_DIR': '/x', P + 'SECRETS_DIR': '/y', P + 'CATALOG': '/z'}.items() if k != P + name}
            done = self.run_script('malrunar-mcp-gateway', env)
            self.assertEqual(done.returncode, 78, name)
            self.assertIn(P + name, done.stderr)

    def test_an_unreadable_catalog_is_78(self):
        env = {P + 'STATE_DIR': '/x', P + 'SECRETS_DIR': '/y', P + 'CATALOG': '/nonexistent/catalog.json', P + 'PYTHON': sys.executable}
        done = self.run_script('malrunar-mcp-gateway', env)
        self.assertEqual(done.returncode, 78)
        self.assertIn('/nonexistent/catalog.json', done.stderr)

    def test_a_missing_interpreter_is_78_and_named(self):
        env = {P + 'STATE_DIR': '/x', P + 'SECRETS_DIR': '/y', P + 'CATALOG': '/z', P + 'PYTHON': 'no-such-python'}
        done = self.run_script('malrunar-mcp-gateway', env)
        self.assertEqual(done.returncode, 78)
        self.assertIn('no-such-python', done.stderr)

    def test_the_admin_wrapper_runs_the_admin_cli(self):
        if os.geteuid() == 0:
            self.skipTest('the admin CLI refuses to run as root')
        with tempfile.TemporaryDirectory() as tmp:
            env = {P + 'SECRETS_DIR': tmp + '/s', P + 'STATE_DIR': tmp + '/st', P + 'CATALOG': write_admin_catalog(tmp), P + 'PYTHON': sys.executable}
            done = self.run_script('malrunar-mcp-gateway-admin', env, 'mcps')
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn('alpha\tFirst', done.stdout)


class KeyPrefixValidationTests(unittest.TestCase):
    def test_the_prefix_is_checked_everywhere_it_is_used(self):
        for prefix in ('', 'A_', 'abc', None, 5):
            with self.subTest(prefix):
                with self.assertRaises(ValueError):
                    keystore.check_prefix(prefix)
                with self.assertRaises(ValueError):
                    keystore.new_token(prefix)
        self.assertEqual(keystore.check_prefix('mcpgw_'), 'mcpgw_')


if __name__ == '__main__':
    unittest.main()
