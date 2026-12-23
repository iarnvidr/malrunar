import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("teams_call_package", ROOT / "package.py")
packager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packager)


class PackageTests(unittest.TestCase):
    def test_deterministic_local_extension_and_narrow_native_manifest(self):
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            first = packager.package(ROOT, one)
            self.assertEqual(first.read_bytes(), packager.package(ROOT, two).read_bytes())
            if (ROOT / "teams-call.xpi").exists():     # inside the image: the shipped add-on is this build
                # compare entries, not bytes: the image was zipped with another zlib
                with zipfile.ZipFile(ROOT / "teams-call.xpi") as shipped, zipfile.ZipFile(first) as built:
                    self.assertEqual({n: shipped.read(n) for n in shipped.namelist()}, {n: built.read(n) for n in built.namelist()})
            with zipfile.ZipFile(first) as archive:
                self.assertEqual(set(archive.namelist()), {"manifest.json", "background.js", "content.js", "adapter.js"})
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual(set(manifest["permissions"]), {"nativeMessaging", "tabs", "https://teams.microsoft.com/*", "https://teams.cloud.microsoft/*"})
                self.assertNotIn("externally_connectable", manifest)
                self.assertEqual(manifest["content_scripts"][0]["all_frames"], False)
        host = json.loads((ROOT / "share/malrunar_teams_call.json").read_text())
        self.assertEqual(host["allowed_extensions"], [packager.EXTENSION_ID])
        self.assertEqual(host["path"], "/opt/malrunar/teams-call/native-host.py")

    def test_policy_example_force_installs_the_packaged_addon(self):
        policy = json.loads((ROOT / "share/policies.json.example").read_text())["policies"]["ExtensionSettings"]
        entry = policy[packager.EXTENSION_ID]
        self.assertEqual(entry["installation_mode"], "force_installed")
        self.assertEqual(entry["install_url"], "file:///opt/malrunar/teams-call/teams-call.xpi")


if __name__ == "__main__":
    unittest.main()
