import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import vm from 'node:vm';
import { webcrypto } from 'node:crypto';
import test from 'node:test';

const require = createRequire(import.meta.url);
const api = require('../extension/adapter.js');
const source = readFileSync(new URL('../extension/background.js', import.meta.url), 'utf8');
const EVENT = () => {
  const listeners = [];
  return { addListener(fn) { listeners.push(fn); }, fire(...args) { return Promise.all(listeners.map(fn => fn(...args))); } };
};
const state = (values = {}) => ({ state: 'incoming', sessionId: 'document:1', revision: 1, observedAt: 100,
  context: { chatId: null, url: 'https://teams.cloud.microsoft/v2/', title: null }, title: null, caller: 'Fixture',
  capabilities: { 'answer-audio': true, 'answer-video': true, decline: true, focus: true }, ...values });

function harness(initial = state(), extraTab = true) {
  let now = 100;
  let nextTab = 3;
  let nextWindow = 2;
  let pendingCommands = [];
  const calls = [];
  const messages = [];
  const intervals = [];
  const tabs = new Map([[1, { id: 1, windowId: 1, active: true, url: 'https://teams.cloud.microsoft/v2/', content: initial }]]);
  if (extraTab) tabs.set(2, { id: 2, windowId: 1, active: false, url: 'https://outlook.office.com/mail/' });
  const windows = new Map([[1, { id: 1, focused: true, state: 'normal', titlePreface: '' }]]);
  const tabList = id => [...tabs.values()].filter(tab => tab.windowId === id).map(tab => structuredClone(tab));
  const port = { onMessage: EVENT(), onDisconnect: EVENT(), disconnect() { this.onDisconnect.fire(); },
    postMessage(message) {
      messages.push(structuredClone(message));
      const commands = pendingCommands;
      pendingCommands = [];
      queueMicrotask(() => this.onMessage.fire({ requestId: message.requestId, commands,
        acceptedResults: (message.results || []).map(result => result.id) }));
    } };
  const browser = {
    runtime: { onMessage: EVENT(), connectNative(name) { assert.equal(name, 'malrunar_teams_call'); return port; } },
    tabs: {
      onRemoved: EVENT(), onActivated: EVENT(), onCreated: EVENT(), onAttached: EVENT(), onDetached: EVENT(), onUpdated: EVENT(),
      async get(id) { if (!tabs.has(id)) throw new Error('closed'); return structuredClone(tabs.get(id)); },
      async query(query) {
        return [...tabs.values()].filter(tab => (query.windowId === undefined || query.windowId === tab.windowId) &&
          (!query.url || api.allowedUrl(tab.url))).map(tab => structuredClone(tab));
      },
      async sendMessage(id, message, options) {
        assert.equal(options.frameId, 0);
        const tab = tabs.get(id);
        if (!tab?.content) throw new Error('no content');
        if (message.type === 'teams-call-inspect') return structuredClone(tab.content);
        if (message.type === 'teams-call-action') {
          const command = message.command;
          if (command.sessionId !== tab.content.sessionId || command.revision !== tab.content.revision) return { ok: false, error: 'stale-session' };
          calls.push({ tabId: id, windowId: tab.windowId, action: command.action, chatId: command.chatId });
          return { ok: true, action: command.action, status: 'executed' };
        }
        throw new Error('unknown message');
      },
      async update(id, values) {
        const tab = tabs.get(id);
        if (values.active) for (const item of tabs.values()) if (item.windowId === tab.windowId) item.active = false;
        Object.assign(tab, values);
        return structuredClone(tab);
      },
      async executeScript() { throw new Error('no fixture injection'); },
    },
    windows: {
      onRemoved: EVENT(),
      async get(id) { if (!windows.has(id)) throw new Error('closed'); return { ...windows.get(id), tabs: tabList(id) }; },
      async update(id, values) { if (!windows.has(id)) throw new Error('closed'); Object.assign(windows.get(id), values); return { ...windows.get(id), tabs: tabList(id) }; },
      async create(values) {
        const id = nextWindow++;
        windows.set(id, { id, focused: true, state: 'normal', titlePreface: '' });
        let tab;
        if (values.tabId) {
          tab = tabs.get(values.tabId);
          const oldWindowId = tab.windowId;
          tab.windowId = id;
          tab.active = true;
          await browser.tabs.onDetached.fire(tab.id, { oldWindowId });
          await browser.tabs.onAttached.fire(tab.id, { newWindowId: id });
        } else {
          tab = { id: nextTab++, windowId: id, active: true, url: values.url };
          tabs.set(tab.id, tab);
          await browser.tabs.onCreated.fire(tab);
        }
        return { ...windows.get(id), tabs: [structuredClone(tab)] };
      },
    },
  };
  const clock = class extends Date { static now() { return now * 1000; } };
  vm.runInNewContext(source, { TeamsCall: api, browser, crypto: webcrypto, Date: clock,
    setInterval(fn) { intervals.push(fn); }, Map, Set, Promise }, { filename: 'background.js' });
  const flush = async () => { for (let i = 0; i < 40; i++) await Promise.resolve(); };
  async function tick() { await flush(); for (const fn of intervals) await fn(); await flush(); }
  async function execute(action, extra = {}) {
    pendingCommands.push({ id: `command-${messages.length}`, action, sessionId: initial.sessionId, revision: initial.revision, expiresAt: now + 5, ...extra });
    await tick(); await tick();
    return messages.flatMap(message => message.results || []).at(-1);
  }
  return { browser, tabs, windows, calls, messages, tick, execute, setNow(value) { now = value; },
    latest() { return messages.at(-1); } };
}

