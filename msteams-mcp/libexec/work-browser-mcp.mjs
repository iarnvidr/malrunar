#!/usr/bin/env node
// A stdio MCP server that looks at and drives the VISIBLE Firefox of the work-browser component. A
// fresh Playwright context cannot attach to Firefox's locked, signed-in profile, so this controls the
// browser windows on the shared X display, and the agent and the person see the same tabs and login
// state. Windows and tabs are identified by the browser's own ids (the extension's window and tab ids, or
// WebDriver BiDi's client windows and browsing contexts), never by the X11 window title, which is the
// same generic string for every Firefox window. Page text is read through WebDriver BiDi (Firefox started
// with --remote-debugging-port, see the README) or, optionally, through the Tail extension of the
// tail-browser-mcp component. X11 is used only for what has no API: real mouse and keyboard input and
// full-window screenshots.
//
// Settings (all optional): MALRUNAR_MSTEAMS_MCP_BROWSER_PROFILE_DIR (the profile of the browser whose
// windows are exposed; set by malrunar-msteams-mcp), MALRUNAR_MSTEAMS_MCP_BROWSER_MCP_BACKEND
// (`bidi`, the default, or `tail`), MALRUNAR_MSTEAMS_MCP_BIDI_URL (default ws://127.0.0.1:9222/session),
// MALRUNAR_MSTEAMS_MCP_TAIL_CLIENT (default /opt/malrunar/tail-browser-mcp/client.mjs),
// MALRUNAR_MSTEAMS_MCP_DOWNLOADS_DIR (default ~/Downloads), MALRUNAR_MSTEAMS_MCP_PROC_DIR (default /proc;
// where a window's process command line is read).
import { spawnSync } from 'node:child_process';
import { createInterface } from 'node:readline';
import { randomBytes } from 'node:crypto';
import { mkdtempSync, readFileSync, readdirSync, rmSync, statSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { join } from 'node:path';

const run = (cmd, args, options = {}) => {
  const result = spawnSync(cmd, args, { encoding: 'utf8', timeout: 15000, maxBuffer: 8 * 1024 * 1024, ...options });
  if (result.error || result.status !== 0) throw new Error(`${cmd} failed: ${(result.stderr || result.error?.message || '').trim()}`);
  return result.stdout.trim();
};
const sleep = ms => new Promise(r => setTimeout(r, ms));

// ---- The X display: windows of the visible browser, and real input -------------------------------

function display() {
  if (process.env.DISPLAY) {
    try { run('xdpyinfo', []); return; } catch { /* Find the current xrdp display. */ }
  }
  const sockets = run('sh', ['-c', 'ls -t /tmp/.X11-unix/X[0-9]* 2>/dev/null || true']).split('\n');
  for (const socket of sockets) {
    if (!socket) continue;
    process.env.DISPLAY = `:${socket.split('X').pop()}`;
    try { run('xdpyinfo', []); return; } catch { /* Try the next display. */ }
  }
  throw new Error('No reachable desktop display. Sign in to the desktop session first.');
}

const PROC_DIR = process.env.MALRUNAR_MSTEAMS_MCP_PROC_DIR || '/proc';

function x11Windows() {
  display();
  const result = spawnSync('xdotool', ['search', '--classname', 'Navigator'], { encoding: 'utf8' });
  if (result.status !== 0) return [];
  return result.stdout.trim().split('\n').filter(Boolean).filter(id => {
    try {
      if (!/WM_WINDOW_ROLE.*"browser"/.test(run('xprop', ['-id', id, 'WM_WINDOW_ROLE']))) return false;
      // Other Firefox windows may share the X display with a different profile. Only expose
      // windows that belong to the visible browser's own profile.
      const pid = run('xdotool', ['getwindowpid', id]);
      if (!/^\d+$/.test(pid)) return false;
      const command = readFileSync(`${PROC_DIR}/${pid}/cmdline`, 'utf8').split('\0');
      const profileIndex = command.indexOf('-profile');
      const profile = process.env.MALRUNAR_MSTEAMS_MCP_BROWSER_PROFILE_DIR || join(homedir(), '.config', 'malrunar-work-browser', 'profile');
      return profileIndex >= 0 && command[profileIndex + 1] === profile;
    }
    catch { return false; }
  }).map(id => ({ id, title: run('xdotool', ['getwindowname', id]) }));
}

function focus(id) { run('xdotool', ['windowactivate', '--sync', id]); }

// ---- Reaching the browser: BiDi or the Tail extension ---------------------------------------------

const BIDI_URL = process.env.MALRUNAR_MSTEAMS_MCP_BIDI_URL || 'ws://127.0.0.1:9222/session';
const EXTENSION_BROWSER = (process.env.MALRUNAR_MSTEAMS_MCP_BROWSER_MCP_BACKEND || 'bidi') === 'tail';
const TAIL_MCP_URL = process.env.TAIL_MCP_URL || 'http://127.0.0.1:18790/mcp';

// Errors from opening a session: the browser could not be reached at all, nothing was sent.
const UNREACHED = /not connected|no browsers? connected|fetch failed|ECONNREFUSED|ECONNRESET|EPIPE|socket hang up|other side closed|BiDi connect timeout|Firefox BiDi is not reachable|terminated/i;
// What the Tail server answers, before it passes anything on, when the extension is not connected.
const REFUSED_UNSENT = /is not connected|no browsers? connected/i;
// Errors that may also come after the request reached the browser (a connection that dropped, a response
// that never came back): only a read can safely be asked again.
const TRANSIENT = new RegExp(`${UNREACHED.source}|Timed out waiting for response|timed out|disconnected`, 'i');

async function bidiSession(fn) {
  for (let attempt = 0; ; attempt++) {
    const ws = new WebSocket(BIDI_URL);
    await new Promise((resolve, reject) => {
      const t = setTimeout(() => reject(new Error('BiDi connect timeout')), 5000);
      ws.onopen = () => { clearTimeout(t); resolve(); };
      ws.onerror = () => { clearTimeout(t); reject(new Error('Firefox BiDi is not reachable')); };
    });
    let next = 0;
    const pending = new Map();
    ws.onmessage = ev => {
      const m = JSON.parse(ev.data);
      const p = m.id !== undefined && pending.get(m.id);
      if (!p) return;
      pending.delete(m.id);
      if (m.type === 'error') p.reject(new Error(`${m.error}: ${m.message}`)); else p.resolve(m.result);
    };
    const send = (method, params = {}, timeoutMs = 20000) => new Promise((resolve, reject) => {
      const id = ++next;
      const t = setTimeout(() => { pending.delete(id); reject(new Error(`${method} timed out`)); }, timeoutMs);
      pending.set(id, { resolve: v => { clearTimeout(t); resolve(v); }, reject: e => { clearTimeout(t); reject(e); } });
      ws.send(JSON.stringify({ id, method, params }));
    });
    try {
      await send('session.new', { capabilities: {} });
    } catch (error) {
      ws.close();
      // Another caller's session may still be open; they are short-lived.
      if (attempt < 5 && /session/i.test(error.message)) { await sleep(700); continue; }
      throw error;
    }
    try { return await fn(send); }
    finally {
      await send('session.end', {}, 3000).catch(() => {});
      ws.close();
    }
  }
}

async function tailSession(fn) {
  const { connection } = await import(process.env.MALRUNAR_MSTEAMS_MCP_TAIL_CLIENT || '/opt/malrunar/tail-browser-mcp/client.mjs');
  return connection(fn);
}

// What a tool may call without having changed anything (so that asking again does no harm).
const READ_OPS = new Set(['kind', 'tabs', 'windows', 'checkAccess', 'cookies', 'extensionVersion']);

// One short-lived protocol session per call, with `ops` (the operations the tools need) on top of it.
// Retried, with a growing pause, when the session could not be opened (nothing was sent) or the Tail server
// says before passing anything on that the extension is not connected. After that a failure may have come
// after the browser acted, so it is repeated only for a read (`mutating: false`) and for a mutating call
// that has not called anything but reads yet: repeating a navigation, click or close would do it twice.
async function backend(fn, { mutating = false } = {}) {
  let last;
  for (let attempt = 0; attempt < 4; attempt++) {
    if (attempt) await sleep(400 * 2 ** (attempt - 1));
    let entered = false, changed = false;
    const guard = ops => !mutating ? ops : new Proxy(ops, {
      get(target, name) {
        const member = target[name];
        if (typeof member !== 'function' || READ_OPS.has(name)) return member;
        return (...args) => {
          changed = true;
          return member.apply(target, args);
        };
      },
    });
    try {
      return await (EXTENSION_BROWSER ? tailSession : bidiSession)(send => {
        entered = true;
        return fn(guard(EXTENSION_BROWSER ? tailOps(send) : bidiOps(send)));
      });
    } catch (error) {
      last = error;
      const message = String(error?.message || error);
      const again = !entered ? UNREACHED.test(message)
        : mutating ? !changed && REFUSED_UNSENT.test(message)
          : TRANSIENT.test(message);
      if (again) continue;
      throw error;
    }
  }
  throw last;
}

const asId = value => (value === undefined || value === null ? null : String(value));

// Tabs and windows as the tools see them, whatever the backend: { id, windowId, url, title, active,
// status, index, lastAccessed }. `windows()` is [{ id, focused, ... }] or null when the backend cannot say.
function tailOps(send) {
  const act = (action, params = {}) => send('extension.action', { action, params });
  const num = value => (value === null || value === undefined ? undefined : Number(value));
  return {
    kind: 'tail',
    async tabs() {
      const { contexts } = await send('browsingContext.getTree', { maxDepth: 0 });
      return contexts.map(c => ({ id: String(c.context), windowId: asId(c.windowId), url: c.url || '', title: c.title || '',
        active: Boolean(c.active), status: c.status, index: c.index, lastAccessed: c.lastAccessed || 0, discarded: Boolean(c.discarded) }));
    },
    async windows() {
      try {
        return (await act('windows')).map(w => ({ id: String(w.id), focused: Boolean(w.focused), lastFocused: Boolean(w.lastFocused), state: w.state, type: w.type,
          incognito: Boolean(w.incognito), left: w.left, top: w.top, width: w.width, height: w.height }));
      } catch (error) {
        if (extensionTooOld(error)) return null;
        throw error;
      }
    },
    async evaluate(tab, expression) {
      const r = await send('script.evaluate', { expression, target: { context: tab.id } });
      return r.result?.value;
    },
    navigate: tab => url => send('browsingContext.navigate', { context: tab.id, url, wait: 'complete' }, 60000),
    async createTab({ url, windowId, active = true }) {
      const tab = await act('create-tab', { url, windowId: num(windowId), active });
      return { id: String(tab.id), windowId: asId(tab.windowId) };
    },
    async newWindow(url) {
      const window = await act('create-window', url ? { url } : {});
      return { id: String(window.id), tabId: asId(window.tabs?.[0]?.id) };
    },
    closeTab: tab => send('browsingContext.close', { context: tab.id }),
    closeWindow: windowId => act('close-window', { windowId: num(windowId) }),
    reload: (tab, bypassCache) => act('reload', { tabId: num(tab.id), bypassCache: Boolean(bypassCache) }),
    history: (tab, delta) => act(delta < 0 ? 'back' : 'forward', { tabId: num(tab.id) }),
    focus: (tab, { window = true } = {}) => act('focus-tab', { tabId: num(tab.id), window }),
    focusWindow: windowId => act('update-window', { windowId: num(windowId), focused: true }),
    // The extension puts this in front of the window's title; the X window that gets it is that window.
    setTitlePreface: (windowId, text) => act('update-window', { windowId: num(windowId), titlePreface: text }),
    async checkAccess(tab) { return (await act('check-access', { tabId: num(tab.id) })).allowed !== false; },
    async extensionVersion() { return (await act('version')).version ?? null; },
    cookies: filter => act('cookies', filter),
  };
}

function bidiOps(send) {
  const call = (method, params, timeoutMs) => send(method, params, timeoutMs);
  const evaluate = async (context, expression) => {
    const r = await call('script.evaluate', { expression, target: { context }, awaitPromise: true, resultOwnership: 'none' });
    if (r.type === 'exception') throw new Error(r.exceptionDetails?.text || 'page script failed');
    return r.result?.value;
  };
  return {
    kind: 'bidi',
    async tabs() {
      const { contexts } = await call('browsingContext.getTree', { maxDepth: 0 });
      const tabs = [];
      for (const [index, c] of contexts.entries()) {
        let title = '', visibility = '', ready = '';
        try { [title, visibility, ready] = JSON.parse(await evaluate(c.context, 'JSON.stringify([document.title, document.visibilityState, document.readyState])')); }
        catch { /* a tab mid-navigation, or a page scripts cannot run in */ }
        tabs.push({ id: c.context, windowId: asId(c.clientWindow), url: c.url || '', title, active: visibility === 'visible',
          status: ready && ready !== 'complete' ? 'loading' : 'complete', index, lastAccessed: 0 });
      }
      return tabs;
    },
    async windows() {
      const { contexts } = await call('browsingContext.getTree', { maxDepth: 0 });
      const ids = [...new Set(contexts.map(c => asId(c.clientWindow)).filter(Boolean))];
      return ids.length ? ids.map(id => ({ id, focused: null })) : null;
    },
    evaluate: (tab, expression) => evaluate(tab.id, expression),
    navigate: tab => async url => {
      // A URL that downloads a file aborts the navigation; that is not a failure.
      try { await call('browsingContext.navigate', { context: tab.id, url, wait: 'complete' }, 60000); }
      catch (error) { if (!/abort|download/i.test(error.message)) throw error; }
    },
    async createTab({ url, windowId, active = true }) {
      const reference = (await this.tabs()).find(t => (windowId ? t.windowId === windowId : true));
      const r = await call('browsingContext.create', { type: 'tab', background: !active, ...(reference ? { referenceContext: reference.id } : {}) });
      if (url && url !== 'about:blank') await this.navigate({ id: r.context })(url);
      return { id: r.context, windowId: asId(reference?.windowId) };
    },
    async newWindow(url) {
      const r = await call('browsingContext.create', { type: 'window' });
      if (url && url !== 'about:blank') await this.navigate({ id: r.context })(url);
      return { id: asId((await this.tabs()).find(t => t.id === r.context)?.windowId), tabId: r.context };
    },
    closeTab: tab => call('browsingContext.close', { context: tab.id }),
    async closeWindow(windowId) {
      for (const tab of (await this.tabs()).filter(t => t.windowId === windowId)) await call('browsingContext.close', { context: tab.id });
    },
    reload: tab => call('browsingContext.reload', { context: tab.id, wait: 'complete' }, 60000),
    history: (tab, delta) => call('browsingContext.traverseHistory', { context: tab.id, delta }, 60000),
    focus: tab => call('browsingContext.activate', { context: tab.id }),
    focusWindow: null,
    setTitlePreface: null,
    checkAccess: async () => true,
    extensionVersion: async () => null,
    async cookies(filter) {
      const r = await call('storage.getCookies', { filter: { ...(filter.domain ? { domain: filter.domain } : {}), ...(filter.name ? { name: filter.name } : {}) } });
      return r.cookies.map(c => ({ name: c.name, domain: c.domain, path: c.path, secure: c.secure, httpOnly: c.httpOnly, sameSite: c.sameSite,
        expirationDate: c.expiry, session: c.expiry === undefined, valueLength: String(c.value?.value ?? '').length }));
    },
  };
}

const REFUSAL = /disabled in extension settings|not known to this extension|Unknown browser action|unknown command|Invalid arguments|Tool .* not found|MCP error -32602/i;
// A Tail extension from this build names itself in its refusals ("... Tail extension 2.0.23.4)"); an older one
// has no browser-action command, finds no tool for it and answers with the bare "disabled in extension settings".
const SELF_NAMED = /Tail extension (\d[\w.]*)/;

function extensionTooOld(error) {
  return REFUSAL.test(String(error?.message || error));
}

// A clear message for the failures an agent cannot work around itself.
async function explain(error) {
  const message = String(error?.message || error);
  if (extensionTooOld(error) && EXTENSION_BROWSER) {
    const named = SELF_NAMED.exec(message);
    const tool = /\(tool '([\w-]+)'/.exec(message)?.[1];
    if (named && /disabled in extension settings/i.test(message)) {
      return `${message}\nThe Tail extension (${named[1]}) has this tool switched off in its settings. Open the extension's options in the work browser and enable ${tool ? `'${tool}'` : 'it'}.`;
    }
    if (named) {
      return `${message}\nThe Tail extension (${named[1]}) does not know this command. The MCP and the extension come from different builds; install the matching tail-browser-mcp component and restart the browser.`;
    }
    return `${message}\nThe Tail extension running in the browser is older than this MCP: it does not report a version and has no browser-action command, so it refuses the new commands. The newer extension is installed only when the browser starts, so restart the work browser (its profile may already hold the new extension file) or install the newer tail-browser-mcp component.`;
  }
  if (!EXTENSION_BROWSER || !UNREACHED.test(message)) return message;
  const health = await tailHealth();
  if (!health.reachable) return `${message}\nThe Tail MCP server is not reachable at ${TAIL_MCP_URL} (${health.error}). Is the tail-browser-mcp service running?`;
  if (!health.browsers.length) return `${message}\nThe Tail MCP server is running, but no browser extension is connected to it. Is Firefox running with the Tail extension enabled?`;
  return `${message}\nThe Tail MCP server has these browsers connected: ${health.browsers.map(b => b.browserId).join(', ')}. Set TAIL_BROWSER_ID to the one to drive.`;
}

async function tailHealth() {
  try {
    const response = await fetch(new URL('/health', TAIL_MCP_URL), { signal: AbortSignal.timeout(3000) });
    const body = await response.json();
    return { reachable: response.ok, browsers: (body.browsers || []).filter(b => b.connected !== false) };
  } catch (error) { return { reachable: false, browsers: [], error: error.cause?.code || error.message }; }
}

// ---- Which tab, which window ---------------------------------------------------------------------

// Pages a page script can run in. Everything else (about:, view-source:, data:, moz-extension:, ...) is
// refused by Firefox for extensions and has no DOM text to read.
const scriptable = url => /^(https?|file|ftp):/i.test(url) || /^about:blank(#.*)?$/i.test(url);
const scheme = url => (/^([a-z][a-z0-9+.-]*):/i.exec(url)?.[1] || 'unknown').toLowerCase();

const byRecent = (a, b) => (b.lastAccessed || 0) - (a.lastAccessed || 0);

const activeTabOf = (tabs, windowId) => {
  const inWindow = tabs.filter(t => t.windowId === windowId);
  return inWindow.find(t => t.active) || inWindow.sort(byRecent)[0];
};

// The window the person is working in, and whether that is certain. The browser's focus flag decides when
// exactly one window has it; when none or several do (a desktop without a window manager reports focus
// loosely), the last-focused window is next, then the window whose active tab was used most recently.
// `sure` is false when two candidates cannot be told apart: a read may still guess, a close must not.
function pickWindow(tabs, windows) {
  const known = new Set(tabs.map(t => t.windowId).filter(Boolean));
  const live = windows ? windows.filter(w => known.has(w.id) || !known.size) : [...known].map(id => ({ id }));
  if (live.length === 1) return { id: live[0].id, sure: true };
  if (!live.length) {
    // The tabs say nothing about windows: the most recently used active tab is the best guess.
    const active = tabs.filter(t => t.active).sort(byRecent);
    return { id: null, sure: active.length <= 1 || (active[0].lastAccessed || 0) > (active[1].lastAccessed || 0) };
  }
  let pool = live.filter(w => w.focused);
  if (pool.length === 1) return { id: pool[0].id, sure: true };
  if (!pool.length) pool = live.filter(w => w.lastFocused);
  if (pool.length === 1) return { id: pool[0].id, sure: true };
  if (!pool.length) pool = live;
  const used = w => activeTabOf(tabs, w.id)?.lastAccessed || 0;
  const ranked = [...pool].sort((x, y) => used(y) - used(x));
  return { id: ranked[0].id, sure: used(ranked[0]) > used(ranked[1]) };
}
const defaultWindowId = (tabs, windows) => pickWindow(tabs, windows).id;

// tab_id, then tab_url, then window_id (the active tab of that window), else the active tab of the
// focused window. window_id is the browser's own window id; the id of an X window from an earlier
// version of browser_windows is also accepted.
async function resolveTab(ops, args) {
  const tabs = await ops.tabs();
  if (!tabs.length) throw new Error('The browser has no open tabs.');
  if (args.tab_id !== undefined && args.tab_id !== null && args.tab_id !== '') {
    const tab = tabs.find(t => t.id === String(args.tab_id));
    if (!tab) throw new Error(`No tab with id ${args.tab_id}. Call browser_tabs for the current ones.`);
    return { tab, tabs, sure: true };
  }
  if (args.tab_url) {
    const matches = tabs.filter(t => t.url === args.tab_url);
    const tab = matches.find(t => t.active) || matches[0];
    if (!tab) throw new Error('No browser tab matches that URL');
    return { tab, tabs, sure: true };
  }
  const windows = await ops.windows();
  let windowId;
  let sure = true;
  if (args.window_id !== undefined && args.window_id !== null && args.window_id !== '') {
    windowId = String(args.window_id);
    if (!tabs.some(t => t.windowId === windowId)) {
      windowId = await windowIdOfX11(ops, windowId, tabs, windows);
      if (!windowId) throw new Error(`No browser window with id ${args.window_id}. Call browser_windows for the current ones.`);
    }
  } else {
    ({ id: windowId, sure } = pickWindow(tabs, windows));
    if (!sure) {
      // The browser cannot say which window is in use; the desktop can: the window with the keyboard focus.
      const focused = await windowWithKeyboardFocus(ops, tabs, windows);
      if (focused) { windowId = focused; sure = true; }
    }
  }
  const tab = windowId === null ? ([...tabs].filter(t => t.active).sort(byRecent)[0] || tabs[0]) : activeTabOf(tabs, windowId);
  if (!tab) throw new Error('That browser window has no tabs.');
  return { tab, tabs, windows, sure };
}

// ---- The browser window on the X display ---------------------------------------------------------

const x11Cache = new Map(); // browser window id -> X window id

// Firefox gives every window the same title ("Mozilla Firefox") while its tab is blank, so titles cannot
// tell windows apart. Ask the browser to put a unique word in front of one window's title, find the X
// window that shows it, and take the word off again.
async function x11ForWindow(ops, windowId, activeTab) {
  const candidates = x11Windows();
  if (!candidates.length) throw new Error('No visible Firefox browser window on the desktop.');
  if (candidates.length === 1 || windowId === null) return candidates[0];
  const cached = x11Cache.get(windowId);
  if (cached && candidates.some(c => c.id === cached)) return candidates.find(c => c.id === cached);
  if (ops.setTitlePreface) {
    const word = `mw${randomBytes(3).toString('hex')}`;
    try {
      await ops.setTitlePreface(windowId, `[${word}] `);
      for (let i = 0; i < 12; i++) {
        const hit = x11Windows().find(w => w.title.includes(`[${word}]`));
        if (hit) { x11Cache.set(windowId, hit.id); return hit; }
        await sleep(250);
      }
    } catch (error) {
      if (UNREACHED.test(String(error?.message))) throw error;
      process.stderr.write(`browser window ${windowId}: title marker failed (${error.message}); matching by title\n`);
    } finally { await ops.setTitlePreface(windowId, '').catch(() => {}); }
  }
  const want = activeTab?.title;
  const byTitle = want ? candidates.filter(c => c.title.startsWith(`${want} — `) || c.title === want) : [];
  if (byTitle.length === 1) return byTitle[0];
  throw new Error(`Could not tell which desktop window is browser window ${windowId}. Close the extra windows or use browser_windows.`);
}

// An X window id given as window_id (what earlier versions of browser_windows returned): which browser window?
async function windowIdOfX11(ops, x11Id, tabs, windows) {
  let candidates;
  try { candidates = x11Windows(); } catch { return null; }
  if (!candidates.some(c => c.id === x11Id)) return null;
  for (const [windowId, id] of x11Cache) if (id === x11Id) return windowId;
  for (const id of new Set(tabs.map(t => t.windowId).filter(Boolean))) {
    try { if ((await x11ForWindow(ops, id, activeTabOf(tabs, id))).id === x11Id) return id; } catch { /* try the next */ }
  }
  return null;
}

// The browser window that has the keyboard focus on the desktop, or null when that cannot be found out.
async function windowWithKeyboardFocus(ops, tabs, windows) {
  try { return (await windowIdOfX11(ops, run('xdotool', ['getactivewindow']).trim(), tabs, windows)) || null; } catch { return null; }
}

// Tools that act on the display. `raise` brings the tab's window to the front first (input does need it).
async function x11Target(args, { raise }) {
  const direct = args.window_id && !args.tab_id && !args.tab_url ? (() => { try { return x11Windows().find(w => w.id === String(args.window_id)); } catch { return null; } })() : null;
  if (direct && !EXTENSION_BROWSER) return { id: direct.id, tab: null };
  try {
    return await backend(async ops => {
      const { tab, tabs, windows } = await resolveTab(ops, args);
      await accessGate(ops, tab);
      if (raise || !tab.active) await ops.focus(tab, { window: Boolean(raise) });
      const target = await x11ForWindow(ops, tab.windowId, tab);
      return { id: target.id, tab, tabs, windows, ops };
    });
  } catch (error) {
    if (EXTENSION_BROWSER || !UNREACHED.test(String(error?.message))) throw error;
    process.stderr.write(`WebDriver BiDi unavailable (${error.message}); using the first visible window\n`);
    return firstX11Window(args);
  }
}

// WebDriver BiDi off: the tools that need no page access still work on the first visible window.
function firstX11Window(args) {
  const choices = x11Windows();
  if (!choices.length) throw new Error('No visible Firefox browser window.');
  const choice = args.window_id ? choices.find(w => w.id === String(args.window_id)) : choices[0];
  if (!choice) throw new Error('That window is not a visible Firefox browser window. Call browser_windows again.');
  return { id: choice.id, tab: null };
}

// A site on the extension's deny list must not be read through the display either.
async function accessGate(ops, tab) {
  if (!/^https?:/i.test(tab.url)) return;
  if (!(await ops.checkAccess(tab).catch(async error => {
    if (!extensionTooOld(error)) throw error;
    await ops.evaluate(tab, 'true'); // Older extensions: a page script is the permission check.
    return true;
  }))) throw new Error('Domain in tab URL is in the deny list');
}

// ---- Reading pages -------------------------------------------------------------------------------

// A PDF opens in Firefox's pdf.js viewer, whose DOM only holds the text of
// pages already rendered on screen, so agents fell back to screenshot+scroll.
// Pull every page's text layer from pdf.js instead; return
// '' while the document is still loading so the settle loop keeps waiting.
const PAGE_TEXT = `(async () => {
  const app = window.PDFViewerApplication;
  if (app) {
    const doc = app.pdfDocument;
    if (!doc) return '';
    const pages = [];
    for (let i = 1; i <= doc.numPages; i++) {
      const content = await (await doc.getPage(i)).getTextContent();
      pages.push('--- page ' + i + ' of ' + doc.numPages + ' ---\\n' +
        content.items.map(item => item.str + (item.hasEOL ? '\\n' : ' ')).join(''));
    }
    return pages.join('\\n\\n');
  }
  return (document.body || document.documentElement).innerText;
})()`;

const TAB_INFO = 'JSON.stringify([document.title, location.href])';

async function readTab(ops, tab) {
  if (/^about:blank/i.test(tab.url)) return { ...tab, text: '' }; // nothing will ever load into it
  // Wait for client-rendered pages (SharePoint, Teams, My Account) to settle:
  // text must be non-empty and unchanged across three reads (~1.6s), up to
  // ~16s. Two reads were not enough -- a SPA's loading shell can hold still
  // that long (one page read 156 characters, then 1197).
  let text = '', previous = null, stable = 0;
  for (let i = 0; i < 20; i++) {
    text = String(await ops.evaluate(tab, PAGE_TEXT) ?? '');
    if (text.trim() && text === previous) { if (++stable >= 2) break; } else stable = 0;
    previous = text;
    await sleep(800);
  }
  const [title, url] = JSON.parse(await ops.evaluate(tab, TAB_INFO));
  return { ...tab, title, url, text };
}

// SharePoint/OneDrive file links (PDF, Word, PowerPoint, Excel) download
// instead of opening, and SharePoint's own viewer renders pages as images --
// so agents fell back to screenshot+scroll. browser_file_text
// downloads the file through the signed-in browser and extracts its text:
// PDFs with poppler's pdftotext, Office Open XML by unzipping it.
const DOWNLOADS = process.env.MALRUNAR_MSTEAMS_MCP_DOWNLOADS_DIR || join(homedir(), 'Downloads');

function downloadsSnapshot() {
  try {
    return new Map(readdirSync(DOWNLOADS).map(f => {
      const st = statSync(join(DOWNLOADS, f));
      return [f, { mtime: st.mtimeMs, size: st.size }];
    }));
  } catch { return new Map(); }
}

// Firefox writes "<name>.part" beside a placeholder "<name>" and renames when
// done, so a download is complete once no .part remains and the file has bytes.
async function waitForNewDownload(before, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const now = downloadsSnapshot();
    const partial = [...now.keys()].some(f => f.endsWith('.part'));
    const fresh = [...now].filter(([f, v]) => !f.endsWith('.part') && v.size > 0
      && (!before.has(f) || before.get(f).mtime !== v.mtime));
    if (fresh.length && !partial) {
      fresh.sort((a, b) => b[1].mtime - a[1].mtime);
      return join(DOWNLOADS, fresh[0][0]);
    }
    await sleep(500);
  }
  return null;
}

const OOXML_TEXT_PY = String.raw`
import html, re, sys, zipfile
z = zipfile.ZipFile(sys.argv[1]); names = z.namelist()
def text(xml):
    xml = re.sub(r'</(w:p|a:p|w:tr|row|si)>', '\n', xml)
    xml = re.sub(r'<(w:tab|w:br|a:br)\b[^>]*/>', ' ', xml)
    return html.unescape(re.sub(r'<[^>]+>', '', xml))
out = []
if 'word/document.xml' in names:
    out.append(text(z.read('word/document.xml').decode('utf-8')))
slides = sorted((n for n in names if re.fullmatch(r'ppt/slides/slide\d+\.xml', n)), key=lambda n: int(re.findall(r'\d+', n)[-1]))
for i, n in enumerate(slides, 1):
    out.append('--- slide %d of %d ---\n' % (i, len(slides)) + text(z.read(n).decode('utf-8')))
if 'xl/sharedStrings.xml' in names:
    out.append('(Excel: cell text only, without the grid)\n' + text(z.read('xl/sharedStrings.xml').decode('utf-8')))
print('\n'.join(out))
`;

// Navigate a tab to a URL that downloads, and return the saved file's path.
async function downloadFile(args, url) {
  const before = downloadsSnapshot();
  await backend(async ops => {
    const { tab } = await resolveTab(ops, args);
    await ops.navigate(tab)(url);
  }, { mutating: true });
  const file = await waitForNewDownload(before, 90000);
  if (!file) throw new Error('No file was downloaded from that URL. If it opens as a web page, use browser_navigate + browser_read instead.');
  return file;
}

async function fileText(args, url) {
  const file = await downloadFile(args, url);
  const name = file.split('/').pop();
  const header = `File: ${name} (${statSync(file).size} bytes), saved to ${file}`;
  const ext = (name.match(/\.([a-z0-9]+)$/i)?.[1] || '').toLowerCase();
  let text;
  if (ext === 'pdf') {
    // Not pdf.js: a PDF may be downloaded instead of rendered (pdfjs.disabled), so
    // poppler's pdftotext extracts it; form feeds separate the pages.
    const r = spawnSync('pdftotext', ['-layout', '-enc', 'UTF-8', file, '-'], { encoding: 'utf8', timeout: 120000, maxBuffer: 64 * 1024 * 1024 });
    if (r.status !== 0) throw new Error(`${header}\nCould not extract PDF text: ${(r.stderr || r.error?.message || '').trim().slice(0, 300)}`);
    const pages = r.stdout.split('\f').filter((page, i, all) => page.trim() || i < all.length - 1);
    text = pages.map((page, i) => `--- page ${i + 1} of ${pages.length} ---\n${page}`).join('\n\n');
  } else if (['docx', 'pptx', 'xlsx', 'docm', 'pptm', 'xlsm'].includes(ext)) {
    const r = spawnSync('python3', ['-c', OOXML_TEXT_PY, file], { encoding: 'utf8', timeout: 60000, maxBuffer: 64 * 1024 * 1024 });
    if (r.status !== 0) throw new Error(`${header}\nCould not extract text: ${(r.stderr || '').trim().slice(0, 300)}`);
    text = r.stdout;
  } else if (['txt', 'csv', 'md', 'json', 'xml', 'html', 'htm'].includes(ext)) {
    text = readFileSync(file, 'utf8');
  } else {
    return `${header}\n(No text extractor for .${ext || '?'} files -- only PDF, Word/PowerPoint/Excel .docx/.pptx/.xlsx and plain text.)`;
  }
  return `${header}\n\n${tidy(text) || '(The file has no extractable text -- it may be a scanned image.)'}`;
}

// ---- Navigation ----------------------------------------------------------------------------------

// What Firefox says when an extension (or the automation protocol) may not open a URL: about: pages other
// than about:blank, file:, data:, view-source: and the like. The URL bar can open them.
const REFUSED = /illegal url|privileged|not allowed|may not|not permitted|invalid url|unsupported (protocol|scheme)|failed to open|NS_ERROR_(UNKNOWN_PROTOCOL|FILE|MALFORMED_URI)|invalid argument/i;

function checkUrl(url, name = 'url') {
  if (typeof url !== 'string' || !url.trim() || url.length > 8192 || /[\0\r\n]/.test(url)) throw new Error(`${name} must be a non-empty URL of at most 8192 characters, on one line`);
  if (!/^[a-z][a-z0-9+.-]*:/i.test(url.trim())) throw new Error(`${name} needs a scheme, such as https:// or about:blank`);
  return url.trim();
}

// Wait until a tab has loaded; `until(tab)` adds a condition (such as a URL that changed). `locate(tabs)`
// finds the tab again each time. Do it inside the session that made the tab: with WebDriver BiDi a browsing
// context id is only valid in the session that saw it (`locate` may fall back to the URL for later sessions).
async function settle(ops, locate, timeoutMs, until = () => true) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const tab = locate(await ops.tabs());
    if (!tab) throw new Error('The browser tab closed');
    if (tab.status === 'complete' && until(tab)) return tab;
    if (Date.now() >= deadline) return { ...tab, timedOut: true };
    await sleep(300);
  }
}
const byId = id => tabs => tabs.find(t => t.id === id);

