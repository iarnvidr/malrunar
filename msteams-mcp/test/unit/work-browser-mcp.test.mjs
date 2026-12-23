// libexec/work-browser-mcp.mjs as an MCP client sees it: the protocol, the tool list, and the behaviour
// that matters when the browser has several windows, pages that are not web pages, and a connection that
// drops. The browser is a model in memory (fixtures/fake-tail-client.mjs stands in for the Tail client and
// the extension, a small WebSocket server for WebDriver BiDi) and the X display is fake (fixtures/fake-x11.mjs
// answers xdotool, xprop, xdpyinfo and import), so nothing here needs a browser or a desktop. The real
// browser is exercised in smoke.sh and test/e2e.
import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { createServer } from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCRIPT = path.join(HERE, '../../libexec/work-browser-mcp.mjs');
const FIXTURES = path.join(HERE, 'fixtures');
const hasDisplay = (() => { try { return fs.readdirSync('/tmp/.X11-unix').some(name => /^X\d+$/.test(name)); } catch { return false; } })();

const OLD_TOOLS = ['browser_click', 'browser_file_text', 'browser_key', 'browser_navigate', 'browser_read',
  'browser_screenshot', 'browser_scroll', 'browser_tabs', 'browser_type', 'browser_windows'];

function session(env = {}) {
  const child = spawn(process.execPath, [SCRIPT], { env: { PATH: process.env.PATH, HOME: process.env.HOME || '/tmp', ...env }, stdio: ['pipe', 'pipe', 'inherit'] });
  const waiting = new Map();
  let buffer = '';
  child.stdout.on('data', chunk => {
    buffer += chunk;
    let at;
    while ((at = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, at); buffer = buffer.slice(at + 1);
      if (!line) continue;
      const message = JSON.parse(line);
      waiting.get(message.id)?.(message);
    }
  });
  let next = 0;
  const request = (method, params) => new Promise((resolve, reject) => {
    const id = ++next;
    const timer = setTimeout(() => reject(new Error(`${method} timed out`)), 60000);
    waiting.set(id, message => { clearTimeout(timer); resolve(message); });
    child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n');
  });
  return {
    request,
    // A tool call: the content on success; on an error result, an Error carrying the text.
    async tool(name, args = {}) {
      const message = await request('tools/call', { name, arguments: args });
      if (message.error) throw new Error(message.error.message);
      if (message.result.isError) throw new Error(message.result.content[0].text);
      return message.result.content;
    },
    async json(name, args = {}) { return JSON.parse((await this.tool(name, args))[0].text); },
    close: () => { child.stdin.end(); child.kill(); },
  };
}

// A browser with two windows whose X windows are both titled "Mozilla Firefox": a window showing an empty new
// tab, and the focused one with a web page and a background tab.
function world(extraEnv = {}, state = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wb-mcp-'));
  const file = name => path.join(dir, name);
  fs.writeFileSync(file('state.json'), JSON.stringify({
    clock: 100, nextTab: 30, nextWindow: 3, log: [], typed: null, activeX11: null,
    windows: [{ id: 1, focused: false, lastFocused: false, preface: '' }, { id: 2, focused: true, lastFocused: true, preface: '' }],
    tabs: [
      { id: 11, windowId: 1, url: 'about:newtab', title: 'New Tab', active: true, status: 'complete', index: 0, lastAccessed: 50 },
      { id: 21, windowId: 2, url: 'https://example.com/a', title: 'Page A', active: true, status: 'complete', index: 0, lastAccessed: 90 },
      { id: 22, windowId: 2, url: 'https://example.com/b', title: 'Page B', active: false, status: 'complete', index: 1, lastAccessed: 70 },
    ],
    ...state,
  }));
  fs.writeFileSync(file('x11.json'), JSON.stringify({ windows: [{ id: '8388610', browserWindow: 1 }, { id: '8388612', browserWindow: 2 }], active: '8388612' }));
  fs.writeFileSync(file('x11.log'), '');
  fs.mkdirSync(file('bin'));
  for (const name of ['xdpyinfo', 'xdotool', 'xprop', 'import']) {
    fs.writeFileSync(file(`bin/${name}`), `#!/bin/sh\nexec "${process.execPath}" "${FIXTURES}/fake-x11.mjs" ${name} "$@"\n`, { mode: 0o755 });
  }
  fs.mkdirSync(file('proc/4242'), { recursive: true });
  fs.mkdirSync(file('downloads'));
  fs.writeFileSync(file('proc/4242/cmdline'), 'firefox\0-profile\0/profile-under-test\0');
  const env = {
    PATH: `${file('bin')}:${process.env.PATH}`, DISPLAY: ':99', DOWNLOADS: file('downloads'),
    MALRUNAR_MSTEAMS_MCP_BROWSER_MCP_BACKEND: 'tail', MALRUNAR_MSTEAMS_MCP_TAIL_CLIENT: path.join(FIXTURES, 'fake-tail-client.mjs'),
    MALRUNAR_MSTEAMS_MCP_BROWSER_PROFILE_DIR: '/profile-under-test', MALRUNAR_MSTEAMS_MCP_PROC_DIR: file('proc'),
    MALRUNAR_MSTEAMS_MCP_DOWNLOADS_DIR: file('downloads'), TAIL_MCP_URL: 'http://127.0.0.1:9/mcp',
    FAKE_STATE: file('state.json'), FAKE_X11: file('x11.json'), FAKE_X11_LOG: file('x11.log'), ...extraEnv,
  };
  const s = session(env);
  return {
    ...s,
    state: () => JSON.parse(fs.readFileSync(file('state.json'), 'utf8')),
    x11: () => fs.readFileSync(file('x11.log'), 'utf8').split('\n').filter(Boolean).map(line => JSON.parse(line)),
    // How many times the browser was asked for something (a method, or `action:<name>`).
    asked: name => JSON.parse(fs.readFileSync(file('state.json'), 'utf8')).log.filter(entry => entry === name).length,
    dir,
    close() { s.close(); fs.rmSync(dir, { recursive: true, force: true }); },
  };
}

