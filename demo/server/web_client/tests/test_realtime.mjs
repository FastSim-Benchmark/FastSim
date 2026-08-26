import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  MEDIA_SIGNAL_SCHEMA,
  REALTIME_CHANNELS,
  REALTIME_SCHEMA,
  REALTIME_SUBPROTOCOL,
  RealtimeMediaClient,
  RealtimeSessionClient,
  RealtimeStreamStore,
  applyJsonPatch,
  buildWebSocketUrl,
  chooseTransportPlan,
  normalizeTransportCapabilities,
  reconnectDelayMs,
} from "../static/realtime.mjs";

function capabilities({
  requestedMode = "auto",
  activeTransport = "webrtc",
  signaling = MEDIA_SIGNAL_SCHEMA,
  snapshotJpeg = true,
  fallbackReason = null,
  channels = REALTIME_CHANNELS,
} = {}) {
  return {
    reads: { camera_jpeg: snapshotJpeg, camera_png: true },
    features: {
      realtime: {
        enabled: true,
        protocol: REALTIME_SCHEMA,
        ticket_endpoint: "/api/v1/realtime/tickets",
        websocket_endpoint: "/api/v1/realtime",
        channels,
        heartbeat_interval_s: 15,
      },
      media: {
        requested_mode: requestedMode,
        selected_transport: activeTransport,
        active_transport: activeTransport,
        signaling,
        provider: activeTransport === "webrtc" ? "aiortc" : "unavailable",
        encoder: activeTransport === "webrtc" ? "libx264" : "unavailable",
        acceleration: "software",
        codecs: ["video/H264", "video/VP8"],
        max_cameras_per_session: 8,
        fallback_reason: fallbackReason,
        snapshot: { jpeg: snapshotJpeg, png: true },
      },
    },
  };
}

test("transport discovery keeps WSS state in explicit snapshot mode", () => {
  const discovery = normalizeTransportCapabilities(capabilities({
    requestedMode: "snapshot",
    activeTransport: "snapshot",
    signaling: "",
  }));
  const plan = chooseTransportPlan(discovery);
  assert.equal(plan.realtime, true);
  assert.equal(plan.media, "snapshot");
  assert.equal(plan.fatal, false);
  assert.equal(plan.warning, null);
});

test("transport matrix makes explicit WebRTC fail visibly and auto fallback actionable", () => {
  const fallbackReason = {
    code: "webrtc_extra_missing",
    message: "Install the optional WebRTC media provider.",
  };
  const explicit = chooseTransportPlan(normalizeTransportCapabilities(capabilities({
    requestedMode: "webrtc",
    activeTransport: "unavailable",
    signaling: "",
    fallbackReason,
  })));
  assert.equal(explicit.fatal, true);
  assert.equal(explicit.media, "unavailable");
  assert.equal(explicit.reason.code, "webrtc_extra_missing");
  assert.equal(explicit.installHint, "python -m pip install 'fastsim-plugin-server[webrtc]'");

  const automatic = chooseTransportPlan(normalizeTransportCapabilities(capabilities({
    requestedMode: "auto",
    activeTransport: "snapshot",
    signaling: "",
    fallbackReason,
  })));
  assert.equal(automatic.realtime, true);
  assert.equal(automatic.media, "snapshot");
  assert.equal(automatic.fatal, false);
  assert.equal(automatic.warning.code, "webrtc_extra_missing");
  assert.equal(automatic.installHint, explicit.installHint);
});

test("continuous snapshot fallback requires JPEG and complete realtime channels", () => {
  const withoutJpeg = chooseTransportPlan(normalizeTransportCapabilities(capabilities({
    requestedMode: "auto",
    activeTransport: "unavailable",
    signaling: "",
    snapshotJpeg: false,
  })));
  assert.equal(withoutJpeg.realtime, true);
  assert.equal(withoutJpeg.media, "unavailable");
  assert.equal(withoutJpeg.fatal, false);

  const incomplete = chooseTransportPlan(normalizeTransportCapabilities(capabilities({
    channels: REALTIME_CHANNELS.filter((channel) => channel !== "log"),
  })));
  assert.equal(incomplete.realtime, false);
});

test("WebSocket URL and reconnect policy are bounded and secret-free", () => {
  assert.equal(
    buildWebSocketUrl("https://sim.example.test/base", "/api/v1/realtime"),
    "wss://sim.example.test/api/v1/realtime",
  );
  assert.equal(reconnectDelayMs(0, () => 0.5), 250);
  assert.equal(reconnectDelayMs(5, () => 0.5), 10_000);
  assert.equal(reconnectDelayMs(99, () => 1), 12_000);
  assert.throws(() => buildWebSocketUrl("https://sim.example.test", "//attacker.test/ws"), /canonical/);
});

