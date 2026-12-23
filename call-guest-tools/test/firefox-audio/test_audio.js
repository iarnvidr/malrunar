const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const code = `${process.env.MALRUNAR_CALL_GUEST_TOOLS_CODE || `${__dirname}/../..`}/firefox-audio`;
const source = name => fs.readFileSync(`${code}/${name}`, 'utf8');

test('background reads the setting and falls back to app processing on errors', async () => {
  let listener, response = {ok:true,json:async()=>({effective:'off'})};
  const calls = [];
  vm.runInNewContext(source('background.js'), {
    browser:{runtime:{onMessage:{addListener(fn){listener=fn}}}}, AbortSignal,
    fetch:async url=>{calls.push(url);if(response instanceof Error)throw response;return response},
  });
  assert.equal(listener({type:'unrelated'}), undefined);
  assert.equal((await listener({type:'call-guest-audio-processing'})).effective, 'off');
  response = {ok:false};
  assert.equal((await listener({type:'call-guest-audio-processing'})).effective, 'app');
  response = new Error('offline');
  assert.equal((await listener({type:'call-guest-audio-processing'})).effective, 'app');
  assert.ok(calls.every(url=>url==='http://127.0.0.1:8091/api/audio-processing'));
});

test('bridge uses extension messaging, waits for the document and propagates changes', async () => {
  let poll, mode='off', events=0;
  const root={setAttribute(name,value){this[name]=value}},document={documentElement:null,dispatchEvent(){events++},addEventListener(){}};
  vm.runInNewContext(source('bridge.js'), {
    document, CustomEvent:class{}, setInterval(fn){poll=fn},
    browser:{runtime:{sendMessage:async message=>{assert.equal(message.type,'call-guest-audio-processing');return {effective:mode}}}},
  });
  await Promise.resolve();await Promise.resolve();
  document.documentElement=root;await poll();
  assert.equal(root['data-call-guest-audio-processing'],'off');assert.equal(events,1);
  await poll();assert.equal(events,1);
  mode='app';await poll();assert.equal(root['data-call-guest-audio-processing'],'app');assert.equal(events,2);
});

test('processing override rewrites new requests and switches existing microphone tracks', async () => {
  let mode='off', listener, requested;
  const changes=[],track={readyState:'live',addEventListener(){},applyConstraints(c){changes.push(c);return Promise.resolve()}};
  const media={getUserMedia:async constraints=>{requested=constraints;return {getAudioTracks:()=>[track]}}};
  vm.runInNewContext(source('page.js'), {
    navigator:{mediaDevices:media},
    document:{documentElement:{getAttribute:()=>mode},addEventListener(name,fn){listener=fn}},
  });
  await media.getUserMedia({video:true,audio:{deviceId:'mic',echoCancellation:true,advanced:[{noiseSuppression:true,channelCount:1}]}});
  assert.equal(requested.audio.echoCancellation,false);assert.equal(requested.audio.noiseSuppression,false);
  assert.equal(requested.audio.autoGainControl,false);assert.equal(requested.audio.deviceId,'mic');
  assert.equal(requested.audio.advanced[0].noiseSuppression,undefined);
  assert.equal(requested.audio.advanced[0].channelCount,1);
  mode='app';listener();assert.equal(changes.at(-1).echoCancellation,true);
  const normal={audio:{echoCancellation:true}};await media.getUserMedia(normal);assert.equal(requested,normal);
  mode='off';listener();assert.equal(changes.at(-1).echoCancellation,false);
});
