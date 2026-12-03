"use strict";

(() => {
  const video = document.querySelector("#live-video");
  const status = document.querySelector("#live-status");
  const sessionPath = location.pathname + "/session";
  const headers = {"X-Home-Notify-Playback": "1"};
  const startupMilliseconds = 18000;
  const sessionTimeout = startupMilliseconds + Number(status.dataset.sessionTimeoutExtra ?? 0);
  const stallMilliseconds = 10000;
  const recoveryPlaybackMilliseconds = 12000;
  const recoveryFrameGapMilliseconds = 2000;
  const heartbeatMilliseconds = 8000;
  const reconnectMilliseconds = 2500;
  let attempt = null;
  let pendingRetry = null;
  let retryTimer = null;
  let resumePaused = false;

  function request(path, method, extra = {}) {
    const timeout = path === sessionPath && method === "POST" ? sessionTimeout : startupMilliseconds;
    return fetch(path, {
      method, cache: "no-store", redirect: "error",
      signal: AbortSignal.timeout(timeout), ...extra,
      headers: {...headers, ...extra.headers},
    });
  }

  function show(state) {
    status.textContent = state ? status.dataset[state] : "";
    video.hidden = Boolean(state && state !== "starting");
  }

  function close(current) {
    clearInterval(current.timer);
    if (current.frameRequest !== null) video.cancelVideoFrameCallback(current.frameRequest);
    current.peer?.close();
    if (current.id) {
      request(sessionPath + "/" + current.id, "DELETE", {keepalive: true}).catch(() => {});
    }
    if (attempt === current) {
      attempt = null;
      video.srcObject = null;
    }
  }

  function isPaused(current) {
    return video.paused && (current.keepPaused || current.hasPlayed || current.hasFrame);
  }

  function pauseBeforeFirstFrame(current) {
    if (current.hasFrame || !current.hasPlayed || current.keepPaused) return;
    current.keepPaused = true;
    video.autoplay = false;
    show(null);
  }

  function fail(current, state) {
    if (attempt !== current) return;
    const paused = isPaused(current);
    close(current);
    if (state === "unavailable" && current.retry && !document.hidden) {
      show("starting");
      pendingRetry = {paused, retry: false};
      retryTimer = setTimeout(retryWhenOnline, reconnectMilliseconds);
    } else {
      show(state);
    }
  }

  function retryWhenOnline() {
    clearTimeout(retryTimer);
    retryTimer = null;
    if (!pendingRetry || !navigator.onLine || document.hidden) return;
    const {paused, retry} = pendingRetry;
    pendingRetry = null;
    connect(retry, paused);
  }

  function responseState(response) {
    if (response.status === 410) return "expired";
    if (response.status === 409) return "busy";
    return "unavailable";
  }

  async function gather(peer) {
    if (peer.iceGatheringState === "complete") return;
    await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => ended(false), startupMilliseconds);
      function ended(complete) {
        clearTimeout(timeout);
        peer.removeEventListener("icegatheringstatechange", check);
        complete ? resolve() : reject(new Error("ICE discovery timed out"));
      }
      function check() {
        if (peer.iceGatheringState === "complete") ended(true);
      }
      peer.addEventListener("icegatheringstatechange", check);
      check();
    });
  }

  async function connect(retry = true, paused = false) {
    if (attempt || pendingRetry || document.hidden) return;
    const current = {
      retry, keepPaused: paused, hasFrame: false, hasPlayed: false,
      id: null, peer: null, timer: null, frameRequest: null,
    };
    attempt = current;
    video.autoplay = !paused;
    show("starting");
    try {
      const response = await request(sessionPath, "POST");
      if (!response.ok) return fail(current, responseState(response));
      const session = await response.json();
      current.id = session.id;
      if (attempt !== current) return close(current);
      const renewAt = Number.isFinite(session.renewAfterSeconds)
        ? performance.now() + session.renewAfterSeconds * 1000
        : Infinity;
      const peer = new RTCPeerConnection({iceServers: session.iceServers, iceTransportPolicy: "relay"});
      current.peer = peer;
      const stream = new MediaStream();
      video.srcObject = stream;
      peer.addTransceiver("video", {direction: "recvonly"});
      peer.addTransceiver("audio", {direction: "recvonly"});
      peer.addEventListener("track", ({track}) => {
        if (attempt !== current) return;
        stream.addTrack(track);
        if (current.keepPaused) return;
        video.play().catch((error) => {
          if (attempt === current && error?.name === "NotAllowedError" && video.paused) {
            current.keepPaused = true;
            video.autoplay = false;
            show(null);
          }
        });
      });
      await peer.setLocalDescription(await peer.createOffer());
      await gather(peer);
      if (attempt !== current) return close(current);
      const path = sessionPath + "/" + current.id;
      const answer = await request(path + "/offer", "POST", {
        body: peer.localDescription.sdp,
        headers: {"Content-Type": "application/sdp"},
      });
      if (!answer.ok) return fail(current, responseState(answer));
      await peer.setRemoteDescription({type: "answer", sdp: await answer.text()});
      if (attempt !== current) return close(current);

      let started = performance.now();
      let lastFrame = null;
      let recoverySince = null;
      let frames = 0;
      let leaseAt = started;
      let checkingLease = false;
      function updateWatchdog(now) {
        if (video.paused) {
          pauseBeforeFirstFrame(current);
          return;
        }
        current.hasPlayed = true;
        if (current.keepPaused) {
          current.keepPaused = false;
          started = now;
          lastFrame = null;
          recoverySince = null;
        }
      }
      function receivedFrame(now) {
        updateWatchdog(now);
        if (!current.hasFrame && attempt === current) {
          current.hasFrame = true;
          show(null);
        }
        if (!current.retry && !video.paused) {
          if (recoverySince === null || now - lastFrame > recoveryFrameGapMilliseconds) {
            recoverySince = now;
          } else if (now - recoverySince >= recoveryPlaybackMilliseconds) {
            current.retry = true;
          }
        }
        lastFrame = now;
      }
      if (current.keepPaused) show(null);
      const canObserveFrames = typeof video.requestVideoFrameCallback === "function";
      if (canObserveFrames) {
        function onFrame(now) {
          if (attempt !== current) return;
          receivedFrame(now);
          current.frameRequest = video.requestVideoFrameCallback(onFrame);
        }
        current.frameRequest = video.requestVideoFrameCallback(onFrame);
      }
      current.timer = setInterval(async () => {
        if (attempt !== current) return;
        const now = performance.now();
        updateWatchdog(now);
        if (now >= renewAt) {
          const paused = isPaused(current);
          close(current);
          if (navigator.onLine) connect(true, paused);
          else {
            show("starting");
            pendingRetry = {paused, retry: true};
          }
          return;
        }
        if (video.paused) {
          recoverySince = null;
          if (lastFrame !== null && peer.connectionState === "connected") lastFrame = now;
        }
        if (!canObserveFrames) {
          const quality = video.getVideoPlaybackQuality?.();
          const rendered = quality ? quality.totalVideoFrames - quality.droppedVideoFrames : 0;
          if (rendered > frames) receivedFrame(now);
          frames = rendered;
        }
        const stalled = lastFrame === null
          ? now - started > startupMilliseconds
          : now - lastFrame > stallMilliseconds;
        if (["failed", "closed"].includes(peer.connectionState) || (!current.keepPaused && stalled)) {
          return fail(current, "unavailable");
        }
        if (now - leaseAt < heartbeatMilliseconds || checkingLease) return;
        checkingLease = true;
        try {
          const lease = await request(path + "/heartbeat", "POST");
          if (!lease.ok) return fail(current, responseState(lease));
          leaseAt = performance.now();
        } catch {
          fail(current, "unavailable");
        } finally {
          checkingLease = false;
        }
      }, 500);
    } catch {
      fail(current, "unavailable");
    }
  }

  function suspend() {
    resumePaused = attempt ? isPaused(attempt) : pendingRetry?.paused ?? resumePaused;
    clearTimeout(retryTimer);
    pendingRetry = null;
    if (attempt) close(attempt);
    show("starting");
  }

  addEventListener("pagehide", suspend);
  addEventListener("pageshow", () => connect(true, resumePaused));
  addEventListener("online", retryWhenOnline);
  video.addEventListener("play", () => {
    if (attempt?.peer) attempt.hasPlayed = true;
  });
  video.addEventListener("pause", () => {
    if (attempt?.peer && video.paused) pauseBeforeFirstFrame(attempt);
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) suspend();
    else connect(true, resumePaused);
  });
  connect();
})();
