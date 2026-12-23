"""The relay and its client over loopback, with small Python programs as children."""
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from malrunar_devops import relay

CLIENT = Path(__file__).resolve().parents[1] / "src/malrunar_devops/relay_client.py"
TOKEN = "t" * 40
ECHO = "import sys\nfor line in sys.stdin:\n    sys.stdout.write(line)\n    sys.stdout.flush()\n"
SLEEPER = ("import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\n"
           "print('started', flush=True)\ntime.sleep(60)\n")
ENVIRONMENT = "import os, sys\nprint(os.environ.get('PROBE', '-'), os.getcwd(), flush=True)\nsys.stdin.read()\n"
BIGGER = "import sys\nsys.stdout.write('x' * 1500000 + '\\n')\n"


def python(code, *args):
    return relay.Program(lambda: [sys.executable, "-c", code, *args])


def read_until(connection, marker, limit=4_000_000):
    data = b""
    while marker not in data and len(data) < limit:
        chunk = connection.recv(65536)
        if not chunk:
            break
        data += chunk
    return data


class RelayCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.token_file = self.write_token("service-token", TOKEN)

    def write_token(self, name, token):
        path = Path(self.tmp.name) / name
        path.write_text(token + "\n")
        path.chmod(0o600)
        return str(path)

    def serve(self, programs=None, token_file=None, **options):
        options.setdefault("default", "echo")
        server = relay.Relay(("127.0.0.1", 0), programs or {"echo": python(ECHO)}, token_file or self.token_file,
                             **options)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def connect(self, server, line=None, name=""):
        connection = socket.create_connection(server.server_address, timeout=10)
        self.addCleanup(connection.close)
        if line is None:
            line = f"MALRUNAR-RELAY {TOKEN}{' ' if name else ''}{name}\n".encode()
        connection.sendall(line)
        return connection

    def refused(self, connection):
        try:
            return connection.recv(100) == b""
        except ConnectionResetError:  # closed with unread input: also "nothing"
            return True


