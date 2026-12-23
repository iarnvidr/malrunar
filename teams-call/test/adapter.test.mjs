import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';

const require = createRequire(import.meta.url);
// jsdom is a test-only dependency (test/package.json); the extension has none.
const { JSDOM } = require('jsdom');
const api = require('../extension/adapter.js');
const CHAT = '19:11111111-1111-1111-1111-111111111111_22222222-2222-2222-2222-222222222222@unq.gbl.spaces';
const OTHER = '19:other@thread.v2';
const URL = 'https://teams.cloud.microsoft/v2/';
const incoming = (caller = 'Fixture caller') => `<section data-tid="incoming-call" role="alert">
  <h2 data-tid="caller-name">${caller}</h2>
  <button aria-label="Accept with audio">Audio</button><button aria-label="Accept with video">Video</button>
  <button aria-label="Decline call">Decline</button></section>`;
const prejoin = `<h1 data-tid="prejoin-meeting-title">Fixture meeting</h1><section data-tid="prejoin-screen">
  <button data-tid="prejoin-join-button">Join now</button><button aria-label="Unmute (Ctrl+Shift+M)">Microphone</button>
  <button aria-label="Turn camera on">Camera</button></section>`;
const connected = `<h1 data-tid="meeting-title">Fixture meeting</h1><section data-tid="call-controls">
  <span data-tid="call-duration">00:08</span><button data-tid="hangup-button" aria-label="Leave">Leave</button>
  <button aria-label="Mute">Mic</button><button aria-label="Turn camera off">Camera</button></section>`;
const chat = (id = CHAT) => `<header data-tid="chat-header" data-chat-id="${id}">
  <h1 data-tid="chat-title">Fixture colleague</h1><button aria-label="Audio call (Ctrl+Shift+C)">Call</button>
  <button aria-label="Video call">Video</button></header>`;

function fixture(html, url = URL) {
  const dom = new JSDOM(`<html><body>${html}</body></html>`, { url });
  // jsdom does not lay out. Model the one browser visibility primitive while
  // retaining its real selectors, DOM ownership, attributes and event clicks.
  dom.window.HTMLElement.prototype.getClientRects = function () {
    if (!this.isConnected || this.closest('[hidden], [aria-hidden="true"], [inert]')) return [];
    for (let node = this; node; node = node.parentElement) {
      if (dom.window.getComputedStyle(node).display === 'none') return [];
    }
    return [{ width: 20, height: 20 }];
  };
  return dom.window.document;
}

function snapshot(tracker, doc) { return tracker.observe(api.inspect(doc, doc.location.href)); }
function command(state, action, extra = {}) { return { sessionId: state.sessionId, revision: state.revision, action, expiresAt: 101, ...extra }; }

test('meeting URL allowlist is exact, no arbitrary navigation or protocol', () => {
  for (const url of ['https://teams.microsoft.com/l/meetup-join/19%3ameeting_test/0?context=%7B%7D',
    'https://teams.cloud.microsoft/meet/123456?p=fixture', 'https://teams.microsoft.com:443/meet/123']) assert.ok(api.meetingUrl(url));
  for (const url of ['https://teams.microsoft.com.evil.invalid/meet/123', 'https://evil.invalid/meet/123',
    'http://teams.microsoft.com/meet/123', 'https://user:@teams.microsoft.com/meet/123', 'https://teams.microsoft.com:444/meet/123',
    'https://teams.microsoft.com/chat', 'javascript:alert(1)', 'https://teams.microsoft.com/meet/123\n']) assert.equal(api.meetingUrl(url), null, url);
});

test('chat IDs include individual and group chats but not email/freeform targets', () => {
  for (const id of [CHAT, OTHER, '19:meeting_abc@thread.tacv2']) assert.ok(api.validChatId(id));
  for (const id of ['person@example.invalid', '19:abc@other.invalid', '19:abc/evil@thread.v2', '../escape']) assert.equal(api.chatUrl(id), null);
  assert.equal(api.chatUrl(OTHER), 'https://teams.microsoft.com/l/chat/19%3Aother%40thread.v2/conversations');
});

test('prejoin is not connected; known mute/camera polarity and join capability', () => {
  const view = api.inspect(fixture(prejoin), URL);
  assert.equal(view.state, 'prejoin');
  assert.equal(view.muted, true);
  assert.equal(view.cameraOn, false);
  assert.equal(view.capabilities.join, true);
  assert.equal(view.capabilities['hang-up'], false);
  assert.equal(view.capabilities['answer-audio'], false);
});

