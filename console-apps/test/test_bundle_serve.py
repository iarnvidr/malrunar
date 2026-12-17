"""How the Flectar and Rusty Teams bundles are served: validators, versioned immutable
assets, precompressed variants, and the version in the page config."""
import gzip
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import support  # noqa: F401  (puts the component and the stand-in host on sys.path)
import app as console
import bundle_serve
import flectar
import rteams

OWNER = {"Remote-User": "zzowner"}
ORIGIN = "https://console.example"
WASM = b"\0asm\1\0\0\0" + b"x" * 300


class BundleCase:
    """Mixed into a TestCase: `module`, `prefix`, `env_dir`, `files`, `wasm`, `script`."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        self.env = patch.dict(os.environ, {self.env_dir: str(self.bundle), "MALRUNAR_CONSOLE_APPS_PWA_ORIGIN": ORIGIN})
        self.env.start()
        app = web.Application()
        self.register(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        (self.bundle / "index.html").write_text(
            '<script type="module">import init from "./%s"; init("%s");</script><link rel="preload" href="/%s/%s">'
            '<p>"%s" stays as prose</p>' % (self.script, self.wasm, self.prefix, self.wasm, "not-a-file"))
        (self.bundle / self.script).write_text("export default () => {}")
        (self.bundle / self.wasm).write_bytes(WASM)
        (self.bundle / (self.wasm + ".gz")).write_bytes(gzip.compress(WASM))
        (self.bundle / (self.wasm + ".br")).write_bytes(b"not-really-brotli")

    async def asyncTearDown(self):
        await self.client.close()
        self.env.stop()
        self.temp.cleanup()

    def version(self):
        return bundle_serve.bundle_version(self.bundle, self.module.BUNDLE_FILES)

    async def test_index_is_no_cache_with_validators_and_points_at_the_versioned_files(self):
        response = await self.client.get(f"/{self.prefix}/", headers=OWNER)
        text = await response.text()
        version = self.version()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertEqual(response.headers["ETag"], f'"{version}-index"')
        self.assertTrue(response.headers["Last-Modified"])
        self.assertIn(f'"/{self.prefix}/v/{version}/{self.script}"', text)
        self.assertIn(f'init("/{self.prefix}/v/{version}/{self.wasm}")', text)
        self.assertIn(f'href="/{self.prefix}/v/{version}/{self.wasm}"', text)
        self.assertIn('"not-a-file" stays as prose', text)
        # index.html itself is never rewritten into a versioned name
        self.assertNotIn("index.html", text)

    async def test_index_revalidates_with_a_304_by_etag_and_by_date(self):
        first = await self.client.get(f"/{self.prefix}/", headers=OWNER)
        again = await self.client.get(f"/{self.prefix}/", headers={**OWNER, "If-None-Match": first.headers["ETag"]})
        self.assertEqual(again.status, 304)
        again = await self.client.get(f"/{self.prefix}/", headers={**OWNER, "If-Modified-Since": first.headers["Last-Modified"]})
        self.assertEqual(again.status, 304)
        other = await self.client.get(f"/{self.prefix}/", headers={**OWNER, "If-None-Match": '"something-else"'})
        self.assertEqual(other.status, 200)

    async def test_versioned_files_are_immutable_and_other_versions_are_gone(self):
        version = self.version()
        response = await self.client.get(f"/{self.prefix}/v/{version}/{self.script}", headers=OWNER)
        self.assertEqual((response.status, await response.text()), (200, "export default () => {}"))
        self.assertEqual(response.headers["Cache-Control"], "private, max-age=31536000, immutable")
        self.assertEqual(response.headers["Content-Type"], "text/javascript")
        self.assertTrue(response.headers["ETag"])
        stale = await self.client.get(f"/{self.prefix}/v/000000000000/{self.script}", headers=OWNER)
        self.assertEqual(stale.status, 404)
        self.assertNotIn("immutable", stale.headers.get("Cache-Control", ""))
        for name in ("index.html", "secret.txt", "..%2Findex.html"):
            self.assertEqual((await self.client.get(f"/{self.prefix}/v/{version}/{name}", headers=OWNER)).status, 404, name)

    async def test_unversioned_asset_urls_keep_working_and_revalidate(self):
        response = await self.client.get(f"/{self.prefix}/{self.script}", headers=OWNER)
        self.assertEqual((response.status, response.headers["Cache-Control"]), (200, "no-cache"))
        again = await self.client.get(f"/{self.prefix}/{self.script}", headers={**OWNER, "If-None-Match": response.headers["ETag"]})
        self.assertEqual(again.status, 304)

    async def test_a_changed_file_is_a_new_version_and_the_old_urls_stop_working(self):
        old = self.version()
        time.sleep(0.01)
        (self.bundle / self.script).write_text("export default () => { /* changed */ }")
        new = self.version()
        self.assertNotEqual(old, new)
        self.assertEqual((await self.client.get(f"/{self.prefix}/v/{old}/{self.script}", headers=OWNER)).status, 404)
        response = await self.client.get(f"/{self.prefix}/v/{new}/{self.script}", headers=OWNER)
        self.assertIn("changed", await response.text())
        self.assertIn(f"/{self.prefix}/v/{new}/", await (await self.client.get(f"/{self.prefix}/", headers=OWNER)).text())

    async def test_version_is_cached_until_a_file_changes(self):
        first = self.version()
        with patch.object(bundle_serve.hashlib, "sha256", side_effect=AssertionError("hashed again")):
            self.assertEqual(self.version(), first)

    async def test_precompressed_variants_by_accept_encoding_on_both_kinds_of_url(self):
        version = self.version()
        for path in (f"/{self.prefix}/{self.wasm}", f"/{self.prefix}/v/{version}/{self.wasm}"):
            response = await self.client.get(path, headers={**OWNER, "Accept-Encoding": "br, gzip"}, auto_decompress=False)
            self.assertEqual((response.headers.get("Content-Encoding"), response.headers["Content-Type"]), ("br", "application/wasm"), path)
            self.assertEqual(await response.read(), b"not-really-brotli")
            self.assertEqual(response.headers["Vary"], "Accept-Encoding")
            response = await self.client.get(path, headers={**OWNER, "Accept-Encoding": "gzip"}, auto_decompress=False)
            self.assertEqual(response.headers.get("Content-Encoding"), "gzip", path)
            self.assertEqual(gzip.decompress(await response.read()), WASM)
            response = await self.client.get(path, headers={**OWNER, "Accept-Encoding": "identity"}, auto_decompress=False)
            self.assertNotIn("Content-Encoding", response.headers)
            self.assertEqual(response.headers["Vary"], "Accept-Encoding")
            self.assertEqual(await response.read(), WASM)
            # q=0 means "not acceptable", which a substring test would get wrong
            response = await self.client.get(path, headers={**OWNER, "Accept-Encoding": "br;q=0, gzip;q=0.5"}, auto_decompress=False)
            self.assertEqual(response.headers.get("Content-Encoding"), "gzip", path)

    async def test_identity_with_br_refused_gets_the_plain_file(self):
        path = f"/{self.prefix}/{self.wasm}"
        for header in ("identity, br;q=0", "gzip;q=0, br;q=0", "br;q=0"):
            response = await self.client.get(path, headers={**OWNER, "Accept-Encoding": header}, auto_decompress=False)
            self.assertNotIn("Content-Encoding", response.headers, header)
            self.assertEqual(await response.read(), WASM)

    async def test_index_is_not_304_for_a_date_older_than_any_file_of_the_bundle(self):
        first = await self.client.get(f"/{self.prefix}/", headers=OWNER)
        stamp = first.headers["Last-Modified"]
        # an asset changes later than index.html: the rewritten index changed too
        later = time.time() + 10
        os.utime(self.bundle / self.script, (later, later))
        again = await self.client.get(f"/{self.prefix}/", headers={**OWNER, "If-Modified-Since": stamp})
        self.assertEqual(again.status, 200)
        self.assertNotEqual(again.headers["Last-Modified"], stamp)

    async def test_each_variant_has_its_own_validator(self):
        path = f"/{self.prefix}/v/{self.version()}/{self.wasm}"
        tags = set()
        for encoding in ("br", "gzip", "identity"):
            response = await self.client.get(path, headers={**OWNER, "Accept-Encoding": encoding}, auto_decompress=False)
            tags.add(response.headers["ETag"])
            again = await self.client.get(path, headers={**OWNER, "Accept-Encoding": encoding, "If-None-Match": response.headers["ETag"]}, auto_decompress=False)
            self.assertEqual(again.status, 304, encoding)
        self.assertEqual(len(tags), 3)

    async def test_the_page_config_carries_the_version(self):
        request = type("R", (), {"app": self.client.app, "headers": OWNER})()
        self.assertEqual(self.module.bundle_info(request), {"version": self.version()})
        other = type("R", (), {"app": self.client.app, "headers": {"Remote-User": "mallory"}})()
        self.assertIsNone(self.module.bundle_info(other))
        (self.bundle / "index.html").unlink()
        self.assertIsNone(self.module.bundle_info(request))


class FlectarBundleTests(BundleCase, unittest.IsolatedAsyncioTestCase):
    module, prefix, env_dir = flectar, "flectar", "MALRUNAR_CONSOLE_APPS_FLECTAR_DIR"
    script, wasm = "flectar_browser.js", "flectar_browser_bg.wasm"

    def register(self, app):
        flectar.register(app, self.root / "state", 8080)

    async def test_the_source_archive_is_never_given_a_content_encoding(self):
        (self.bundle / "source.tar.gz").write_bytes(b"\x1f\x8b")
        response = await self.client.get("/flectar/source.tar.gz", headers={**OWNER, "Accept-Encoding": "gzip, br"}, auto_decompress=False)
        self.assertEqual(response.status, 200)
        self.assertNotIn("Content-Encoding", response.headers)


class RustyBundleTests(BundleCase, unittest.IsolatedAsyncioTestCase):
    module, prefix, env_dir = rteams, "rteams", "MALRUNAR_CONSOLE_APPS_RTEAMS_DIR"
    script, wasm = "web_app.js", "web_app_bg.wasm"

    def register(self, app):
        rteams.register(app, self.root / "state")

    async def test_the_bridge_is_not_a_bundle_file(self):
        response = await self.client.get("/rteams/v/%s/health" % self.version(), headers=OWNER)
        self.assertEqual(response.status, 404)


class ConsolePageConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_page_config_lists_the_versions_of_the_installed_bundles(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("f", "r"):
                (root / name).mkdir()
                (root / name / "index.html").write_text("x")
            env = {"ZZHOST_STATE_DIR": str(root / "state"), "MALRUNAR_CONSOLE_APPS_FLECTAR_DIR": str(root / "f"), "MALRUNAR_CONSOLE_APPS_RTEAMS_DIR": str(root / "r"),
                   "MALRUNAR_CONSOLE_APPS_PWA_ORIGIN": ORIGIN, "MALRUNAR_CONSOLE_APPS_FLECTAR": "1", "MALRUNAR_CONSOLE_APPS_RTEAMS": "1", "MALRUNAR_CONSOLE_APPS_FLECTAR_MIRROR": "0"}
            index = root / "index.html"
            index.write_text('<script id="call-config" type="application/json">__CONFIG__</script>__TITLE__')
            with patch.dict(os.environ, env), patch.object(console.mail, "ENABLED", True), patch.object(flectar, "_ensure_configured"), \
                    patch.object(console, "INDEX", index), patch.object(console, "PUSH_URL_FILE", str(root / "missing")):
                client = TestClient(TestServer(console.create_app()))
                await client.start_server()
                try:
                    text = await (await client.get("/", headers=OWNER)).text()
                finally:
                    await client.close()
        config = json.loads(text.split('type="application/json">')[1].split("</script>")[0])
        for key in ("flectar", "rteams"):
            self.assertRegex(config[key]["bundle"]["version"], r"^[0-9a-f]{12}$")
        self.assertNotIn("bundles", config)     # no key beyond the ones the host's app.py already carries


class HelperTests(unittest.TestCase):
    def test_accept_encoding_parsing(self):
        self.assertEqual(bundle_serve.accepted_encodings("gzip, deflate, br"), {"gzip", "deflate", "br"})
        self.assertEqual(bundle_serve.accepted_encodings("br;q=0, gzip;q=0.8"), {"gzip"})
        self.assertEqual(bundle_serve.accepted_encodings("*"), {"*"})
        self.assertEqual(bundle_serve.accepted_encodings(None), set())

    def test_references_are_rewritten_only_when_quoted_as_a_file_of_the_bundle(self):
        names = {"index.html": "", "app.js": "", "app_bg.wasm": ""}
        text = ('import "./app.js"; fetch(\'/x/app_bg.wasm\'); `app.js` url(app_bg.wasm) "/x/app.js" app.js.map "app.jsx" '
                '"myapp.js" "/x/index.html"')
        out = bundle_serve.versioned_references(text, "/x", names, "v1")
        self.assertIn('import "/x/v/v1/app.js";', out)
        self.assertIn("fetch('/x/v/v1/app_bg.wasm')", out)
        self.assertIn("`/x/v/v1/app.js`", out)
        self.assertIn("url(/x/v/v1/app_bg.wasm)", out)
        self.assertIn('"/x/v/v1/app.js"', out)
        self.assertIn("app.js.map", out)
        self.assertIn('"app.jsx"', out)
        self.assertIn('"myapp.js"', out)
        self.assertIn('"/x/index.html"', out)


if __name__ == "__main__":
    unittest.main()