test("RFC 6902 application is immutable, complete, and prototype-safe", () => {
  const source = { items: [{ id: 1 }, { id: 2 }], state: { fps: 30 }, copy: null };
  const result = applyJsonPatch(source, [
    { op: "test", path: "/state/fps", value: 30 },
    { op: "replace", path: "/state/fps", value: 60 },
    { op: "add", path: "/items/-", value: { id: 3 } },
    { op: "copy", from: "/items/0", path: "/copy" },
    { op: "move", from: "/items/1", path: "/items/0" },
    { op: "remove", path: "/items/2" },
  ]);
  assert.deepEqual(result, {
    items: [{ id: 2 }, { id: 1 }],
    state: { fps: 60 },
    copy: { id: 1 },
  });
  assert.equal(source.state.fps, 30);
  assert.throws(
    () => applyJsonPatch({}, [{ op: "add", path: "/__proto__/polluted", value: true }]),
    /unsafe/,
  );
});

test("stream store fences epochs, generations, revisions, and resume cursors", () => {
  const store = new RealtimeStreamStore();
  store.acceptSession("epoch-a");
  const snapshot = store.apply({
    schema: REALTIME_SCHEMA,
    type: "stream.snapshot",
    stream: "state",
    server_epoch: "epoch-a",
    sequence: 10,
    generation: 7,
    payload: { revision: 4, value: { state: { fps: 30 } } },
  }, 7);
  assert.equal(snapshot.status, "applied");

  const delta = store.apply({
    schema: REALTIME_SCHEMA,
    type: "stream.delta",
    stream: "state",
    server_epoch: "epoch-a",
    sequence: 11,
    generation: 7,
    payload: {
      base_revision: 4,
      revision: 5,
      patch: [{ op: "replace", path: "/state/fps", value: 59.8 }],
    },
  }, 7);
  assert.deepEqual(delta.value, { state: { fps: 59.8 } });
  assert.deepEqual(store.resume(), { server_epoch: "epoch-a", cursors: { state: 11 } });

  const stale = store.apply({
    type: "stream.snapshot",
    stream: "state",
    server_epoch: "epoch-a",
    sequence: 12,
    generation: 6,
    payload: { revision: 6, value: { state: { fps: 1 } } },
  }, 7);
  assert.equal(stale.status, "stale_generation");
  assert.equal(store.resume().cursors.state, 11);

  const mismatch = store.apply({
    type: "stream.delta",
    stream: "state",
    server_epoch: "epoch-a",
    sequence: 13,
    generation: 7,
    payload: { base_revision: 3, revision: 6, patch: [] },
  }, 7);
  assert.deepEqual(mismatch, { status: "resync", stream: "state", knownRevision: 5 });

  store.acceptSession("epoch-b");
  assert.deepEqual(store.resume(), { server_epoch: "epoch-b", cursors: {} });
});

class FakeSocket {
  constructor() {
    this.readyState = 0;
    this.listeners = new Map();
    this.sent = [];
    this.closeCalls = [];
  }

  addEventListener(type, callback) {
    const callbacks = this.listeners.get(type) ?? [];
    callbacks.push(callback);
    this.listeners.set(type, callbacks);
  }

  emit(type, event = {}) {
    for (const callback of this.listeners.get(type) ?? []) callback(event);
  }

  send(value) { this.sent.push(value); }

  close(code = 1000, reason = "") {
    if (this.readyState === 3) return;
    this.readyState = 3;
    this.closeCalls.push({ code, reason });
    this.emit("close", { code, reason });
  }
}

