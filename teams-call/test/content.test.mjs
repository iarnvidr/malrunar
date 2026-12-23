import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const script = fs.readFileSync(new URL('../extension/content.js', import.meta.url), 'utf8');

test('video capture draws decoded call video and excludes the page and non-stream video', async () => {
  let receive;
  const drawn = [];
  const source = {
    readyState: 2, videoWidth: 640, videoHeight: 360,
    getBoundingClientRect: () => ({ width: 640, height: 360, left: 0, top: 0, right: 640, bottom: 360 }),
    srcObject: { getVideoTracks: () => [{ readyState: 'live' }] },
  };
  const context = { fillRect() {}, drawImage: video => drawn.push(video) };
  const document = {
    documentElement: {},
    createElement: tag => {
      assert.equal(tag, 'canvas');
      return { getContext: () => context, toDataURL: () => 'data:image/jpeg;base64,abcd' };
    },
    querySelectorAll: selector => {
      assert.equal(selector, 'video');
      return [{ ...source, srcObject: null }, source];
    },
  };
  vm.runInNewContext(script, {
    document, location: { href: 'https://teams.microsoft.com/' },
    innerWidth: 1280, innerHeight: 720, getComputedStyle: () => ({ visibility: 'visible' }),
    HTMLMediaElement: { HAVE_CURRENT_DATA: 2 },
    crypto: { randomUUID: () => 'test-document' },
    TeamsCall: {
      Tracker: class { observe() { return { sessionId: 'call:1', state: 'connected' }; } },
      inspect: () => ({}), LIVE: new Set(['connected']),
    },
    browser: { runtime: { onMessage: { addListener: listener => { receive = listener; } }, sendMessage: async () => {} } },
    MutationObserver: class { observe() {} },
    addEventListener() {}, setInterval() {},
  });
  assert.equal(await receive({ type: 'teams-call-video-frame', sessionId: 'old-call' }), null);
  const frame = await receive({ type: 'teams-call-video-frame', sessionId: 'call:1' });
  assert.equal(frame.jpeg, 'abcd');
  assert.deepEqual(drawn, [source]);
});
