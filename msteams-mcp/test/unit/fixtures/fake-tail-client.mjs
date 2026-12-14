// A stand-in for the Tail client (libexec/work-browser-mcp.mjs loads it from MALRUNAR_MSTEAMS_MCP_TAIL_CLIENT)
// with the browser behind it modelled in memory: windows with their own ids, tabs, the pages Firefox will not
// let an extension open, and the permission error the real extension used to raise for a page without an
// origin. The model is kept in the JSON file FAKE_STATE so the fake X display (fake-x11.mjs) can read it,
// and every request is appended to its `log` so tests can see what was (and was not) asked of the browser.
//   FAKE_FAIL_CONNECTIONS=n  the first n sessions fail as if no browser were connected
//   FAKE_TIMEOUT_ONCE=m      the first request with method m (or action m) is carried out and then reports a timeout
//   FAKE_DISABLED_TOOL=1     the extension of this build with its browser-action tool switched off (names itself in the refusal)
//   FAKE_OLD_EXTENSION=1     an extension from before browser-action: the bare "disabled in extension settings"
//   FAKE_RESET_ONCE=m        the same, but the connection is reported reset (an error that looks like "nothing was sent")
import { readFileSync, writeFileSync } from 'node:fs';

const file = process.env.FAKE_STATE;
const load = () => JSON.parse(readFileSync(file, 'utf8'));
const save = state => writeFileSync(file, JSON.stringify(state));
let connections = 0;
const faulted = new Set();

const PRIVILEGED = /^(about:(?!blank$|newtab$|home$)|view-source:|data:|file:|javascript:|chrome:)/i;
const scriptable = url => /^(https?|file|ftp):/i.test(url) || /^about:blank$/i.test(url);
const nullOrigin = url => !/^https?:/i.test(url);
const titleOf = url => (/^about:newtab$/.test(url) ? 'New Tab' : /^about:blank$/.test(url) ? '' : `Page at ${url}`);

