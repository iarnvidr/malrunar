"""The nginx route generator: the key-in-the-path pattern comes from the key prefix, and nothing else is guessed."""
import contextlib
import io
import re
import unittest

import support  # noqa: F401  (puts the component and the helpers on sys.path)

import keystore  # noqa: E402
import nginx_routes  # noqa: E402


class NginxRoutesTests(unittest.TestCase):
    def test_the_default_prefix_and_a_custom_one(self):
        default = nginx_routes.render()
        self.assertIn(r'(/mcpgw_[0-9a-f]{16}\.[A-Za-z0-9_-]{43})?', default)
        custom = nginx_routes.render('abc_')
        self.assertIn(r'(/abc_[0-9a-f]{16}\.[A-Za-z0-9_-]{43})?', custom)
        self.assertNotIn('mcpgw_', custom)

    def test_the_generated_pattern_matches_exactly_the_keys_of_that_prefix(self):
        for prefix in ('mcpgw_', 'abc_', 'x1_'):
            _, secret, token = keystore.new_token(prefix)
            pattern = re.compile(re.search(r'location ~ "(\^/mcp/[^"]+)"', nginx_routes.render(prefix)).group(1))
            self.assertTrue(pattern.fullmatch('/mcp/some-mcp'), prefix)
            self.assertTrue(pattern.fullmatch(f'/mcp/some-mcp/{token}'), prefix)
            self.assertFalse(pattern.fullmatch(f'/mcp/some-mcp/{token}x'), prefix)
            self.assertFalse(pattern.fullmatch('/mcp/some-mcp/' + token.replace(prefix, 'zzz_', 1)), prefix)
            self.assertFalse(pattern.fullmatch('/mcp/some-mcp/extra/path'), prefix)

    def test_an_invalid_prefix_is_refused(self):
        for prefix in ('', 'ABC_', 'a b_', 'abc', '"; return 200; #'):
            with self.subTest(prefix), self.assertRaises(ValueError):
                nginx_routes.render(prefix)

    def test_the_options_shape_the_output(self):
        text = nginx_routes.render('mcpgw_', upstream='192.0.2.1:1', auth_basic_off=True, clear_headers=('Remote-User',))
        self.assertIn('proxy_pass http://192.0.2.1:1;', text)
        self.assertEqual(text.count('auth_basic off;'), text.count('location '))
        self.assertIn('proxy_set_header Remote-User "";', text)
        plain = nginx_routes.render()
        self.assertNotIn('auth_basic', plain)
        self.assertNotIn('Remote-User', plain)
        self.assertIn('proxy_pass http://127.0.0.1:18800;', plain)
        self.assertIn('location /mcp/ {', plain)                       # everything else under /mcp/ is a 404 at the proxy
        self.assertIn('return 404;', plain)

    def test_the_cli_reads_the_setting(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = nginx_routes.main([], env={'MALRUNAR_MCP_GATEWAY_KEY_PREFIX': 'abc_', 'MALRUNAR_MCP_GATEWAY_PORT': '19000'})
        self.assertEqual(code, 0)
        self.assertIn('/abc_[0-9a-f]{16}', out.getvalue())
        self.assertIn('127.0.0.1:19000', out.getvalue())
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(nginx_routes.main([], env={'MALRUNAR_MCP_GATEWAY_KEY_PREFIX': 'Bad'}), 78)
        self.assertIn('key prefix', err.getvalue())


if __name__ == '__main__':
    unittest.main()
