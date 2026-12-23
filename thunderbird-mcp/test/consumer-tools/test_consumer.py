"""consumer/apply.py and consumer/mail_fields.py against a stand-in component built from the patches' own context.

  python3 -m unittest discover -s thunderbird-mcp/test/consumer-tools
The real add-on (that every hunk and anchor still matches it) is checked by test/smoke.sh.
"""
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
CONSUMER = Path(os.environ.get("CONSUMER_DIR") or HERE.parent.parent / "consumer")
sys.path.insert(0, str(CONSUMER))
sys.dont_write_bytecode = True
import apply  # noqa: E402
import mail_fields as mf  # noqa: E402

HELPER = (CONSUMER / "mail-fields.js").read_text()


def before_side(target):
    """The text the patches expect in `target`: the context and removed lines of each hunk."""
    out = []
    for name in apply.PATCHES:
        body = apply.patch_sections((CONSUMER / "patches" / name).read_text()).get(target, "")
        inside = False
        for line in body.splitlines(keepends=True):
            if line.startswith("@@"):
                inside = True
                out.append("\n")
            elif inside and line.startswith((" ", "-")):
                out.append(line[1:])
    return "".join(out)


def fields_fixture():
    """The few lines of api.js that the field wiring touches."""
    return "".join([
        mf.TOOL_GET_MESSAGE.replace('name: "getMessage",\n', 'name: "searchMessages",\n') + mf.SEARCH_DESCRIPTION
        + mf.SEARCH_DEDUP_PROPERTY + '": "x" },\n',
        mf.TOOL_GET_MESSAGE, mf.GET_MESSAGE_DESCRIPTION, mf.RECENT_SUBFOLDERS_PROPERTY + ' Default: true." },\n',
        mf.PAGINATE, mf.PAGE, "            }\n", mf.GET_MESSAGE_FIELDS,
        mf.DISPATCH_SEARCH, mf.DISPATCH_GET_MESSAGE, "args.messageId);\n", mf.DISPATCH_RECENT,
    ])