class RelayTests(RelayCase):
    def test_an_authenticated_connection_is_a_stdio_pipe_to_a_fresh_program(self):
        connection = self.connect(self.serve())
        self.assertEqual(connection.recv(3), b"OK\n")
        connection.sendall(b"hello\n")
        self.assertEqual(read_until(connection, b"\n"), b"hello\n")

    def test_the_name_picks_the_program_and_no_name_means_the_default(self):
        server = self.serve({"one": python("print('one')"), "two": python("print('two')")}, default="one")
        for name, expected in (("", b"one"), ("one", b"one"), ("two", b"two")):
            self.assertEqual(read_until(self.connect(server, name=name), expected + b"\n"), b"OK\n" + expected + b"\n")

    def test_without_a_default_a_name_is_required(self):
        server = self.serve(default=None)
        self.assertTrue(self.refused(self.connect(server)))
        self.assertEqual(self.connect(server, name="echo").recv(3), b"OK\n")

    def test_wrong_unknown_or_malformed_greetings_get_nothing(self):
        server = self.serve()
        token = TOKEN.encode()
        for line in (b"MALRUNAR-RELAY wrong\n", b"MALRUNAR-RELAY \n", b"hello\n", b"OTHER " + token + b"\n",
                     b"MALRUNAR-RELAY " + b"x" * 500 + b"\n", b"MALRUNAR-RELAY " + token[:-1] + b"\n",
                     b"MALRUNAR-RELAY " + token + b" nope\n", b"MALRUNAR-RELAY " + token + b" ECHO\n",
                     b"MALRUNAR-RELAY " + token + b"  echo\n", b"MALRUNAR-RELAY " + token + b" echo extra\n",
                     b"MALRUNAR-RELAY " + token + b" \xff\n", b"MALRUNAR-RELAY wrong echo\n"):
            self.assertTrue(self.refused(self.connect(server, line)), line[:40])

    def test_the_greeting_word_is_configurable(self):
        server = self.serve(greeting="EXAMPLE-RELAY")
        self.assertTrue(self.refused(self.connect(server)))
        connection = self.connect(server, b"EXAMPLE-RELAY " + TOKEN.encode() + b"\n")
        self.assertEqual(connection.recv(3), b"OK\n")

    def test_an_empty_or_shared_token_file_never_authenticates(self):
        server = self.serve()
        Path(self.token_file).chmod(0o644)
        self.assertTrue(self.refused(self.connect(server)))
        Path(self.token_file).chmod(0o600)
        Path(self.token_file).write_text("")
        self.assertTrue(self.refused(self.connect(server)))

    def test_a_silent_client_is_dropped(self):
        with patch.object(relay, "HANDSHAKE_TIMEOUT", 0.3):
            connection = self.connect(self.serve(), b"")
            self.assertEqual(connection.recv(10), b"")

    def test_a_setup_gives_the_child_its_environment_and_directory(self):
        work = os.path.realpath(self.tmp.name)
        with_setup = relay.Program(lambda: [sys.executable, "-c", ENVIRONMENT],
                                   lambda: ({"PROBE": "own-environment"}, work))
        server = self.serve({"own": with_setup, "plain": python(ENVIRONMENT)}, default="plain")
        with patch.dict(os.environ, {"PROBE": "inherited"}):
            self.assertIn(f"own-environment {work}\n".encode(), read_until(self.connect(server, name="own"), work.encode() + b"\n"))
            self.assertIn(b"OK\ninherited ", read_until(self.connect(server, name="plain"), b"inherited "))

    def test_a_program_that_cannot_be_set_up_closes_the_connection_before_ok(self):
        def fail():
            raise ValueError("bad setting")
        server = self.serve({"echo": relay.Program(fail), "other": relay.Program(lambda: ["x"], fail)})
        self.assertTrue(self.refused(self.connect(server)))
        self.assertTrue(self.refused(self.connect(server, name="other")))

    def test_closing_the_connection_stops_the_child_even_if_it_ignores_its_input(self):
        pidfile = Path(self.tmp.name) / "pid"
        with patch.object(relay, "REAP_WAIT", 0.3):
            server = self.serve({"echo": python(SLEEPER, str(pidfile))})
            connection = self.connect(server)
            self.assertEqual(read_until(connection, b"started\n"), b"OK\nstarted\n")
            pid = int(pidfile.read_text())
            os.kill(pid, 0)
            connection.close()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                os.kill(pid, signal.SIGKILL)
                self.fail("the child outlived its connection")

    def test_the_child_ending_ends_the_connection(self):
        connection = self.connect(self.serve({"echo": python("print('bye')")}))
        self.assertEqual(read_until(connection, b"bye\n"), b"OK\nbye\n")
        self.assertEqual(connection.recv(10), b"")

    def test_connections_are_capped_and_a_slot_is_freed_when_one_ends(self):
        server = self.serve(limit=1)
        first = self.connect(server)
        self.assertEqual(first.recv(3), b"OK\n")
        second = socket.create_connection(server.server_address, timeout=5)
        self.addCleanup(second.close)
        self.assertEqual(second.recv(10), b"BUSY\n")
        first.close()
        for _ in range(100):
            if self.connect(server).recv(10).startswith(b"OK"):
                break
            time.sleep(0.05)
        else:
            self.fail("the slot was never freed")

    def test_large_messages_pass_through_whole(self):
        connection = self.connect(self.serve({"echo": python(BIGGER)}))
        data = b""
        while chunk := connection.recv(1 << 20):
            data += chunk
        self.assertEqual(data, b"OK\n" + b"x" * 1_500_000 + b"\n")

    def test_the_table_and_the_settings_are_validated(self):
        for programs, options in (({}, {}), ({"Bad Name": python(ECHO)}, {}), ({"echo": python(ECHO)}, {"default": "x"}),
                                  ({"echo": python(ECHO)}, {"greeting": "two words"}),
                                  ({"echo": python(ECHO)}, {"limit": 0})):
            with self.assertRaises(ValueError):
                relay.Relay(("127.0.0.1", 0), programs, self.token_file, **options)

    def test_ensure_started_names_what_is_wrong_and_never_raises(self):
        busy = socket.socket()
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        self.addCleanup(busy.close)
        good = {"MALRUNAR_DEVOPS_TOKEN_FILE": self.token_file}
        cases = (({}, "MALRUNAR_DEVOPS_TOKEN_FILE"),
                 ({**good, "MALRUNAR_DEVOPS_RELAY_PORT": "x"}, "MALRUNAR_DEVOPS_RELAY_PORT"),
                 ({**good, "MALRUNAR_DEVOPS_RELAY_MAX_CONNECTIONS": "0"}, "MALRUNAR_DEVOPS_RELAY_MAX_CONNECTIONS"),
                 ({**good, "MALRUNAR_DEVOPS_RELAY_GREETING": "a b"}, "MALRUNAR_DEVOPS_RELAY_GREETING"),
                 ({**good, "MALRUNAR_DEVOPS_RELAY_PORT": str(busy.getsockname()[1])}, "not started"))
        for environment, named in cases:
            with patch.object(relay, "_server", None), patch.dict(os.environ, environment, clear=True), \
                    patch("sys.stderr") as stderr:
                self.assertFalse(relay.ensure_started({"echo": python(ECHO)}))
            self.assertIn(named, "".join(call.args[0] for call in stderr.write.call_args_list))

    def test_ensure_started_survives_no_thread_and_a_badly_typed_table_and_frees_the_port(self):
        free = socket.socket()
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
        free.close()
        environment = {"MALRUNAR_DEVOPS_TOKEN_FILE": self.token_file, "MALRUNAR_DEVOPS_RELAY_PORT": str(port)}
        with patch.object(relay, "_server", None), patch.dict(os.environ, environment, clear=True), \
                patch("sys.stderr"):
            self.assertFalse(relay.ensure_started({1: python(ECHO)}))
            with patch.object(relay.threading, "Thread", side_effect=RuntimeError("can't start new thread")):
                self.assertFalse(relay.ensure_started({"echo": python(ECHO)}))
            self.assertIsNone(relay._server)
        with socket.socket() as again:  # the listener that could not be served was closed
            again.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            again.bind(("127.0.0.1", port))


