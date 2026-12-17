"""The seam to the host: settings and their legacy prefix, the host's names, the origin, the two mail reads, the
manifest and the imports the modules are allowed to make."""
import ast
import hashlib
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401  (puts the component and the stand-in host on sys.path)
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

import console_apps_host as host
import flectar
import mail
import pwa
import rteams
from test_flectar_mirror import INBOX, FakeThunderbird


class SettingTests(unittest.TestCase):
    def test_the_components_own_variable_wins(self):
        env = {"MALRUNAR_CONSOLE_APPS_FLECTAR_DIR": "/own", "ZZHOST_FLECTAR_DIR": "/legacy"}
        self.assertEqual(host.setting("FLECTAR_DIR", environ=env), "/own")

    def test_one_prefix_in_front_of_a_known_name_is_found(self):
        env = {"ZZHOST_RTEAMS": "1", "ZZHOST_PWA_ORIGIN": "https://x.example", "PATH": "/bin"}
        self.assertEqual(host.legacy_prefix(env), "ZZHOST_")
        self.assertEqual(host.setting("PWA_ORIGIN", environ=env), "https://x.example")
        self.assertIsNone(host.setting("FLECTAR_DIR", environ=env))

    def test_two_prefixes_are_not_guessed_between(self):
        env = {"ZZHOST_RTEAMS": "1", "ZZOTHER_FLECTAR": "1"}
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(host.legacy_prefix(env), "")
        self.assertIsNone(host.setting("RTEAMS", environ=env))
        self.assertIn("MALRUNAR_CONSOLE_APPS_ENV_PREFIX", err.getvalue())     # it says so, it does not stay silent
        self.assertIn("ZZHOST_, ZZOTHER_", err.getvalue())

    def test_the_prefix_can_be_given_and_can_be_empty(self):
        env = {"MALRUNAR_CONSOLE_APPS_ENV_PREFIX": "ZZ_", "ZZ_FLECTAR": "1", "ZZHOST_RTEAMS": "1"}
        self.assertEqual(host.legacy_prefix(env), "ZZ_")
        self.assertEqual(host.setting("FLECTAR", environ=env), "1")
        self.assertIsNone(host.setting("RTEAMS", environ=env))
        self.assertEqual(host.legacy_prefix({"MALRUNAR_CONSOLE_APPS_ENV_PREFIX": "", "ZZHOST_RTEAMS": "1"}), "")

    def test_other_variables_are_not_mistaken_for_a_prefix(self):
        for env in ({"RTEAMS": "1"}, {"lower_RTEAMS": "1"}, {"MALRUNAR_RTEAMS": "1"}, {"X_FLECTAR_EXTRA": "1"}):
            self.assertEqual(host.legacy_prefix(env), "", env)

    def test_flags_are_exactly_one(self):
        with patch.dict(os.environ, {"MALRUNAR_CONSOLE_APPS_FLECTAR": "true"}):
            self.assertFalse(flectar.enabled())
        with patch.dict(os.environ, {"MALRUNAR_CONSOLE_APPS_FLECTAR": "1"}):
            self.assertTrue(flectar.enabled())
        with patch.dict(os.environ, {"ZZHOST_FLECTAR": "1"}):
            self.assertTrue(flectar.enabled())
            self.assertFalse(rteams.enabled())

    def test_pop_removes_both_spellings(self):
        with patch.dict(os.environ, {"MALRUNAR_CONSOLE_APPS_RTEAMS_BACKEND_TOKEN": "a", "ZZHOST_RTEAMS_BACKEND_TOKEN": "b"}):
            self.assertEqual(host.pop_setting("RTEAMS_BACKEND_TOKEN"), "a")
            self.assertEqual([k for k in os.environ if k.endswith("RTEAMS_BACKEND_TOKEN")], [])


