"use strict";

const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {resolve} = require("node:path");
const test = require("node:test");
const {runInNewContext} = require("node:vm");

const source = readFileSync(resolve(__dirname, "../../../app/bot/hikvision_webrtc.js"), "utf8");
const settled = () => new Promise(setImmediate);

async function openPlayer({
  autoplay = true, frameCallbacks = true, renewal = null, createStatuses = [],
  nativeEvents = false, offerDelay = 0, hasTrack = true, holdHeartbeat = false, sessionTimeoutExtra,
} = {}) {
  const scheduled = new Map();
  const requests = {created: 0, deleted: [], heartbeats: [], timeouts: []};
  const events = new Map();
  const videoEvents = new EventTarget();
  const status = {dataset: {starting: "starting", unavailable: "unavailable", sessionTimeoutExtra}};
  const navigator = {onLine: true};
  let now = 0;
  let nextId = 0;
  let frameRequest = null;
  let totalFrames = 0;
  let failHeartbeat = null;

  const video = {
    controls: true,
    paused: true,
    playbackAllowed: autoplay,
    set srcObject(_stream) {
      this.paused = true;
      totalFrames = 0;
    },
    async play() {
      if (!this.playbackAllowed) {
        throw Object.assign(new Error("Playback needs user interaction"), {name: "NotAllowedError"});
      }
      if (this.paused) {
        this.paused = false;
        queueVideoEvent("play");
      }
    },
    getVideoPlaybackQuality() {
      return {totalVideoFrames: totalFrames, droppedVideoFrames: 0};
    },
    addEventListener: (...args) => videoEvents.addEventListener(...args),
    pause() {
      if (this.paused) return;
      this.paused = true;
      queueVideoEvent("pause");
    },
  };
  if (frameCallbacks) {
    video.requestVideoFrameCallback = (callback) => {
      frameRequest = callback;
      return ++nextId;
    };
    video.cancelVideoFrameCallback = () => { frameRequest = null; };
  }

  class Peer {
    iceGatheringState = "complete";
    connectionState = "connected";
    localDescription = {sdp: "fixture-offer"};

    addTransceiver() {}
    addEventListener(type, callback) {
      assert.equal(type, "track");
      this.onTrack = callback;
    }
    async createOffer() {}
    async setLocalDescription() {}
    async setRemoteDescription() {
      if (hasTrack) this.onTrack({track: {kind: "video"}});
    }
    close() { this.connectionState = "closed"; }
  }

  function schedule(callback, delay, interval = 0) {
    const id = ++nextId;
    scheduled.set(id, {callback, due: now + delay, interval});
    return id;
  }

  function queueVideoEvent(type) {
    if (nativeEvents) schedule(() => videoEvents.dispatchEvent(new Event(type)), 0);
  }

  async function advance(milliseconds) {
    const end = now + milliseconds;
    for (;;) {
      const next = [...scheduled].sort((a, b) => a[1].due - b[1].due)[0];
      if (!next || next[1].due > end) break;
      const [id, timer] = next;
      now = timer.due;
      if (timer.interval) timer.due += timer.interval;
      else scheduled.delete(id);
      timer.callback();
      await settled();
    }
    now = end;
  }

  const document = {
    hidden: false,
    querySelector: (selector) => selector === "#live-video" ? video : status,
    addEventListener: (type, callback) => events.set(type, callback),
  };
  runInNewContext(source, {
    document, navigator,
    location: {pathname: "/live/fixture"},
    performance: {now: () => now},
    AbortSignal: {timeout: (delay) => ({delay})},
    addEventListener: (type, callback) => events.set(type, callback),
    RTCPeerConnection: Peer,
    MediaStream: class { addTrack() {} },
    setTimeout: schedule,
    setInterval: (callback, delay) => schedule(callback, delay, delay),
    clearTimeout: (id) => scheduled.delete(id),
    clearInterval: (id) => scheduled.delete(id),
    fetch: async (path, {method, signal}) => {
      requests.timeouts.push(signal.delay);
      const parts = path.split("/");
      if (path.endsWith("/session") && method === "POST") {
        assert.ok(navigator.onLine);
        const responseStatus = createStatuses[requests.created] ?? 200;
        const id = String(++requests.created);
        return {
          ok: responseStatus === 200, status: responseStatus,
          json: async () => ({id, iceServers: [], renewAfterSeconds: renewal}),
        };
      }
      if (method === "DELETE") requests.deleted.push(parts.at(-1));
      if (path.endsWith("/heartbeat")) {
        requests.heartbeats.push(parts.at(-2));
        if (holdHeartbeat && requests.heartbeats.length === 1) {
          return new Promise((resolve) => {
            failHeartbeat = () => resolve({ok: false, status: 503});
          });
        }
      }
      if (offerDelay && path.endsWith("/offer")) {
        await new Promise((resolve) => schedule(resolve, offerDelay));
      }
      return {ok: true, text: async () => "fixture-answer"};
    },
  });
  await settled();
  return {
    advance, document, events, navigator, requests, status, video,
    failHeartbeat() {
      assert.ok(failHeartbeat);
      failHeartbeat();
    },
    presentFrame() {
      assert.equal(video.paused, false);
      totalFrames++;
      const callback = frameRequest;
      frameRequest = null;
      callback?.(now);
    },
  };
}

test("named camera grants additional time only to opening the session", async () => {
  const selected = await openPlayer({sessionTimeoutExtra: "10000"});
  assert.deepEqual(selected.requests.timeouts.slice(0, 2), [28000, 18000]);
  const event = await openPlayer();
  assert.deepEqual(event.requests.timeouts.slice(0, 2), [18000, 18000]);
});

