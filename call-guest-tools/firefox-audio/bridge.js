// Isolated world: ask the extension background for the setting, then hand it to page.js
// through an attribute + event. Unknown/unreachable = "app" (no change).
let last = null;
async function poll() {
  let mode = "app";
  try {
    const data = await browser.runtime.sendMessage({ type: "call-guest-audio-processing" });
    if (data.effective === "off") mode = "off";
  } catch (_) {}
  if (document.documentElement && mode !== last) {
    last = mode;
    document.documentElement.setAttribute("data-call-guest-audio-processing", mode);
    document.dispatchEvent(new CustomEvent("call-guest-audio-processing"));
  }
}
poll();
setInterval(poll, 2000);

// A JSON string crosses Firefox's page/extension world boundary safely.
document.addEventListener('call-guest-rtc-stats', event => {
  if (typeof event.detail !== 'string' || event.detail.length > 4096) return;
  try {
    const report = JSON.parse(event.detail);
    browser.runtime.sendMessage({type: 'call-guest-rtc-stats', report}).catch(() => {});
  } catch (_) {}
});