// How a later call (another session) names the tab: its id, or on BiDi its window's active tab.
const nameTab = tab => (EXTENSION_BROWSER ? { tab_id: tab.id } : tab.windowId ? { window_id: tab.windowId } : { tab_url: tab.url });

// Type the URL into the address bar of the tab's window: what a person does, and the only way to
// open pages the extension API refuses.
async function urlBarNavigate(args, tab, url) {
  const target = await x11Target(nameTab(tab), { raise: true });
  focus(target.id);
  run('xdotool', ['key', '--clearmodifiers', 'ctrl+l']);
  run('xdotool', ['type', '--clearmodifiers', '--delay', '1', '--', url]);
  run('xdotool', ['key', 'Return']);
  return backend(ops => settle(ops, tabs => byId(tab.id)(tabs) || tabs.find(t => t.url === url), 20000, current => current.url !== tab.url || current.url === url));
}

async function navigate(args, url) {
  url = checkUrl(url);
  const before = downloadsSnapshot();
  let tab, final;
  try {
    final = await backend(async ops => {
      const tabs = await ops.tabs();
      if (!tabs.length) {
        const created = await ops.newWindow(url);
        return (await ops.tabs()).find(t => t.id === created.tabId) || null;
      }
      tab = (await resolveTab(ops, args)).tab;
      await ops.navigate(tab)(url);
      return byId(tab.id)(await ops.tabs()) || null;
    }, { mutating: true });
  } catch (error) {
    const message = String(error?.message || error);
    if (!EXTENSION_BROWSER && !tab && UNREACHED.test(message)) {
      // BiDi is optional and may be off: what a person does still works, only without waiting for the load.
      process.stderr.write(`browser_navigate: BiDi unavailable (${message}); using the address bar\n`);
      const { id } = firstX11Window(args);
      focus(id);
      run('xdotool', ['key', '--clearmodifiers', 'ctrl+l']);
      run('xdotool', ['type', '--clearmodifiers', '--delay', '1', '--', url]);
      run('xdotool', ['key', 'Return']);
      return 'Done. Use browser_read for the page text (browser_screenshot only for visuals).';
    }
    if (!tab || !REFUSED.test(message) || /deny list/i.test(message)) throw error;
    process.stderr.write(`browser_navigate: ${message}; typing the URL into the address bar\n`);
    final = await urlBarNavigate(args, tab, url);
  }
  const file = await waitForNewDownload(before, 2500);
  if (file) return `That URL downloaded a file (${file.split('/').pop()}) instead of opening a page. Use browser_file_text with the same URL to read its text.`;
  return `Loaded. Use browser_read to get the page text.${final?.url ? `\n${describeTab(final)}` : ''}`;
}

