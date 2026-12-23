"""Tests for bin/malrunar-work-browser-recycle: stand-in /proc, cgroup, TCP table and idle command."""
import importlib.machinery
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "bin/malrunar-work-browser-recycle"
LOADER = importlib.machinery.SourceFileLoader("work_browser_recycle", str(SCRIPT))
recycle = importlib.util.module_from_spec(importlib.util.spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(recycle)


class RecycleTests(unittest.TestCase):
    def test_only_a_succeeding_command_and_no_viewer_mean_idle(self):
        self.assertTrue(recycle.idle("true"))
        for command in ("false", "/nonexistent/command", "'unterminated"):
            self.assertFalse(recycle.idle(command), command)

        def hang(*args, **kwargs):
            raise subprocess.TimeoutExpired("x", 30)

        self.assertFalse(recycle.idle("true", run=hang))
        self.assertTrue(recycle.idle("true", 3389, sessions=lambda port: 0))
        self.assertFalse(recycle.idle("true", 3389, sessions=lambda port: 1))
        self.assertFalse(recycle.idle("true", 3389, sessions=lambda port: None))  # unreadable table

    def test_viewer_sessions_counts_established_connections_to_the_port(self):
        with tempfile.TemporaryDirectory() as folder:
            table = Path(folder, "tcp")
            table.write_text("header\n 0: 00000000:0D3D 00000000:0000 0A\n 1: 0100007F:0D3D 0100007F:C000 01\n"
                             " 2: 0100007F:C000 0100007F:0D3D 01\n")
            self.assertEqual(recycle.viewer_sessions(3389, table), 1)
            self.assertIsNone(recycle.viewer_sessions(3389, Path(folder, "missing")))

    def test_pressure_report_uses_cgroup_usage_and_counts_private_memory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "memory.max").write_text("1000")
            (root / "memory.current").write_text("749")
            (root / "memory.swap.current").write_text("12")
            self.assertIsNone(recycle.pressure_sample(root))
            (root / "memory.current").write_text("750")
            self.assertEqual(recycle.pressure_sample(root), {"current_bytes": 750, "limit_bytes": 1000, "swap_bytes": 12})
            process = root / "123"
            process.mkdir()
            (process / "cmdline").write_bytes(b"/opt/example/firefox/firefox\0https://page.example.invalid\0")
            (process / "status").write_text(
                "Name:\tWeb Content\nVmRSS: 123 kB\nRssAnon: 81 kB\nRssShmem: 22 kB\nVmSwap: 5 kB\n")
            self.assertEqual(recycle.browser_memory("/opt/example/firefox/", root),
                             [{"pid": 123, "process": "Web Content", "rss_kib": 123,
                               "anon_kib": 81, "shared_kib": 22, "swap_kib": 5}])

    def test_two_checks_over_the_limit_and_the_cooldown(self):
        self.assertFalse(recycle.should_recycle([4000], 3072, 100.0, None, 60))
        self.assertFalse(recycle.should_recycle([100, 4000], 3072, 100.0, None, 60))
        self.assertTrue(recycle.should_recycle([4000, 4000], 3072, 100.0, None, 60))
        self.assertFalse(recycle.should_recycle([4000, 4000], 3072, 100.0, 90.0, 60))

    def test_settings(self):
        with self.assertRaisesRegex(ValueError, "IDLE_COMMAND"):
            recycle.settings({})
        config = recycle.settings({"MALRUNAR_WORK_BROWSER_RECYCLE_IDLE_COMMAND": "true"})
        self.assertEqual((config["limit"], config["viewer_port"], config["prefix"]), (3072, None, "/opt/malrunar/firefox/"))
        result = subprocess.run([sys.executable, str(SCRIPT)], env={"PATH": "/usr/bin:/bin"}, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 78)


if __name__ == "__main__":
    unittest.main()
