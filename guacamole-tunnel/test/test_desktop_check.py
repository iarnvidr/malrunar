"""desktop_check.py against a fake Guacamole web application."""
import asyncio
import base64
import contextlib
import io
import os
import sys
import tempfile
import unittest

from aiohttp import web

CODE = os.environ.get('MALRUNAR_GUAC_TUNNEL_CODE', os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, CODE)

import desktop_check  # noqa: E402

TOKEN = 'TOKEN-that-must-not-be-printed'
PASSWORD = 'proxy-password-not-to-be-printed'
PNG = '3.img,1.0;'
SYNC = '4.sync,3.123;'


class Fake:
    def __init__(self, frames=(PNG, SYNC), drop_first=False):
        self.frames, self.drop_first = frames, drop_first
        self.queries, self.answers, self.deleted, self.authorisation = [], [], [], []

    async def tokens(self, request):
        self.authorisation.append(request.headers.get('Authorization'))
        return web.json_response({'authToken': TOKEN})

    async def delete(self, request):
        self.deleted.append(request.match_info['token'])
        return web.Response(status=204)

    async def tunnel(self, request):
        self.queries.append(dict(request.query))
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        for frame in self.frames:
            await socket.send_str(frame)
        if self.drop_first and len(self.queries) == 1:
            # The first viewer is evicted as soon as a second one has connected, as a desktop without sharing does.
            while len(self.queries) < 2:
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.2)
            await socket.close()
            return socket
        async for message in socket:
            self.answers.append(message.data)
        return socket


async def run_check(fake, env_extra=None, argv=()):
    app = web.Application()
    app.router.add_post('/gw/api/tokens', fake.tokens)
    app.router.add_delete('/gw/api/tokens/{token}', fake.delete)
    app.router.add_get('/gw/websocket-tunnel', fake.tunnel)
    runner = web.AppRunner(app, shutdown_timeout=1)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = runner.addresses[0][1]
    env = {'MALRUNAR_GUAC_TUNNEL_CHECK_URL': f'http://127.0.0.1:{port}/gw/',
           'MALRUNAR_GUAC_TUNNEL_CHECK_CONNECTION_ID': '7',
           'MALRUNAR_GUAC_TUNNEL_CHECK_TIMEOUT_SECONDS': '2', **(env_extra or {})}
    out, err = io.StringIO(), io.StringIO()

    def call():
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return desktop_check.main(list(argv), env)

    try:
        status = await asyncio.to_thread(call)
    finally:
        await runner.cleanup()
    return status, out.getvalue() + err.getvalue()


class DesktopCheckTest(unittest.TestCase):
    def test_frame_and_sync_pass_and_the_token_is_deleted(self):
        fake = Fake()
        status, output = asyncio.run(run_check(fake))
        self.assertEqual(status, 0, output)
        self.assertEqual(fake.queries[0]['GUAC_ID'], '7')
        self.assertEqual(fake.queries[0]['GUAC_DATA_SOURCE'], 'postgresql')
        self.assertIn('4.sync,3.123;', fake.answers)
        self.assertEqual(fake.deleted, [TOKEN])
        self.assertIsNone(fake.authorisation[0])
        self.assertNotIn(TOKEN, output)

    def test_shared_needs_both_viewers(self):
        desktop_check.HOLD_SECONDS = 1
        fake = Fake()
        status, output = asyncio.run(run_check(fake, argv=['--shared']))
        self.assertEqual(status, 0, output)
        self.assertEqual(len(fake.queries), 2)

    def test_shared_fails_when_the_first_viewer_is_evicted(self):
        desktop_check.HOLD_SECONDS = 2
        status, output = asyncio.run(run_check(Fake(drop_first=True), argv=['--shared']))
        self.assertEqual(status, 1, output)
        self.assertIn('closed during verification', output)

    def test_no_picture_fails(self):
        fake = Fake(frames=(SYNC,))
        status, output = asyncio.run(run_check(fake))
        self.assertEqual(status, 1, output)
        self.assertIn('No desktop frame arrived', output)
        self.assertEqual(fake.deleted, [TOKEN])

    def test_guacamole_error_fails(self):
        status, output = asyncio.run(run_check(Fake(frames=('5.error,4.nope,3.519;',))))
        self.assertEqual(status, 1, output)
        self.assertIn('desktop error', output)

    def test_basic_auth_from_a_password_file(self):
        with tempfile.NamedTemporaryFile('w', suffix='.pw') as handle:
            handle.write(PASSWORD + '\n')
            handle.flush()
            fake = Fake()
            status, output = asyncio.run(run_check(fake, {'MALRUNAR_GUAC_TUNNEL_CHECK_USER': 'probe',
                                                          'MALRUNAR_GUAC_TUNNEL_CHECK_PASSWORD_FILE': handle.name}))
        self.assertEqual(status, 0, output)
        self.assertEqual(fake.authorisation[0], 'Basic ' + base64.b64encode(f'probe:{PASSWORD}'.encode()).decode())
        self.assertNotIn(PASSWORD, output)

    def test_missing_and_invalid_settings_are_named(self):
        url, connection = 'MALRUNAR_GUAC_TUNNEL_CHECK_URL', 'MALRUNAR_GUAC_TUNNEL_CHECK_CONNECTION_ID'
        good = {url: 'http://guacamole.invalid/gw', connection: '1'}
        for env, name in (({connection: '1'}, url), ({url: good[url]}, connection),
                          ({**good, url: 'ftp://guacamole.invalid'}, url),
                          ({**good, 'MALRUNAR_GUAC_TUNNEL_CHECK_USER': 'probe'}, 'CHECK_PASSWORD_FILE'),
                          ({**good, 'MALRUNAR_GUAC_TUNNEL_CHECK_TIMEOUT_SECONDS': '0'}, 'CHECK_TIMEOUT_SECONDS')):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(desktop_check.main([], env), 78, env)
            self.assertIn(name, err.getvalue())

    def test_instructions_keep_an_incomplete_suffix(self):
        self.assertEqual(desktop_check.instructions('4.sync,1.1;3.im'), ([['sync', '1']], '3.im'))


if __name__ == '__main__':
    unittest.main()