class HostNameTests(unittest.TestCase):
    def test_every_name_comes_from_the_hosts_own_constants(self):
        self.assertEqual(host.host_tag(), "zz-console")
        self.assertEqual(host.mail_csrf(), mail.CSRF_VALUE)
        self.assertEqual(host.calendar_csrf(), "zz-console-teams")
        self.assertEqual((flectar.CSRF_VALUE, rteams.CSRF_VALUE), ("zz-console-flectar", "zz-console-rteams"))

    def test_the_bridge_learns_them_when_the_app_registers_flectar(self):
        import flectar_caldav
        import flectar_jmap
        saved = (flectar_jmap.ACCOUNT, flectar_jmap.ACCOUNT_SCHEME, flectar_jmap.MAIL_CSRF, flectar_jmap.TEXT_CLASS, flectar_caldav.CALENDAR_CSRF)
        self.addCleanup(lambda: (flectar_jmap.set_host(saved[0], saved[2], saved[4])))
        app = web.Application()
        flectar.register(app, "/nonexistent", 1)
        self.assertEqual((flectar_jmap.ACCOUNT, flectar_jmap.ACCOUNT_SCHEME, flectar_jmap.MAIL_CSRF, flectar_jmap.TEXT_CLASS, flectar_caldav.CALENDAR_CSRF),
                         ("zz", "zzaccount://", "zz-console-mail", "zz-text", "zz-console-teams"))
        self.assertEqual(flectar_jmap.mailbox_path(flectar_jmap.mailbox_id(flectar_jmap.ACCOUNT_SCHEME + "k")), "zzaccount://k")

    def test_a_plain_text_document_of_the_host_gets_no_html_body(self):
        import flectar_jmap
        self.addCleanup(flectar_jmap.set_host, flectar_jmap.ACCOUNT, flectar_jmap.MAIL_CSRF, "zz-console-teams")
        flectar_jmap.set_host(host.host_stem(), host.mail_csrf(), host.calendar_csrf())
        base = {"from": [{"name": "ZZ", "email": "zz@example.org"}], "to": [], "date": "", "messageId": "m1", "text": "hello", "subject": "ZZ"}
        plain = dict(base, document='<meta charset="utf-8"><style>x</style><pre class="zz-text">hello</pre>')
        rich = dict(base, document='<meta charset="utf-8"><style>x</style><p>hello</p>')
        with patch.object(flectar_jmap, "detail", return_value=plain):
            self.assertFalse(any(part.get_content_type() == "text/html" for part in __import__("email").message_from_bytes(flectar_jmap.synth_message("e1")).walk()))
        with patch.object(flectar_jmap, "detail", return_value=rich):
            self.assertTrue(any(part.get_content_type() == "text/html" for part in __import__("email").message_from_bytes(flectar_jmap.synth_message("e1")).walk()))

    def test_the_stem_can_be_set(self):
        with patch.dict(os.environ, {"MALRUNAR_CONSOLE_APPS_ACCOUNT_STEM": "abc"}):
            self.assertEqual(host.host_stem(), "abc")


class OriginTests(unittest.TestCase):
    def request(self, app=None, headers=None):
        return make_mocked_request("GET", "/", headers={"Host": "console.example:8443", **(headers or {})}, app=app or web.Application())

    def test_with_nothing_configured_it_is_the_origin_of_the_request(self):
        with patch.dict(os.environ, {}, clear=False):
            for key in [k for k in os.environ if k.endswith("PWA_ORIGIN")]:
                os.environ.pop(key)
            request = self.request()
            self.assertEqual(host.canonical_origin(request), "http://console.example:8443")
            self.assertEqual(host.canonical_origin(self.request(headers={"X-Forwarded-Proto": "https, http"})), "https://console.example:8443")

    def test_the_setting_beats_the_request_and_the_hosts_service_beats_both(self):
        with patch.dict(os.environ, {"MALRUNAR_CONSOLE_APPS_PWA_ORIGIN": "https://set.example/"}):
            self.assertEqual(host.canonical_origin(self.request()), "https://set.example")
            app = web.Application()
            app[pwa.STATE] = pwa.Service("https://service.example/")
            self.assertEqual(host.canonical_origin(self.request(app)), "https://service.example")

    def test_no_default_origin_is_built_in(self):
        for module in ("flectar.py", "rteams.py", "console_apps_host.py"):
            self.assertNotRegex((support.CODE / module).read_text(), r"https://[a-z0-9-]+\.[a-z0-9.-]+[a-z]\"")


class NoOriginConfiguredTests(unittest.IsolatedAsyncioTestCase):
    """With no origin configured anywhere the console's own scheme and host are the origin, for Flectar and Rusty Teams."""

    async def test_flectar_and_rteams_accept_their_own_origin_and_refuse_others(self):
        import tempfile
        from aiohttp.test_utils import TestClient, TestServer
        import app as console
        env = {"MALRUNAR_CONSOLE_APPS_FLECTAR": "1", "MALRUNAR_CONSOLE_APPS_RTEAMS": "1", "MALRUNAR_CONSOLE_APPS_FLECTAR_MIRROR": "0"}
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {**env, "ZZHOST_STATE_DIR": temp}), \
                patch.object(mail, "ENABLED", True), patch.object(flectar, "_ensure_configured"), \
                patch("flectar_jmap.folders", return_value={"identities": [{"email": "a@b.c"}], "folders": []}):
            for key in [k for k in os.environ if k.endswith("PWA_ORIGIN")]:
                os.environ.pop(key)
            client = TestClient(TestServer(console.create_app()))
            await client.start_server()
            try:
                own = "http://%s:%s" % (client.server.host, client.server.port)
                owner = {"Remote-User": "zzowner"}
                for path, body in (("/jmap/api", {"methodCalls": []}), ("/rteams/bridge/request", {})):
                    refused = await client.post(path, json=body, headers={**owner, "Origin": "https://evil.example"})
                    self.assertEqual(refused.status, 403, path)
                    allowed = await client.post(path, json=body, headers={**owner, "Origin": own})
                    self.assertNotEqual(allowed.status, 403, path)
                session = await (await client.get("/jmap/session", headers=owner)).json()
                self.assertEqual(session["apiUrl"], own + "/jmap/api")
            finally:
                await client.close()


class MailReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_without_the_hosts_functions_the_component_reads_through_the_client(self):
        self.assertFalse(hasattr(mail, "folders_data") or hasattr(mail, "list_messages"))
        client = FakeThunderbird()
        data = await host.folders_data(client)
        self.assertEqual(data["folders"][0]["path"], INBOX)
        self.assertEqual(set(data), {"folders", "accounts", "identities", "signedOutSince", "checkedAt"})
        self.assertEqual(data["folders"][0], {"name": "ZZ Inbox", "path": INBOX, "type": "inbox", "accountId": "a1", "total": 3, "unread": 2, "depth": 0})
        self.assertEqual(data["identities"][0]["accountName"], "owner@example.org")
        page = await host.list_messages(client, INBOX, 1, 1)
        self.assertEqual((page["offset"], page["limit"], page["hasMore"], len(page["messages"])), (1, 1, True, 1))
        self.assertEqual(client.calls[-1][1]["daysBack"], mail.ALL_TIME_DAYS)
        self.assertEqual(set(page), {"messages", "totalMatches", "offset", "limit", "hasMore"})

    async def test_a_plain_list_answer_is_wrapped_like_the_hosts_page(self):
        class Client:
            accounts = []

            async def call(self, tool, arguments, timeout=30):
                return [{"id": "m1"}]
        page = await host.list_messages(Client(), INBOX, 0, 50)
        self.assertEqual(page, {"messages": [{"id": "m1"}], "totalMatches": 1, "offset": 0, "limit": 50, "hasMore": False})

    async def test_a_refused_folder_list_is_the_hosts_error(self):
        class Client:
            accounts = []

            async def call(self, tool, arguments, timeout=30):
                return None
        with self.assertRaises(mail.MailError):
            await host.folders_data(Client())

    async def test_a_host_that_has_the_functions_is_used_directly(self):
        calls = []

        async def folders_data(client):
            calls.append(("folders", client))
            return {"folders": []}

        async def list_messages(client, folder, offset, limit, unread, flagged):
            calls.append(("messages", folder, offset, limit))
            return {"messages": []}
        with patch.object(mail, "folders_data", folders_data, create=True), patch.object(mail, "list_messages", list_messages, create=True):
            self.assertEqual(await host.folders_data("c"), {"folders": []})
            self.assertEqual(await host.list_messages("c", "f", 5, 7), {"messages": []})
        self.assertEqual(calls, [("folders", "c"), ("messages", "f", 5, 7)])


class ManifestTests(unittest.TestCase):
    def test_the_manifest_lists_every_module_with_its_hash(self):
        manifest = json.loads((support.CODE / "manifest.json").read_text())
        self.assertEqual(manifest["hostInterface"], host.INTERFACE_VERSION)
        names = {entry["name"] for entry in manifest["files"]}
        self.assertEqual(names, {p.name for p in support.CODE.glob("*.py")})
        for entry in manifest["files"]:
            self.assertEqual(hashlib.sha256((support.CODE / entry["name"]).read_bytes()).hexdigest(), entry["sha256"], entry["name"])
            self.assertEqual(entry["hostInterface"], host.INTERFACE_VERSION)
        pins = support.HERE.parent / "pins.env"     # not in the image: the check runs in a checkout only
        if pins.is_file():
            self.assertEqual(manifest["version"], re.search(r"^VERSION=(\S+)$", pins.read_text(), re.M).group(1))

    def test_the_readme_names_the_interface_version(self):
        self.assertIn("Host interface version: %d" % host.INTERFACE_VERSION, (support.CODE / "README.md").read_text())


class ImportTests(unittest.TestCase):
    HOST_MODULES = {"pwa", "mail", "users", "teams", "teams_call", "teams_media"}
    OWN = {p.stem for p in support.CODE.glob("*.py")}
    THIRD_PARTY = {"aiohttp", "yarl"}

    def test_the_modules_import_only_the_stdlib_aiohttp_themselves_and_the_documented_host_modules(self):
        stdlib = set(sys.stdlib_module_names)
        for path in sorted(support.CODE.glob("*.py")):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module] if isinstance(node, ast.ImportFrom) else []
                for name in names:
                    top = name.split(".")[0]
                    self.assertTrue(top in stdlib or top in self.THIRD_PARTY or top in self.OWN or top in self.HOST_MODULES, (path.name, name))

    def test_the_readme_documents_every_host_module_the_code_imports(self):
        readme = (support.CODE / "README.md").read_text()
        for module in self.HOST_MODULES:
            self.assertIn("`%s`" % module, readme, module)


if __name__ == "__main__":
    unittest.main()