test('initialize and tools/list speak MCP and keep the ten original browser tools', async () => {
  const s = session();
  try {
    const init = await s.request('initialize', { protocolVersion: '2024-11-05', capabilities: {}, clientInfo: { name: 'test', version: '0' } });
    assert.equal(init.result.serverInfo.name, 'malrunar-work-browser-mcp');
    const list = await s.request('tools/list', {});
    const names = list.result.tools.map(tool => tool.name);
    for (const name of OLD_TOOLS) assert.ok(names.includes(name), `${name} is still listed`);
    for (const name of ['browser_new_tab', 'browser_new_window', 'browser_close_tab', 'browser_close_window', 'browser_switch_tab', 'browser_back',
      'browser_forward', 'browser_reload', 'browser_wait', 'browser_eval', 'browser_cookies', 'browser_download', 'browser_upload', 'browser_health']) {
      assert.ok(names.includes(name), `${name} is listed`);
    }
    for (const tool of list.result.tools) assert.equal(tool.inputSchema.type, 'object');
    // The argument shapes of the original tools did not change: the same required arguments.
    const byName = Object.fromEntries(list.result.tools.map(tool => [tool.name, tool.inputSchema]));
    assert.deepEqual(byName.browser_navigate.required, ['url']);
    assert.deepEqual(byName.browser_click.required, ['x', 'y']);
    assert.ok('window_id' in byName.browser_read.properties && 'tab_url' in byName.browser_read.properties);
    const unknown = await s.request('no/such/method', {});
    assert.match(unknown.error.message, /Unknown method/);
  } finally { s.close(); }
});

test('without a browser or a display a tool call returns an error result that says so', { skip: hasDisplay }, async () => {
  const s = session({ MALRUNAR_MSTEAMS_MCP_BIDI_URL: 'ws://127.0.0.1:1/session' });
  try {
    await assert.rejects(s.tool('browser_windows'), /BiDi is not reachable|BiDi connect timeout|No reachable desktop display|xdpyinfo failed|sh failed/);
  } finally { s.close(); }
});

test('selecting the tail backend does not crash the server when its client is missing', async () => {
  const s = session({ MALRUNAR_MSTEAMS_MCP_BROWSER_MCP_BACKEND: 'tail', MALRUNAR_MSTEAMS_MCP_TAIL_CLIENT: '/nonexistent/client.mjs', TAIL_MCP_URL: 'http://127.0.0.1:9/mcp' });
  try {
    await assert.rejects(s.tool('browser_tabs'), /nonexistent|Cannot find/);
    assert.ok((await s.request('tools/list', {})).result.tools.length > 10);
  } finally { s.close(); }
});