test("session mints a 201 ticket, authenticates in-frame, and acknowledges heartbeat", async () => {
  let socket;
  let socketUrl;
  let socketProtocol;
  let acceptedStatuses;
  const states = [];
  const ticket = "A".repeat(43);
  const restClient = {
    async request(endpoint, options, accepted) {
      assert.equal(endpoint, "/api/v1/realtime/tickets");
      assert.equal(options.method, "POST");
      acceptedStatuses = accepted;
      return {
        response: { status: 201 },
        body: {
          schema: "fastsim-realtime-ticket/1",
          ticket,
          expires_in_s: 30,
          websocket_endpoint: "/api/v1/realtime",
        },
      };
    },
  };
  const client = new RealtimeSessionClient({
    baseUrl: "https://sim.example.test",
    restClient,
    clientId: "web-client-12345678",
    webSocketFactory(url, protocol) {
      socketUrl = url;
      socketProtocol = protocol;
      socket = new FakeSocket();
      queueMicrotask(() => {
        socket.readyState = 1;
        socket.emit("open");
        const opened = JSON.parse(socket.sent[0]);
        socket.emit("message", { data: JSON.stringify({
          schema: REALTIME_SCHEMA,
          type: "session.accepted",
          request_id: opened.request_id,
          session_id: "session-1",
          server_epoch: "epoch-1",
          slot_generation: 7,
          limits: { subscriptions: 32, cameras: 8 },
          resume: { status: "accepted", reset_streams: [] },
        }) });
      });
      return socket;
    },
    onState: (state) => states.push(state.state),
  });

  const discovery = normalizeTransportCapabilities(capabilities()).realtime;
  const session = await client.start(discovery);
  assert.equal(session.slotGeneration, 7);
  assert.deepEqual(acceptedStatuses, [200, 201]);
  assert.equal(socketUrl, "wss://sim.example.test/api/v1/realtime");
  assert.equal(socketProtocol, REALTIME_SUBPROTOCOL);
  assert.doesNotMatch(socketUrl, new RegExp(ticket));
  assert.notEqual(socketProtocol, ticket);
  const opened = JSON.parse(socket.sent[0]);
  assert.equal(opened.type, "session.open");
  assert.equal(opened.ticket, ticket);
  assert.deepEqual(opened.resume, { server_epoch: null, cursors: {} });
  assert.ok(states.includes("active"));

  socket.emit("message", { data: JSON.stringify({
    schema: REALTIME_SCHEMA,
    type: "session.heartbeat",
    nonce: "heartbeat-nonce",
  }) });
  const acknowledgement = JSON.parse(socket.sent.at(-1));
  assert.equal(acknowledgement.type, "session.heartbeat_ack");
  assert.equal(acknowledgement.nonce, "heartbeat-nonce");
  client.stop();
});

class FakePeer {
  constructor(configuration) {
    this.configuration = configuration;
    this.listeners = new Map();
    this.remoteDescriptions = [];
    this.localDescription = null;
    this.iceCandidates = [];
    this.closed = false;
  }

  addEventListener(type, callback) {
    const callbacks = this.listeners.get(type) ?? [];
    callbacks.push(callback);
    this.listeners.set(type, callbacks);
  }

  emit(type, event = {}) {
    for (const callback of this.listeners.get(type) ?? []) callback(event);
  }

  async setRemoteDescription(description) { this.remoteDescriptions.push(description); }
  async createAnswer() { return { type: "answer", sdp: "v=0 answer" }; }
  async setLocalDescription(description) { this.localDescription = description; }
  async addIceCandidate(candidate) { this.iceCandidates.push(candidate); }
  close() { this.closed = true; }
}