const describeTab = tab => JSON.stringify({ tab_id: tab.id, window_id: tab.windowId, url: tab.url, title: tab.title, active: tab.active, status: tab.status });
const publicTab = tab => ({ tab_id: Number.isNaN(Number(tab.id)) ? tab.id : Number(tab.id), window_id: tab.windowId, url: tab.url, title: tab.title, active: tab.active, index: tab.index, status: tab.status,
  // Kept from earlier versions of browser_tabs, which listed only these.
  ...(tab.discarded ? { discarded: true } : {}) });

// ---- Tools ---------------------------------------------------------------------------------------

function integer(value, name, min = 0, max = 10000) {
  if (!Number.isInteger(value) || value < min || value > max) throw new Error(`${name} must be an integer from ${min} to ${max}`);
  return String(value);
}

const target = {
  window_id: { type: 'string', description: "The browser's own window id from browser_windows (default: the focused window)." },
  tab_id: { type: ['integer', 'string'], description: 'A tab id from browser_tabs (default: the active tab of the window).' },
  tab_url: { type: 'string', description: 'The exact URL of a tab from browser_tabs.' },
};
const object = (properties = {}, required) => ({ type: 'object', properties, ...(required ? { required } : {}) });

const tools = [
  { name: 'browser_windows', description: 'List the Firefox work-browser windows: the browser\'s window ids (use as window_id), which one is focused, the active tab of each, and the desktop (X) window id.', inputSchema: object() },
  { name: 'browser_tabs', description: 'List the tabs of the shared work browser, including background tabs, with tab_id, window_id, URL, title and which tab is active. Use tab_id or a URL with browser_read and the other tools.', inputSchema: object() },
  { name: 'browser_screenshot', description: 'View a Firefox work-browser window (the whole window, address bar included). Coordinates in the image can be used with browser_click.', inputSchema: object({ ...target }) },
  { name: 'browser_read', description: 'Read the current page, or any other tab (tab_id, tab_url, window_id), without changing focus. Returns URL, title and DOM text and waits for client-rendered pages to settle. Pages that are not web pages (about:newtab, view-source:, ...) have no text: the result says so. Use screenshots only for canvas/report visuals.', inputSchema: object({ ...target }) },
  { name: 'browser_file_text', description: 'Read a document file (PDF, Word .docx, PowerPoint .pptx, Excel .xlsx, or plain text) from a URL -- typically a SharePoint/OneDrive document link, which downloads instead of opening. Downloads it through the signed-in browser and returns the extracted text. Use this instead of opening documents in a viewer and screenshotting pages.', inputSchema: object({ ...target, url: { type: 'string' } }, ['url']) },
  { name: 'browser_click', description: 'Click at screenshot coordinates in a Firefox window.', inputSchema: object({ ...target, x: { type: 'integer' }, y: { type: 'integer' }, button: { type: 'integer', enum: [1, 2, 3] } }, ['x', 'y']) },
  { name: 'browser_type', description: 'Type text into the focused field in a Firefox window.', inputSchema: object({ ...target, text: { type: 'string' } }, ['text']) },
  { name: 'browser_key', description: 'Press an X11 key combination, such as Return, Tab, Escape, ctrl+l, or ctrl+a.', inputSchema: object({ ...target, key: { type: 'string' } }, ['key']) },
  { name: 'browser_scroll', description: 'Scroll a Firefox window by wheel steps; positive values scroll down.', inputSchema: object({ ...target, steps: { type: 'integer' } }, ['steps']) },
  { name: 'browser_navigate', description: 'Open a URL in a tab (default: the active tab) and wait for it to finish loading. Any scheme Firefox accepts works: http(s), about:blank, about:newtab, file:, data:, view-source:, moz-extension: ... Pages the browser API refuses are opened by typing the URL into the address bar.', inputSchema: object({ ...target, url: { type: 'string' } }, ['url']) },
  { name: 'browser_new_tab', description: 'Open a new tab (default URL about:blank) in a window and return its tab_id.', inputSchema: object({ window_id: target.window_id, url: { type: 'string' }, background: { type: 'boolean', description: 'Do not switch to the new tab.' }, wait: { type: 'boolean', description: 'Wait for the page to load (default true).' } }) },
  { name: 'browser_new_window', description: 'Open a new browser window (default URL about:blank) and return its window_id and tab_id.', inputSchema: object({ url: { type: 'string' } }) },
  { name: 'browser_close_tab', description: 'Close a tab (tab_id, tab_url, or the active tab of a window). The last tab of the last window is kept unless force is true.', inputSchema: object({ ...target, force: { type: 'boolean' } }) },
  { name: 'browser_close_window', description: 'Close a browser window and its tabs. The last window is kept unless force is true.', inputSchema: object({ window_id: target.window_id, force: { type: 'boolean' } }, ['window_id']) },
  { name: 'browser_switch_tab', description: 'Make a tab the active tab of its window and bring the window to the front.', inputSchema: object({ ...target }) },
  { name: 'browser_back', description: 'Go back in the tab\'s history and wait for the page to load.', inputSchema: object({ ...target }) },
  { name: 'browser_forward', description: 'Go forward in the tab\'s history and wait for the page to load.', inputSchema: object({ ...target }) },
  { name: 'browser_reload', description: 'Reload a tab and wait for the page to load.', inputSchema: object({ ...target, bypass_cache: { type: 'boolean' } }) },
  { name: 'browser_wait', description: 'Wait until a tab has finished loading and, optionally, until its URL contains url_contains, its text contains text, or a CSS selector matches. Returns the tab; says so when the time ran out.', inputSchema: object({ ...target, url_contains: { type: 'string' }, text: { type: 'string' }, selector: { type: 'string' }, timeout_ms: { type: 'integer', description: 'Default 30000, at most 120000.' } }) },
  { name: 'browser_eval', description: 'Run JavaScript in a page and return the JSON result. expression is a JavaScript expression (it may be a promise); for statements, pass function, a function expression such as "(a) => { ...; return a; }", with args. Runs in the page\'s content-script context; web pages only.', inputSchema: object({ ...target, expression: { type: 'string' }, function: { type: 'string' }, args: { type: 'array' } }) },
  { name: 'browser_cookies', description: 'List cookies (metadata only: name, domain, path, flags, expiry, value length; never the values) for a url, domain or name. The Tail backend needs the extension\'s cookies permission, which opens a request on the desktop the first time.', inputSchema: object({ url: { type: 'string' }, domain: { type: 'string' }, name: { type: 'string' } }) },
  { name: 'browser_download', description: 'Download the file at a URL through the signed-in browser and return where it was saved (see browser_file_text for the text of a document).', inputSchema: object({ ...target, url: { type: 'string' } }, ['url']) },
  { name: 'browser_upload', description: 'Put a local file into an <input type=file> of a page, chosen by a CSS selector, and fire its input and change events. The file is read on the machine of this MCP server (at most 8 MB). When a page refuses this, click its upload button and type the file path into the file dialog with browser_type.', inputSchema: object({ ...target, selector: { type: 'string' }, path: { type: 'string' } }, ['selector', 'path']) },
  { name: 'browser_health', description: 'Check the connection to the browser (and the Tail server and extension) and say what works.', inputSchema: object() },
];

