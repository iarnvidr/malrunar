"""Socket and video defaults, and the README listing exactly the settings the code reads."""
import importlib.util
import os
from pathlib import Path
import re
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CODE = ("server.py", "native-host.py", "bin/malrunar-teams-call")


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


server = load("settings_server", "server.py")
native = load("settings_native", "native-host.py")


class SettingsTests(unittest.TestCase):
    def test_server_and_native_host_agree_on_the_socket(self):
        for env in ({}, {"XDG_RUNTIME_DIR": "/run/example"}, {"MALRUNAR_TEAMS_CALL_SOCKET": "/run/example/a.sock"}):
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(server.socket_path(), native.socket_path())
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(str(server.socket_path()), f"/tmp/malrunar-teams-call-{os.getuid()}/teams-call.sock")

    def test_video_dir_follows_the_runtime_dir_or_the_setting(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/example"}, clear=True):
            self.assertEqual(str(native.video_root()), "/run/example/teams-call-video")
        with mock.patch.dict(os.environ, {"MALRUNAR_TEAMS_CALL_VIDEO_DIR": "/run/example/v"}, clear=True):
            self.assertEqual(str(native.video_root()), "/run/example/v")

    def test_readme_lists_the_settings_the_code_reads(self):
        read = set()
        for name in CODE:
            read |= set(re.findall(r"MALRUNAR_TEAMS_CALL_([A-Z_]*[A-Z])", (ROOT / name).read_text()))
        readme = (ROOT / "README.md").read_text()
        rows = set(re.findall(r"^\| `MALRUNAR_TEAMS_CALL_([A-Z_]*[A-Z])`", readme, re.M))
        self.assertEqual(read - rows, set(), "read but not documented")
        self.assertEqual(rows - read, set(), "documented but not read")


if __name__ == "__main__":
    unittest.main()
