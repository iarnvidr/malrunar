// Read localhost in the extension context. Content-script fetches inherit the page's
// network permissions and can prompt each meeting site for access to local services.
browser.runtime.onMessage.addListener((message) => {
  if (message?.type === 'call-guest-rtc-stats') {
    const raw = message.report;
    if (!raw || typeof raw.page !== 'string' || !/^[a-zA-Z0-9-]{8,80}$/.test(raw.page)) return undefined;
    const report = {page: raw.page};
    for (const field of ['connections', 'rtt_ms', 'audio_buffer_ms', 'video_buffer_ms', 'video_encode_ms']) {
      report[field] = Number.isFinite(raw[field]) && raw[field] >= 0 && raw[field] <= 10000 ? raw[field] : null;
    }
    return fetch('http://127.0.0.1:8091/api/call-stats', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(report),
      signal: AbortSignal.timeout(3000),
    }).then(response => ({ok: response.ok})).catch(() => ({ok: false}));
  }
  if (message?.type !== "call-guest-audio-processing") return undefined;
  return fetch("http://127.0.0.1:8091/api/audio-processing", {
    cache: "no-store", signal: AbortSignal.timeout(3000),
  }).then(async (response) => {
    if (!response.ok) return { effective: "app" };
    const data = await response.json();
    return { effective: data.effective === "off" ? "off" : "app" };
  }).catch(() => ({ effective: "app" }));
});