test('web launcher offers continue-web, not join or a desktop protocol action', () => {
  const doc = fixture('<h1>Join Teams meeting</h1><a href="https://teams.cloud.microsoft/v2/?meetingjoin=true">Continue on this browser</a>');
  const view = api.inspect(doc, URL);
  assert.equal(view.state, 'prejoin');
  assert.equal(view.capabilities['continue-web'], true);
  assert.equal(view.capabilities.join, false);
  const desktop = api.inspect(fixture('<a href="msteams:/l/meetup-join/fixture">Continue on this browser</a>'), URL);
  assert.equal(desktop.capabilities['continue-web'], false);
});

test('incoming offers explicit audio, explicit video, and decline only', () => {
  const view = api.inspect(fixture(incoming()), URL);
  assert.equal(view.state, 'incoming');
  assert.equal(view.caller, 'Fixture caller');
  for (const action of ['answer-audio', 'answer-video', 'decline']) assert.equal(view.capabilities[action], true);
  assert.equal(view.capabilities['call-audio'], false);
});

test('generic accept cannot silently answer with camera enabled', () => {
  const view = api.inspect(fixture('<section role="alert"><button>Accept call</button><button>Decline call</button></section>'), URL);
  assert.equal(view.capabilities['answer-audio'], false);
  assert.equal(view.capabilities['answer-video'], false);
});

test('Danish labels support the same explicit incoming and connected controls', () => {
  const view = api.inspect(fixture('<section role="alert"><button>Besvar med lyd</button><button>Besvar med video</button><button>Afvis opkald</button></section>'), URL);
  assert.equal(view.state, 'incoming');
  const call = api.inspect(fixture('<section data-tid="call-controls"><button>Forlad møde</button><button>Slå lyden til</button><button>Slå kameraet til</button></section>'), URL);
  assert.equal(call.state, 'connected');
  assert.equal(call.muted, true);
  assert.equal(call.cameraOn, false);
});

test('connected requires an actual call surface, not an isolated leave button', () => {
  assert.equal(api.inspect(fixture(connected), URL).state, 'connected');
  assert.equal(api.inspect(fixture('<button>Leave</button>'), URL).state, 'unavailable');
});

test('ringing, connecting, ended and signed-out are distinct states', () => {
  const make = text => fixture(`<span data-tid="call-status">${text}</span><button data-tid="hangup-button">Leave</button>`);
  assert.equal(api.inspect(make('Calling…'), URL).state, 'ringing');
  assert.equal(api.inspect(make('Connecting…'), URL).state, 'connecting');
  assert.equal(api.inspect(fixture('<h2 data-tid="call-ended">Call ended</h2>'), URL).state, 'ended');
  assert.equal(api.inspect(fixture('<button>Sign in to Teams</button>'), URL).state, 'signed-out');
});

test('hidden, inert, disabled and duplicate controls never produce a click', () => {
  const doc = fixture(prejoin + '<div hidden><button>Join now</button></div><div inert><button>Join now</button></div>');
  assert.equal(api.inspect(doc, URL).capabilities.join, true);
  doc.querySelector('[data-tid="prejoin-join-button"]').disabled = true;
  assert.equal(api.inspect(doc, URL).capabilities.join, false);
  assert.equal(api.inspect(fixture(prejoin + '<button>Join now</button>'), URL).state, 'unavailable');
  assert.equal(api.inspect(fixture(incoming() + incoming('Another caller')), URL).state, 'unavailable');
});

test('contradictory toggle labels fail closed rather than guessing polarity', () => {
  const view = api.inspect(fixture(connected + '<button>Unmute</button><button>Turn camera on</button>'), URL);
  for (const key of ['mute', 'unmute', 'camera-on', 'camera-off']) assert.equal(view.capabilities[key], false);
  assert.equal(view.muted, null);
  assert.equal(view.cameraOn, null);
});

test('opening a chat deep link is not evidence that that chat is visible', () => {
  const url = api.chatUrl(CHAT);
  const doc = fixture(chat().replace(` data-chat-id="${CHAT}"`, ''), url);
  const view = api.inspect(doc, url);
  assert.equal(view.context.chatId, null);
  assert.equal(view.capabilities['call-audio'], false);
});