const tidy = text => {
  text = text.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
  return text.length > 60000 ? text.slice(0, 60000) + '\n…[truncated at 60000 chars]' : text;
};
const text = value => [{ type: 'text', text: typeof value === 'string' ? value : JSON.stringify(value) }];

async function windowsList() {
  let x11 = [];
  let x11Error = null;
  try { x11 = x11Windows(); } catch (error) { x11Error = error; }
  let list;
  try {
    list = await backend(async ops => {
      const [tabs, windows] = await Promise.all([ops.tabs(), ops.windows()]);
      const ids = windows ? windows.map(w => w.id) : [...new Set(tabs.map(t => t.windowId).filter(Boolean))];
      if (!ids.length) return null;
      const focused = defaultWindowId(tabs, windows);
      const entries = [];
      for (const id of ids) {
        const own = tabs.filter(t => t.windowId === id);
        const active = activeTabOf(tabs, id);
        const info = windows?.find(w => w.id === id) || {};
        let x11Id = x11Cache.get(id);
        if (!x11Id && x11.length === 1 && ids.length === 1) x11Id = x11[0].id;
        entries.push({ id, window_id: id, focused: id === focused, state: info.state, type: info.type, incognito: info.incognito,
          tab_count: own.length, active_tab: active ? { tab_id: Number(active.id), url: active.url, title: active.title } : null,
          title: active?.title || '', ...(x11Id ? { x11_id: x11Id } : {}) });
      }
      return entries;
    });
  } catch (error) {
    if (x11Error) throw new Error(`${await explain(error)}\n${x11Error.message}`);
    // The browser API is off: the X windows are still listed, as they always were.
    process.stderr.write(`browser_windows: ${error.message}\n`);
    return x11;
  }
  if (list) return list;
  if (x11Error) throw x11Error;
  return x11;
}