test('two windows with generic X titles: windows are told apart by the browser\'s own ids', async () => {
  const w = world();
  try {
    const windows = await w.json('browser_windows');
    assert.deepEqual(windows.map(item => [item.id, item.focused, item.tab_count]), [['1', false, 1], ['2', true, 2]]);
    assert.equal(windows[0].active_tab.url, 'about:newtab');
    assert.equal(windows[1].active_tab.url, 'https://example.com/a');

    // No arguments: the active tab of the focused window, not "could not match this window".
    assert.match((await w.tool('browser_read'))[0].text, /URL: https:\/\/example\.com\/a\nTitle: Page A\n\nText of https:\/\/example\.com\/a/);
    // The other window by its id, and a background tab by id, without switching to it.
    assert.match((await w.tool('browser_read', { window_id: '1' }))[0].text, /about:newtab/);
    assert.match((await w.tool('browser_read', { tab_id: 22 }))[0].text, /URL: https:\/\/example\.com\/b/);
    assert.match((await w.tool('browser_read', { tab_url: 'https://example.com/b' }))[0].text, /Page B/);
    assert.equal(w.asked('action:focus-tab'), 0, 'reading does not change what is shown');

    const tabs = await w.json('browser_tabs');
    assert.deepEqual(tabs.map(tab => [tab.tab_id, tab.window_id, tab.active]), [[11, '1', true], [21, '2', true], [22, '2', false]]);
    assert.ok(tabs.every(tab => 'url' in tab && 'title' in tab), 'browser_tabs still lists url and title');

    await assert.rejects(w.tool('browser_read', { window_id: '99' }), /No browser window with id 99/);
    await assert.rejects(w.tool('browser_read', { tab_id: 5 }), /No tab with id 5/);
  } finally { w.close(); }
});

test('screenshot and input go to the X window of the chosen browser window', async () => {
  const w = world();
  try {
    const [image] = await w.tool('browser_screenshot', { window_id: '1' });
    assert.equal(image.mimeType, 'image/png');
    assert.equal(Buffer.from(image.data, 'base64').subarray(1, 4).toString(), 'PNG');
    const shots = () => w.x11().filter(call => call.command === 'import').map(call => call.args[call.args.indexOf('-window') + 1]);
    assert.deepEqual(shots(), ['8388610'], 'window 1 is the first X window');
    assert.equal(w.state().windows[0].preface, '', 'the title marker was taken off again');
    assert.equal(w.asked('action:update-window'), 2, 'one marker set, one cleared');

    // Without a window_id: the focused browser window. The mapping of window 2 is found the same way.
    await w.tool('browser_screenshot');
    assert.deepEqual(shots(), ['8388610', '8388612']);

    // A second shot of window 1 reuses what was learned instead of marking the window again.
    const marks = w.asked('action:update-window');
    await w.tool('browser_screenshot', { window_id: '1' });
    assert.equal(w.asked('action:update-window'), marks);
    assert.deepEqual(shots(), ['8388610', '8388612', '8388610']);

    // Input raises the window it is meant for, in the browser and on the display.
    await w.tool('browser_click', { window_id: '1', x: 10, y: 20 });
    const calls = w.x11();
    assert.ok(calls.some(call => call.command === 'xdotool' && call.args[0] === 'windowactivate' && call.args.at(-1) === '8388610'));
    assert.ok(calls.some(call => call.command === 'xdotool' && call.args[0] === 'mousemove' && call.args.includes('8388610')));
    assert.equal(w.state().windows[0].focused, true);

    // The X window id that browser_windows used to return still selects that window.
    assert.match((await w.tool('browser_read', { window_id: '8388610' }))[0].text, /about:newtab/);
  } finally { w.close(); }
});

test('a window the browser cannot mark falls back to the title, and says so when it cannot decide', async () => {
  const w = world({ FAKE_OLD_EXTENSION: '1' });
  try {
    // The old extension has no window control, but tabs and reads still work (the default window is the most recently used).
    assert.match((await w.tool('browser_read'))[0].text, /Text of https:\/\/example\.com\/a/);
    await assert.rejects(w.tool('browser_screenshot'), /older than this MCP|Could not tell which desktop window/);
    await assert.rejects(w.tool('browser_new_tab', { url: 'about:blank' }), /newer tail-browser-mcp/);
  } finally { w.close(); }
});