class ClientTests(RelayCase):
    def run_client(self, stdin, *args, **env):
        base = {"PATH": os.environ.get("PATH", ""), "MALRUNAR_DEVOPS_TOKEN_FILE": self.token_file}
        return subprocess.run([sys.executable, str(CLIENT), *args], input=stdin, capture_output=True, timeout=30,
                              env={**base, **env})

    def port_of(self, server):
        return {"MALRUNAR_DEVOPS_RELAY_PORT": str(server.server_address[1])}

    def test_the_client_is_a_transparent_stdio_pipe_to_the_default_or_named_program(self):
        server = self.serve({"echo": python(ECHO), "shout": python("print(input().upper())")})
        done = self.run_client(b"quiet\n", **self.port_of(server))
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"quiet\n", b""))
        done = self.run_client(b"quiet\n", "shout", **self.port_of(server))
        self.assertEqual((done.returncode, done.stdout), (0, b"QUIET\n"))

    def test_the_client_refuses_a_bad_name_before_it_connects(self):
        for args in (("Echo",), ("a b",), ("../x",), ("x" * 40,), ("echo", "shout"), ("",)):
            done = self.run_client(b"", *args, MALRUNAR_DEVOPS_RELAY_PORT="1")
            self.assertEqual((done.returncode, done.stdout), (64, b""), args)

    def test_exit_codes_say_what_is_wrong_without_printing_the_token(self):
        unset = self.run_client(b"", MALRUNAR_DEVOPS_TOKEN_FILE="")
        self.assertEqual(unset.returncode, 78)
        self.assertIn(b"MALRUNAR_DEVOPS_TOKEN_FILE", unset.stderr)
        missing = self.run_client(b"", MALRUNAR_DEVOPS_TOKEN_FILE=str(Path(self.tmp.name) / "none"))
        self.assertEqual(missing.returncode, 77)
        free = socket.socket()
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
        free.close()
        unreachable = self.run_client(b"", MALRUNAR_DEVOPS_RELAY_PORT=str(port))
        self.assertEqual(unreachable.returncode, 69)
        server = self.serve(token_file=self.write_token("other-token", "y" * 40))  # the relay holds a different token
        refused = self.run_client(b"", **self.port_of(server))
        self.assertEqual(refused.returncode, 77)
        for done in (unset, missing, unreachable, refused):
            self.assertNotIn(TOKEN.encode(), done.stdout + done.stderr)
            self.assertEqual(done.stdout, b"")


if __name__ == "__main__":
    unittest.main()