async function call(name, args) {
  if (name === 'browser_windows') return text(await windowsList());
  if (name === 'browser_health') return text(await health());
  if (name === 'browser_tabs') return backend(async ops => {
    const tabs = await ops.tabs();
    return text(tabs.map(publicTab));
  });
  if (name === 'browser_read') {
    try {
      const page = await backend(async ops => {
        const { tab } = await resolveTab(ops, args);
        if (!scriptable(tab.url)) return { ...tab, text: null };
        return readTab(ops, tab);
      });
      if (page.text === null) return text(`URL: ${page.url}\nTitle: ${page.title}\n\n(No page text: this is a ${scheme(page.url)}: page, which scripts cannot read. Use browser_screenshot, or browser_navigate to a web page.)`);
      return text(`URL: ${page.url}\nTitle: ${page.title}\n\n${tidy(page.text) || '(No text on this page -- it may be a canvas/report surface such as a Power BI visual. Use browser_screenshot.)'}`);
    } catch (error) {
      if (EXTENSION_BROWSER || args.tab_url || args.tab_id) throw error; // Honor the extension's site permissions.
      process.stderr.write(`browser_read: BiDi unavailable (${error.message}); using the clipboard fallback\n`);
    }
  }
  if (name === 'browser_file_text') {
    if (typeof args.url !== 'string' || !/^https?:\/\//i.test(args.url) || args.url.length > 4096) throw new Error('url must be an HTTP(S) URL');
    return text(await fileText(args, args.url));
  }
  if (name === 'browser_download') {
    if (typeof args.url !== 'string' || !/^https?:\/\//i.test(args.url) || args.url.length > 4096) throw new Error('url must be an HTTP(S) URL');
    const file = await downloadFile(args, args.url);
    return text({ file, name: file.split('/').pop(), bytes: statSync(file).size });
  }
  if (name === 'browser_navigate') return text(await navigate(args, args.url));
  if (name === 'browser_new_tab') {
    const url = checkUrl(args.url ?? 'about:blank');
    const created = await backend(async ops => {
      let windowId = args.window_id === undefined ? undefined : String(args.window_id);
      if (windowId === undefined) {
        const tabs = await ops.tabs();
        if (!tabs.length) {
          const window = await ops.newWindow(url);
          return { tab: await settle(ops, byId(window.tabId), 30000), id: window.id };
        }
        windowId = defaultWindowId(tabs, await ops.windows()) ?? undefined;
      }
      let made, pendingUrl;
      try { made = await ops.createTab({ url, windowId, active: args.background !== true }); }
      catch (error) {
        // A URL the browser API refuses to open in a new tab: open a blank one and type the URL.
        if (!REFUSED.test(String(error?.message))) throw error;
        made = await ops.createTab({ url: 'about:blank', windowId, active: true });
        pendingUrl = url;
      }
      const tab = args.wait !== false && !pendingUrl ? await settle(ops, byId(made.id), 30000) : byId(made.id)(await ops.tabs());
      return { tab, pendingUrl };
    }, { mutating: true });
    let { tab } = created;
    if (created.pendingUrl && tab) tab = await urlBarNavigate(args, tab, created.pendingUrl);
    return text(tab ? publicTab(tab) : { window_id: created.id });
  }
  if (name === 'browser_new_window') {
    const url = checkUrl(args.url ?? 'about:blank');
    const { created, tab } = await backend(async ops => {
      const created = await ops.newWindow(url);
      return { created, tab: created.tabId ? await settle(ops, byId(created.tabId), 30000) : null };
    }, { mutating: true });
    return text({ window_id: created.id, ...(tab ? publicTab(tab) : {}) });
  }
  if (name === 'browser_close_tab') {
    const closed = await backend(async ops => {
      const { tab, tabs, sure } = await resolveTab(ops, args);
      // Closing is not undoable: with no tab named, only the active tab of the focused window will do, and only
      // when the browser leaves no doubt which window that is.
      if (!sure) {
        const choices = tabs.filter(t => t.active).map(t => `tab_id ${t.id} (window ${t.windowId ?? '?'}: ${t.url || 'blank'})`).join('; ');
        throw new Error(`Several windows are open and the browser does not say which one you are working in, so nothing was closed. Name the tab: pass tab_id, tab_url or window_id. Active tabs: ${choices}.`);
      }
      const last = tabs.length === 1;
      const lastInWindow = tabs.filter(t => t.windowId === tab.windowId).length === 1;
      if (last && args.force !== true) throw new Error('That is the last tab of the browser; closing it would close the browser. Open another tab first, or pass force.');
      await ops.closeTab(tab);
      return { closed: publicTab(tab), window_closed: lastInWindow };
    }, { mutating: true });
    return text(closed);
  }
  if (name === 'browser_close_window') {
    const closed = await backend(async ops => {
      const tabs = await ops.tabs();
      const ids = new Set(tabs.map(t => t.windowId));
      const id = String(args.window_id);
      if (!ids.has(id)) throw new Error(`No browser window with id ${id}. Call browser_windows for the current ones.`);
      if (ids.size === 1 && args.force !== true) throw new Error('That is the last browser window; closing it would close the browser. Open another window first, or pass force.');
      await ops.closeWindow(id);
      x11Cache.delete(id);
      return { closed_window: id };
    }, { mutating: true });
    return text(closed);
  }
  if (name === 'browser_switch_tab') {
    const tab = await backend(async ops => {
      const { tab } = await resolveTab(ops, args);
      await ops.focus(tab, { window: true });
      return (await ops.tabs()).find(t => t.id === tab.id);
    }, { mutating: true });
    return text(publicTab(tab));
  }
  if (name === 'browser_back' || name === 'browser_forward' || name === 'browser_reload') {
    const settled = await backend(async ops => {
      const { tab } = await resolveTab(ops, args);
      if (name === 'browser_reload') await ops.reload(tab, args.bypass_cache === true);
      else await ops.history(tab, name === 'browser_back' ? -1 : 1);
      await sleep(300); // The tab reports its old status until the navigation has begun.
      return settle(ops, byId(tab.id), 30000);
    }, { mutating: true });
    return text(publicTab(settled));
  }
  if (name === 'browser_wait') {
    const timeout = Math.min(Math.max(Number(args.timeout_ms ?? 30000) || 30000, 1000), 120000);
    const deadline = Date.now() + timeout;
    for (;;) {
      const { tab, ready } = await backend(async ops => {
        const { tab } = await resolveTab(ops, args);
        if (tab.status !== 'complete') return { tab, ready: false };
        if (args.url_contains && !tab.url.includes(args.url_contains)) return { tab, ready: false };
        if ((args.text || args.selector) && scriptable(tab.url)) {
          const check = `(async () => { const t = ${JSON.stringify(args.text ?? null)}, s = ${JSON.stringify(args.selector ?? null)};
            return JSON.stringify(document.readyState !== 'loading' && (t === null || (document.body?.innerText || '').includes(t)) && (s === null || document.querySelector(s) !== null)); })()`;
          return { tab, ready: JSON.parse(await ops.evaluate(tab, check)) === true };
        }
        return { tab, ready: !(args.text || args.selector) };
      });
      if (ready) return text(publicTab(tab));
      if (Date.now() >= deadline) return text({ ...publicTab(tab), timed_out: true, note: `Not ready after ${timeout} ms.` });
      await sleep(400);
    }
  }
  if (name === 'browser_eval') {
    const source = args.function !== undefined ? String(args.function) : args.expression !== undefined ? `() => (${args.expression})` : null;
    if (!source || source.length > 100000) throw new Error('Pass expression or function (at most 100000 characters)');
    const call = `(async () => { const v = await (${source}).apply(null, ${JSON.stringify(args.args ?? [])});
      try { return JSON.stringify(v === undefined ? null : v); } catch (e) { return JSON.stringify(String(v)); } })()`;
    const result = await backend(async ops => {
      const { tab } = await resolveTab(ops, args);
      if (!scriptable(tab.url)) throw new Error(`Scripts cannot run in a ${scheme(tab.url)}: page. Navigate the tab to a web page first.`);
      return ops.evaluate(tab, call);
    }, { mutating: true });
    return text(tidy(typeof result === 'string' ? result : JSON.stringify(result ?? null)));
  }
  if (name === 'browser_cookies') {
    const cookies = await backend(ops => ops.cookies({ url: args.url, domain: args.domain, name: args.name }));
    return text(cookies);
  }
  if (name === 'browser_upload') {
    if (typeof args.selector !== 'string' || !args.selector || typeof args.path !== 'string' || !args.path) throw new Error('selector and path are required');
    const size = statSync(args.path).size;
    if (size > 8 * 1024 * 1024) throw new Error('The file is larger than 8 MB; use the file dialog (click the upload button, then browser_type the path).');
    const base64 = readFileSync(args.path).toString('base64');
    const fileName = args.path.split('/').pop();
    const script = `(async () => {
      const input = document.querySelector(${JSON.stringify(args.selector)});
      if (!input) return JSON.stringify({ ok: false, error: 'no element matches the selector' });
      if (!(input instanceof HTMLInputElement) || input.type !== 'file') return JSON.stringify({ ok: false, error: 'the element is not an <input type=file>' });
      const bytes = Uint8Array.from(atob(${JSON.stringify(base64)}), c => c.charCodeAt(0));
      const transfer = new DataTransfer();
      transfer.items.add(new File([bytes], ${JSON.stringify(fileName)}));
      input.files = transfer.files;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(new Event('change', { bubbles: true }));
      return JSON.stringify({ ok: input.files.length === 1, files: input.files.length });
    })()`;
    const result = JSON.parse(await backend(async ops => {
      const { tab } = await resolveTab(ops, args);
      if (!scriptable(tab.url)) throw new Error(`Scripts cannot run in a ${scheme(tab.url)}: page.`);
      return ops.evaluate(tab, script);
    }, { mutating: true }));
    if (!result.ok) throw new Error(`Could not set the file: ${result.error || 'the page did not accept it'}. Click the page's upload button and type the path into the file dialog instead.`);
    return text({ uploaded: fileName, bytes: size });
  }

  // Everything below acts on the desktop window.
  const raise = name !== 'browser_screenshot';
  const { id } = await x11Target(args, { raise });
  if (name === 'browser_screenshot') {
    const dir = mkdtempSync(join(tmpdir(), 'work-browser-'));
    try {
      const png = join(dir, 'window.png');
      run('import', ['-silent', '-window', id, '-strip', png]);
      return [{ type: 'image', data: readFileSync(png).toString('base64'), mimeType: 'image/png' }];
    } finally { rmSync(dir, { recursive: true, force: true }); }
  }
  focus(id);
  if (name === 'browser_read') {
    // No DOM access here (this drives Firefox over X11, not Playwright), so read
    // the rendered text via the clipboard: Escape any open menu, Select-All,
    // Copy, then read the clipboard. Firefox writes the clipboard
    // asynchronously, so poll xclip briefly.
    run('xdotool', ['key', '--clearmodifiers', 'Escape']);
    run('xdotool', ['key', '--clearmodifiers', 'ctrl+a']);
    run('xdotool', ['key', '--clearmodifiers', 'ctrl+c']);
    let clip = '';
    for (let i = 0; i < 8; i++) {
      const r = spawnSync('xclip', ['-selection', 'clipboard', '-o'], { encoding: 'utf8', timeout: 5000, maxBuffer: 16 * 1024 * 1024 });
      if (r.status === 0 && r.stdout.trim()) { clip = r.stdout; break; }
      spawnSync('sleep', ['0.3']);
    }
    clip = clip.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
    if (!clip) return text('(No selectable text on this page — it may be a canvas/report surface such as a Power BI visual. Use browser_screenshot instead.)');
    return text(clip.length > 60000 ? clip.slice(0, 60000) + '\n…[truncated at 60000 chars]' : clip);
  }
  if (name === 'browser_click') {
    run('xdotool', ['mousemove', '--window', id, integer(args.x, 'x'), integer(args.y, 'y'), 'click', integer(args.button ?? 1, 'button', 1, 3)]);
  } else if (name === 'browser_type') {
    if (typeof args.text !== 'string' || args.text.length > 10000) throw new Error('text must be a string of at most 10000 characters');
    run('xdotool', ['type', '--clearmodifiers', '--delay', '1', '--', args.text]);
  } else if (name === 'browser_key') {
    if (typeof args.key !== 'string' || !/^[a-zA-Z0-9_+\-]{1,40}$/.test(args.key)) throw new Error('Invalid X11 key combination');
    run('xdotool', ['key', '--clearmodifiers', args.key]);
  } else if (name === 'browser_scroll') {
    const count = Number(integer(Math.abs(args.steps), 'steps', 0, 30));
    for (let i = 0; i < count; i++) run('xdotool', ['click', args.steps >= 0 ? '5' : '4']);
  } else throw new Error(`Unknown tool: ${name}`);
  return text('Done. Use browser_read for the page text (browser_screenshot only for visuals).');
}

async function health() {
  const report = { backend: EXTENSION_BROWSER ? 'tail' : 'bidi' };
  if (EXTENSION_BROWSER) {
    const tail = await tailHealth();
    report.tail_server = { url: TAIL_MCP_URL, reachable: tail.reachable, ...(tail.error ? { error: tail.error } : {}), browsers: tail.browsers.map(b => b.browserId) };
  }
  try {
    const { tabs, windows, version } = await backend(async ops => ({
      tabs: await ops.tabs(), windows: await ops.windows(),
      // Refused by an extension from before the browser-action command: it names no version.
      version: await ops.extensionVersion().catch(error => {
        if (!extensionTooOld(error)) throw error;
        const named = SELF_NAMED.exec(String(error.message));
        return named ? { switchedOff: named[1] } : null;
      }),
    }));
    if (EXTENSION_BROWSER) {
      report.extension_version = typeof version === 'string' ? version : version?.switchedOff ?? null;
      if (version?.switchedOff) report.extension_note = "The browser-action tool is switched off in the Tail extension's settings: enable it in the extension's options.";
      else if (!version) report.extension_note = 'The Tail extension running in the browser is older than this MCP (no browser-action command): restart the work browser so it loads the installed extension. Window and tab control stays limited until then.';
    }
    report.tabs = tabs.length;
    report.windows = windows ? windows.length : new Set(tabs.map(t => t.windowId).filter(Boolean)).size;
    report.window_control = windows !== null;
    report.ok = true;
  } catch (error) { report.ok = false; report.error = await explain(error); }
  try { report.desktop_windows = x11Windows().length; } catch (error) { report.desktop_windows = null; report.desktop_error = error.message; }
  return report;
}

// A start-up probe: say in the log, once, whether the browser can be reached. It never delays the
// protocol and never fails the server: the tools retry and explain on their own.
if (EXTENSION_BROWSER) {
  tailHealth().then(h => process.stderr.write(h.reachable
    ? `work-browser-mcp: Tail server reachable, browsers connected: ${h.browsers.map(b => b.browserId).join(', ') || 'none'}\n`
    : `work-browser-mcp: Tail server not reachable at ${TAIL_MCP_URL} (${h.error})\n`));
}

const send = value => process.stdout.write(JSON.stringify(value) + '\n');
for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
  let request;
  try {
    request = JSON.parse(line);
    if (request.method === 'notifications/initialized' || request.id === undefined) continue;
    let result;
    if (request.method === 'initialize') result = { protocolVersion: '2024-11-05', capabilities: { tools: {} }, serverInfo: { name: 'malrunar-work-browser-mcp', version: '2.0.0' } };
    else if (request.method === 'tools/list') result = { tools };
    else if (request.method === 'tools/call') {
      try { result = { content: await call(request.params?.name, request.params?.arguments || {}) }; }
      catch (error) { result = { content: [{ type: 'text', text: await explain(error) }], isError: true }; }
    } else throw new Error(`Unknown method: ${request.method}`);
    send({ jsonrpc: '2.0', id: request.id, result });
  } catch (error) {
    if (request?.id !== undefined) send({ jsonrpc: '2.0', id: request.id, error: { code: -32603, message: error.message } });
  }
}