test('pages that are not web pages are never sent to the permission path', async () => {
  const w = world();
  try {
    const evaluated = () => w.asked('script.evaluate');
    const before = evaluated();
    // The extension used to answer these with: Type error for parameter permissions ... "null/*".
    const text = (await w.tool('browser_read', { window_id: '1' }))[0].text;
    assert.match(text, /URL: about:newtab/);
    assert.match(text, /about: page, which scripts cannot read/);
    assert.equal((await w.tool('browser_screenshot', { window_id: '1' }))[0].type, 'image');
    assert.equal(evaluated(), before, 'no page script was run in about:newtab');
    await assert.rejects(w.tool('browser_eval', { window_id: '1', expression: '1+1' }), /Scripts cannot run in a about: page/);
    assert.equal(evaluated(), before);
    // ...while a web page is evaluated.
    assert.deepEqual(await w.json('browser_eval', { tab_id: 21, expression: 'document.title' }), { evaluated: true });
  } finally { w.close(); }
});

test('a site on the deny list is not screenshotted either', async () => {
  const w = world({}, { tabs: [{ id: 21, windowId: 2, url: 'https://denied.example/x', title: 'D', active: true, status: 'complete', index: 0, lastAccessed: 90 }], windows: [{ id: 2, focused: true, lastFocused: true, preface: '' }] });
  try {
    await assert.rejects(w.tool('browser_screenshot'), /deny list/);
    assert.equal(w.x11().filter(call => call.command === 'import').length, 0);
  } finally { w.close(); }
});

test('browser_navigate accepts about:blank and any scheme, and uses the address bar when the API refuses', async () => {
  const w = world();
  try {
    assert.match((await w.tool('browser_navigate', { window_id: '1', url: 'about:blank' }))[0].text, /^Loaded/);
    assert.equal(w.state().tabs.find(tab => tab.id === 11).url, 'about:blank');
    assert.equal(w.x11().filter(call => call.command === 'xdotool' && call.args[0] === 'key').length, 0, 'no keyboard needed for about:blank');

    // Firefox refuses to open about:preferences from an extension: the URL is typed into the address bar.
    assert.match((await w.tool('browser_navigate', { window_id: '1', url: 'about:preferences' }))[0].text, /^Loaded/);
    const typed = w.x11().filter(call => call.command === 'xdotool').map(call => call.args);
    assert.ok(typed.some(args => args[0] === 'key' && args.includes('ctrl+l')), 'focused the address bar');
    assert.ok(typed.some(args => args[0] === 'type' && args.at(-1) === 'about:preferences'), 'typed the URL');
    assert.ok(typed.some(args => args[0] === 'key' && args.at(-1) === 'Return'));
    assert.equal(w.state().tabs.find(tab => tab.id === 11).url, 'about:preferences');

    // https goes through the API, in the default window: typing raised window 1, so that is the focused one now.
    await w.tool('browser_navigate', { url: 'https://example.com/c' });
    assert.equal(w.state().tabs.find(tab => tab.id === 11).url, 'https://example.com/c');
    await w.tool('browser_navigate', { window_id: '2', url: 'https://example.com/d' });
    assert.equal(w.state().tabs.find(tab => tab.id === 21).url, 'https://example.com/d');

    await assert.rejects(w.tool('browser_navigate', { url: 'example.com' }), /needs a scheme/);
    await assert.rejects(w.tool('browser_navigate', { url: 'https://x.example/\nctrl+l' }), /one line/);
  } finally { w.close(); }
});

test('browser_new_tab and browser_new_window open any URL; a refused one is typed in', async () => {
  const w = world();
  try {
    const blank = await w.json('browser_new_tab', { window_id: '1' });
    assert.equal(blank.url, 'about:blank');
    assert.equal(blank.window_id, '1');
    const newtab = await w.json('browser_new_tab', { url: 'about:newtab' });
    assert.equal(newtab.window_id, '2', 'the default window is the focused one');
    const source = await w.json('browser_new_tab', { url: 'view-source:https://example.com/a' });
    assert.equal(source.url, 'view-source:https://example.com/a');
    const background = await w.json('browser_new_tab', { url: 'https://example.com/d', background: true });
    assert.equal(background.active, false);
    const created = await w.json('browser_new_window', { url: 'https://example.com/w' });
    assert.equal(created.url, 'https://example.com/w');
    assert.equal((await w.json('browser_windows')).length, 3);
  } finally { w.close(); }
});