for (const frameCallbacks of [true, false]) {
  const mode = frameCallbacks ? "frame callbacks" : "playback quality fallback";
  test(`two attempts with a single frame end as unavailable (${mode})`, async () => {
    const player = await openPlayer({frameCallbacks});
    player.presentFrame();
    await player.advance(13_500);
    assert.equal(player.requests.created, 2);
    player.presentFrame();
    await player.advance(30_000);

    assert.equal(player.requests.created, 2);
    assert.deepEqual(player.requests.deleted, ["1", "2"]);
    assert.equal(player.status.textContent, "unavailable");
  });
}

test("sustained playback restores one recovery attempt", async () => {
  const player = await openPlayer();
  await player.advance(21_000);
  assert.equal(player.requests.created, 2);
  player.presentFrame();
  for (let index = 0; index < 13; index++) {
    await player.advance(1_000);
    player.presentFrame();
  }
  await player.advance(13_000);
  assert.equal(player.requests.created, 3);
  await player.advance(30_000);
  assert.equal(player.requests.created, 3);
  assert.deepEqual(player.requests.deleted, ["1", "2", "3"]);
});

for (const firstFrameDelay of [0, 16_000]) {
  test(`blocked autoplay holds the lease and the user can play (frame delay ${firstFrameDelay} ms)`, async () => {
    const player = await openPlayer({autoplay: false});
    await player.advance(45_000);
    assert.equal(player.requests.created, 1);
    assert.deepEqual(player.requests.deleted, []);
    assert.deepEqual(player.requests.heartbeats, Array(5).fill("1"));
    assert.equal(player.video.hidden, false);
    assert.equal(player.video.controls, true);
    assert.equal(player.status.textContent, "");

    player.video.playbackAllowed = true;
    await player.video.play();
    await player.advance(firstFrameDelay);
    assert.deepEqual(player.requests.deleted, []);
    player.presentFrame();
    await player.advance(13_000);
    assert.equal(player.requests.created, 2);
    assert.deepEqual(player.requests.deleted, ["1"]);
  });
}

for (const nativeEvents of [false, true]) {
  const mode = nativeEvents ? "native events before the remote description" : "synchronous video state";
  test(`early manual pause holds the same session until Play (${mode})`, async () => {
    const player = await openPlayer({autoplay: false, nativeEvents, offerDelay: nativeEvents ? 6_000 : 0});
    assert.equal(player.video.paused, true);
    player.video.playbackAllowed = true;
    await player.video.play();
    await player.advance(4_500);
    player.video.pause();
    await player.advance(22_000);

    assert.equal(player.requests.created, 1);
    assert.deepEqual(player.requests.deleted, []);
    assert.deepEqual(player.requests.heartbeats, Array(nativeEvents ? 2 : 3).fill("1"));
    assert.equal(player.video.paused, true);
    assert.equal(player.video.hidden, false);
    assert.equal(player.status.textContent, "");

    await player.video.play();
    await player.advance(16_000);
    player.presentFrame();
    await player.advance(500);
    assert.equal(player.requests.created, 1);
    assert.deepEqual(player.requests.deleted, []);
    assert.equal(player.requests.heartbeats.at(-1), "1");
    assert.equal(player.status.textContent, "");
  });
}

test("manual Play without a first frame still retries once", async () => {
  const player = await openPlayer({autoplay: false, nativeEvents: true});
  player.video.playbackAllowed = true;
  await player.video.play();
  await player.advance(45_000);

  assert.equal(player.requests.created, 2);
  assert.deepEqual(player.requests.deleted, ["1", "2"]);
  assert.equal(player.status.textContent, "unavailable");
});

for (const paused of [false, true]) {
  const action = paused ? "Pause" : "Play";
  test(`reconnecting preserves ${action} while the native event is queued`, async () => {
    const player = await openPlayer({
      autoplay: paused, nativeEvents: true, holdHeartbeat: true,
    });
    await player.advance(8_000);
    assert.deepEqual(player.requests.heartbeats, ["1"]);
    if (paused) {
      player.video.pause();
    } else {
      player.video.playbackAllowed = true;
      await player.video.play();
    }
    player.failHeartbeat();
    await settled();
    await player.advance(2_500);

    assert.equal(player.requests.created, 2);
    assert.deepEqual(player.requests.deleted, ["1"]);
    assert.equal(player.video.autoplay, !paused);
    assert.equal(player.video.paused, paused);
  });
}

test("the initial paused state without a track still retries once", async () => {
  const player = await openPlayer({hasTrack: false, nativeEvents: true});
  assert.equal(player.video.paused, true);
  await player.advance(45_000);

  assert.equal(player.requests.created, 2);
  assert.deepEqual(player.requests.deleted, ["1", "2"]);
  assert.equal(player.status.textContent, "unavailable");
});

test("manual pause survives backgrounding and an offline renewal with a retry", async () => {
  const player = await openPlayer({renewal: 30, createStatuses: [200, 200, 503, 200]});
  player.presentFrame();
  player.video.paused = true;
  player.document.hidden = true;
  player.events.get("visibilitychange")();
  player.events.get("pagehide")();
  player.document.hidden = false;
  player.events.get("pageshow")();
  player.events.get("visibilitychange")();
  await settled();
  assert.equal(player.requests.created, 2);
  assert.equal(player.video.autoplay, false);
  assert.equal(player.video.paused, true);

  player.navigator.onLine = false;
  await player.advance(30_000);
  assert.equal(player.requests.created, 2);
  assert.deepEqual(player.requests.deleted, ["1", "2"]);
  player.navigator.onLine = true;
  player.events.get("online")();
  await settled();
  await player.advance(2_500);
  assert.equal(player.requests.created, 4);
  assert.equal(player.video.autoplay, false);
  assert.equal(player.video.paused, true);
});
