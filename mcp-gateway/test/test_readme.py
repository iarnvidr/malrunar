"""The README documents exactly the settings the code reads, and nothing a reader is promised is missing from the image recipe."""
import re
import unittest

import support  # noqa: F401  (puts the component and the helpers on sys.path)

PREFIX = 'MALRUNAR_MCP_GATEWAY_'
CODE_FILES = ('gateway.py', 'admin.py', 'nginx_routes.py', 'bin/malrunar-mcp-gateway', 'bin/malrunar-mcp-gateway-admin', 'conformance.py')


def code_settings():
    """Every setting name the component reads: `p + 'NAME'`, `ENV_PREFIX + 'NAME'`, and full MALRUNAR_MCP_GATEWAY_NAME literals."""
    found = set()
    for name in CODE_FILES:
        text = (support.CODE / name).read_text()
        found |= set(re.findall(r"""(?:\bp|ENV_PREFIX|prefix)\s*\+\s*['"]([A-Z][A-Z_]*[A-Z])['"]""", text))
        found |= {m for m in re.findall(PREFIX + r'([A-Z][A-Z_]*[A-Z])\b', text)}
        found |= set(re.findall(r'\$\{?prefix\}?([A-Z][A-Z_]*[A-Z])', text))
        for required in re.findall(r"for \w+ in \(((?:'[A-Z_]+',? ?)+)\)", text):
            found |= set(re.findall(r"'([A-Z_]+)'", required))
    return found


class ReadmeTests(unittest.TestCase):
    def setUp(self):
        self.readme = (support.CODE / 'README.md').read_text()

    def test_every_setting_the_code_reads_is_in_the_readme(self):
        documented = set(re.findall(PREFIX + r'([A-Z][A-Z_]*[A-Z])', self.readme))
        # A setting may be written in short form in a table row ("`..._PORT`") after the one it belongs with.
        documented |= set(re.findall(r'\.\.\._([A-Z][A-Z_]*[A-Z])`', self.readme))
        read = code_settings()
        self.assertGreater(len(read), 40, read)                          # the extraction itself works
        self.assertEqual(sorted(read - documented), [], 'settings the code reads but the README does not list')

    def test_the_readme_lists_no_setting_the_code_does_not_read(self):
        documented = set(re.findall(PREFIX + r'([A-Z][A-Z_]*[A-Z])', self.readme))
        documented |= set(re.findall(r'\.\.\._([A-Z][A-Z_]*[A-Z])`', self.readme))
        documented.discard('IDLE_TIMEOUT_')
        read = code_settings() | {'IDLE_TIMEOUT_NAME'}
        extra = {name for name in documented - read if not name.endswith('_NAME')}
        self.assertEqual(sorted(extra), [], 'settings the README lists but the code does not read')

    def test_every_documented_default_that_is_generic_matches_the_code(self):
        import gateway
        cfg = gateway.Config()
        for needle in (cfg.key_prefix, cfg.scope_prefix, cfg.one_shot_header, cfg.realm, cfg.widget_prefix, cfg.oidc_client_chatgpt,
                       cfg.oidc_client_claude, cfg.resource_name, cfg.instructions, str(cfg.port), cfg.host):
            self.assertIn(f'`{needle}`', self.readme, needle)

    def test_the_readme_has_the_sections_the_conventions_ask_for(self):
        for heading in ('## Dependencies', '## Settings', '## The catalog', '## Tool policy', '## Moving a deployment', '## Tests'):
            self.assertIn(heading, self.readme)

    def test_the_readme_carries_no_old_names(self):
        others = {m for m in re.findall(r'\b([A-Z]+)_MCP_GATEWAY_', self.readme) if m != 'MALRUNAR'}
        self.assertEqual(others, set())
        self.assertEqual(len(re.findall(r'(?<![A-Z_])MCP_GATEWAY_', self.readme)), 0)


if __name__ == '__main__':
    unittest.main()