class MailFieldsTests(unittest.TestCase):
    def test_every_edit_is_applied_once_and_nothing_existing_is_removed(self):
        after = mf.apply(fields_fixture(), HELPER, "Europe/Berlin")
        for kept in (mf.PAGINATE, mf.PAGE, mf.GET_MESSAGE_FIELDS.replace("                      body,\n", ""),
                     mf.DISPATCH_GET_MESSAGE, mf.SEARCH_DEDUP_PROPERTY, mf.RECENT_SUBFOLDERS_PROPERTY):
            self.assertIn(kept, after)
        self.assertEqual(after.count("BEGIN MALRUNAR MAIL FIELDS"), 1)
        self.assertEqual(after.count("mfDecoratePage(page);"), 1)
        self.assertIn("mfOffsetFor(args)", after)
        self.assertIn("args.dedupByMessageId), args);", after)
        self.assertEqual(after.count('name: "getThread"'), 1)
        self.assertEqual(after.count('name: "listFolderMessages"'), 1)
        self.assertEqual(after.count("envelope: { type"), 2)
        self.assertIn("date` is UTC", after)
        self.assertIn("dateLocal is Europe/Berlin", after)
        self.assertNotIn("@TIME_ZONE@", after)
        self.assertNotIn("{TIME_ZONE}", after)

    def test_a_missing_or_repeated_anchor_fails_the_build(self):
        for anchor in (mf.PAGINATE, mf.PAGE, mf.GET_MESSAGE_FIELDS, mf.DISPATCH_SEARCH, mf.DISPATCH_RECENT, mf.DISPATCH_GET_MESSAGE,
                       mf.TOOL_GET_MESSAGE, mf.SEARCH_DESCRIPTION, mf.SEARCH_DEDUP_PROPERTY, mf.RECENT_SUBFOLDERS_PROPERTY,
                       mf.GET_MESSAGE_DESCRIPTION):
            base = fields_fixture()
            with self.subTest(anchor=anchor[:50], problem="missing"), self.assertRaises(ValueError):
                mf.apply(base.replace(anchor, "", 1) if base.count(anchor) == 1 else base.replace(anchor, ""), HELPER, "UTC")
            with self.subTest(anchor=anchor[:50], problem="repeated"), self.assertRaises(ValueError):
                mf.apply(base + anchor, HELPER, "UTC")

    def test_the_new_tools_are_read_only_and_the_helper_declares_what_is_wired(self):
        for name in ("getThread", "listFolderMessages"):
            start = mf.NEW_TOOLS.index(f'name: "{name}"')
            self.assertIn('group: "messages", crud: "read"', mf.NEW_TOOLS[start:start + 400])
        for name in ("mfDecoratePage", "mfMessageFields", "mfAnnotateSearch", "mfOffsetFor", "getThread", "mfListFolderMessages"):
            self.assertIn(f"function {name}(", HELPER)
        self.assertNotIn("require(", HELPER)
        self.assertNotIn("import ", HELPER)


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.component, self.app = root / "component", root / "app"
        self.component.mkdir()
        self.app.mkdir()
        with zipfile.ZipFile(self.component / "thunderbird-mcp.xpi", "w") as archive:
            archive.writestr("manifest.json", json.dumps({"version": "1.2.3.209984"}))
            # the patches' context already holds the getRecentMessages call
            archive.writestr("mcp_server/api.js",
                             before_side("extension/mcp_server/api.js") + fields_fixture().replace(mf.DISPATCH_RECENT, ""))
        (self.component / "mcp-bridge.cjs").write_text(before_side("mcp-bridge.cjs") + "await fs.promises.realpath(filePath)\n")
        self.env = {"MALRUNAR_THUNDERBIRD_MCP_DIR": str(self.component), "MALRUNAR_THUNDERBIRD_APP": str(self.app)}

    def run_main(self, **extra):
        with mock.patch.dict(os.environ, {**self.env, **extra}, clear=True), mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            return apply.main()

    def addon(self):
        with zipfile.ZipFile(self.component / "thunderbird-mcp.xpi") as archive:
            return json.loads(archive.read("manifest.json")), archive.read("mcp_server/api.js").decode()

    def test_the_patchset_applies_once_and_bumps_the_version(self):
        self.assertEqual(self.run_main(MALRUNAR_THUNDERBIRD_MCP_ADDON_REVISION="3"), 0)
        manifest, api = self.addon()
        self.assertEqual(manifest["version"], "1.2.3.2000003")
        self.assertIn("MALRUNAR_THUNDERBIRD_MCP_CONSOLE_TOKEN", api)
        self.assertIn('MF_TIME_ZONE = "UTC"', api)
        self.assertIn("MALRUNAR_THUNDERBIRD_PROFILE_DIR", (self.component / "mcp-bridge.cjs").read_text())
        self.assertTrue((self.component / "MODIFIED.txt").is_file())
        self.assertFalse((self.app / "distribution").exists())
        self.assertNotEqual(self.run_main(), 0, "a second run must refuse")
        self.assertEqual(self.addon()[0]["version"], "1.2.3.2000003")

    def test_the_policy_file_is_merged_and_points_at_the_patched_add_on(self):
        existing = self.app / "distribution" / "policies.json"
        existing.parent.mkdir()
        existing.write_text(json.dumps({"policies": {"DisableTelemetry": True}}))
        self.assertEqual(self.run_main(MALRUNAR_THUNDERBIRD_MCP_POLICY_FILE=str(CONSUMER / "policies.example.json")), 0)
        policy = json.loads(existing.read_text())["policies"]
        self.assertTrue(policy["DisableTelemetry"])
        url = policy["ExtensionSettings"][apply.ADDON_ID]["install_url"]
        self.assertEqual(url, f"file://{(self.component / 'thunderbird-mcp.xpi').resolve()}")

    def test_bad_settings_exit_78_and_write_nothing(self):
        before = (self.component / "thunderbird-mcp.xpi").read_bytes()
        for setting, value in (("TIME_ZONE", 'x"; alert(1)'), ("ADDON_REVISION", "0"),
                               ("POLICY_FILE", "/nonexistent.json"), ("DIR", "/nonexistent")):
            with self.subTest(setting=setting):
                self.assertEqual(self.run_main(**{"MALRUNAR_THUNDERBIRD_MCP_" + setting: value}), 78)
        self.assertEqual((self.component / "thunderbird-mcp.xpi").read_bytes(), before)

    def test_missing_or_ambiguous_context_is_refused(self):
        patch = "@@ -1 +1 @@\n-old\n+new\n"
        self.assertEqual(apply.apply_patch("old\n", patch), "new\n")
        for text in ("other\n", "old\nold\n"):
            with self.assertRaises(ValueError):
                apply.apply_patch(text, patch)
        with self.assertRaises(ValueError):
            apply.apply_patch("old\n", "no hunks")


if __name__ == "__main__":
    unittest.main()