test('switching, closing and history', async () => {
  const w = world();
  try {
    assert.equal((await w.json('browser_switch_tab', { tab_id: 22 })).active, true);
    assert.equal(w.state().tabs.find(tab => tab.id === 21).active, false);
    assert.match((await w.tool('browser_read'))[0].text, /Page B/);

    assert.equal((await w.json('browser_reload', { tab_id: 22 })).status, 'complete');
    await w.json('browser_back', { tab_id: 22 });
    await w.json('browser_forward', { tab_id: 22 });
    assert.equal(w.asked('action:back') + w.asked('action:forward') + w.asked('action:reload'), 3);

    assert.equal((await w.json('browser_wait', { tab_id: 22, text: 'Text of' })).tab_id, 22);
    const waited = await w.json('browser_wait', { tab_id: 22, url_contains: 'nowhere', timeout_ms: 1000 });
    assert.equal(waited.timed_out, true);

    const closed = await w.json('browser_close_tab', { tab_id: 22 });
    assert.equal(closed.closed.tab_id, 22);
    assert.equal(w.state().tabs.some(tab => tab.id === 22), false);
    // The last tab of window 2 closes the window; the last tab of the browser is kept.
    assert.equal((await w.json('browser_close_tab', { tab_id: 21 })).window_closed, true);
    await assert.rejects(w.tool('browser_close_tab', { tab_id: 11 }), /last tab of the browser/);
    await assert.rejects(w.tool('browser_close_window', { window_id: '1' }), /last browser window/);
    assert.equal((await w.json('browser_windows')).length, 1);
  } finally { w.close(); }
});

test('cookies are described, never returned; uploads and downloads', async () => {
  const w = world();
  try {
    const [cookie] = await w.json('browser_cookies', { domain: 'example.com' });
    assert.equal(cookie.name, 'session');
    assert.equal('value' in cookie, false);
    assert.equal(cookie.valueLength, 12);

    const file = path.join(w.dir, 'upload.txt');
    fs.writeFileSync(file, 'hello');
    assert.deepEqual(await w.json('browser_upload', { tab_id: 21, selector: 'input[type=file]', path: file }), { uploaded: 'upload.txt', bytes: 5 });

    // A download: the file appears in the downloads directory while the browser navigates.
    const pending = w.json('browser_download', { url: 'https://example.com/report.pdf' });
    await new Promise(resolve => setTimeout(resolve, 700));
    fs.writeFileSync(path.join(w.dir, 'downloads/report.pdf'), 'PDF');
    const downloaded = await pending;
    assert.equal(downloaded.name, 'report.pdf');
    assert.equal(downloaded.bytes, 3);
  } finally { w.close(); }
});

test('a connection that is not there yet is retried with a pause, and a navigation is never repeated', async () => {
  const w = world({ FAKE_FAIL_CONNECTIONS: '2' });
  try {
    assert.equal((await w.json('browser_tabs')).length, 3, 'the third attempt connected');
  } finally { w.close(); }

  const n = world({ FAKE_TIMEOUT_ONCE: 'browsingContext.navigate' });
  try {
    // The request left and the browser never answered: it may have happened, so it is reported, not repeated.
    await assert.rejects(n.tool('browser_navigate', { url: 'https://example.com/once' }), /Timed out waiting for response/);
    assert.equal(n.asked('browsingContext.navigate'), 1);
  } finally { n.close(); }

  // A connection that resets after the browser acted looks like "never connected": a navigation or close must
  // still happen once (a repeated close would close whatever tab became active next).
  const reset = world({ FAKE_RESET_ONCE: 'browsingContext.navigate' });
  try {
    await assert.rejects(reset.tool('browser_navigate', { url: 'https://example.com/once' }), /ECONNRESET/);
    assert.equal(reset.asked('browsingContext.navigate'), 1);
  } finally { reset.close(); }
  const closing = world({ FAKE_RESET_ONCE: 'browsingContext.close' });
  try {
    await assert.rejects(closing.tool('browser_close_tab', { tab_id: 22 }), /ECONNRESET/);
    assert.equal(closing.asked('browsingContext.close'), 1);
    assert.deepEqual(closing.state().tabs.map(tab => tab.id), [11, 21], 'only the chosen tab was closed');
  } finally { closing.close(); }

  const r = world({ FAKE_TIMEOUT_ONCE: 'script.evaluate' });
  try {
    // A read can simply be asked again.
    assert.match((await r.tool('browser_read'))[0].text, /Text of https:\/\/example\.com\/a/);
    assert.ok(r.asked('script.evaluate') >= 2);
  } finally { r.close(); }
});