test('verified header or actual client route can identify the selected chat', () => {
  const url = `https://teams.cloud.microsoft/v2/#/conversations/${encodeURIComponent(CHAT)}`;
  const view = api.inspect(fixture(chat().replace(` data-chat-id="${CHAT}"`, ''), url), url);
  assert.equal(view.context.chatId, CHAT);
  assert.equal(view.capabilities['call-audio'], true);
  assert.equal(api.inspect(fixture(chat(), api.chatUrl(CHAT)), api.chatUrl(CHAT)).context.chatId, CHAT);
  assert.equal(api.inspect(fixture(chat(OTHER), url), url).context.chatId, null);
});

test('outgoing controls must belong to the verified header, not message/sidebar content', () => {
  const doc = fixture(`<header data-tid="chat-header" data-chat-id="${CHAT}">Fixture</header><button>Audio call</button><div data-tid="message-body"><button>Video call</button></div>`);
  const view = api.inspect(doc, URL);
  assert.equal(view.capabilities['call-audio'], false);
  assert.equal(view.capabilities['call-video'], false);
});

test('outgoing call has a separate explicit action with exact chat identity', () => {
  const doc = fixture(chat());
  const tracker = new api.Tracker('doc');
  const state = snapshot(tracker, doc);
  let clicks = 0;
  doc.querySelector('button').addEventListener('click', () => clicks++);
  assert.throws(() => tracker.execute(doc, URL, command(state, 'call-audio', { chatId: OTHER }), 100), /wrong-chat/);
  assert.throws(() => tracker.execute(doc, URL, command(state, 'call-audio'), 100), /wrong-chat/);
  assert.equal(clicks, 0);
  assert.equal(tracker.execute(doc, URL, command(state, 'call-audio', { chatId: CHAT }), 100).status, 'executed');
  assert.equal(clicks, 1);
  assert.throws(() => tracker.execute(doc, URL, command(state, 'call-audio', { chatId: CHAT }), 100), /snapshot-consumed/);
  assert.equal(clicks, 1);
});

test('same incoming session/revision is re-observed atomically before answering', () => {
  const doc = fixture(incoming());
  const tracker = new api.Tracker('doc');
  const state = snapshot(tracker, doc);
  let clicks = 0;
  doc.addEventListener('click', () => clicks++);
  doc.body.innerHTML = incoming('Different caller');
  assert.throws(() => tracker.execute(doc, URL, command(state, 'answer-audio'), 100), /stale-session/);
  assert.equal(clicks, 0);
  const next = snapshot(tracker, doc);
  assert.notEqual(next.sessionId, state.sessionId);
});

test('a new incoming DOM offer rotates even if the same person calls again', () => {
  const doc = fixture(incoming());
  const tracker = new api.Tracker('doc');
  const state = snapshot(tracker, doc);
  doc.body.innerHTML = incoming();
  assert.notEqual(snapshot(tracker, doc).sessionId, state.sessionId);
});

test('stable heartbeat does not change revision; a semantic change does', () => {
  const doc = fixture(connected);
  const tracker = new api.Tracker('doc');
  const state = snapshot(tracker, doc);
  assert.equal(snapshot(tracker, doc).revision, state.revision);
  doc.querySelector('[aria-label="Mute"]').setAttribute('aria-label', 'Unmute');
  const changed = snapshot(tracker, doc);
  assert.equal(changed.sessionId, state.sessionId);
  assert.ok(changed.revision > state.revision);
  assert.throws(() => tracker.execute(doc, URL, command(state, 'hang-up'), 100), /stale-session/);
});

test('incoming/prejoin to connected retain the capture session, end/new call do not', () => {
  for (const html of [incoming(), prejoin]) {
    const doc = fixture(html);
    const tracker = new api.Tracker('doc');
    const before = snapshot(tracker, doc);
    doc.body.innerHTML = connected;
    assert.equal(snapshot(tracker, doc).sessionId, before.sessionId);
    doc.body.innerHTML = '<h2 data-tid="call-ended">Call ended</h2>';
    snapshot(tracker, doc);
    doc.body.innerHTML = incoming();
    assert.notEqual(snapshot(tracker, doc).sessionId, before.sessionId);
  }
});

test('expired commands and unknown UI do not click', () => {
  const doc = fixture(prejoin);
  const tracker = new api.Tracker('doc');
  const state = snapshot(tracker, doc);
  assert.throws(() => tracker.execute(doc, URL, command(state, 'join'), 102), /expired-action/);
  doc.body.innerHTML = '<button>Something new</button>';
  const unknown = snapshot(tracker, doc);
  assert.equal(unknown.state, 'unavailable');
  assert.throws(() => tracker.execute(doc, URL, command(unknown, 'join'), 100), /unsupported-action/);
});
