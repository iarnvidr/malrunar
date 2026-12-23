import asyncio
import gzip
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import support  # noqa: F401  (puts the component and the stand-in host on sys.path)
import app as console
import rteams

OWNER = {"Remote-User": "zzowner"}
WRITE = {"Remote-User": "zzowner", rteams.CSRF_HEADER: rteams.CSRF_VALUE}
ORIGIN = "https://console.example"
TOKEN = "bridge-secret-for-tests"


class FakeBackend:
    """Stands in for the Rusty Teams backend; records what it was asked."""

    def __init__(self):
        self.requests = []
        self.stream_closed = asyncio.Event()
        self.release = asyncio.Event()
        self.sent_first = asyncio.Event()

    async def record(self, request):
        body = await request.read()
        self.requests.append((request.method, request.path_qs, dict(request.headers), body))
        return body

    async def echo(self, request):
        body = await self.record(request)
        return web.json_response({"ok": True, "len": len(body)}, status=int(request.query.get("status", "200")))

    async def events(self, request):
        await self.record(request)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        try:
            await response.write(b"event: one\ndata: 1\n\n")
            self.sent_first.set()
            await self.release.wait()
            await response.write(b"event: two\ndata: 2\n\n")
            await response.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            raise
        finally:
            self.stream_closed.set()
        return response

    async def refuse_events(self, request):
        await self.record(request)
        return web.json_response({"error": "nope"}, status=409)

    def app(self):
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_get("/bridge/health", self.echo)
        app.router.add_post("/bridge/request", self.echo)
        app.router.add_post("/bridge/script", self.echo)
        app.router.add_post("/bridge/realtime/open", self.echo)
        app.router.add_get("/bridge/realtime/{id}/events", self.events)
        app.router.add_post("/bridge/realtime/{id}/{action}", self.echo)
        app.router.add_post("/bridge/call/command", self.echo)
        app.router.add_get("/bridge/call/events", self.events)
        app.router.add_get("/bridge/secret", self.echo)
        return app


