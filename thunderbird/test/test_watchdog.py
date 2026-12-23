"""Tests for the watchdog and the launcher's run files: time, subprocess, sockets and /proc are all replaced.

  python3 -m unittest discover -s thunderbird/test
"""
import configparser
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOADER = importlib.machinery.SourceFileLoader("thunderbird_watchdog", str(ROOT / "bin/malrunar-thunderbird-watchdog"))
watchdog = importlib.util.module_from_spec(importlib.util.spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(watchdog)

RUNNING = "thunderbird                      RUNNING   pid 4242, uptime 0:05:10\n"


class FakeSupervisor:
    """Stands in for subprocess.run; records every command."""

    def __init__(self, status=RUNNING, restart_returncode=0):
        self.status, self.restart_returncode, self.commands = status, restart_returncode, []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        if command[-2] == "status":
            return subprocess.CompletedProcess(command, 0, stdout=self.status, stderr="")
        return subprocess.CompletedProcess(command, self.restart_returncode, stdout="thunderbird: stopped\n", stderr="")

    @property
    def restarts(self):
        return [command for command in self.commands if "restart" in command]


class ParseStatusTests(unittest.TestCase):
    def test_running_with_uptime(self):
        self.assertEqual(watchdog.parse_status(RUNNING), ("RUNNING", 4242, 310))
        self.assertEqual(watchdog.parse_status("thunderbird RUNNING pid 7, uptime 1 day, 2:03:04\n"),
                         ("RUNNING", 7, 86400 + 2 * 3600 + 3 * 60 + 4))
        self.assertEqual(watchdog.parse_status("thunderbird RUNNING pid 7, uptime 3 days, 0:00:01\n")[2], 3 * 86400 + 1)

    def test_other_states_have_no_pid_or_uptime(self):
        self.assertEqual(watchdog.parse_status("thunderbird                      STARTING  \n"), ("STARTING", None, None))
        self.assertEqual(watchdog.parse_status("thunderbird                      FATAL     Exited too quickly\n"),
                         ("FATAL", None, None))
        self.assertNotEqual(watchdog.parse_status("thunderbird: ERROR (no such process)\n")[0], "RUNNING")
        self.assertEqual(watchdog.parse_status("")[0], "UNKNOWN")


class ProcessTreeTests(unittest.TestCase):
    def test_descendants_are_found_even_with_odd_command_names(self):
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            for pid, command, parent in ((10, "thunderbird-wrapper", 1), (11, "thunder (bird) x", 10), (12, "gpu", 11),
                                         (20, "other", 1)):
                (proc / str(pid)).mkdir()
                (proc / str(pid) / "stat").write_text(f"{pid} ({command}) S {parent} 0 0 0\n")
            (proc / "self").mkdir()
            self.assertEqual(watchdog.process_tree(10, proc), {10, 11, 12})


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.connection = self.folder / "connection.json"
        self.state = self.folder / "state.json"
        self.clock = [10_000.0]
        self.lines = []
        self.supervisor = FakeSupervisor()
        self.open_ports = {51234}
        self.tree = {4242, 4243}

    def make(self, **overrides):
        options = dict(now=lambda: self.clock[0], run=self.supervisor, connect=lambda port: port in self.open_ports,
                       tree=lambda pid: self.tree, connection_file=self.connection, state_file=self.state,
                       emit=self.lines.append)
        options.update(overrides)
        return watchdog.Watchdog(**options)

    def write_connection(self, **fields):
        data = {"port": 51234, "token": "SECRET-TOKEN-VALUE", "pid": 4243}
        data.update(fields)
        self.connection.write_text(json.dumps(data))

    def decisions(self):
        return [json.loads(line)["decision"] for line in self.lines]

    def run_checks(self, dog, count):
        for _ in range(count):
            dog.check()
            self.clock[0] += 30

    def test_healthy_add_on_is_left_alone(self):
        self.write_connection()
        dog = self.make()
        self.run_checks(dog, 5)
        self.assertEqual(self.decisions(), ["ok"] * 5)
        self.assertEqual(self.supervisor.restarts, [])

    def test_pid_of_thunderbird_itself_or_a_child_both_match_and_missing_pid_is_not_checked(self):
        for pid in (4242, 4243):
            self.write_connection(pid=pid)
            self.assertIsNone(self.make().assess(4242))
        data = {"port": 51234, "token": "x"}
        self.connection.write_text(json.dumps(data))
        self.assertIsNone(self.make().assess(4242))

    def test_missing_file_restarts_only_after_three_bad_checks_in_a_row(self):
        dog = self.make()
        self.run_checks(dog, 2)
        self.assertEqual(self.supervisor.restarts, [])
        self.run_checks(dog, 1)
        self.assertEqual(self.supervisor.restarts, [["supervisorctl", "-c", "/etc/supervisor/supervisord.conf", "restart", "thunderbird"]])
        self.assertEqual(self.decisions(), ["bad", "bad", "restart"])
        self.assertEqual(json.loads(self.lines[-1])["reason"], "connection_file_missing")

    def test_a_good_check_resets_the_streak(self):
        dog = self.make()
        self.run_checks(dog, 2)
        self.write_connection()
        self.run_checks(dog, 1)
        self.connection.unlink()
        self.run_checks(dog, 2)
        self.assertEqual(self.supervisor.restarts, [])

    def test_stale_pid_and_closed_port_are_each_detected(self):
        self.write_connection(pid=999)
        self.assertEqual(self.make().assess(4242), "pid_not_running_thunderbird")
        self.write_connection(port=40000)
        self.assertEqual(self.make().assess(4242), "port_closed")
        self.connection.write_text("{not json")
        self.assertEqual(self.make().assess(4242), "connection_file_unreadable")
        self.connection.write_text(json.dumps({"token": "x"}))
        self.assertEqual(self.make().assess(4242), "connection_file_unreadable")

    def test_nothing_happens_while_thunderbird_is_young_or_not_running(self):
        for status in ("thunderbird RUNNING pid 4242, uptime 0:02:00\n", "thunderbird RUNNING pid 4242, uptime 0:00:05\n",
                       "thunderbird STARTING\n", "thunderbird STOPPED Not started\n", "thunderbird FATAL Exited too quickly\n"):
            self.supervisor.status = status
            dog = self.make()
            self.run_checks(dog, 4)  # no connection file at all
        self.assertEqual(set(self.decisions()), {"skip"})
        self.assertEqual(self.supervisor.restarts, [])

    def test_uptime_just_over_two_minutes_counts(self):
        self.supervisor.status = "thunderbird RUNNING pid 4242, uptime 0:02:01\n"
        dog = self.make()
        self.run_checks(dog, 3)
        self.assertEqual(len(self.supervisor.restarts), 1)

    def test_at_most_three_restarts_per_hour_then_suppressed_until_the_window_moves(self):
        dog = self.make()
        self.run_checks(dog, 9)  # three bad checks each: three restarts
        self.assertEqual(len(self.supervisor.restarts), 3)
        self.run_checks(dog, 6)
        self.assertEqual(len(self.supervisor.restarts), 3)
        self.assertIn("restart_suppressed", self.decisions())
        self.clock[0] += watchdog.WINDOW_SECONDS
        self.run_checks(dog, 3)
        self.assertEqual(len(self.supervisor.restarts), 4)

    def test_counters_survive_a_restart_of_the_watchdog(self):
        dog = self.make()
        self.run_checks(dog, 9)
        self.assertEqual(len(self.supervisor.restarts), 3)
        again = self.make()  # new process, same /run state file
        self.assertEqual(len(again.restarts), 3)
        self.run_checks(again, 3)
        self.assertEqual(len(self.supervisor.restarts), 3)
        self.assertEqual(self.decisions()[-1], "restart_suppressed")

    def test_streak_is_persisted_too(self):
        dog = self.make()
        self.run_checks(dog, 2)
        again = self.make()
        self.run_checks(again, 1)
        self.assertEqual(len(self.supervisor.restarts), 1)

    def test_only_the_thunderbird_program_is_ever_touched(self):
        dog = self.make()
        self.run_checks(dog, 6)
        for command in self.supervisor.commands:
            self.assertEqual(command[:3], ["supervisorctl", "-c", "/etc/supervisor/supervisord.conf"])
            self.assertEqual(command[-1], "thunderbird")
            self.assertIn(command[3], ("status", "restart"))
            self.assertEqual(len(command), 5)

    def test_every_decision_is_one_json_line_and_never_contains_the_token(self):
        self.write_connection()
        dog = self.make()
        self.run_checks(dog, 2)
        self.connection.unlink()
        self.run_checks(dog, 3)
        self.assertEqual(len(self.lines), 5)
        for line in self.lines:
            self.assertNotIn("\n", line)
            entry = json.loads(line)
            self.assertEqual(entry["program"], "thunderbird")
            self.assertNotIn("SECRET-TOKEN-VALUE", line)

    def test_supervisorctl_failure_is_logged_and_survived(self):
        def broken(command, **kwargs):
            raise FileNotFoundError("supervisorctl")
        dog = self.make(run=broken)
        dog.check()
        self.assertEqual(self.decisions(), ["skip"])

    def test_failing_restart_is_logged_with_its_exit_code(self):
        self.supervisor.restart_returncode = 7
        dog = self.make()
        self.run_checks(dog, 3)
        entry = json.loads(self.lines[-1])
        self.assertEqual((entry["decision"], entry["returncode"]), ("restart", 7))

    def test_serve_loop_survives_an_unexpected_error_and_sleeps_between_checks(self):
        dog = self.make()
        calls = []
        original = dog.check

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            original()

        dog.check = flaky

        def sleep(seconds):
            self.assertEqual(seconds, 30)
            if len(calls) >= 3:
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            dog.serve(sleep=sleep)
        self.assertEqual(self.decisions()[0], "error")
        self.assertEqual(len(calls), 3)


class ConfigurationTests(unittest.TestCase):
    def test_the_fragment_runs_the_watchdog_as_root_and_does_not_retry_a_disabled_one(self):
        programs = configparser.ConfigParser(interpolation=None)
        programs.read(ROOT / "etc/supervisor/conf.d/malrunar-thunderbird-watchdog.conf")
        section = programs["program:thunderbird-watchdog"]
        self.assertEqual(section["user"], "root")
        self.assertEqual(section["command"], "/opt/malrunar/thunderbird/bin/malrunar-thunderbird-watchdog")
        self.assertEqual((section["autorestart"], section["exitcodes"], section["startsecs"]), ("unexpected", "0", "0"))

    def test_it_does_nothing_unless_enabled(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith("MALRUNAR_")}
        result = subprocess.run([sys.executable, str(ROOT / "bin/malrunar-thunderbird-watchdog")], env=env, timeout=20)
        self.assertEqual(result.returncode, 0)

    def test_run_files_are_cleared_before_thunderbird_starts(self):
        script = (ROOT / "bin/malrunar-thunderbird").read_text()
        self.assertLess(script.index("tb_clear_run_files"), script.index('"$TB_APP/thunderbird" --no-remote'))
        with tempfile.TemporaryDirectory() as folder:
            connection, marker = Path(folder, "connection.json"), Path(folder, "run", "signed-out")
            connection.write_text("{}")
            env = {"PATH": os.environ["PATH"], "MALRUNAR_THUNDERBIRD_MCP_CONNECTION_FILE": str(connection),
                   "MALRUNAR_THUNDERBIRD_SIGNED_OUT_MARKER": str(marker)}
            command = ["bash", "-c", f'set -eu; . "{ROOT}/lib/common.sh"; tb_clear_run_files']
            subprocess.run(command, env=env, check=True)
            self.assertTrue(connection.exists(), "the connection file is only cleared when asked")
            marker.write_text("old")
            subprocess.run(command, env={**env, "MALRUNAR_THUNDERBIRD_CLEAR_CONNECTION_FILE": "1"}, check=True)
            self.assertFalse(connection.exists() or marker.exists())

    def test_a_rejected_token_writes_the_marker_and_output_passes_through(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder, "signed-out")
            command = ["bash", "-c", f'set -eu; . "{ROOT}/lib/common.sh"; tb_watch_sign_out "{marker}"']
            result = subprocess.run(command, input="hello\n", capture_output=True, text=True, check=True)
            self.assertEqual((result.stderr, marker.exists()), ("hello\n", False))
            subprocess.run(command, input="mailnews.oauth: error invalid_grant", capture_output=True, text=True, check=True)
            self.assertRegex(marker.read_text(), r"^\d{4}-\d\d-\d\dT")


if __name__ == "__main__":
    unittest.main()
