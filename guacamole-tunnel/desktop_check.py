"""Open one Guacamole connection the way a viewer does and check that a desktop frame arrives.

Usage: python3 desktop_check.py [--shared]

It gets a token from the Guacamole web application, opens the websocket tunnel for one connection, answers
the `sync` instructions and succeeds once a picture and a `sync` have arrived. With --shared it opens two
viewers and requires both to get a picture and to stay connected for a moment, which is what the
guacamole-tunnel service provides. The token is deleted afterwards. Neither the token, the password nor a
request URL is ever printed.

Settings (MALRUNAR_GUAC_TUNNEL_*, see README.md); a missing or invalid one ends with status 78.
Exit status 0: the desktop answered; 1: it did not.
"""
import asyncio
import os
import sys
from urllib.parse import quote, urlencode, urlsplit

from aiohttp import BasicAuth, ClientSession, ClientTimeout, WSMsgType

PREFIX = 'MALRUNAR_GUAC_TUNNEL_'
EX_CONFIG = 78
HOLD_SECONDS = 3


class ConfigError(Exception):
    """A setting is missing or invalid; the message names it."""


class DesktopFailure(Exception):
    """A diagnostic that contains no session token or credentials."""


def read_config(env):
    def get(name):
        return env.get(PREFIX + name, '').strip()

    url = get('CHECK_URL').rstrip('/')
    if not url:
        raise ConfigError(f'{PREFIX}CHECK_URL is required (the Guacamole web application with its context path)')
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.query or parts.fragment:
        raise ConfigError(f'{PREFIX}CHECK_URL must be an http(s) URL without user name, query or fragment')
    connection = get('CHECK_CONNECTION_ID')
    if not connection:
        raise ConfigError(f'{PREFIX}CHECK_CONNECTION_ID is required (the connection identifier in Guacamole)')
    user, password_file = get('CHECK_USER'), get('CHECK_PASSWORD_FILE')
    if bool(user) != bool(password_file):
        raise ConfigError(f'{PREFIX}CHECK_USER and {PREFIX}CHECK_PASSWORD_FILE are set together or not at all')
    password = ''
    if password_file:
        try:
            with open(password_file, encoding='utf-8') as handle:
                password = handle.read().rstrip('\r\n')
        except (OSError, UnicodeDecodeError):
            raise ConfigError(f'{PREFIX}CHECK_PASSWORD_FILE cannot be read') from None
    timeout = get('CHECK_TIMEOUT_SECONDS') or '40'
    if not (timeout.isascii() and timeout.isdigit() and int(timeout) > 0):
        raise ConfigError(f'{PREFIX}CHECK_TIMEOUT_SECONDS must be a positive whole number')
    return {'url': url, 'connection': connection, 'user': user, 'password': password,
            'data_source': get('DATA_SOURCE') or 'postgresql', 'timeout': int(timeout)}


def instructions(buffer):
    """Return the complete Guacamole instructions of `buffer` and the incomplete rest."""
    complete = []
    start = offset = 0
    arguments = []
    while offset < len(buffer):
        dot = buffer.find('.', offset)
        if dot < 0:
            break
        length = int(buffer[offset:dot])
        end = dot + 1 + length
        if end >= len(buffer):
            break
        arguments.append(buffer[dot + 1:end])
        delimiter = buffer[end]
        offset = end + 1
        if delimiter == ';':
            complete.append(arguments)
            arguments = []
            start = offset
        elif delimiter != ',':
            raise DesktopFailure('Invalid Guacamole instruction')
    return complete, buffer[start:]


async def read_frames(socket, ready):
    buffer = ''
    frame = sync = False
    async for message in socket:
        if message.type != WSMsgType.TEXT:
            break
        parsed, buffer = instructions(buffer + message.data)
        for command in parsed:
            if command[0] == 'error':
                raise DesktopFailure('Guacamole reported a desktop error')
            if command[0] in ('img', 'png', 'jpeg', 'webp'):
                frame = True
            if command[0] == 'sync' and len(command) > 1:
                timestamp = command[1]
                await socket.send_str(f'4.sync,{len(timestamp)}.{timestamp};')
                sync = True
        if frame and sync:
            ready.set()
    raise DesktopFailure('Desktop tunnel closed during verification')


async def watch(session, url, viewers, timeout):
    """Open `viewers` tunnels; all must deliver a frame, and two or more must then stay connected."""
    sockets, readers, waits = [], [], []
    try:
        events = []
        for _ in range(viewers):
            socket = await session.ws_connect(url)
            sockets.append(socket)
            ready = asyncio.Event()
            events.append(ready)
            readers.append(asyncio.create_task(read_frames(socket, ready)))
        readiness = asyncio.gather(*(event.wait() for event in events))
        waits.append(readiness)
        done, _ = await asyncio.wait([readiness, *readers], timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        for reader in readers:
            if reader in done:
                await reader
        if readiness not in done:
            raise DesktopFailure('No desktop frame arrived')
        if viewers > 1:
            hold = asyncio.create_task(asyncio.sleep(HOLD_SECONDS))
            waits.append(hold)
            done, _ = await asyncio.wait([hold, *readers], return_when=asyncio.FIRST_COMPLETED)
            for reader in readers:
                if reader in done:
                    await reader
    finally:
        for task in [*readers, *waits]:
            task.cancel()
        await asyncio.gather(*readers, *waits, return_exceptions=True)
        for socket in sockets:
            await socket.close()


async def check(config, shared=False):
    root = config['url']
    auth = BasicAuth(config['user'], config['password'], encoding='utf-8') if config['user'] else None
    async with ClientSession(auth=auth, timeout=ClientTimeout(total=config['timeout'] + 5)) as session:
        async with session.post(root + '/api/tokens', data={}) as response:
            response.raise_for_status()
            token = (await response.json())['authToken']
        try:
            query = urlencode({
                'token': token, 'GUAC_DATA_SOURCE': config['data_source'], 'GUAC_ID': config['connection'],
                'GUAC_TYPE': 'c', 'GUAC_WIDTH': '1280', 'GUAC_HEIGHT': '720', 'GUAC_DPI': '96',
                'GUAC_IMAGE': 'image/png',
            })
            await watch(session, root + '/websocket-tunnel?' + query, 2 if shared else 1, config['timeout'])
        finally:
            async with session.delete(root + '/api/tokens/' + quote(token, safe='')):
                pass
    if shared:
        return 'two viewers delivered desktop frames and stayed connected together'
    return 'the websocket tunnel delivered a desktop frame'


def main(argv, env):
    if argv not in ([], ['--shared']):
        print('usage: desktop_check.py [--shared]', file=sys.stderr)
        return 2
    try:
        config = read_config(env)
    except ConfigError as error:
        print(f'desktop check: configuration error: {error}', file=sys.stderr)
        return EX_CONFIG
    try:
        result = asyncio.run(check(config, shared=bool(argv)))
    except Exception as error:
        # Requests carry the session token: only our own messages or the exception's class are printed.
        detail = str(error) if isinstance(error, DesktopFailure) else type(error).__name__
        print(f'desktop check failed: {detail}', file=sys.stderr)
        return 1
    print(f'desktop check passed: {result}')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:], os.environ))
