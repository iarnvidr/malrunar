/* No page-script messaging bridge, credentials, fetch interception, or API tokens. */
(() => {
  'use strict';
  if (globalThis.__teamsCallContentInstalled) return;
  globalThis.__teamsCallContentInstalled = true;
  const tracker = new TeamsCall.Tracker(crypto.randomUUID());
  let queued = false;
  function snapshot() {
    const state = tracker.observe(TeamsCall.inspect(document, location.href));
    return { ...state, observedAt: Date.now() / 1000 };
  }
  function videoFrame(sessionId) {
    const state = snapshot();
    if (!sessionId || state.sessionId !== sessionId || !TeamsCall.LIVE.has(state.state)) return null;
    const canvas = document.createElement('canvas');
    canvas.width = 960; canvas.height = 540;
    const context = canvas.getContext('2d', { alpha: false });
    if (!context) return null;
    context.fillStyle = '#000'; context.fillRect(0, 0, 960, 540);
    const videos = [...document.querySelectorAll('video')].filter(video => {
      const bounds = video.getBoundingClientRect();
      return video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA && !video.paused && !video.ended &&
        video.videoWidth > 0 && video.videoHeight > 0 && bounds.width >= 32 && bounds.height >= 24 &&
        bounds.right > 0 && bounds.bottom > 0 && bounds.left < innerWidth && bounds.top < innerHeight &&
        getComputedStyle(video).visibility === 'visible' &&
        video.srcObject?.getVideoTracks?.().some(track => track.readyState === 'live');
    }).slice(0, 9);
    // Draw only decoded MediaStream video. Empty calls produce a black frame.
    const columns = Math.ceil(Math.sqrt(videos.length));
    const rows = Math.ceil(videos.length / columns);
    videos.forEach((video, index) => {
      const cellWidth = 960 / columns, cellHeight = 540 / rows;
      const scale = Math.min(cellWidth / video.videoWidth, cellHeight / video.videoHeight);
      const width = video.videoWidth * scale, height = video.videoHeight * scale;
      context.drawImage(video, (index % columns) * cellWidth + (cellWidth - width) / 2,
        Math.floor(index / columns) * cellHeight + (cellHeight - height) / 2, width, height);
    });
    for (const quality of [0.72, 0.58, 0.44, 0.32]) {
      const jpeg = canvas.toDataURL('image/jpeg', quality).split(',', 2)[1];
      if (jpeg && jpeg.length <= 115 * 1024) return { type: 'video-frame', sessionId, jpeg };
    }
    return null;
  }
  function publish() {
    queued = false;
    browser.runtime.sendMessage({ type: 'teams-call-state', state: snapshot() }).catch(() => {});
  }
  function schedule() {
    if (!queued) { queued = true; setTimeout(publish, 50); }
  }
  browser.runtime.onMessage.addListener(message => {
    if (message?.type === 'teams-call-inspect') return Promise.resolve(snapshot());
    if (message?.type === 'teams-call-video-frame') return Promise.resolve(videoFrame(message.sessionId));
    if (message?.type !== 'teams-call-action') return undefined;
    try {
      const result = tracker.execute(document, location.href, message.command);
      schedule();
      return Promise.resolve(result);
    } catch (error) {
      schedule();
      return Promise.resolve({ ok: false, error: error.message });
    }
  });
  const observer = new MutationObserver(schedule);
  observer.observe(document.documentElement, { childList: true, subtree: true, attributes: true, characterData: true,
    attributeFilter: ['aria-label', 'aria-hidden', 'aria-disabled', 'aria-pressed', 'title', 'disabled', 'hidden', 'data-tid', 'data-chat-id', 'data-conversation-id'] });
  addEventListener('hashchange', schedule);
  addEventListener('popstate', schedule);
  setInterval(publish, 1000);
  publish();
})();
