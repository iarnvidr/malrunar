"""Tests for bin/malrunar-work-browser-prepare: a temporary profile and a stand-in /proc.

  python3 -m unittest discover -s work-browser/test
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parent.parent / "bin/malrunar-work-browser-prepare"
LOADER = importlib.machinery.SourceFileLoader("work_browser_prepare", str(SCRIPT))
prepare = importlib.util.module_from_spec(importlib.util.spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(prepare)

EXT = "helper@example.invalid"
ASKED = {"MALRUNAR_WORK_BROWSER_GRANT_EXTENSION": EXT, "MALRUNAR_WORK_BROWSER_GRANT_PERMISSIONS": "find",
         "MALRUNAR_WORK_BROWSER_GRANT_ORIGINS": "<all_urls>", "MALRUNAR_WORK_BROWSER_ALLOW_MEDIA": "1"}
OTHER = {"other@example.invalid": {"permissions": ["tabs"], "origins": ["https://x.example.invalid/*"], "data_collection": ["none"]},
         "zzz@example.invalid": {"permissions": [], "origins": [], "data_collection": []}}
LIMITED = {"permissions": [], "origins": ["http://127.0.0.1/*", "https://search.example.invalid/*"], "data_collection": []}


class ProfileCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.profile = self.root / "browser-profile"
        self.profile.mkdir()
        self.proc = self.root / "proc"
        self.proc.mkdir()  # an empty /proc: no process holds anything unless a test adds one
        self.prefs = self.profile / "extension-preferences.json"
        self.user_js = self.profile / "user.js"

    def write_prefs(self, data, mode=0o600):
        self.prefs.write_text(json.dumps({EXT: LIMITED, **OTHER} if data is None else data))
        self.prefs.chmod(mode)

    def add_process(self, pid, command):
        (self.proc / str(pid)).mkdir()
        (self.proc / str(pid) / "cmdline").write_bytes(b"\0".join(part.encode() for part in command) + b"\0")

    def run_prepare(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            prepare.prepare(self.profile, self.proc, ASKED)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def preferences(self):
        return json.loads(self.prefs.read_text())


class GrantTests(ProfileCase):
    def test_merge_adds_find_and_all_urls_and_keeps_everything_else(self):
        self.write_prefs(None)
        steps = {entry["step"]: entry for entry in self.run_prepare()}
        self.assertEqual(steps["extension-permissions"]["result"], "merged")
        data = self.preferences()
        self.assertEqual(data[EXT]["permissions"], ["find"])
        self.assertEqual(data[EXT]["origins"], ["http://127.0.0.1/*", "https://search.example.invalid/*", "<all_urls>"])
        self.assertEqual(data[EXT]["data_collection"], [])
        for key, value in OTHER.items():
            self.assertEqual(data[key], value)
        self.assertEqual(list(data), [EXT, *OTHER])  # same entries, same order

    def test_existing_permissions_are_extended_not_replaced(self):
        self.write_prefs({EXT: {"permissions": ["clipboardRead"], "origins": ["https://a.example/*"], "data_collection": ["x"]}})
        self.run_prepare()
        self.assertEqual(self.preferences()[EXT], {"permissions": ["clipboardRead", "find"],
                                             "origins": ["https://a.example/*", "<all_urls>"], "data_collection": ["x"]})

    def test_a_missing_tail_entry_is_created(self):
        self.write_prefs(OTHER)
        self.run_prepare()
        self.assertEqual(self.preferences()[EXT], {"permissions": ["find"], "origins": ["<all_urls>"], "data_collection": []})
        self.assertEqual(self.preferences()["other@example.invalid"], OTHER["other@example.invalid"])

    def test_idempotent_without_any_write_once_everything_is_in_place(self):
        self.write_prefs(None)
        self.run_prepare()
        before, mtime = self.prefs.read_bytes(), self.prefs.stat().st_mtime_ns
        with patch.object(prepare, "atomic_write") as write:
            results = [entry["result"] for entry in self.run_prepare()]
        write.assert_not_called()
        self.assertEqual(results, ["unchanged", "unchanged"])
        self.assertEqual((self.prefs.read_bytes(), self.prefs.stat().st_mtime_ns), (before, mtime))

    def test_missing_or_malformed_file_is_left_alone_and_logged(self):
        steps = {entry["step"]: entry for entry in self.run_prepare()}
        self.assertEqual(steps["extension-permissions"]["result"], "skipped")
        self.assertFalse(self.prefs.exists())
        for content in ("{not json", "[]", '{"%s": "text"}' % EXT, '{"%s": {"origins": "x"}}' % EXT):
            self.prefs.write_text(content)
            steps = {entry["step"]: entry for entry in self.run_prepare()}
            self.assertEqual(steps["extension-permissions"]["result"], "skipped", content)
            self.assertEqual(self.prefs.read_text(), content)

    def test_lock_symlink_naming_a_running_firefox_skips_the_edit(self):
        self.write_prefs(None)
        before = self.prefs.read_bytes()
        os.symlink("127.0.0.1:+4321", self.profile / "lock")
        self.add_process(4321, ["/opt/example/firefox/firefox", "--profile", str(self.profile)])
        steps = {entry["step"]: entry for entry in self.run_prepare()}
        self.assertEqual(steps["extension-permissions"]["result"], "skipped")
        self.assertIn("lock", steps["extension-permissions"]["reason"])
        self.assertEqual(self.prefs.read_bytes(), before)

    def test_stale_lock_from_a_dead_or_reused_pid_does_not_block(self):
        self.write_prefs(None)
        os.symlink("127.0.0.1:+4321", self.profile / "lock")
        self.assertEqual({e["step"]: e["result"] for e in self.run_prepare()}["extension-permissions"], "merged")  # pid gone
        self.write_prefs(None)
        self.add_process(4321, ["/usr/bin/sleep", "100"])  # the pid now belongs to something that is not Firefox
        self.assertEqual({e["step"]: e["result"] for e in self.run_prepare()}["extension-permissions"], "merged")

    def test_process_using_the_profile_skips_the_edit(self):
        self.write_prefs(None)
        self.add_process(777, ["/opt/example/firefox/firefox", "-profile", str(self.profile), "-purgecaches"])
        steps = {entry["step"]: entry for entry in self.run_prepare()}
        self.assertEqual(steps["extension-permissions"]["result"], "skipped")
        self.assertIn("777", steps["extension-permissions"]["reason"])

    def test_a_firefox_on_another_profile_does_not_block(self):
        self.write_prefs(None)
        self.add_process(777, ["/opt/example/firefox/firefox", "-profile", str(self.root / "other")])
        self.assertEqual({e["step"]: e["result"] for e in self.run_prepare()}["extension-permissions"], "merged")

    def test_held_parentlock_skips_the_edit(self):
        self.write_prefs(None)
        parentlock = self.profile / ".parentlock"
        parentlock.write_text("")
        # POSIX locks belong to a process: hold it from a child, as Firefox would.
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import fcntl,sys,time;f=open(sys.argv[1],'r+');fcntl.lockf(f,fcntl.LOCK_EX);"
                                   "print('locked',flush=True);time.sleep(30)", str(parentlock)],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "locked")
        steps = {entry["step"]: entry for entry in self.run_prepare()}
        self.assertEqual(steps["extension-permissions"]["result"], "skipped")
        self.assertIn("parentlock", steps["extension-permissions"]["reason"])
        holder.kill()
        holder.wait()
        self.assertEqual({e["step"]: e["result"] for e in self.run_prepare()}["extension-permissions"], "merged")

    def test_mode_is_preserved_and_the_write_is_atomic(self):
        self.write_prefs(None, mode=0o640)
        inode = self.prefs.stat().st_ino
        replaced = []
        real_replace = os.replace

        def spy(source, target):
            replaced.append((Path(source).name, Path(target).name, Path(source).read_text()))
            real_replace(source, target)

        with patch.object(prepare.os, "replace", spy):
            self.run_prepare()
        self.assertEqual(stat.S_IMODE(self.prefs.stat().st_mode), 0o640)
        extension_replaces = [item for item in replaced if item[1] == "extension-preferences.json"]
        self.assertEqual(len(extension_replaces), 1)
        self.assertTrue(extension_replaces[0][0].endswith(".tmp"))
        self.assertIn("<all_urls>", extension_replaces[0][2])  # the complete new content was in place before the rename
        self.assertNotEqual(self.prefs.stat().st_ino, inode)  # a new file replaced it, never an in-place rewrite
        self.assertEqual([p.name for p in self.profile.iterdir() if p.name.endswith(".tmp")], [])

    def test_failed_write_leaves_the_original_and_no_temporary_file(self):
        self.write_prefs(None)
        before = self.prefs.read_bytes()
        with patch.object(prepare.os, "replace", side_effect=OSError("disk full")):
            results = {entry["step"]: entry for entry in self.run_prepare()}
        self.assertEqual(results["extension-permissions"]["result"], "error")
        self.assertEqual(self.prefs.read_bytes(), before)
        self.assertEqual([p.name for p in self.profile.iterdir() if p.name.endswith(".tmp")], [])


class UserJsTests(ProfileCase):
    WANTED = ['user_pref("permissions.default.camera", 1);', 'user_pref("permissions.default.microphone", 1);',
              'user_pref("media.navigator.permission.disabled", true);']

    def test_new_user_js_gets_the_three_preferences(self):
        self.run_prepare()
        text = self.user_js.read_text()
        for line in self.WANTED:
            self.assertEqual(text.count(line), 1)

    def test_existing_content_is_kept_and_conflicting_lines_are_removed(self):
        self.user_js.write_text('user_pref("keep.me", "yes");\n// a comment\n'
                                'user_pref("permissions.default.camera", 2);\n'
                                'pref("media.navigator.permission.disabled", false);\n'
                                'user_pref("also.keep", 5);\n')
        self.run_prepare()
        text = self.user_js.read_text()
        for line in ('user_pref("keep.me", "yes");', "// a comment", 'user_pref("also.keep", 5);'):
            self.assertEqual(text.count(line), 1)
        self.assertNotIn('"permissions.default.camera", 2', text)
        self.assertNotIn('false', text)
        for line in self.WANTED:
            self.assertEqual(text.count(line), 1)
        self.assertTrue(text.rstrip().endswith(prepare.END))  # nothing after the block can override it

    def test_idempotent_and_stable_over_many_starts(self):
        self.user_js.write_text('user_pref("keep.me", "yes");\n')
        self.run_prepare()
        first = self.user_js.read_text()
        for _ in range(3):
            self.run_prepare()
        self.assertEqual(self.user_js.read_text(), first)
        self.assertEqual(first.count(prepare.BEGIN), 1)

    def test_unterminated_block_keeps_the_lines_after_it(self):
        self.user_js.write_text(f'{prepare.BEGIN}\nuser_pref("keep.me", 1);\n')
        self.run_prepare()
        text = self.user_js.read_text()
        self.assertIn('user_pref("keep.me", 1);', text)
        self.assertEqual(text.count(prepare.BEGIN), 1)
        self.assertEqual(text.count(prepare.END), 1)

    def test_user_js_mode_is_preserved(self):
        self.user_js.write_text('user_pref("keep.me", 1);\n')
        self.user_js.chmod(0o600)
        self.run_prepare()
        self.assertEqual(stat.S_IMODE(self.user_js.stat().st_mode), 0o600)

    def test_user_js_is_written_even_while_firefox_holds_the_profile(self):
        os.symlink("127.0.0.1:+4321", self.profile / "lock")
        self.add_process(4321, ["/opt/example/firefox/firefox"])
        self.write_prefs(None)
        steps = {entry["step"]: entry["result"] for entry in self.run_prepare()}
        self.assertEqual(steps, {"extension-permissions": "skipped", "user-js": "written"})


class NeverFailsTests(ProfileCase):
    def test_missing_profile_directory_is_logged_and_survived(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            prepare.prepare(self.root / "does-not-exist", self.proc, ASKED)
        self.assertEqual(json.loads(out.getvalue())["result"], "skipped")

    def test_unexpected_errors_are_contained_per_step(self):
        with patch.object(prepare, "grant_permissions", side_effect=RuntimeError("boom")):
            steps = {entry["step"]: entry for entry in self.run_prepare()}
        self.assertEqual(steps["extension-permissions"], {**steps["extension-permissions"], "result": "error", "error": "RuntimeError"})
        self.assertEqual(steps["user-js"]["result"], "written")  # the other step still ran

    def test_main_returns_zero_even_when_everything_is_broken(self):
        with patch.object(prepare, "prepare", side_effect=RuntimeError("boom")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(prepare.main([str(self.profile)]), 0)

    def test_script_runs_as_a_program_exits_zero_and_logs_json_lines(self):
        self.write_prefs(None)
        result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.profile)], capture_output=True, text=True,
                                timeout=60, env=ASKED)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([line["step"] for line in lines], ["extension-permissions", "user-js"])
        result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(self.root / "missing")], capture_output=True,
                                text=True, timeout=60, env=ASKED)
        self.assertEqual(result.returncode, 0)

    def test_profile_defaults_to_the_environment_then_the_home_directory(self):
        seen = []
        with patch.object(prepare, "prepare", side_effect=lambda profile: seen.append(str(profile))):
            with patch.dict(os.environ, {"MALRUNAR_WORK_BROWSER_PROFILE_DIR": "/somewhere/profile"}):
                prepare.main([])
            with patch.dict(os.environ, {"HOME": "/home/someone"}, clear=True):
                prepare.main([])
        self.assertEqual(seen, ["/somewhere/profile", "/home/someone/.config/malrunar-work-browser/profile"])


class WiringTests(unittest.TestCase):
    def test_nothing_is_touched_unless_asked(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()) as out:
            prepare.prepare(folder, env={})
            self.assertEqual((os.listdir(folder), out.getvalue()), ([], ""))

    def test_the_launcher_runs_it_best_effort_before_firefox_starts(self):
        text = SCRIPT.with_name("malrunar-work-browser").read_text()
        self.assertLess(text.index("malrunar-work-browser-prepare"), text.index('"$WB_FIREFOX" -profile'))
        line = next(line for line in text.splitlines() if 'malrunar-work-browser-prepare" "$profile"' in line)
        self.assertTrue(line.strip().startswith("timeout ") and line.endswith("|| true"), line)
        self.assertTrue(SCRIPT.stat().st_mode & stat.S_IXUSR)


if __name__ == "__main__":
    unittest.main()