class RustyCase(unittest.IsolatedAsyncioTestCase):
    enable = True
    token = TOKEN
    backend_up = True

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        env = {"ZZHOST_STATE_DIR": str(self.root / "state"), "MALRUNAR_CONSOLE_APPS_RTEAMS_DIR": str(self.bundle), "MALRUNAR_CONSOLE_APPS_PWA_ORIGIN": ORIGIN}
        if self.enable:
            env["MALRUNAR_CONSOLE_APPS_RTEAMS"] = "1"
        self.env = patch.dict(os.environ, env)
        self.env.start()
        if not self.enable:
            os.environ.pop("MALRUNAR_CONSOLE_APPS_RTEAMS", None)
        self.fake = FakeBackend()
        self.backend = TestServer(self.fake.app())
        await self.backend.start_server()
        url = str(self.backend.make_url("")).rstrip("/") if self.backend_up else "http://127.0.0.1:1"
        self.patches = [patch.object(rteams, "BACKEND_URL", url), patch.object(rteams, "_TOKEN", self.token)]
        for item in self.patches:
            item.start()
        self.client = TestClient(TestServer(console.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        self.fake.release.set()
        await self.client.close()
        await self.backend.close()
        for item in self.patches:
            item.stop()
        self.env.stop()
        self.temp.cleanup()


class DisabledTests(RustyCase):
    enable = False

    async def test_routes_are_absent_without_the_flag(self):
        for path in ("/rteams/", "/rteams", "/rteams/bridge/health", "/api/rteams/settings"):
            response = await self.client.get(path, headers=OWNER, allow_redirects=False)
            self.assertEqual(response.status, 404, path)

    async def test_page_config_has_no_rteams_key(self):
        index = self.root / "index.html"
        index.write_text('<script id="call-config" type="application/json">__CONFIG__</script>__TITLE__')
        with patch.object(console, "INDEX", index), patch.object(console, "PUSH_URL_FILE", str(self.root / "missing")):
            text = await (await self.client.get("/", headers=OWNER)).text()
        self.assertNotIn("rteams", text)


class SourceTests(unittest.TestCase):
    def run_import(self, env):
        import subprocess
        code = ("import os, sys; sys.path[:0] = %r; import rteams; "
                "print(rteams._TOKEN, [k for k in os.environ if k.endswith('RTEAMS_BACKEND_TOKEN')])" % [str(support.HERE / "fakehost"), str(support.CODE)])
        return subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout.strip()

    def test_token_is_popped_from_the_environment_at_import(self):
        env = {**os.environ, "MALRUNAR_CONSOLE_APPS_RTEAMS_BACKEND_TOKEN": "x-secret"}
        self.assertEqual(self.run_import(env), "x-secret []")

    def test_a_hosts_own_prefix_works_and_its_token_is_popped_too(self):
        env = {**os.environ, "ZZHOST_RTEAMS_BACKEND_TOKEN": "y-secret", "ZZHOST_RTEAMS": "1"}
        self.assertEqual(self.run_import(env), "y-secret []")

    def test_module_never_logs_or_prints(self):
        source = (support.CODE / "rteams.py").read_text()
        for word in ("print(", "logging", "log("):
            self.assertNotIn(word, source)


class GuardTests(RustyCase):
    async def test_other_users_get_403_everywhere(self):
        (self.bundle / "index.html").write_text("x")
        other = {"Remote-User": "mallory", rteams.CSRF_HEADER: rteams.CSRF_VALUE}
        for method, path in (("GET", "/rteams/"), ("GET", "/rteams"), ("GET", "/rteams/web_app.js"), ("GET", "/rteams/bridge/health"),
                             ("POST", "/rteams/bridge/request"), ("GET", "/rteams/bridge/call/events"), ("GET", "/api/rteams/settings"),
                             ("PUT", "/api/rteams/settings"), ("GET", "/rteams/bridge/secret")):
            response = await self.client.request(method, path, headers=other, json={} if method != "GET" else None, allow_redirects=False)
            self.assertEqual(response.status, 403, path)
        self.assertEqual(self.fake.requests, [])
        self.assertEqual((await self.client.get("/rteams/bridge/health")).status, 401)

    async def test_post_is_same_origin_only(self):
        for extra in ({"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}, {"Sec-Fetch-Site": "none"},
                      {"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": "http://console.example"},
                      {"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"},
                      {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"}):
            response = await self.client.post("/rteams/bridge/request", json={}, headers={**OWNER, **extra})
            self.assertEqual(response.status, 403, extra)
        self.assertEqual(self.fake.requests, [])
        for extra in ({"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}, {"Origin": ORIGIN + "/"}, {"Sec-Fetch-Site": "same-origin"}, {}):
            response = await self.client.post("/rteams/bridge/request", json={}, headers={**OWNER, **extra})
            self.assertEqual(response.status, 200, extra)

    async def test_origin_may_be_the_scheme_and_host_the_request_arrived_on(self):
        host = self.client.make_url("/").authority
        own = f"http://{host}"
        response = await self.client.post("/rteams/bridge/request", json={}, headers={**OWNER, "Origin": own})
        self.assertEqual(response.status, 200)
        response = await self.client.post("/rteams/bridge/request", json={}, headers={**OWNER, "Origin": f"https://{host}"})
        self.assertEqual(response.status, 403)
        response = await self.client.post("/rteams/bridge/request", json={}, headers={**OWNER, "Origin": f"https://{host}", "X-Forwarded-Proto": "https"})
        self.assertEqual(response.status, 200)

    async def test_cross_site_bridge_reads_are_refused_but_the_page_can_be_opened(self):
        (self.bundle / "index.html").write_text("x")
        self.assertEqual((await self.client.get("/rteams/bridge/health", headers={**OWNER, "Sec-Fetch-Site": "cross-site"})).status, 403)
        self.assertEqual((await self.client.get("/rteams/bridge/health", headers={**OWNER, "Sec-Fetch-Site": "same-origin"})).status, 200)
        self.assertEqual((await self.client.get("/rteams/", headers={**OWNER, "Sec-Fetch-Site": "cross-site"})).status, 200)


class SettingsTests(RustyCase):
    async def test_defaults(self):
        response = await self.client.get("/api/rteams/settings", headers=OWNER)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(await response.json(), {"teams": "console", "available": False})

    async def test_put_round_trip_and_availability(self):
        (self.bundle / "index.html").write_text("<p>rusty</p>")
        response = await self.client.put("/api/rteams/settings", json={"teams": "rteams"}, headers=WRITE)
        self.assertEqual(await response.json(), {"teams": "rteams", "available": True})
        response = await self.client.put("/api/rteams/settings", json={"teams": "both"}, headers=WRITE)
        self.assertEqual(await response.json(), {"teams": "both", "available": True})
        self.assertEqual(await (await self.client.get("/api/rteams/settings", headers=OWNER)).json(), {"teams": "both", "available": True})
        saved = json.loads((self.root / "state" / "rteams-ui.json").read_text())
        self.assertEqual(saved, {"teams": "both"})
        self.assertEqual(list((self.root / "state").glob("*.tmp")), [])

    async def test_bad_values_are_rejected(self):
        for body in ({"teams": "outlook"}, {"teams": 3}, {}, {"other": "rteams"}, [1]):
            response = await self.client.put("/api/rteams/settings", json=body, headers=WRITE)
            self.assertEqual(response.status, 400, body)
        self.assertFalse((self.root / "state" / "rteams-ui.json").exists())

    async def test_invalid_file_falls_back_to_the_default(self):
        (self.root / "state").mkdir()
        (self.root / "state" / "rteams-ui.json").write_text('{"teams": "nope"}')
        self.assertEqual((await (await self.client.get("/api/rteams/settings", headers=OWNER)).json())["teams"], "console")
        (self.root / "state" / "rteams-ui.json").write_text("not json")
        self.assertEqual((await (await self.client.get("/api/rteams/settings", headers=OWNER)).json())["teams"], "console")

    async def test_write_needs_the_header_and_the_owner(self):
        self.assertEqual((await self.client.put("/api/rteams/settings", json={"teams": "rteams"}, headers=OWNER)).status, 403)
        other = {"Remote-User": "mallory", rteams.CSRF_HEADER: rteams.CSRF_VALUE}
        self.assertEqual((await self.client.put("/api/rteams/settings", json={"teams": "rteams"}, headers=other)).status, 403)
        cross = {**WRITE, "Sec-Fetch-Site": "cross-site"}
        self.assertEqual((await self.client.put("/api/rteams/settings", json={"teams": "rteams"}, headers=cross)).status, 403)
        self.assertFalse((self.root / "state" / "rteams-ui.json").exists())

    async def test_page_config_carries_the_setting(self):
        (self.bundle / "index.html").write_text("x")
        await self.client.put("/api/rteams/settings", json={"teams": "both"}, headers=WRITE)
        index = self.root / "index.html"
        index.write_text('<script id="call-config" type="application/json">__CONFIG__</script>__TITLE__')
        with patch.object(console, "INDEX", index), patch.object(console, "PUSH_URL_FILE", str(self.root / "missing")):
            text = await (await self.client.get("/", headers=OWNER)).text()
        config = json.loads(text.split('type="application/json">')[1].split("</script>")[0])
        self.assertEqual(config["rteams"], {"available": True, "teams": "both", "bundle": {"version": config["rteams"]["bundle"]["version"]}})
        self.assertRegex(config["rteams"]["bundle"]["version"], "^[0-9a-f]{12}$")
        other = type("R", (), {"app": self.client.app, "headers": {"Remote-User": "mallory"}})()
        self.assertEqual(rteams.page_config(other), {"available": False, "teams": "console"})


class NoTokenTests(RustyCase):
    token = ""

    async def test_unavailable_without_a_token_even_with_a_bundle(self):
        (self.bundle / "index.html").write_text("x")
        self.assertFalse((await (await self.client.get("/api/rteams/settings", headers=OWNER)).json())["available"])
        response = await self.client.get("/rteams/bridge/health", headers=OWNER)
        self.assertEqual(response.status, 503)
        self.assertEqual(self.fake.requests, [])


class BundleTests(RustyCase):
    async def test_serves_index_and_assets_without_caching(self):
        (self.bundle / "index.html").write_text("<p>rusty</p>")
        (self.bundle / "web_app_bg.wasm").write_bytes(b"\0asm\1\0\0\0")
        (self.bundle / "web_app.js").write_text("export {}")
        (self.bundle / "NotoColorEmoji.ttf").write_bytes(b"\0\1\0\0")
        (self.bundle / "secret.txt").write_text("no")
        response = await self.client.get("/rteams/", headers=OWNER)
        self.assertEqual((response.status, await response.text()), (200, "<p>rusty</p>"))
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertTrue(response.headers["Content-Type"].startswith("text/html"))
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        for name, ctype in (("web_app_bg.wasm", "application/wasm"), ("web_app.js", "text/javascript"), ("NotoColorEmoji.ttf", "font/ttf")):
            response = await self.client.get(f"/rteams/{name}", headers=OWNER)
            self.assertEqual((response.status, response.headers["Content-Type"]), (200, ctype), name)
        self.assertEqual((await self.client.get("/rteams/secret.txt", headers=OWNER)).status, 404)
        self.assertEqual((await self.client.get("/rteams/..%2Fsecret.txt", headers=OWNER)).status, 404)

    async def test_conditional_requests_work(self):
        (self.bundle / "index.html").write_text("<p>rusty</p>")
        first = await self.client.get("/rteams/", headers=OWNER)
        self.assertTrue(first.headers.get("ETag"))
        again = await self.client.get("/rteams/", headers={**OWNER, "If-None-Match": first.headers["ETag"]})
        self.assertEqual(again.status, 304)
        again = await self.client.get("/rteams/", headers={**OWNER, "If-Modified-Since": first.headers["Last-Modified"]})
        self.assertEqual(again.status, 304)

    async def test_precompressed_siblings_are_served_with_the_wasm_type(self):
        raw = b"\0asm\1\0\0\0" + b"x" * 200
        (self.bundle / "web_app_bg.wasm").write_bytes(raw)
        (self.bundle / "web_app_bg.wasm.gz").write_bytes(gzip.compress(raw))
        (self.bundle / "web_app_bg.wasm.br").write_bytes(b"not-really-brotli")
        response = await self.client.get("/rteams/web_app_bg.wasm", headers={**OWNER, "Accept-Encoding": "gzip"}, auto_decompress=False)
        self.assertEqual((response.status, response.headers.get("Content-Encoding"), response.headers["Content-Type"]), (200, "gzip", "application/wasm"))
        self.assertEqual(gzip.decompress(await response.read()), raw)
        response = await self.client.get("/rteams/web_app_bg.wasm", headers={**OWNER, "Accept-Encoding": "br, gzip"}, auto_decompress=False)
        self.assertEqual((response.headers.get("Content-Encoding"), response.headers["Content-Type"]), ("br", "application/wasm"))
        self.assertEqual(await response.read(), b"not-really-brotli")
        response = await self.client.get("/rteams/web_app_bg.wasm", headers={**OWNER, "Accept-Encoding": "identity"}, auto_decompress=False)
        self.assertNotIn("Content-Encoding", response.headers)
        self.assertEqual(await response.read(), raw)

    async def test_missing_bundle_is_404_and_bare_path_redirects(self):
        self.assertEqual((await self.client.get("/rteams/", headers=OWNER)).status, 404)
        self.assertEqual((await self.client.get("/rteams/web_app.js", headers=OWNER)).status, 404)
        response = await self.client.get("/rteams", headers=OWNER, allow_redirects=False)
        self.assertEqual((response.status, response.headers["Location"]), (302, "/rteams/"))


class ProxyTests(RustyCase):
    async def test_allow_list_unknown_paths_and_methods(self):
        for method, path in (("GET", "/rteams/bridge/secret"), ("GET", "/rteams/bridge/"), ("GET", "/rteams/bridge/health/extra"),
                             ("POST", "/rteams/bridge/health"), ("GET", "/rteams/bridge/request"), ("GET", "/rteams/bridge/script"),
                             ("DELETE", "/rteams/bridge/request"), ("PUT", "/rteams/bridge/request"), ("HEAD", "/rteams/bridge/health"),
                             ("OPTIONS", "/rteams/bridge/health"), ("GET", "/rteams/bridge/realtime/open"), ("POST", "/rteams/bridge/realtime/abc/events"),
                             ("POST", "/rteams/bridge/realtime/abc/other"), ("GET", "/rteams/bridge/realtime/abc/stop"),
                             ("POST", "/rteams/bridge/realtime/../stop"), ("POST", "/rteams/bridge/realtime/%2e%2e/stop"),
                             ("POST", "/rteams/bridge/realtime/a%2Fb/stop"), ("GET", "/rteams/bridge/call/command"), ("POST", "/rteams/bridge/call/events"),
                             ("GET", "/rteams/bridge/../health"), ("GET", "/rteams/bridge/realtime//events")):
            response = await self.client.request(method, path, headers=OWNER, json={} if method in ("POST", "PUT", "DELETE") else None)
            self.assertIn(response.status, (404, 405), (method, path))
        self.assertEqual(self.fake.requests, [])

    async def test_every_allowed_route_reaches_the_backend(self):
        calls = [("GET", "health"), ("POST", "request"), ("POST", "script"), ("POST", "realtime/open"), ("POST", "realtime/r-1/activity"),
                 ("POST", "realtime/r-1/resend"), ("POST", "realtime/r-1/stop"), ("POST", "call/command")]
        for method, tail in calls:
            response = await self.client.request(method, f"/rteams/bridge/{tail}", headers=OWNER, json={"a": 1} if method == "POST" else None)
            self.assertEqual(response.status, 200, tail)
            self.assertTrue((await response.json())["ok"])
        self.assertEqual([(m, p) for m, p, _, _ in self.fake.requests], [(m, f"/bridge/{t}") for m, t in calls])

    async def test_token_goes_upstream_and_is_never_echoed(self):
        response = await self.client.post("/rteams/bridge/request?x=1", json={"hello": "there"}, headers={
            **OWNER, "Cookie": "a=b", "Authorization": "Bearer user-secret", "X-Bridge-Token": "forged"})
        self.assertEqual(response.status, 200)
        method, path, headers, body = self.fake.requests[0]
        self.assertEqual((method, path, json.loads(body)), ("POST", "/bridge/request?x=1", {"hello": "there"}))
        self.assertEqual(headers["X-Bridge-Token"], TOKEN)
        self.assertEqual(headers["Content-Type"], "application/json")
        for name in ("Cookie", "Authorization", "Remote-User"):
            self.assertNotIn(name, headers)
        everything = json.dumps(dict(response.headers)) + await response.text()
        self.assertNotIn(TOKEN, everything)
        index = self.root / "index.html"
        index.write_text('<script id="call-config" type="application/json">__CONFIG__</script>__TITLE__')
        with patch.object(console, "INDEX", index), patch.object(console, "PUSH_URL_FILE", str(self.root / "missing")):
            self.assertNotIn(TOKEN, await (await self.client.get("/", headers=OWNER)).text())
        self.assertNotIn(TOKEN, json.dumps(await (await self.client.get("/api/rteams/settings", headers=OWNER)).json()))

    async def test_status_and_json_pass_through(self):
        response = await self.client.post("/rteams/bridge/request?status=422", json={}, headers=OWNER)
        self.assertEqual(response.status, 422)
        self.assertEqual(response.headers["Content-Type"], "application/json")
        self.assertEqual(await response.json(), {"ok": True, "len": 2})
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_body_caps(self):
        big = b'{"a":"' + b"x" * (1024 * 1024) + b'"}'
        json_header = {**OWNER, "Content-Type": "application/json"}
        for tail in ("request", "realtime/open", "call/command", "realtime/r/stop"):
            response = await self.client.post(f"/rteams/bridge/{tail}", data=big, headers=json_header)
            self.assertEqual(response.status, 413, tail)
        self.assertEqual(self.fake.requests, [])
        # chunked, no Content-Length: the cap still applies
        async def chunks():
            for _ in range(20):
                yield b"x" * (100 * 1024)
        response = await self.client.post("/rteams/bridge/request", data=chunks(), headers=json_header)
        self.assertEqual(response.status, 413)
        self.assertEqual(self.fake.requests, [])
        ok = b'{"a":"' + b"x" * (1024 * 1024 - 20) + b'"}'
        self.assertEqual((await self.client.post("/rteams/bridge/request", data=ok, headers=json_header)).status, 200)
        upload = b'{"file":"' + b"y" * (5 * 1024 * 1024) + b'"}'
        response = await self.client.post("/rteams/bridge/script", data=upload, headers=json_header)
        self.assertEqual((response.status, (await response.json())["len"]), (200, len(upload)))
        too_big = b"z" * (30 * 1024 * 1024 + 1)
        self.assertEqual((await self.client.post("/rteams/bridge/script", data=too_big, headers=json_header)).status, 413)

    async def test_backend_down_gives_503(self):
        self.patches[0].stop()
        with patch.object(rteams, "BACKEND_URL", "http://127.0.0.1:1"):
            app = console.create_app()
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                for method, path in (("POST", "/rteams/bridge/request"), ("GET", "/rteams/bridge/call/events"), ("GET", "/rteams/bridge/call/state"),
                                     ("GET", "/rteams/bridge/snapshot/meta"), ("GET", "/rteams/bridge/snapshot"), ("GET", "/rteams/bridge/call/video/x"),
                                     ("GET", "/rteams/bridge/realtime/r1/events")):
                    response = await client.request(method, path, headers=OWNER, json={} if method == "POST" else None)
                    self.assertEqual(response.status, 503, path)
                    body = await response.json()
                    self.assertEqual(list(body), ["error"])
                    self.assertNotIn(TOKEN, json.dumps(body))
            finally:
                await client.close()
        self.patches[0].start()


class CallHookTests(RustyCase):
    """rteams.set_call_hooks(): what a host may follow."""

    RING = b"data: pending-ring\n\n"

    async def asyncSetUp(self):
        self.commands, self.broken, self.reported = [], False, []
        create = console.create_app

        def create_app():
            app = create()
            rteams.set_call_hooks(app, on_command=self.on_command, replay=self.replay)
            return app

        with patch.object(console, "create_app", create_app):
            await super().asyncSetUp()
        loop = asyncio.get_running_loop()
        self.addCleanup(loop.set_exception_handler, loop.get_exception_handler())
        loop.set_exception_handler(lambda loop, context: self.reported.append(context["message"]))

    def on_command(self, body, answer):
        if self.broken:
            raise RuntimeError("broken hook")
        self.commands.append((body, json.loads(answer)["ok"]))

    def replay(self):
        if self.broken:
            raise RuntimeError("broken hook")
        return [self.RING]

    async def command(self, query=""):
        return await self.client.post("/rteams/bridge/call/command" + query, headers=OWNER, data=b'{"AcceptRing":{}}')

    async def read(self, path):
        self.fake.release.set()
        response = await self.client.get(path, headers=OWNER)
        self.assertEqual(response.status, 200)
        return await asyncio.wait_for(response.read(), 5)

    async def test_an_answered_command_reaches_the_hook(self):
        self.assertEqual((await self.command()).status, 200)
        self.assertEqual(self.commands, [(b'{"AcceptRing":{}}', True)])

    async def test_a_refused_command_and_other_routes_do_not(self):
        self.assertEqual((await self.command("?status=409")).status, 409)
        response = await self.client.post("/rteams/bridge/request", headers=OWNER, data=b"{}")
        self.assertEqual(response.status, 200)
        self.assertEqual(self.commands, [])

    async def test_replayed_frames_come_first_on_call_events_only(self):
        self.assertTrue((await self.read("/rteams/bridge/call/events")).startswith(self.RING + b"event: one"))
        self.assertNotIn(b"pending-ring", await self.read("/rteams/bridge/realtime/r-1/events"))

    async def test_a_failing_hook_changes_neither_the_answer_nor_the_stream(self):
        self.broken = True
        self.assertEqual((await self.command()).status, 200)
        self.assertTrue((await self.read("/rteams/bridge/call/events")).startswith(b"event: one"))
        self.assertEqual(self.reported, ["rteams call hook failed"] * 2)


class StreamTests(RustyCase):
    async def read_until(self, response, marker, timeout=5):
        data = b""
        async def go():
            nonlocal data
            while marker not in data:
                chunk = await response.content.readany()
                if not chunk:
                    return
                data += chunk
        await asyncio.wait_for(go(), timeout)
        return data

    async def test_events_are_forwarded_as_they_arrive(self):
        response = await self.client.get("/rteams/bridge/realtime/abc-1/events?since=3", headers={**OWNER, "Last-Event-ID": "7"})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Content-Type"], "text/event-stream")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        # the first event is readable while the backend is still holding the stream open
        first = await self.read_until(response, b"\n\n")
        self.assertEqual(first, b"event: one\ndata: 1\n\n")
        self.assertFalse(self.fake.release.is_set())
        self.fake.release.set()
        rest = await self.read_until(response, b"data: 2\n\n")
        self.assertEqual(rest, b"event: two\ndata: 2\n\n")
        method, path, headers, _ = self.fake.requests[0]
        self.assertEqual((method, path), ("GET", "/bridge/realtime/abc-1/events?since=3"))
        self.assertEqual((headers["X-Bridge-Token"], headers["Last-Event-ID"]), (TOKEN, "7"))
        self.assertNotIn(TOKEN, json.dumps(dict(response.headers)))
        response.close()

    async def test_call_events_stream_too(self):
        self.fake.release.set()
        response = await self.client.get("/rteams/bridge/call/events", headers=OWNER)
        self.assertEqual(await response.read(), b"event: one\ndata: 1\n\nevent: two\ndata: 2\n\n")

    async def test_upstream_is_closed_when_the_client_disconnects(self):
        response = await self.client.get("/rteams/bridge/call/events", headers=OWNER)
        await self.read_until(response, b"\n\n")
        await asyncio.wait_for(self.fake.sent_first.wait(), 5)
        self.assertFalse(self.fake.stream_closed.is_set())
        # the backend is quiet now: only the disconnect can end the relay
        response.close()
        await asyncio.wait_for(self.fake.stream_closed.wait(), 10)

    async def test_error_status_from_the_backend_is_passed_on(self):
        self.fake.events = self.fake.refuse_events
        await self.backend.close()
        self.backend = TestServer(self.fake.app())
        await self.backend.start_server()
        with patch.object(rteams, "BACKEND_URL", str(self.backend.make_url("")).rstrip("/")):
            client = TestClient(TestServer(console.create_app()))
            await client.start_server()
            try:
                response = await client.get("/rteams/bridge/call/events", headers=OWNER)
                self.assertEqual((response.status, await response.json()), (409, {"error": "nope"}))
            finally:
                await client.close()


if __name__ == "__main__":
    unittest.main()
