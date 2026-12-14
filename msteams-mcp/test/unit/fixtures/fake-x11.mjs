// A stand-in for xdpyinfo, xdotool, xprop and import, run as `fake-x11.mjs <command> <args...>`. It models two
// X windows that both carry the generic title "Mozilla Firefox" (plus whatever title preface the fake
// browser's window has been given, see fake-tail-client.mjs) and records every call in FAKE_X11_LOG.
//   FAKE_X11: JSON file { windows: [{ id, browserWindow }], active }
import { appendFileSync, readFileSync, writeFileSync } from 'node:fs';

const [command, ...args] = process.argv.slice(2);
appendFileSync(process.env.FAKE_X11_LOG, JSON.stringify({ command, args }) + '\n');
const x11 = JSON.parse(readFileSync(process.env.FAKE_X11, 'utf8'));
const state = JSON.parse(readFileSync(process.env.FAKE_STATE, 'utf8'));
const nameOf = id => {
  const window = x11.windows.find(w => w.id === id);
  const preface = state.windows.find(w => w.id === window?.browserWindow)?.preface || '';
  return `${preface}Mozilla Firefox`;
};
switch (command) {
  case 'xdpyinfo': break;
  case 'xprop': console.log('WM_WINDOW_ROLE(STRING) = "browser"'); break;
  case 'xdotool': {
    const [verb, ...rest] = args;
    if (verb === 'search') console.log(x11.windows.map(w => w.id).join('\n'));
    else if (verb === 'getwindowpid') console.log('4242');
    else if (verb === 'getwindowname') console.log(nameOf(rest[0]));
    else if (verb === 'getactivewindow') console.log(x11.active);
    else if (verb === 'windowactivate') state.activeX11 = rest[rest.length - 1];
    // Typing a URL into the address bar and pressing Return loads it in the active tab of that window.
    else if (verb === 'type') state.typed = rest[rest.length - 1];
    else if (verb === 'key' && rest[rest.length - 1] === 'Return' && state.typed) {
      const browserWindow = x11.windows.find(w => w.id === state.activeX11)?.browserWindow;
      const tab = state.tabs.find(t => t.windowId === browserWindow && t.active);
      if (tab) Object.assign(tab, { url: state.typed, title: `Page at ${state.typed}`, status: 'complete' });
      state.typed = null;
    }
    writeFileSync(process.env.FAKE_STATE, JSON.stringify(state));
    break;
  }
  case 'import': writeFileSync(args[args.length - 1], Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==', 'base64')); break;
  default: process.exit(1);
}
