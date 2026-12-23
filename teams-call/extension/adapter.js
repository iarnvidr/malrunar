/* Narrow DOM adapter, intentionally independent of Microsoft private APIs.
 * Exact visible accessible labels and known Teams control IDs only. Missing or
 * ambiguous controls disable an action; they never trigger coordinate fallbacks.
 * CommonJS export keeps the same browser code under fixture tests. */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.TeamsCall = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';
  const HOSTS = new Set(['teams.microsoft.com', 'teams.cloud.microsoft']);
  const ACTIONS = ['open-meeting', 'open-chat', 'continue-web', 'join', 'answer-audio', 'answer-video', 'decline',
    'call-audio', 'call-video', 'mute', 'unmute', 'camera-on', 'camera-off', 'hang-up', 'focus'];
  const LIVE = new Set(['prejoin', 'incoming', 'ringing', 'connecting', 'connected']);
  const SPEC = {
    'continue-web': { ids: ['browser-join-button', 'joinOnWeb'], links: true,
      labels: ['Continue on this browser', 'Join on the web instead', 'Use the web app instead',
        'Continue in this browser', 'Fortsæt i denne browser', 'Deltag på internettet i stedet', 'Brug webappen i stedet'] },
    join: { ids: ['prejoin-join-button'], labels: ['Join now', 'Deltag nu'] },
    'answer-audio': { ids: ['incoming-call-audio-button', 'call-notification-accept-audio-button'],
      labels: ['Accept with audio', 'Answer with audio', 'Answer audio', 'Accept audio call',
        'Besvar med lyd', 'Accepter med lyd', 'Besvar lydopkald'] },
    'answer-video': { ids: ['incoming-call-video-button', 'call-notification-accept-video-button'],
      labels: ['Accept with video', 'Answer with video', 'Answer video', 'Accept video call',
        'Besvar med video', 'Accepter med video', 'Besvar videoopkald'] },
    decline: { ids: ['incoming-call-decline-button', 'call-notification-reject-button'],
      labels: ['Decline', 'Decline call', 'Reject call', 'Afvis', 'Afvis opkald'] },
    'call-audio': { ids: ['audio-call-button', 'chat-header-audio-call-button'],
      labels: ['Audio call', 'Start audio call', 'Lydopkald', 'Start lydopkald'] },
    'call-video': { ids: ['video-call-button', 'chat-header-video-call-button'],
      labels: ['Video call', 'Start video call', 'Videoopkald', 'Start videoopkald'] },
    // Toggle IDs alone cannot establish polarity; require an explicit label.
    mute: { ids: [], labels: ['Mute', 'Mute microphone', 'Turn microphone off', 'Slå lyden fra', 'Slå mikrofon fra', 'Slå mikrofonen fra'] },
    unmute: { ids: [], labels: ['Unmute', 'Unmute microphone', 'Turn microphone on', 'Slå lyden til', 'Slå mikrofon til', 'Slå mikrofonen til'] },
    'camera-on': { ids: [], labels: ['Turn camera on', 'Camera on', 'Start video', 'Slå kamera til', 'Slå kameraet til'] },
    'camera-off': { ids: [], labels: ['Turn camera off', 'Camera off', 'Stop video', 'Slå kamera fra', 'Slå kameraet fra'] },
    'hang-up': { ids: ['call-hangup', 'hangup-button', 'call-hangup-button'],
      labels: ['Hang up', 'Leave', 'Leave call', 'Leave meeting', 'End call', 'Læg på', 'Forlad', 'Forlad opkald', 'Forlad møde', 'Afslut opkald'] },
  };
  const HEADER = '[data-tid="chat-header"], [data-tid="chat-header-container"], [data-tid="conversation-header"], [data-tid="chat-title"], [data-tid="chat-header-title"]';
  const INCOMING = '[data-tid="incoming-call"], [data-tid="incoming-call-toast"], [data-tid="call-notification"], [data-tid="incoming-call-notification"]';
  const CALL = '[data-tid="calling-screen"], [data-tid="call-screen"], [data-tid="call-controls"], [data-tid="call-control-bar"], [data-tid="meeting-stage"]';

  function text(value) { return String(value ?? '').replace(/\s+/g, ' ').trim().slice(0, 240); }
  function label(value) {
    return text(value).replace(/\s*\((?:Ctrl|Control|Alt|Shift|Cmd|⌘|Windows)[^)]*\)\s*$/i, '').toLocaleLowerCase('en-US');
  }
  function allowedUrl(raw) {
    if (typeof raw !== 'string' || raw.length > 4096 || /[\u0000-\u0020\u007f\\]/.test(raw)) return false;
    try { const u = new URL(raw); return u.protocol === 'https:' && HOSTS.has(u.hostname) && !u.username && !u.password && !u.port; }
    catch { return false; }
  }
  function meetingUrl(raw) {
    if (!allowedUrl(raw) || raw.length > 4096 || /[\u0000-\u0020]/.test(raw)) return null;
    const u = new URL(raw);
    if (!/^\/l\/meetup-join\/[^/]+(?:\/[^/]+)?\/?$/.test(u.pathname) && !/^\/meet\/\d+\/?$/.test(u.pathname)) return null;
    return u.href;
  }
  function validChatId(value) {
    return typeof value === 'string' && /^19:[A-Za-z0-9._~:+\-=]{1,256}@(?:thread\.(?:v2|tacv2)|unq\.gbl\.spaces)$/.test(value);
  }
  function chatUrl(chatId) {
    return validChatId(chatId) ? `https://teams.microsoft.com/l/chat/${encodeURIComponent(chatId)}/conversations` : null;
  }
  function visible(node) {
    if (!node || node.hidden || node.closest('[hidden], [aria-hidden="true"], [inert]')) return false;
    const style = node.ownerDocument?.defaultView?.getComputedStyle(node);
    if (style && (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse')) return false;
    return Boolean(node.getClientRects().length);
  }
  function enabled(node) { return visible(node) && !node.disabled && node.getAttribute('aria-disabled') !== 'true'; }
  function names(node) {
    const labelled = (node.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
      .map(id => node.ownerDocument.getElementById(id)?.textContent || '').join(' ');
    return [node.getAttribute('aria-label'), labelled, node.getAttribute('title'), node.textContent].filter(Boolean).map(label);
  }
  function visibleNodes(doc, selector) { return Array.from(doc.querySelectorAll(selector)).filter(visible); }
  function exactText(doc, selector, accepted) {
    const wanted = accepted.map(label);
    return visibleNodes(doc, selector).find(node => wanted.includes(label(node.textContent)));
  }
  function buttons(doc, spec) {
    const wanted = spec.labels.map(label);
    return Array.from(doc.querySelectorAll(spec.links ? 'button, [role="button"], a[href]' : 'button, [role="button"]')).filter(node => {
      // Never mistake buttons in message content for the live call toolbar.
      if (!enabled(node) || node.closest('[data-tid="chat-pane-message"], [data-tid="message-body"], [data-tid="messageContent"]')) return false;
      if (node.tagName === 'A' && !allowedUrl(node.href)) return false;
      return spec.ids.includes(node.getAttribute('data-tid')) || names(node).some(name => wanted.includes(name));
    });
  }
  function unique(items) { return items.length === 1 ? items[0] : null; }
  function chatIdentity(doc, rawUrl, header) {
    if (!header || !allowedUrl(rawUrl)) return null;
    const ids = new Set();
    // Attributes are accepted only in the visible chat header, not arbitrary
    // messages, the sidebar, or a caller-supplied navigation intent.
    for (const node of [header, ...header.querySelectorAll('[data-chat-id], [data-conversation-id]')]) {
      for (const attr of ['data-chat-id', 'data-conversation-id']) {
        const value = node.getAttribute(attr);
        if (validChatId(value)) ids.add(value);
      }
    }
    const u = new URL(rawUrl);
    let route = '';
    try { route = decodeURIComponent(u.pathname + u.hash); } catch { return null; }
    const match = route.match(/(?:^|[\/#])(?:l\/chat|chat|conversations)\/(19:[^/?#]+@(?:thread\.(?:v2|tacv2)|unq\.gbl\.spaces))(?:\/|$|[?#])/);
    // /l/chat is a navigation intent, not proof that an asynchronously loaded
    // header belongs to it. Require a header ID there. Actual client routes may
    // establish identity, but conflicting URL/header IDs always fail closed.
    if (match && validChatId(match[1]) && (!u.pathname.startsWith('/l/chat/') || ids.size)) ids.add(match[1]);
    return ids.size === 1 ? [...ids][0] : null;
  }
  function inspect(doc, rawUrl) {
    const capabilities = Object.fromEntries(ACTIONS.map(key => [key, false]));
    const result = { state: 'unavailable', title: null, caller: null, muted: null, cameraOn: null,
      context: { chatId: null, url: allowedUrl(rawUrl) ? rawUrl : null, title: null }, capabilities,
      error: 'Teams call controls are not recognized. Use the desktop to inspect the page.', controls: {}, anchor: null };
    if (!allowedUrl(rawUrl)) return result;
    const controls = Object.fromEntries(Object.entries(SPEC).map(([action, spec]) => [action, buttons(doc, spec)]));
    const one = action => unique(controls[action]);
    const header = unique(visibleNodes(doc, HEADER).filter(node => !node.parentElement?.closest(HEADER)));
    for (const action of ['call-audio', 'call-video']) controls[action] = controls[action].filter(node => header?.contains(node));
    const incoming = unique(visibleNodes(doc, INCOMING));
    const callRoots = visibleNodes(doc, CALL);
    const prejoin = one('join');
    const launcher = one('continue-web');
    const answer = one('answer-audio') || one('answer-video');
    const hangup = one('hang-up');
    const signedOut = exactText(doc, '[data-tid="sign-in-button"], button, a[role="button"]',
      ['Sign in', 'Sign in to Teams', 'Log på', 'Log på Teams']);
    const status = visibleNodes(doc, '[data-tid="call-status"], [data-tid="call-state"], [data-tid="call-status-text"]');
    const statusText = status.map(node => label(node.textContent));
    const ended = exactText(doc, '[data-tid="call-ended"], [data-tid="call-ended-title"]',
      ['You left the meeting', 'Call ended', 'The call has ended', 'Du forlod mødet', 'Opkaldet er afsluttet']);
    const duration = visibleNodes(doc, '[data-tid="call-duration"], [data-tid="call-timer"]')
      .find(node => /^\d{1,2}:\d{2}(?::\d{2})?$/.test(text(node.textContent)));
    const ambiguousIncoming = controls['answer-audio'].length > 1 || controls['answer-video'].length > 1 || controls.decline.length > 1;
    const ambiguousCall = controls['hang-up'].length > 1 || controls.join.length > 1;
    if (ambiguousIncoming || ambiguousCall || (answer && prejoin) || (incoming && hangup)) {
      result.error = 'Multiple call surfaces are visible. Select the intended call in the desktop.';
      return result;
    }
    if (signedOut && !answer && !hangup && !prejoin && !header) result.state = 'signed-out';
    else if (answer && one('decline')) {
      result.state = 'incoming';
      result.anchor = answer;
    } else if ((prejoin || launcher) && !hangup) { result.state = 'prejoin'; result.anchor = prejoin || launcher; }
    else if (hangup && statusText.some(s => ['calling', 'calling…', 'calling...', 'ringing', 'ringer', 'ringer…', 'ringer...'].includes(s))) {
      result.state = 'ringing'; result.anchor = hangup;
    } else if (hangup && statusText.some(s => ['connecting', 'connecting…', 'connecting...', 'joining', 'joining…', 'opretter forbindelse', 'opretter forbindelse…', 'deltager'].includes(s))) {
      result.state = 'connecting'; result.anchor = hangup;
    } else if (hangup && (duration || callRoots.length)) { result.state = 'connected'; result.anchor = hangup; }
    else if (ended && !hangup) { result.state = 'ended'; result.anchor = ended; }
    else if (header && !answer && !hangup && !prejoin) { result.state = 'idle'; result.anchor = header; }
    else if (visibleNodes(doc, '[data-tid="app-bar"], [data-tid="app-bar-2"], [data-tid="teams-app-bar"]').length && !answer && !hangup && !prejoin) result.state = 'idle';
    result.context.chatId = chatIdentity(doc, rawUrl, header);
    result.context.title = header ? text(header.textContent) || null : null;
    const title = unique(visibleNodes(doc, '[data-tid="meeting-title"], [data-tid="call-title"], [data-tid="prejoin-meeting-title"]'));
    result.title = title ? text(title.textContent) || null : result.context.title;
    if (result.state === 'incoming') {
      const incomingRoot = incoming || answer.closest('[role="dialog"], [role="alert"]');
      const callers = incomingRoot?.querySelectorAll('[data-tid="caller-name"], [data-tid="incoming-call-caller-name"], [data-tid="call-notification-title"]') || [];
      const caller = unique(Array.from(callers).filter(visible));
      result.caller = caller ? text(caller.textContent) || null : null;
    }
    const permitted = result.state === 'incoming' ? ['answer-audio', 'answer-video', 'decline']
      : result.state === 'prejoin' ? prejoin ? ['join', 'mute', 'unmute', 'camera-on', 'camera-off'] : ['continue-web']
        : ['connected', 'connecting', 'ringing'].includes(result.state) ? ['mute', 'unmute', 'camera-on', 'camera-off', 'hang-up']
          : result.state === 'idle' && result.context.chatId ? ['call-audio', 'call-video'] : [];
    for (const action of permitted) {
      const control = one(action);
      if (control) { capabilities[action] = true; result.controls[action] = control; }
    }
    if (capabilities.mute && capabilities.unmute) {
      capabilities.mute = capabilities.unmute = false;
      delete result.controls.mute; delete result.controls.unmute;
    }
    if (capabilities['camera-on'] && capabilities['camera-off']) {
      capabilities['camera-on'] = capabilities['camera-off'] = false;
      delete result.controls['camera-on']; delete result.controls['camera-off'];
    }
    result.muted = capabilities.unmute ? true : capabilities.mute ? false : null;
    result.cameraOn = capabilities['camera-off'] ? true : capabilities['camera-on'] ? false : null;
    capabilities.focus = true;
    if (result.state !== 'unavailable') result.error = result.state === 'signed-out' ? 'Sign in normally in the work browser.' : null;
    return result;
  }

  class Tracker {
    constructor(documentId) { this.documentId = documentId; this.epoch = 0; this.revision = 0; this.previous = null; this.key = ''; this.consumed = new Set(); }
    observe(view) {
      const before = this.previous;
      const newLifecycle = before && ((!LIVE.has(before.state) && LIVE.has(view.state)) ||
        (view.state === 'incoming' && (before.state !== 'incoming' || view.anchor !== before.anchor || view.caller !== before.caller)) ||
        (LIVE.has(view.state) && before.state === view.state && view.anchor !== before.anchor) ||
        (!LIVE.has(view.state) && before.context.chatId !== view.context.chatId));
      if (!before || newLifecycle) { this.epoch += 1; this.revision = 0; this.key = ''; }
      const { controls, anchor, ...plain } = view;
      const key = JSON.stringify(plain);
      if (key !== this.key) { this.revision += 1; this.key = key; }
      this.previous = view;
      return { ...plain, sessionId: `${this.documentId}:${this.epoch}`, revision: this.revision };
    }
    execute(doc, rawUrl, command, now = Date.now() / 1000) {
      const view = inspect(doc, rawUrl);
      const state = this.observe(view);
      if (!command || command.expiresAt < now || !Number.isFinite(command.expiresAt)) throw new Error('expired-action');
      if (command.sessionId !== state.sessionId || command.revision !== state.revision) throw new Error('stale-session');
      if (!state.capabilities[command.action] || !view.controls[command.action]) throw new Error('unsupported-action');
      if (['call-audio', 'call-video'].includes(command.action) && (!validChatId(command.chatId) || command.chatId !== state.context.chatId)) throw new Error('wrong-chat');
      const key = JSON.stringify([state.sessionId, state.revision]);
      if (this.consumed.has(key)) throw new Error('snapshot-consumed');
      this.consumed.add(key);
      while (this.consumed.size > 256) this.consumed.delete(this.consumed.values().next().value);
      // No await between re-observation and click. A delayed command cannot be
      // applied to the next incoming call or a newly selected conversation.
      view.controls[command.action].click();
      return { ok: true, status: 'executed', action: command.action };
    }
  }
  return { ACTIONS, LIVE, allowedUrl, meetingUrl, validChatId, chatUrl, visible, inspect, Tracker };
});