export async function connection(fn) {
  if (connections++ < Number(process.env.FAKE_FAIL_CONNECTIONS || 0)) throw new Error('Browser "browser" is not connected.');
  // The fault to raise after this request has been carried out, if any.
  const request = (state, name) => {
    state.log.push(name);
    for (const [variable, message] of [['FAKE_TIMEOUT_ONCE', 'Timed out waiting for response'], ['FAKE_RESET_ONCE', 'read ECONNRESET']]) {
      if (process.env[variable] === name && !faulted.has(variable)) { faulted.add(variable); return message; }
    }
    return null;
  };
  const send = async (method, params = {}) => {
    const state = load();
    const fault = request(state, method === 'extension.action' ? `action:${params.action}` : method);
    const finish = value => { save(state); if (fault) throw new Error(fault); return value; };
    const tab = id => state.tabs.find(t => String(t.id) === String(id));
    const windowOf = id => state.windows.find(w => w.id === Number(id));
    const touch = target => { target.lastAccessed = ++state.clock; };
    if (method === 'browsingContext.getTree') {
      return finish({ contexts: state.tabs.map(t => ({ context: String(t.id), url: t.url, title: t.title, active: t.active, status: t.status,
        discarded: false, windowId: t.windowId, index: t.index, lastAccessed: t.lastAccessed })) });
    }
    if (method === 'script.evaluate') {
      const target = tab(params.target.context);
      if (!target) throw new Error('The browser tab closed before it could be read');
      // What the real extension did for a page without an origin: it asked for the origin "null/*".
      if (nullOrigin(target.url) && !scriptable(target.url)) throw new Error('Type error for parameter permissions (Error processing origins.0: Value "null/*" must either match <all_urls>');
      if (target.url.includes('denied.example')) throw new Error('Domain in tab URL is in the deny list');
      const expression = params.expression;
      state.evaluated = expression.slice(0, 200);
      if (expression.includes('PDFViewerApplication')) return finish({ result: { value: `Text of ${target.url}` } });
      if (expression.includes('document.title, location.href')) return finish({ result: { value: JSON.stringify([target.title, target.url]) } });
      if (expression.includes('document.readyState')) return finish({ result: { value: 'true' } });
      if (expression.includes('querySelector(')) return finish({ result: { value: JSON.stringify({ ok: true, files: 1 }) } });
      return finish({ result: { value: expression.includes('JSON.stringify(v') ? JSON.stringify({ evaluated: true }) : true } });
    }
    if (method === 'browsingContext.navigate') {
      const target = tab(params.context);
      if (!target) throw new Error('The browser tab closed during navigation');
      if (PRIVILEGED.test(params.url)) throw new Error(`Illegal URL: ${params.url}`);
      Object.assign(target, { url: params.url, title: titleOf(params.url), status: 'complete' });
      touch(target);
      return finish({});
    }
    if (method === 'browsingContext.close') {
      const target = tab(params.context);
      state.tabs = state.tabs.filter(t => t !== target);
      const siblings = state.tabs.filter(t => t.windowId === target.windowId);
      if (siblings.length && !siblings.some(t => t.active)) siblings[0].active = true;
      if (!siblings.length) state.windows = state.windows.filter(w => w.id !== target.windowId);
      return finish({});
    }
    if (method !== 'extension.action') throw new Error(`Unsupported extension operation: ${method}`);
    const p = params.params || {};
    if (process.env.FAKE_OLD_EXTENSION) throw new Error("Command 'browser-action' is disabled in extension settings");
    // This build's extension: it names itself and the tool, so a client can tell "switched off" from "older".
    if (process.env.FAKE_DISABLED_TOOL) throw new Error("Command 'browser-action' is disabled in extension settings (tool 'browser-action'; Tail extension 2.0.23.4)");
    switch (params.action) {
      case 'version': return finish({ version: '2.0.23.4' });
      case 'windows': return finish(state.windows.map(w => ({ id: w.id, focused: w.focused, lastFocused: w.lastFocused, state: 'normal', type: 'normal', incognito: false })));
      case 'check-access': return finish({ allowed: !tab(p.tabId).url.includes('denied.example'), url: tab(p.tabId).url });
      case 'focus-tab': {
        const target = tab(p.tabId);
        for (const t of state.tabs.filter(t => t.windowId === target.windowId)) t.active = t === target;
        if (p.window !== false) for (const w of state.windows) { w.focused = w.id === target.windowId; w.lastFocused = w.focused; }
        touch(target);
        return finish(target);
      }
      case 'create-tab': {
        if (PRIVILEGED.test(p.url || '')) throw new Error(`Illegal URL: ${p.url}`);
        const windowId = p.windowId ?? state.windows.find(w => w.focused)?.id ?? state.windows[0].id;
        if (p.active !== false) for (const t of state.tabs.filter(t => t.windowId === windowId)) t.active = false;
        const created = { id: state.nextTab++, windowId, url: p.url || 'about:newtab', title: titleOf(p.url || 'about:newtab'), active: p.active !== false, status: 'complete', index: state.tabs.length, lastAccessed: 0 };
        touch(created);
        state.tabs.push(created);
        return finish(created);
      }
      case 'create-window': {
        if (PRIVILEGED.test(p.url || '')) throw new Error(`Illegal URL: ${p.url}`);
        const id = state.nextWindow++;
        for (const w of state.windows) w.focused = false;
        state.windows.push({ id, focused: true, lastFocused: true, preface: '' });
        const created = { id: state.nextTab++, windowId: id, url: p.url || 'about:blank', title: titleOf(p.url || 'about:blank'), active: true, status: 'complete', index: 0, lastAccessed: 0 };
        touch(created);
        state.tabs.push(created);
        return finish({ id, tabs: [created] });
      }
      case 'update-window': {
        const w = windowOf(p.windowId);
        if (p.titlePreface !== undefined) w.preface = p.titlePreface;
        if (p.focused) for (const other of state.windows) { other.focused = other === w; other.lastFocused = other === w; }
        return finish({ id: w.id });
      }
      case 'close-window':
        state.tabs = state.tabs.filter(t => t.windowId !== p.windowId);
        state.windows = state.windows.filter(w => w.id !== p.windowId);
        return finish(true);
      case 'reload': case 'back': case 'forward':
        tab(p.tabId).status = 'complete';
        return finish(true);
      case 'cookies':
        return finish([{ name: 'session', domain: '.example.com', path: '/', secure: true, httpOnly: true, valueLength: 12 }]);
      default: throw new Error(`Unknown browser action: ${params.action}`);
    }
  };
  return fn(send);
}
