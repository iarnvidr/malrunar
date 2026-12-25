// The "open this chat" message of the built page: node --test, with PAGE naming the image's web/index.html.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const code = readFileSync(process.env.PAGE, 'utf8').split('// open-chat: begin')[1].split('// open-chat: end')[0];

function page({ embedded = true, ready = true, result = 'opened' } = {}) {
  const asked = [], answers = [], listeners = [];
  const parent = { postMessage: (data, origin) => answers.push([{ ...data }, origin]) };
  const context = {
    embedded, parent, window: { __rtReady: ready }, location: { origin: 'https://console.test' },
    open_chat: id => { asked.push(id); return result; },
    addEventListener: (type, listener) => listeners.push(listener)
  };
  vm.runInNewContext(code + '\n;globalThis.answerChat = answerChat;', context);
  const send = (data, from = {}) => listeners.forEach(listener => listener({
    data, origin: from.origin ?? 'https://console.test', source: from.source ?? parent }));
  return { asked, answers, send, context };
}
const open = { type: 'rusty-teams-open-chat', request: 7, id: '19:invented@thread.v2' };

test('the embedding page on the same origin opens a chat and gets the result', () => {
  for (const result of ['opened', 'unknown', 'busy']) {
    const { asked, answers, send } = page({ result });
    send(open);
    assert.deepEqual(asked, [open.id]);
    assert.deepEqual(answers, [[{ type: 'rusty-teams-chat', request: 7, result }, 'https://console.test']]);
  }
});

test('another origin, another window, a page on its own and a malformed message are ignored', () => {
  const ignored = [page(), page(), page({ embedded: false }), page(), page(), page(), page()];
  ignored[0].send(open, { origin: 'https://elsewhere.test' });
  ignored[1].send(open, { source: {} });
  ignored[2].send(open);
  ignored[3].send({ ...open, id: '' });
  ignored[4].send({ ...open, id: 7 });
  ignored[5].send({ ...open, id: 'x'.repeat(513) });
  ignored[6].send({ type: 'rusty-teams-view', view: 'chat' });
  for (const { asked, answers } of ignored) assert.deepEqual([asked, answers], [[], []]);
});

test('a request before the app is up is answered once it is', () => {
  const { asked, send, context } = page({ ready: false });
  send(open);
  assert.deepEqual(asked, []);
  context.answerChat();
  context.answerChat();
  assert.deepEqual(asked, [open.id]);
});