test("media serializes camera reconfiguration and isolates tracks from a shared event stream", async () => {
  const signals = [];
  const peers = [];
  const tracks = [];
  const metadata = [];
  const originalMediaStream = globalThis.MediaStream;
  globalThis.MediaStream = class FakeMediaStream {
    constructor(streamTracks) { this.tracks = streamTracks; }
  };
  try {
    const media = new RealtimeMediaClient({
      sendSignal: (message) => { signals.push(message); return true; },
      peerConnectionFactory: (configuration) => {
        const peer = new FakePeer(configuration);
        peers.push(peer);
        return peer;
      },
      onTrack: (entityId, track, stream, descriptor) => tracks.push({ entityId, track, stream, descriptor }),
      onMetadata: (value) => metadata.push(value),
    });
    const overview = { entityId: "sensors.overview", maxFps: 30, maxWidth: 1280, maxHeight: 720 };
    const side = { entityId: "sensors.side", maxFps: 24, maxWidth: 1280, maxHeight: 720 };
    media.start(7, [overview], ["video/H264"]);
    const open = signals.at(-1);
    assert.equal(open.type, "media.open");
    assert.equal(open.expected_generation, 7);

    media.updateCameras(7, [overview, side]);
    assert.equal(signals.filter((message) => message.type === "media.configure").length, 0);
    await media.handleSignal({
      schema: MEDIA_SIGNAL_SCHEMA,
      type: "media.offer",
      request_id: "superseded-request",
      peer_id: "old-peer",
      revision: 1,
      sdp: "v=0 stale",
      tracks: [],
    });
    assert.equal(peers.length, 0);

    await media.handleSignal({
      schema: MEDIA_SIGNAL_SCHEMA,
      type: "media.offer",
      request_id: open.request_id,
      peer_id: "peer-1",
      revision: 1,
      sdp: "v=0 offer-1",
      ice_servers: [{ urls: ["stun:example.test"] }],
      tracks: [{
        entity_id: "sensors.overview",
        mid: "0",
        track_id: "track-overview",
        width: 1280,
        height: 720,
        max_fps: 30,
      }],
    });
    const answer = signals.find((message) => message.type === "media.answer");
    assert.equal(answer.peer_id, "peer-1");
    assert.equal(answer.revision, 1);
    const configure = signals.find((message) => message.type === "media.configure");
    assert.equal(configure.expected_generation, 7);
    assert.equal(configure.peer_id, "peer-1");
    assert.equal(configure.revision, 1);
    assert.equal(configure.cameras.length, 2);

    const videoTrack = { addEventListener() {}, stop() {} };
    const wrongSharedStream = { tracks: [{ id: "wrong-first-track" }, videoTrack] };
    peers[0].emit("track", {
      track: videoTrack,
      streams: [wrongSharedStream],
      transceiver: { mid: "0" },
    });
    assert.equal(tracks[0].entityId, "sensors.overview");
    assert.deepEqual(tracks[0].stream.tracks, [videoTrack]);
    assert.notEqual(tracks[0].stream, wrongSharedStream);

    await media.handleSignal({
      schema: MEDIA_SIGNAL_SCHEMA,
      type: "media.offer",
      request_id: configure.request_id,
      peer_id: "peer-1",
      revision: 2,
      sdp: "v=0 offer-2",
      tracks: [
        { entity_id: "sensors.overview", mid: "0", track_id: "track-overview", width: 1280, height: 720, max_fps: 30 },
        { entity_id: "sensors.side", mid: "1", track_id: "track-side", width: 1280, height: 720, max_fps: 24 },
      ],
    });
    const overviewTrack = { id: "overview", addEventListener() {}, stop() {} };
    const sideTrack = { id: "side", addEventListener() {}, stop() {} };
    const sharedStream = { tracks: [overviewTrack, sideTrack] };
    peers[0].emit("track", { track: overviewTrack, streams: [sharedStream], transceiver: { mid: "0" } });
    peers[0].emit("track", { track: sideTrack, streams: [sharedStream], transceiver: { mid: "1" } });
    assert.equal(tracks.at(-2).entityId, "sensors.overview");
    assert.equal(tracks.at(-1).entityId, "sensors.side");
    assert.deepEqual(tracks.at(-2).stream.tracks, [overviewTrack]);
    assert.deepEqual(tracks.at(-1).stream.tracks, [sideTrack]);
    assert.notEqual(tracks.at(-2).stream, tracks.at(-1).stream);
    assert.notEqual(tracks.at(-2).stream, sharedStream);
    assert.notEqual(tracks.at(-1).stream, sharedStream);
    peers[0].emit("icecandidate", { candidate: { toJSON: () => ({ candidate: "candidate:1" }) } });
    const outboundIce = signals.at(-1);
    assert.equal(outboundIce.type, "media.ice");
    assert.equal(outboundIce.revision, 2);
    await media.handleSignal({
      schema: MEDIA_SIGNAL_SCHEMA,
      type: "media.ice",
      peer_id: "peer-1",
      revision: 2,
      candidate: { candidate: "candidate:2" },
    });
    assert.deepEqual(peers[0].iceCandidates, [{ candidate: "candidate:2" }]);

    const channelListeners = new Map();
    const channel = {
      label: "fastsim-camera-meta-v1",
      addEventListener(type, callback) { channelListeners.set(type, callback); },
    };
    peers[0].emit("datachannel", { channel });
    channelListeners.get("message")({ data: JSON.stringify({ entity_id: "sensors.side", generation: 7, tick: 99 }) });
    assert.equal(metadata[0].tick, 99);
    media.close();
    assert.equal(peers[0].closed, true);
    assert.equal(signals.at(-1).type, "media.close");
  } finally {
    if (originalMediaStream === undefined) delete globalThis.MediaStream;
    else globalThis.MediaStream = originalMediaStream;
  }
});

test("static workbench exposes WSS/WebRTC CSP, centered video, and explicit demo mode", () => {
  const html = readFileSync(new URL("../static/index.html", import.meta.url), "utf8");
  const css = readFileSync(new URL("../static/styles.css", import.meta.url), "utf8");
  const script = readFileSync(new URL("../start_server.sh", import.meta.url), "utf8");
  assert.match(html, /connect-src http: https: ws: wss:/);
  assert.match(html, /id=["']transportWarning["']/);
  assert.match(html, /id=["']retryMediaButton["']/);
  assert.match(css, /\.camera-tile-frame img,\s*\.camera-tile-frame video\s*\{[^}]*object-fit:\s*contain/s);
  assert.match(css, /\.transport-warning\s*\{/);
  assert.doesNotMatch(css, /radial-gradient/);
  assert.match(script, /--media-mode webrtc/);
  assert.match(script, /CONDA_ENV="\$\{FASTSIM_CONDA_ENV:-\}"/);
  assert.match(script, /command -v fastsim-server/);
});
