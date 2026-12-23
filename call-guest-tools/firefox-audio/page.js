// Page world: when the call console says "off", strip the call app's echo cancellation, noise
// suppression and auto gain from microphone requests, and switch already-open tracks too.
(() => {
  const media = navigator.mediaDevices;
  if (!media || !media.getUserMedia || media.__callVmAudioWrapped) return;
  const original = media.getUserMedia.bind(media);
  const tracks = new Set();
  const processingOff = () => document.documentElement.getAttribute("data-call-guest-audio-processing") === "off";
  const OFF = { echoCancellation: false, noiseSuppression: false, autoGainControl: false };
  const rewrite = (constraints) => {
    if (!processingOff() || !constraints || !constraints.audio) return constraints;
    const audio = constraints.audio === true ? {} : { ...constraints.audio };
    for (const key of Object.keys(OFF)) delete audio[key];
    if (audio.advanced) audio.advanced = audio.advanced.map((set) => {
      const copy = { ...set };
      for (const key of Object.keys(OFF)) delete copy[key];
      return copy;
    });
    return { ...constraints, audio: { ...audio, ...OFF } };
  };
  media.getUserMedia = async (constraints) => {
    const stream = await original(rewrite(constraints));
    for (const track of stream.getAudioTracks()) {
      tracks.add(track);
      track.addEventListener("ended", () => tracks.delete(track));
    }
    return stream;
  };
  media.__callVmAudioWrapped = true;
  document.addEventListener("call-guest-audio-processing", () => {
    const off = processingOff();
    for (const track of tracks) {
      if (track.readyState !== "live") { tracks.delete(track); continue; }
      // Back on = let the browser defaults apply again (what call apps normally get).
      track.applyConstraints(off ? OFF : { echoCancellation: true, noiseSuppression: true, autoGainControl: true }).catch(() => {});
    }
  });
})();
