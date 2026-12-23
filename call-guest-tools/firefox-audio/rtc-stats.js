// Read-only WebRTC measurements. Never reports URLs, ICE addresses or media.
(() => {
  if (typeof window.RTCPeerConnection !== 'function') return;
  const peers = new Set(), previous = new WeakMap();
  const page = crypto.randomUUID();
  const Native = window.RTCPeerConnection;
  window.RTCPeerConnection = new Proxy(Native, {
    construct(target, args, newTarget) {
      const peer = Reflect.construct(target, args, newTarget);
      if (peers.size >= 64) peers.delete(peers.values().next().value);
      peers.add(peer);
      return peer;
    },
  });
  let busy = false, reported = false;
  const milliseconds = value => Number.isFinite(value) && value >= 0 && value <= 10 ? value * 1000 : null;
  async function sample() {
    if (busy || (!peers.size && !reported)) return;
    busy = true;
    const report = {page, connections: 0, rtt_ms: null, audio_buffer_ms: null, video_buffer_ms: null, video_encode_ms: null};
    const add = (field, seconds) => {
      const ms = milliseconds(seconds);
      if (ms !== null) report[field] = Math.max(report[field] ?? 0, ms);
    };
    try {
      await Promise.all([...peers].map(async peer => {
        if (peer.connectionState === 'closed') { peers.delete(peer); return; }
        if (peer.connectionState !== 'connected' && !['connected', 'completed'].includes(peer.iceConnectionState)) return;
        report.connections++;
        try {
          const stats = await peer.getStats(), old = previous.get(peer) || new Map(), next = new Map();
          const selected = new Set();
          stats.forEach(s => { if (s.type === 'transport' && s.selectedCandidatePairId) selected.add(s.selectedCandidatePairId); });
          stats.forEach(s => {
            if (s.type === 'candidate-pair' && (selected.has(s.id) || (!selected.size && s.nominated && s.state === 'succeeded'))) add('rtt_ms', s.currentRoundTripTime);
            const before = old.get(s.id), kind = s.kind || s.mediaType;
            if (before && s.type === 'inbound-rtp' && ['audio', 'video'].includes(kind)) {
              const count = s.jitterBufferEmittedCount - before.jitterBufferEmittedCount;
              if (count > 0) add(`${kind}_buffer_ms`, (s.jitterBufferDelay - before.jitterBufferDelay) / count);
            }
            if (before && s.type === 'outbound-rtp' && kind === 'video') {
              const frames = s.framesEncoded - before.framesEncoded;
              if (frames > 0) add('video_encode_ms', (s.totalEncodeTime - before.totalEncodeTime) / frames);
            }
            next.set(s.id, {jitterBufferDelay: s.jitterBufferDelay, jitterBufferEmittedCount: s.jitterBufferEmittedCount,
              framesEncoded: s.framesEncoded, totalEncodeTime: s.totalEncodeTime});
          });
          previous.set(peer, next);
        } catch (_) {} // A site's call must continue if stats are unavailable.
      }));
      document.dispatchEvent(new CustomEvent('call-guest-rtc-stats', {detail: JSON.stringify(report)}));
      reported = peers.size > 0;
    } finally { busy = false; }
  }
  setInterval(sample, 5000);
})();
