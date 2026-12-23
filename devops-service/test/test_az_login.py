"""The az-login endpoint with fake processes and loopback only: no az, no cloud, no credential."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from malrunar_devops import az_login

TOKEN = "t" * 40
AZ = "/usr/bin/az"
TENANT = "tenant.example.invalid"


def token_file(directory, text=TOKEN + "\n", mode=0o600):
    path = Path(directory) / "service-token"
    path.write_text(text)
    path.chmod(mode)
    return str(path)


class FakeProcess:
    def __init__(self, lines, rc=0, hold=None):
        self.stdout = iter(lines)
        self.rc, self.hold = rc, hold
        self.killed = self.waited = False
        self.returncode = None

    def wait(self, timeout=None):
        if self.hold:
            self.hold.wait(5)
        self.waited, self.returncode = True, self.rc
        return self.rc

    def poll(self):
        return self.returncode if self.waited else None

    def kill(self):
        self.killed = True


class Completed:
    def __init__(self, returncode, stderr=""):
        self.returncode, self.stderr = returncode, stderr


def finished(login, state, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if login.snapshot()["state"] == state:
            return True
        time.sleep(0.01)
    return False


# The fake pid is 0 for process.pid, so the tests must never reach os.killpg with a FakeProcess: they end with waited=True.
class LoginTests(unittest.TestCase):
    def login(self, process):
        self.seen = []

        def popen(command, **kwargs):
            self.seen.append((command, kwargs))
            return process
        return az_login.Login(TENANT, popen=popen, binary=lambda: AZ)

    def test_code_is_parsed_and_only_fixed_fields_are_exposed(self):
        hold = threading.Event()
        login = self.login(FakeProcess([
            "WARNING: account someone@example.invalid secret-token-value\n",
            "To sign in, open the page https://example.invalid/device and enter the code AB12CD34 to authenticate.\n",
        ], hold=hold))
        self.assertTrue(login.start())
        self.assertTrue(finished(login, "waiting"))
        self.assertEqual(login.snapshot(), {"state": "waiting", "code": "AB12CD34"})
        self.assertFalse(login.start())  # one login at a time
        hold.set()
        self.assertTrue(finished(login, "complete"))
        self.assertEqual(login.snapshot(), {"state": "complete", "code": ""})

    def test_command_is_the_fixed_device_code_login_without_account_output(self):
        login = self.login(FakeProcess([]))
        login.start()
        self.assertTrue(finished(login, "complete"))
        command, kwargs = self.seen[0]
        self.assertEqual(command, [AZ, "login", "--use-device-code", "--tenant", TENANT,
                                   "--allow-no-subscriptions", "-o", "none"])
        self.assertEqual(kwargs["env"]["AZURE_CORE_LOGIN_EXPERIENCE_V2"], "off")
        self.assertIs(kwargs["start_new_session"], True)

    def test_failure_and_missing_binary_are_reported_without_output(self):
        login = self.login(FakeProcess(["boom secret\n"], rc=1))
        login.start()
        self.assertTrue(finished(login, "failed"))
        self.assertEqual(login.snapshot(), {"state": "failed", "code": ""})
        missing = az_login.Login(TENANT, binary=lambda: None)
        missing.start()
        self.assertTrue(finished(missing, "failed"))


class ResourceBoundTests(unittest.TestCase):
    def test_a_thread_that_cannot_start_never_leaves_the_login_stuck_in_starting(self):
        login = az_login.Login(TENANT, popen=lambda *a, **k: FakeProcess([]), binary=lambda: AZ)
        with patch.object(az_login.threading, "Thread", side_effect=RuntimeError("can't start new thread")):
            self.assertFalse(login.start())
        self.assertEqual(login.snapshot(), {"state": "failed", "code": ""})
        self.assertTrue(login.start())  # and the next request can try again
        self.assertTrue(finished(login, "complete"))

    def test_no_login_starts_when_the_process_already_has_too_many_threads(self):
        login = az_login.Login(TENANT, popen=lambda *a, **k: FakeProcess([]), binary=lambda: AZ)
        with patch.object(az_login.threading, "active_count", return_value=az_login.THREAD_CAP):
            self.assertFalse(login.start())
        self.assertEqual(login.snapshot()["state"], "failed")

    @unittest.skipUnless(os.name == "posix", "process groups")
    def test_run_group_kills_the_whole_group_on_a_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            pidfile = Path(directory) / "child.pid"
            with self.assertRaises(subprocess.TimeoutExpired):
                az_login.run_group(["sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait"], 1,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            child = int(pidfile.read_text())
            end = time.monotonic() + 5
            while time.monotonic() < end:
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    return
                # A killed grandchild can linger as a zombie until the container's init reaps it.
                stat = Path(f"/proc/{child}/stat")
                if stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    return
                time.sleep(0.05)
            self.fail("the grandchild of a timed-out az outlived it")

    def test_run_group_returns_the_exit_status_and_stderr(self):
        result = az_login.run_group(["sh", "-c", "echo oops >&2; exit 3"], 5, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True)
        self.assertEqual((result.returncode, result.stderr.strip()), (3, "oops"))

    def test_requests_in_flight_are_capped_and_an_idle_connection_is_dropped(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(az_login, "REQUEST_TIMEOUT", 0.5):
            server = az_login.make_server(az_login.Login(TENANT, binary=lambda: None), token_file(directory),
                                          port=0, limit=1)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                stuck = socket.create_connection(("127.0.0.1", port))  # takes the only slot and says nothing
                time.sleep(0.1)
                second = socket.create_connection(("127.0.0.1", port), timeout=5)
                self.assertTrue(second.recv(100).startswith(b"HTTP/1.0 503"))
                second.close()
                time.sleep(1.0)  # the idle connection times out and frees the slot
                request = urllib.request.Request(f"http://127.0.0.1:{port}/az-login",
                                                 headers={"Authorization": f"Bearer {TOKEN}"})
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                stuck.close()
            finally:
                server.shutdown()
                server.server_close()


class TokenProbeTests(unittest.TestCase):
    def probe(self, result, **extra):
        self.calls = []

        def run(command, **kwargs):
            self.calls.append((command, kwargs))
            if isinstance(result, Exception):
                raise result
            return result
        return az_login.TokenProbe(TENANT, run=run, binary=lambda: AZ, **extra)

    def test_command_never_lets_the_token_out_of_the_process(self):
        probe = self.probe(Completed(0))
        self.assertEqual(probe.check(), {"state": "ok"})
        command, kwargs = self.calls[0]
        self.assertEqual(command, [AZ, "account", "get-access-token", "--tenant", TENANT,
                                   "--resource", az_login.DEVOPS_RESOURCE, "-o", "none"])
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)

    def test_another_audience_can_be_probed(self):
        probe = self.probe(Completed(0), resource="api://other.example.invalid")
        self.assertEqual(probe.check(), {"state": "ok"})
        command = self.calls[0][0]
        self.assertEqual(command[command.index("--resource") + 1], "api://other.example.invalid")

    def test_failures_are_classified_and_az_text_is_never_returned(self):
        secret = "SECRET-DETAIL someone@example.invalid"
        cases = {
            "AADSTS700082: The refresh token has expired due to inactivity. " + secret: "expired",
            "ERROR: Please run 'az login' to setup account. " + secret: "signed_out",
            "something else entirely " + secret: "unknown",
        }
        for text, state in cases.items():
            self.assertEqual(self.probe(Completed(1, text)).check(), {"state": state})
        self.assertEqual(self.probe(subprocess.TimeoutExpired("az", 30)).check(), {"state": "unknown"})
        self.assertEqual(az_login.TokenProbe(TENANT, binary=lambda: None).check(), {"state": "unknown"})

    def test_result_is_cached_for_the_ttl(self):
        now = [100.0]
        probe = self.probe(Completed(0), clock=lambda: now[0], ttl=60)
        probe.check()
        probe.check()
        self.assertEqual(len(self.calls), 1)
        now[0] += 61
        probe.check()
        self.assertEqual(len(self.calls), 2)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.hold = threading.Event()
        process = FakeProcess(["enter the code ZZ99YY88 to authenticate\n"], hold=self.hold)
        self.login = az_login.Login(TENANT, popen=lambda *a, **k: process, binary=lambda: AZ)
        probe = az_login.TokenProbe(TENANT, run=lambda *a, **k: Completed(0), binary=lambda: AZ)
        other = az_login.TokenProbe(TENANT, run=lambda *a, **k: Completed(1, "AADSTS700082 expired"),
                                    binary=lambda: AZ, resource="api://other.example.invalid")
        self.server = az_login.make_server(self.login, token_file(self.directory.name), port=0, token_probe=probe,
                                           scope_probes={"other": other})
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.hold.set)

    def call(self, method, token=TOKEN, path="/az-login"):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method,
                                         data=b"{}" if method == "POST" else None,
                                         headers={"Authorization": f"Bearer {token}"} if token else {})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.load(error)

    def test_token_is_required_and_compared_exactly(self):
        for token in (None, "", "wrong", TOKEN + "x", TOKEN[:-1]):
            self.assertEqual(self.call("POST", token)[0], 401)
            self.assertEqual(self.call("GET", token)[0], 401)
        self.assertEqual(self.login.snapshot()["state"], "idle")
        self.assertEqual(self.call("GET", path="/other")[0], 404)

    def test_az_token_needs_the_service_token_and_reports_only_a_state(self):
        for token in (None, "wrong"):
            self.assertEqual(self.call("GET", token, "/az-token")[0], 401)
        self.assertEqual(self.call("GET", path="/az-token"), (200, {"state": "ok"}))
        self.assertEqual(self.call("POST", path="/az-token")[0], 404)  # a probe never starts a login

    def test_az_token_scope_picks_a_fixed_probe_and_refuses_anything_else(self):
        self.assertEqual(self.call("GET", path="/az-token?scope=other"), (200, {"state": "expired"}))
        self.assertEqual(self.call("GET", path="/az-token")[1], {"state": "ok"})
        for query in ("scope=unknown", "scope=", "x=1", "scope=other&x=1"):
            self.assertEqual(self.call("GET", path="/az-token?" + query)[0], 400)
        self.assertEqual(self.call("GET", None, "/az-token?scope=other")[0], 401)
        self.assertEqual(self.call("GET", path="/az-login?scope=other")[0], 404)

    def test_post_returns_the_code_and_get_reports_progress(self):
        status, body = self.call("POST")
        self.assertEqual((status, body), (200, {"state": "waiting", "code": "ZZ99YY88"}))
        self.assertEqual(self.call("POST")[1]["code"], "ZZ99YY88")  # joins the running login
        self.hold.set()
        self.assertTrue(finished(self.login, "complete"))
        self.assertEqual(self.call("GET"), (200, {"state": "complete", "code": ""}))


class SettingsTests(unittest.TestCase):
    def test_a_missing_empty_or_shared_token_file_never_authorizes(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(az_login.authorized("Bearer x", str(Path(directory) / "none")))
            self.assertFalse(az_login.authorized("Bearer ", token_file(directory, "\n")))
            self.assertFalse(az_login.authorized(f"Bearer {TOKEN}", token_file(directory, mode=0o644)))
            self.assertTrue(az_login.authorized(f"Bearer {TOKEN}", token_file(directory)))

    def test_ensure_started_names_what_is_missing_and_never_raises(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(az_login, "_server", None):
            good = {"MALRUNAR_DEVOPS_TOKEN_FILE": token_file(directory)}
            for environment, tenant, named in (
                    ({}, TENANT, "MALRUNAR_DEVOPS_TOKEN_FILE"),
                    (good, "--debug", "tenant"),
                    (good, None, "tenant"),
                    ({**good, "MALRUNAR_DEVOPS_AZ_LOGIN_PORT": "x"}, TENANT, "MALRUNAR_DEVOPS_AZ_LOGIN_PORT")):
                with patch.dict(os.environ, environment, clear=True), patch("sys.stderr") as stderr:
                    self.assertFalse(az_login.ensure_started(tenant))
                self.assertIn(named, "".join(call.args[0] for call in stderr.write.call_args_list))

    def test_ensure_started_survives_no_thread_and_a_bad_scopes_table_and_frees_the_port(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(az_login, "_server", None), \
                patch("sys.stderr"):
            free = socket.socket()
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
            free.close()
            environment = {"MALRUNAR_DEVOPS_TOKEN_FILE": token_file(directory),
                           "MALRUNAR_DEVOPS_AZ_LOGIN_PORT": str(port)}
            with patch.dict(os.environ, environment, clear=True):
                self.assertFalse(az_login.ensure_started(TENANT, scopes=["not a table"]))
                with patch.object(az_login.threading, "Thread", side_effect=RuntimeError("can't start new thread")):
                    self.assertFalse(az_login.ensure_started(TENANT))
            self.assertIsNone(az_login._server)
            with socket.socket() as again:  # the listener that could not be served was closed
                again.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                again.bind(("127.0.0.1", port))


if __name__ == "__main__":
    unittest.main()