test('existing shared-window incoming call is visible without capturing other work tabs', async () => {
  const h = harness();
  await h.tick();
  const snapshot = h.latest().snapshots[0];
  assert.equal(snapshot.state, 'incoming');
  assert.equal(snapshot.capture.allowed, false);
  assert.equal(h.calls.length, 0);
  assert.equal(h.windows.size, 1);
});

test('explicit answer first isolates the same Teams tab then clicks that session', async () => {
  const h = harness();
  await h.tick();
  const answer = await h.execute('answer-audio');
  assert.equal(answer.ok, true);
  assert.equal(answer.status, 'executed');
  assert.deepEqual(h.calls, [{ tabId: 1, windowId: 2, action: 'answer-audio', chatId: undefined }]);
  assert.equal(h.tabs.get(2).windowId, 1); // Outlook stays in its original window.
  assert.match(h.windows.get(2).titlePreface, /^TEAMSCALL_[a-f0-9]{32} $/);
  assert.equal(h.latest().snapshots[0].capture.allowed, true);
  assert.equal(h.latest().snapshots[0].sessionId, 'document:1');
});

test('decline does not move tabs, place calls, or authorize media', async () => {
  const h = harness();
  await h.tick();
  const result = await h.execute('decline');
  assert.equal(result.ok, true);
  assert.equal(h.windows.size, 1);
  assert.equal(h.calls[0].action, 'decline');
  assert.equal(h.latest().snapshots[0].capture.allowed, false);
});

test('stale incoming revision cannot answer a newer offer', async () => {
  const h = harness();
  await h.tick();
  h.tabs.get(1).content = state({ sessionId: 'document:2', caller: 'Different fixture caller' });
  const result = await h.execute('answer-audio');
  assert.equal(result.ok, false);
  assert.equal(result.error, 'stale-session');
  assert.equal(h.calls.length, 0);
});

test('new unrelated tab or navigation revokes dedicated-window capture', async () => {
  const h = harness();
  await h.tick();
  await h.execute('focus');
  assert.equal(h.latest().snapshots[0].capture.allowed, true);
  const other = { id: 9, windowId: 2, active: true, url: 'https://outlook.office.com/mail/' };
  h.tabs.get(1).active = false;
  h.tabs.set(9, other);
  await h.browser.tabs.onCreated.fire(other);
  await h.tick();
  assert.equal(h.latest().snapshots[0].capture.allowed, false);
  assert.equal(h.windows.get(2).titlePreface, '');
  h.tabs.get(1).url = 'https://login.microsoftonline.com/';
  await h.browser.tabs.onUpdated.fire(1, { url: h.tabs.get(1).url }, h.tabs.get(1));
  await h.tick();
  assert.equal(h.latest().snapshots.length, 0);
});

test('fresh browser heartbeat cannot capture stale content snapshots', async () => {
  const h = harness();
  await h.tick();
  await h.execute('focus');
  h.setNow(104);
  await h.tick();
  assert.equal(h.latest().snapshots.length, 0);
  assert.equal(h.windows.get(2).titlePreface, '');
});

test('opening a meeting is a navigation acknowledgement, never a join', async () => {
  const h = harness(state({ state: 'idle', capabilities: { focus: true } }));
  await h.tick();
  const result = await h.execute('open-meeting', { url: 'https://teams.microsoft.com/meet/123?p=fixture' });
  assert.equal(result.ok, true);
  assert.equal(result.status, 'opened');
  assert.equal(h.calls.length, 0);
  assert.equal([...h.tabs.values()].at(-1).url, 'https://teams.microsoft.com/meet/123?p=fixture');
});

test('opening an exact chat does not automatically call it', async () => {
  const h = harness(state({ state: 'idle', capabilities: { focus: true } }));
  await h.tick();
  const result = await h.execute('open-chat', { chatId: '19:fixture@thread.v2' });
  assert.equal(result.ok, true);
  assert.equal(result.status, 'opened');
  assert.equal(h.calls.length, 0);
  assert.equal([...h.tabs.values()].at(-1).url, api.chatUrl('19:fixture@thread.v2'));
});

test('expired commands, unapproved targets and opening during an incoming call fail closed', async () => {
  const h = harness();
  await h.tick();
  assert.equal((await h.execute('answer-video', { expiresAt: 99 })).error, 'expired-action');
  assert.equal((await h.execute('open-meeting', { url: 'https://teams.microsoft.com/meet/123' })).error, 'active-call');
  assert.equal(h.calls.length, 0);
  const idle = harness(state({ state: 'idle', capabilities: { focus: true } }));
  await idle.tick();
  assert.equal((await idle.execute('open-meeting', { url: 'https://example.invalid/' })).error, 'invalid-target');
  assert.equal(idle.windows.size, 1);
});

test('state messages are accepted only from top-frame allowed Teams tabs', async () => {
  const h = harness(state({ state: 'idle' }));
  await h.tick();
  for (const sender of [{ frameId: 1, tab: h.tabs.get(1) }, { frameId: 0, tab: h.tabs.get(2) }, { frameId: 0 }]) {
    await h.browser.runtime.onMessage.fire({ type: 'teams-call-state', state: state({ caller: 'forged' }) }, sender);
  }
  await h.tick();
  assert.equal(h.latest().snapshots[0].state, 'idle');
});
