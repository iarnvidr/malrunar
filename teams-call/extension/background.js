/* Native messaging only: no page-accessible HTTP/WebSocket control endpoint. */
(() => {
  'use strict';
  const states = new Map();
  const dedicated = new Map();
  const captures = new Map();
  const completed = new Map();
  const executing = new Set();
  const instanceId = crypto.randomUUID();
  let selectedTab = null;
  let port = null;
  let exchanging = false;
  let exchangeAt = 0;
  let counter = 0;
  let frameSource = null;
  let framePending = false;

  const none = () => ({ allowed: false, windowTitleToken: null, activeTeamsTab: false });
  const fresh = state => state && Date.now() / 1000 - state.observedAt <= 3 && state.observedAt <= Date.now() / 1000 + 1;
  const safeError = error => ['expired-action', 'stale-session', 'snapshot-consumed', 'unsupported-action', 'wrong-chat', 'active-call', 'invalid-target', 'missing-tab'].includes(error?.message)
    ? error.message : 'browser-action-failed';

  async function clearCapture(windowId) {
    captures.delete(windowId);
    try { await browser.windows.update(windowId, { titlePreface: '' }); } catch { /* window closed */ }
  }

  async function updateCapture(windowId) {
    const token = dedicated.get(windowId);
    if (!token) return;
    try {
      const win = await browser.windows.get(windowId, { populate: true });
      const tab = win.tabs?.length === 1 ? win.tabs[0] : null;
      const state = tab && states.get(tab.id);
      if (!tab?.active || !TeamsCall.allowedUrl(tab.url) || !fresh(state) || !TeamsCall.LIVE.has(state.state) || win.state === 'minimized') {
        await clearCapture(windowId); return;
      }
      await browser.windows.update(windowId, { titlePreface: `${token} ` });
      // Recheck after the asynchronous title write: a navigation/tab switch
      // during it cannot leave an advertised capture permission behind.
      const check = await browser.tabs.query({ windowId });
      const current = states.get(tab.id);
      if (check.length !== 1 || check[0].id !== tab.id || !check[0].active || !TeamsCall.allowedUrl(check[0].url) ||
          !fresh(current) || current.sessionId !== state.sessionId || !TeamsCall.LIVE.has(current.state)) {
        await clearCapture(windowId); return;
      }
      captures.set(windowId, { allowed: true, windowTitleToken: token, activeTeamsTab: true, sessionId: state.sessionId });
    } catch { await clearCapture(windowId); }
  }

  async function inspectTab(tabId) {
    const tab = await browser.tabs.get(tabId);
    if (!TeamsCall.allowedUrl(tab.url)) { states.delete(tabId); throw new Error('missing-tab'); }
    const state = await browser.tabs.sendMessage(tabId, { type: 'teams-call-inspect' }, { frameId: 0 });
    if (!state || !fresh(state)) throw new Error('stale-session');
    states.set(tabId, { ...state, tabId, windowId: tab.windowId });
    return states.get(tabId);
  }

  async function makeDedicated(tabId) {
    let tab = await browser.tabs.get(tabId);
    const existing = await browser.tabs.query({ windowId: tab.windowId });
    if (!dedicated.has(tab.windowId) || existing.length !== 1) {
      const win = await browser.windows.create({ tabId, focused: true });
      dedicated.set(win.id, `TEAMSCALL_${crypto.randomUUID().replaceAll('-', '')}`);
      tab = await browser.tabs.get(tabId);
    }
    await browser.tabs.update(tabId, { active: true });
    await browser.windows.update(tab.windowId, { focused: true, state: 'normal' });
    selectedTab = tabId;
    const state = states.get(tabId);
    if (state) states.set(tabId, { ...state, windowId: tab.windowId });
    return tab;
  }

  async function run(command) {
    if (!command || typeof command.id !== 'string' || executing.has(command.id) || completed.has(command.id)) return;
    executing.add(command.id);
    let result;
    try {
      if (!Number.isFinite(command.expiresAt) || command.expiresAt <= Date.now() / 1000) throw new Error('expired-action');
      if (['open-meeting', 'open-chat'].includes(command.action)) {
        // Opening never joins/dials. Refresh all known sessions so a fresh
        // incoming call is not silently replaced by a stale client request.
        await Promise.all([...states.keys()].map(id => inspectTab(id).catch(() => {})));
        if ([...states.values()].some(state => fresh(state) && TeamsCall.LIVE.has(state.state))) throw new Error('active-call');
        const url = command.action === 'open-meeting' ? TeamsCall.meetingUrl(command.url) : TeamsCall.chatUrl(command.chatId);
        if (!url) throw new Error('invalid-target');
        if (command.expiresAt <= Date.now() / 1000) throw new Error('expired-action');
        const win = await browser.windows.create({ url, focused: true });
        dedicated.set(win.id, `TEAMSCALL_${crypto.randomUUID().replaceAll('-', '')}`);
        const [tab] = win.tabs?.length ? win.tabs : await browser.tabs.query({ windowId: win.id });
        if (tab?.id == null) throw new Error('missing-tab');
        selectedTab = tab.id;
        result = { ok: true, action: command.action, status: 'opened' };
      } else {
        const old = [...states.values()].find(state => state.sessionId === command.sessionId);
        if (!old) throw new Error('stale-session');
        let state = await inspectTab(old.tabId);
        if (state.sessionId !== command.sessionId || state.revision !== command.revision) throw new Error('stale-session');
        if (!state.capabilities?.[command.action]) throw new Error('unsupported-action');
        // User-authorized answering/joining/calling/focusing puts only this
        // Teams tab in its own window. It keeps the same logged-in profile.
        if (['focus', 'continue-web', 'join', 'answer-audio', 'answer-video', 'call-audio', 'call-video'].includes(command.action)) {
          await makeDedicated(old.tabId);
          state = await inspectTab(old.tabId);
          if (state.sessionId !== command.sessionId || state.revision !== command.revision) throw new Error('stale-session');
        }
        if (command.expiresAt <= Date.now() / 1000) throw new Error('expired-action');
        if (command.action === 'focus') result = { ok: true, action: command.action, status: 'executed' };
        else result = await browser.tabs.sendMessage(old.tabId, { type: 'teams-call-action', command }, { frameId: 0 });
        selectedTab = old.tabId;
        await inspectTab(old.tabId).catch(() => {});
      }
    } catch (error) { result = { ok: false, action: command.action, error: safeError(error) }; }
    finally { executing.delete(command.id); }
    completed.set(command.id, { id: command.id, ...result });
    while (completed.size > 32) completed.delete(completed.keys().next().value);
  }

  browser.runtime.onMessage.addListener((message, sender) => {
    if (message?.type !== 'teams-call-state' || sender.frameId !== 0 || !sender.tab || !TeamsCall.allowedUrl(sender.tab.url)) return undefined;
    if (!message.state || !fresh(message.state)) return undefined;
    const state = { ...message.state, tabId: sender.tab.id, windowId: sender.tab.windowId };
    states.set(sender.tab.id, state);
    return Promise.resolve({ ok: true });
  });
  browser.tabs.onRemoved.addListener((tabId, info) => {
    states.delete(tabId);
    if (selectedTab === tabId) selectedTab = null;
    clearCapture(info.windowId);
  });
  browser.tabs.onActivated.addListener(info => { clearCapture(info.windowId); });
  browser.tabs.onCreated.addListener(tab => { clearCapture(tab.windowId); });
  browser.tabs.onAttached.addListener((tabId, info) => { clearCapture(info.newWindowId); });
  browser.tabs.onDetached.addListener((tabId, info) => { clearCapture(info.oldWindowId); });
  browser.tabs.onUpdated.addListener((tabId, change, tab) => {
    if (change.url || change.status === 'loading') {
      states.delete(tabId);
      clearCapture(tab.windowId);
    }
  });
  browser.windows.onRemoved.addListener(id => { dedicated.delete(id); captures.delete(id); });

  function connect() {
    if (port) return;
    try {
      port = browser.runtime.connectNative('malrunar_teams_call');
      port.onDisconnect.addListener(() => { port = null; exchanging = false; });
      port.onMessage.addListener(message => {
        if (message?.requestId !== counter) return;
        exchanging = false;
        for (const id of message.acceptedResults || []) completed.delete(id);
        for (const command of message.commands || []) run(command);
      });
    } catch { port = null; }
  }

  async function exchange() {
    if (exchanging) {
      if (Date.now() - exchangeAt > 4000) { try { port?.disconnect(); } catch {} port = null; exchanging = false; }
      else return;
    }
    exchanging = true;
    exchangeAt = Date.now();
    try {
      connect();
      if (!port) return;
      await Promise.all([...dedicated.keys()].map(updateCapture));
      const snapshots = [];
      frameSource = null;
      for (const [tabId, state] of states) {
        if (!fresh(state)) continue;
        let tab;
        try { tab = await browser.tabs.get(tabId); } catch { states.delete(tabId); continue; }
        if (!TeamsCall.allowedUrl(tab.url)) { states.delete(tabId); continue; }
        const capture = captures.get(tab.windowId);
        const selected = tabId === selectedTab && tab.active;
        snapshots.push({ ...state, context: { ...state.context, url: tab.url },
          selected, active: tab.active,
          capture: capture?.sessionId === state.sessionId ? capture : none() });
        if (selected && capture?.allowed === true && capture.sessionId === state.sessionId && TeamsCall.LIVE.has(state.state)) {
          frameSource = { tabId, sessionId: state.sessionId };
        }
      }
      counter += 1;
      port.postMessage({ type: 'exchange', requestId: counter, instanceId, snapshots, results: [...completed.values()] });
    } catch { exchanging = false; }
    finally { if (!port) exchanging = false; }
  }

  async function relayVideo() {
    const source = frameSource;
    if (!source || !port || framePending) return;
    framePending = true;
    try {
      const frame = await browser.tabs.sendMessage(source.tabId,
        { type: 'teams-call-video-frame', sessionId: source.sessionId }, { frameId: 0 });
      const current = states.get(source.tabId);
      const tab = await browser.tabs.get(source.tabId);
      const capture = captures.get(tab.windowId);
      if (port && frame?.type === 'video-frame' && frame.sessionId === source.sessionId &&
          typeof frame.jpeg === 'string' && frame.jpeg.length <= 115 * 1024 && tab.active &&
          tab.id === selectedTab && TeamsCall.allowedUrl(tab.url) && fresh(current) &&
          current.sessionId === source.sessionId && TeamsCall.LIVE.has(current.state) &&
          capture?.allowed === true && capture.sessionId === source.sessionId) port.postMessage(frame);
    } catch { /* Navigation and tab closure discard the current frame. */ }
    finally { framePending = false; }
  }
  // Inject into already-open Teams tabs after extension installation/update.
  // Normal startup document_idle injection is otherwise enough. A ping avoids
  // duplicate content observers when the extension is merely reconnecting.
  async function discover() {
    const tabs = await browser.tabs.query({ url: ['https://teams.microsoft.com/*', 'https://teams.cloud.microsoft/*'] });
    for (const tab of tabs) {
      try { await inspectTab(tab.id); }
      catch {
        try {
          await browser.tabs.executeScript(tab.id, { file: 'adapter.js', frameId: 0 });
          await browser.tabs.executeScript(tab.id, { file: 'content.js', frameId: 0 });
        } catch { /* user can reload unsupported/restricted tabs */ }
      }
    }
  }
  discover().catch(() => {});
  setInterval(exchange, 500);
  setInterval(relayVideo, 125);
  exchange();
})();
