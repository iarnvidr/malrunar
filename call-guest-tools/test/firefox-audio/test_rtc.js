const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const code = `${process.env.MALRUNAR_CALL_GUEST_TOOLS_CODE || `${__dirname}/../..`}/firefox-audio`;

test('RTC sampling uses selected pair RTT and interval deltas, keeps constructor semantics and expires closed peers', async () => {
  let poll, report, delay = 2, emitted = 100, encode = 1, frames = 50;
  class Peer {
    static marker = 'native';
    constructor() { this.connectionState = 'connected'; }
    async getStats() {
      return new Map([
        ['transport', {type:'transport', selectedCandidatePairId:'chosen'}],
        ['chosen', {id:'chosen', type:'candidate-pair', currentRoundTripTime:0.034}],
        ['other', {id:'other', type:'candidate-pair', currentRoundTripTime:9}],
        ['audio', {id:'audio',type:'inbound-rtp',kind:'audio',jitterBufferDelay:delay,jitterBufferEmittedCount:emitted}],
        ['video', {id:'video',type:'outbound-rtp',kind:'video',totalEncodeTime:encode,framesEncoded:frames}],
      ]);
    }
  }
  const window = {RTCPeerConnection:Peer};
  vm.runInNewContext(fs.readFileSync(`${code}/rtc-stats.js`, 'utf8'), {
    window, crypto:{randomUUID:()=> 'test-page-identifier'},
    document:{dispatchEvent:e=>{report=JSON.parse(e.detail)}},
    CustomEvent:class{constructor(type, options){this.detail=options.detail}},
    setInterval:fn=>{poll=fn},
  });
  assert.equal(window.RTCPeerConnection.marker, 'native');
  const peer = new window.RTCPeerConnection();
  assert.ok(peer instanceof Peer);assert.ok(peer instanceof window.RTCPeerConnection);
  await poll();assert.equal(report.rtt_ms,34);assert.equal(report.audio_buffer_ms,null);
  delay+=0.6;emitted+=20;encode+=0.1;frames+=10;
  await poll();assert.ok(Math.abs(report.audio_buffer_ms-30)<0.00001);
  assert.ok(Math.abs(report.video_encode_ms-10)<0.00001);
  delay=0;emitted=0;encode=0;frames=0;
  await poll();assert.equal(report.audio_buffer_ms,null);assert.equal(report.video_encode_ms,null);
  peer.connectionState='closed';await poll();assert.equal(report.connections,0);assert.equal(report.rtt_ms,null);
});

test('extension strips page URLs and ICE addresses before forwarding measurements', async () => {
  let listener, sent;
  vm.runInNewContext(fs.readFileSync(`${code}/background.js`, 'utf8'), {
    browser:{runtime:{onMessage:{addListener:fn=>{listener=fn}}}}, AbortSignal,
    fetch:async (url,options)=>{sent={url,body:JSON.parse(options.body)};return {ok:true}},
  });
  await listener({type:'call-guest-rtc-stats',report:{page:'test-page-id',connections:1,rtt_ms:25,audio_buffer_ms:Infinity,
    url:'https://private.example/meeting',address:'1.2.3.4'}});
  assert.equal(sent.url,'http://127.0.0.1:8091/api/call-stats');
  assert.equal(sent.body.rtt_ms,25);assert.equal(sent.body.audio_buffer_ms,null);
  assert.equal(sent.body.url,undefined);assert.equal(sent.body.address,undefined);
});