test('when the browser never connects the error says what to check', async () => {
  const w = world({ FAKE_FAIL_CONNECTIONS: '99' });
  try {
    await assert.rejects(w.tool('browser_tabs'), error => {
      assert.match(error.message, /is not connected/);
      assert.match(error.message, /Tail MCP server is not reachable at http:\/\/127\.0\.0\.1:9\/mcp/);
      return true;
    });
    const health = await w.json('browser_health');
    assert.equal(health.ok, false);
    assert.equal(health.backend, 'tail');
    assert.equal(health.tail_server.reachable, false);
  } finally { w.close(); }
});

test('browser_health reports what works', async () => {
  const w = world();
  try {
    const health = await w.json('browser_health');
    assert.deepEqual([health.ok, health.tabs, health.windows, health.window_control, health.desktop_windows], [true, 3, 2, true, 2]);
  } finally { w.close(); }
});

// A minimal WebDriver BiDi endpoint: enough of the WebSocket protocol for the Node client, and a browsing
// context tree that the protocol commands change.
function bidiServer() {
  const contexts = [{ context: 'ctx-1', url: 'about:blank', clientWindow: 'win-a', title: '', visible: true }, { context: 'ctx-2', url: 'https://example.com/a', clientWindow: 'win-b', title: 'Page A', visible: true }];
  const commands = [];
  const server = createServer();
  server.on('upgrade', (request, socket) => {
    socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${createHash('sha1').update(request.headers['sec-websocket-key'] + ['258EAFA5', 'E914', '47DA', '95CA', 'C5AB0DC85B11'].join('-')).digest('base64')}\r\n\r\n`);
    const reply = value => {
      const body = Buffer.from(JSON.stringify(value));
      const head = body.length < 126 ? Buffer.from([0x81, body.length]) : Buffer.from([0x81, 126, body.length >> 8, body.length & 255]);
      socket.write(Buffer.concat([head, body]));
    };
    let buffer = Buffer.alloc(0);
    socket.on('data', chunk => {
      buffer = Buffer.concat([buffer, chunk]);
      for (;;) {
        if (buffer.length < 2) return;
        let length = buffer[1] & 127, offset = 2;
        if (length === 126) { length = buffer.readUInt16BE(2); offset = 4; }
        if (buffer.length < offset + 4 + length) return;
        const mask = buffer.subarray(offset, offset + 4);
        const payload = Buffer.from(buffer.subarray(offset + 4, offset + 4 + length).map((byte, i) => byte ^ mask[i % 4]));
        buffer = buffer.subarray(offset + 4 + length);
        let message;
        try { message = JSON.parse(payload.toString()); } catch { socket.end(); return; }
        commands.push({ method: message.method, params: message.params });
        const done = result => reply({ type: 'success', id: message.id, result });
        const find = id => contexts.find(c => c.context === id);
        switch (message.method) {
          case 'browsingContext.getTree': done({ contexts: contexts.map(({ context, url, clientWindow }) => ({ context, url, clientWindow, children: [] })) }); break;
          case 'script.evaluate': {
            const c = find(message.params.target.context);
            const expression = message.params.expression;
            const value = expression.includes('visibilityState') ? JSON.stringify([c.title, 'visible'])
              : expression.includes('location.href') ? JSON.stringify([c.title, c.url]) : `Text of ${c.url}`;
            done({ type: 'success', result: { type: 'string', value } });
            break;
          }
          case 'browsingContext.navigate': Object.assign(find(message.params.context), { url: message.params.url, title: 'Loaded' }); done({ navigation: 'n' }); break;
          case 'browsingContext.create': contexts.push({ context: `ctx-${contexts.length + 1}`, url: 'about:blank', clientWindow: message.params.type === 'window' ? 'win-c' : 'win-b', title: '', visible: true }); done({ context: contexts.at(-1).context }); break;
          case 'browsingContext.close': contexts.splice(contexts.indexOf(find(message.params.context)), 1); done({}); break;
          default: done({});
        }
      }
    });
  });
  return new Promise(resolve => server.listen(0, '127.0.0.1', () => resolve({ port: server.address().port, commands, contexts, close: () => server.close() })));
}

test('with BiDi off the address-bar navigation of earlier versions still works', async () => {
  const w = world({ MALRUNAR_MSTEAMS_MCP_BROWSER_MCP_BACKEND: 'bidi', MALRUNAR_MSTEAMS_MCP_BIDI_URL: 'ws://127.0.0.1:1/session' });
  try {
    assert.match((await w.tool('browser_navigate', { url: 'https://example.com/typed' }))[0].text, /^Done\./);
    const typed = w.x11().filter(call => call.command === 'xdotool').map(call => call.args);
    assert.ok(typed.some(args => args[0] === 'type' && args.at(-1) === 'https://example.com/typed'));
    assert.ok(typed.some(args => args[0] === 'key' && args.includes('ctrl+l')));
    // Input needs no page access either.
    await w.tool('browser_key', { key: 'Escape' });
  } finally { w.close(); }
});

test('the BiDi backend lists windows by client window and opens about:blank', async () => {
  const bidi = await bidiServer();
  const w = world({ MALRUNAR_MSTEAMS_MCP_BROWSER_MCP_BACKEND: 'bidi', MALRUNAR_MSTEAMS_MCP_BIDI_URL: `ws://127.0.0.1:${bidi.port}/session` });
  try {
    const tabs = await w.json('browser_tabs');
    assert.deepEqual(tabs.map(tab => [tab.tab_id, tab.window_id, tab.url]), [['ctx-1', 'win-a', 'about:blank'], ['ctx-2', 'win-b', 'https://example.com/a']]);
    assert.deepEqual((await w.json('browser_windows')).map(item => item.id), ['win-a', 'win-b']);
    assert.match((await w.tool('browser_read', { tab_id: 'ctx-2' }))[0].text, /URL: https:\/\/example\.com\/a/);
    await w.tool('browser_navigate', { tab_id: 'ctx-2', url: 'about:blank' });
    assert.equal(bidi.contexts[1].url, 'about:blank');
    const created = await w.json('browser_new_tab', { window_id: 'win-b', url: 'about:blank' });
    assert.equal(created.window_id, 'win-b');
    assert.ok(bidi.commands.some(command => command.method === 'browsingContext.create' && command.params.type === 'tab'));
  } finally { w.close(); bidi.close(); }
});

// Two windows as seen on a test VM: window 1 shows about:blank, window 7 is the one being worked in.
const twoWindows = (windows, tabs) => ({
  windows: windows.map(([id, focused, lastFocused]) => ({ id, focused, lastFocused, preface: '' })),
  tabs: tabs.map(([id, windowId, url, lastAccessed, active = true]) => ({ id, windowId, url, title: url === 'about:blank' ? '' : `Page at ${url}`, active, status: 'complete', index: 0, lastAccessed })),
});

test('every default is the active tab of the focused window, even when another window was used later', async () => {
  const { windows, tabs } = twoWindows([[1, false, false], [7, true, true]],
    [[11, 1, 'about:blank', 500], [71, 7, 'https://example.com/seven', 90], [72, 7, 'https://example.com/other', 70, false]]);
  const w = world({}, { windows, tabs });
  try {
    const listed = await w.json('browser_windows');
    assert.equal(listed.find(x => x.window_id === '7').focused, true);
    assert.match((await w.tool('browser_read'))[0].text, /Page at https:\/\/example\.com\/seven/);
    assert.equal((await w.json('browser_reload', {})).tab_id, 71);
    assert.equal((await w.json('browser_switch_tab', {})).tab_id, 71);
    const closed = await w.json('browser_close_tab', {});
    assert.equal(closed.closed.tab_id, 71);
    assert.equal(closed.window_closed, false);
    assert.equal(w.state().tabs.some(t => t.id === 11), true, 'the about:blank tab of window 1 stays');
    assert.equal(w.state().windows.some(x => x.id === 1), true);
  } finally { w.close(); }
});

test('with no focused window the last focused one is used, and then the most recently used active tab', async () => {
  const lastFocused = twoWindows([[1, false, false], [7, false, true]], [[11, 1, 'about:blank', 500], [71, 7, 'https://example.com/seven', 90]]);
  const a = world({}, lastFocused);
  try {
    assert.equal((await a.json('browser_reload', {})).tab_id, 71);
    assert.equal((await a.json('browser_close_tab', {})).closed.tab_id, 71);
  } finally { a.close(); }
  const recent = twoWindows([[1, false, false], [7, false, false]], [[11, 1, 'about:blank', 50], [71, 7, 'https://example.com/seven', 90]]);
  const b = world({}, recent);
  try {
    assert.equal((await b.json('browser_close_tab', {})).closed.tab_id, 71);
  } finally { b.close(); }
});

test('when the browser reports focus on several windows the most recently used one wins; a tie closes nothing', async () => {
  const both = twoWindows([[1, true, false], [7, true, true]], [[11, 1, 'about:blank', 50], [71, 7, 'https://example.com/seven', 90]]);
  const a = world({}, both);
  try {
    assert.match((await a.tool('browser_read'))[0].text, /seven/);
    assert.equal((await a.json('browser_close_tab', {})).closed.tab_id, 71);
  } finally { a.close(); }
  // Nothing tells the windows apart: reading may guess, closing must not.
  const tie = twoWindows([[1, true, false], [7, true, true]], [[11, 1, 'about:blank', 0], [71, 7, 'https://example.com/seven', 0]]);
  const b = world({}, tie);
  try {
    assert.ok((await b.tool('browser_read'))[0].text.length > 0);
    const before = b.asked('browsingContext.close');
    await assert.rejects(b.tool('browser_close_tab', {}), /nothing was closed.*tab_id 11.*tab_id 71/s);
    assert.equal(b.asked('browsingContext.close'), before);
    assert.equal(b.state().tabs.length, 2);
    // Naming the tab is always enough.
    assert.equal((await b.json('browser_close_tab', { tab_id: 71 })).closed.tab_id, 71);
  } finally { b.close(); }
});

test('a refusal from this build says the tool is switched off; a bare one says the extension is older', async () => {
  const off = world({ FAKE_DISABLED_TOOL: '1' });
  try {
    await assert.rejects(off.tool('browser_new_tab', { url: 'about:blank' }), error => {
      assert.match(error.message, /switched off in its settings/);
      assert.match(error.message, /'browser-action'/);
      assert.doesNotMatch(error.message, /older than this MCP/);
      return true;
    });
    const health = await off.json('browser_health');
    assert.equal(health.extension_version, '2.0.23.4');
    assert.match(health.extension_note, /switched off/);
  } finally { off.close(); }
  const old = world({ FAKE_OLD_EXTENSION: '1' });
  try {
    await assert.rejects(old.tool('browser_new_tab', { url: 'about:blank' }), error => {
      assert.match(error.message, /older than this MCP/);
      assert.match(error.message, /restart the work browser/);
      return true;
    });
    const health = await old.json('browser_health');
    assert.equal(health.extension_version, null);
    assert.match(health.extension_note, /older than this MCP/);
  } finally { old.close(); }
  const current = world();
  try {
    assert.equal((await current.json('browser_health')).extension_version, '2.0.23.4');
  } finally { current.close(); }
});

test('an extension that reports no window ids and no recency: reads guess, closing refuses', async () => {
  const tabs = [[11, null, 'about:blank', 0], [71, null, 'https://example.com/seven', 0]].map(([id, windowId, url, lastAccessed]) =>
    ({ id, windowId, url, title: `Page at ${url}`, active: true, status: 'complete', index: 0, lastAccessed }));
  const w = world({ FAKE_OLD_EXTENSION: '1' }, { tabs, windows: [] });
  try {
    assert.ok((await w.tool('browser_read'))[0].text.length > 0);
    await assert.rejects(w.tool('browser_close_tab', {}), /nothing was closed/);
    assert.equal(w.state().tabs.length, 2);
    assert.equal((await w.json('browser_close_tab', { tab_url: 'https://example.com/seven' })).closed.tab_id, 71);
  } finally { w.close(); }
});

test('when the browser cannot tell the windows apart the desktop\'s keyboard focus decides', async () => {
  // Both windows flagged focused, nothing used more recently; the fake desktop has window 2 in front.
  const { windows, tabs } = twoWindows([[1, true, false], [2, true, true]], [[11, 1, 'about:blank', 0], [21, 2, 'https://example.com/two', 0]]);
  const w = world({}, { windows, tabs });
  try {
    assert.match((await w.tool('browser_read'))[0].text, /two/);
    assert.equal((await w.json('browser_close_tab', {})).closed.tab_id, 21);
    assert.equal(w.state().tabs.some(t => t.id === 11), true);
  } finally { w.close(); }
});

