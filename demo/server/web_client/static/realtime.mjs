export const REALTIME_SCHEMA = "fastsim-realtime/1";
export const REALTIME_TICKET_SCHEMA = "fastsim-realtime-ticket/1";
export const MEDIA_SIGNAL_SCHEMA = "fastsim-media-signal/1";
export const REALTIME_SUBPROTOCOL = "fastsim.realtime.v1";

export const REALTIME_CHANNELS = Object.freeze([
  "run",
  "state",
  "scene",
  "control_state",
  "control_applied",
  "plugin",
  "operation",
  "log",
  "metrics",
]);
const REQUIRED_REALTIME_CHANNELS = Object.freeze([
  "run",
  "state",
  "scene",
  "control_state",
  "plugin",
  "operation",
  "log",
]);

export const RUN_SCOPED_CHANNELS = new Set(["state", "scene", "control_state", "control_applied", "plugin"]);
const MEDIA_MODES = new Set(["webrtc", "snapshot", "auto"]);
const MEDIA_TRANSPORTS = new Set(["webrtc", "snapshot", "unavailable"]);
const RECONNECT_DELAYS_MS = Object.freeze([250, 500, 1000, 2000, 4000, 10_000]);
const MAX_FRAME_BYTES = 4 * 1024 * 1024;
const MAX_PATCH_OPERATIONS = 256;
const FORBIDDEN_POINTER_TOKENS = new Set(["__proto__", "prototype", "constructor"]);

function safeText(value, fallback = "", limit = 512) {
  if (typeof value !== "string") return fallback;
  const normalized = value.replace(/[\0-\x1f\x7f]+/g, " ").trim();
  return normalized ? normalized.slice(0, limit) : fallback;
}

function canonicalEndpoint(value, fallback) {
  const endpoint = typeof value === "string" && value ? value : fallback;
  if (
    !endpoint.startsWith("/") || endpoint.startsWith("//") || endpoint.includes("\\") ||
    endpoint.includes("#") || endpoint.split("/", 1)[0] === "." ||
    endpoint.split("/").some((part) => part === "." || part === "..")
  ) throw new Error("Realtime endpoint must be a canonical absolute path");
  return endpoint;
}

export function normalizeTransportCapabilities(capabilities = {}) {
  const features = capabilities?.features ?? {};
  const realtime = features?.realtime ?? {};
  const media = features?.media ?? {};
  const requestedMode = MEDIA_MODES.has(media.requested_mode) ? media.requested_mode : "auto";
  const selectedTransport = MEDIA_TRANSPORTS.has(media.selected_transport)
    ? media.selected_transport
    : "unavailable";
  const activeTransport = MEDIA_TRANSPORTS.has(media.active_transport)
    ? media.active_transport
    : selectedTransport;
  const fallback = media.fallback_reason && typeof media.fallback_reason === "object"
    ? Object.freeze({
      code: safeText(media.fallback_reason.code, "media_provider_unavailable", 128),
      message: safeText(media.fallback_reason.message, "Realtime media is unavailable."),
    })
    : null;
  const advertisedChannels = Array.isArray(realtime.channels)
    ? realtime.channels.filter((channel) => REALTIME_CHANNELS.includes(channel))
    : [];
  const codecs = Array.isArray(media.codecs)
    ? media.codecs.filter((codec) => typeof codec === "string" && /^video\/[A-Za-z0-9._+-]{1,64}$/.test(codec))
    : [];
  const snapshot = media.snapshot ?? {};
  const realtimeEnabled = realtime.enabled === true && realtime.protocol === REALTIME_SCHEMA;
  return Object.freeze({
    realtime: Object.freeze({
      enabled: realtimeEnabled,
      protocol: safeText(realtime.protocol, REALTIME_SCHEMA, 64),
      ticketEndpoint: canonicalEndpoint(realtime.ticket_endpoint, "/api/v1/realtime/tickets"),
      websocketEndpoint: canonicalEndpoint(realtime.websocket_endpoint, "/api/v1/realtime"),
      channels: Object.freeze([...new Set(advertisedChannels)]),
      heartbeatIntervalS: Number.isFinite(realtime.heartbeat_interval_s)
        ? Math.max(1, Math.min(120, realtime.heartbeat_interval_s))
        : 15,
    }),
    media: Object.freeze({
      requestedMode,
      selectedTransport,
      activeTransport,
      signaling: safeText(media.signaling, "", 64),
      provider: safeText(media.provider, "unavailable", 128),
      encoder: safeText(media.encoder, "unavailable", 128),
      acceleration: ["software", "nvidia", "none"].includes(media.acceleration) ? media.acceleration : "none",
      codecs: Object.freeze(codecs),
      maxCameras: Number.isSafeInteger(media.max_cameras_per_session)
        ? Math.max(0, Math.min(8, media.max_cameras_per_session))
        : 0,
      fallbackReason: fallback,
      snapshot: Object.freeze({
        jpeg: snapshot.jpeg === true || capabilities?.reads?.camera_jpeg === true,
        png: snapshot.png === true || capabilities?.reads?.camera_png === true,
      }),
    }),
  });
}

export function chooseTransportPlan(discovery) {
  const realtimeReady = discovery?.realtime?.enabled === true &&
    REQUIRED_REALTIME_CHANNELS.every((channel) => discovery.realtime.channels.includes(channel));
  const media = discovery?.media ?? {};
  const snapshotReady = media.snapshot?.jpeg === true;
  const reason = media.fallbackReason ?? Object.freeze({
    code: realtimeReady ? "media_provider_unavailable" : "realtime_unavailable",
    message: realtimeReady ? "Realtime camera media is unavailable." : "Realtime session transport is unavailable.",
  });
  const installHint = ["webrtc_extra_missing", "media_provider_unavailable"].includes(reason.code)
    ? "python -m pip install 'fastsim-plugin-server[webrtc]'"
    : "";

  if (media.requestedMode === "snapshot") {
    return Object.freeze({
      realtime: realtimeReady,
      media: snapshotReady ? "snapshot" : "unavailable",
      fatal: !snapshotReady,
      warning: null,
      reason: snapshotReady ? null : reason,
      installHint: "",
    });
  }
  if (media.requestedMode === "webrtc") {
    const ready = realtimeReady && media.activeTransport === "webrtc" &&
      media.signaling === MEDIA_SIGNAL_SCHEMA;
    return Object.freeze({
      realtime: ready,
      media: ready ? "webrtc" : "unavailable",
      fatal: !ready,
      warning: null,
      reason: ready ? null : reason,
      installHint: ready ? "" : installHint,
    });
  }
  if (realtimeReady && media.activeTransport === "webrtc" && media.signaling === MEDIA_SIGNAL_SCHEMA) {
    return Object.freeze({ realtime: true, media: "webrtc", fatal: false, warning: null, reason: null, installHint: "" });
  }
  const warning = Object.freeze({
    code: reason.code,
    message: reason.message,
  });
  return Object.freeze({
    realtime: realtimeReady,
    media: snapshotReady ? "snapshot" : "unavailable",
    fatal: !realtimeReady && !snapshotReady,
    warning,
    reason,
    installHint,
  });
}

export function buildWebSocketUrl(baseUrl, endpoint) {
  const base = new URL(baseUrl);
  if (!['http:', 'https:'].includes(base.protocol)) throw new Error("FastSim Server URL must use HTTP or HTTPS");
  const url = new URL(canonicalEndpoint(endpoint, "/api/v1/realtime"), `${base.origin}/`);
  url.protocol = base.protocol === "https:" ? "wss:" : "ws:";
  return url.href;
}

export function buildRealtimeTicketRequest(clientId) {
  const id = safeText(clientId, "", 128);
  if (!/^web-client-[A-Za-z0-9._-]{8,120}$/.test(id)) throw new Error("Realtime client ID is invalid");
  return Object.freeze({ schema: REALTIME_TICKET_SCHEMA, client_id: id, protocol: REALTIME_SCHEMA });
}

export function normalizeRealtimeTicket(payload) {
  if (
    payload?.schema !== REALTIME_TICKET_SCHEMA || typeof payload.ticket !== "string" ||
    payload.ticket.length < 32 || payload.ticket.length > 512 ||
    !/^[A-Za-z0-9_-]+$/.test(payload.ticket) || !Number.isFinite(payload.expires_in_s) ||
    payload.expires_in_s <= 0 || payload.expires_in_s > 30
  ) throw new Error("FastSim Server returned an invalid realtime ticket");
  return Object.freeze({
    ticket: payload.ticket,
    expiresInS: payload.expires_in_s,
    websocketEndpoint: canonicalEndpoint(payload.websocket_endpoint, "/api/v1/realtime"),
  });
}

export function reconnectDelayMs(attempt, random = Math.random) {
  const index = Math.max(0, Math.min(RECONNECT_DELAYS_MS.length - 1, Number(attempt) || 0));
  const base = RECONNECT_DELAYS_MS[index];
  const jitter = Math.max(-0.2, Math.min(0.2, (Number(random()) - 0.5) * 0.4));
  return Math.round(base * (1 + jitter));
}

function decodePointer(path) {
  if (path === "") return [];
  if (typeof path !== "string" || !path.startsWith("/")) throw new Error("JSON Patch path is invalid");
  return path.slice(1).split("/").map((token) => {
    if (/~(?:[^01]|$)/.test(token)) throw new Error("JSON Patch pointer escape is invalid");
    const decoded = token.replaceAll("~1", "/").replaceAll("~0", "~");
    if (FORBIDDEN_POINTER_TOKENS.has(decoded)) throw new Error("JSON Patch path is unsafe");
    return decoded;
  });
}

function cloneJson(value) {
  if (value === undefined) return undefined;
  return JSON.parse(JSON.stringify(value));
}

function valuesEqual(left, right) {
  if (Object.is(left, right)) return true;
  if (Array.isArray(left) && Array.isArray(right)) {
    return left.length === right.length && left.every((item, index) => valuesEqual(item, right[index]));
  }
  if (left && right && typeof left === "object" && typeof right === "object") {
    const leftKeys = Object.keys(left);
    const rightKeys = Object.keys(right);
    return leftKeys.length === rightKeys.length && leftKeys.every((key) => (
      Object.hasOwn(right, key) && valuesEqual(left[key], right[key])
    ));
  }
  return false;
}

function locate(documentValue, tokens, { allowAppend = false } = {}) {
  if (!tokens.length) return { parent: null, key: null, value: documentValue };
  let parent = documentValue;
  for (const token of tokens.slice(0, -1)) {
    if (Array.isArray(parent)) {
      if (!/^0$|^[1-9]\d*$/.test(token) || Number(token) >= parent.length) throw new Error("JSON Patch array path is out of range");
      parent = parent[Number(token)];
    } else if (parent && typeof parent === "object" && Object.hasOwn(parent, token)) {
      parent = parent[token];
    } else throw new Error("JSON Patch path does not exist");
  }
  const key = tokens.at(-1);
  if (Array.isArray(parent)) {
    if (allowAppend && key === "-") return { parent, key, value: undefined };
    if (!/^0$|^[1-9]\d*$/.test(key)) throw new Error("JSON Patch array index is invalid");
    const index = Number(key);
    if (index > parent.length || (!allowAppend && index >= parent.length)) throw new Error("JSON Patch array path is out of range");
    return { parent, key: index, value: parent[index] };
  }
  if (!parent || typeof parent !== "object") throw new Error("JSON Patch parent is not a container");
  return { parent, key, value: Object.hasOwn(parent, key) ? parent[key] : undefined };
}

function readPointer(documentValue, path) {
  const location = locate(documentValue, decodePointer(path));
  if (location.parent !== null && location.value === undefined && !Object.hasOwn(location.parent, location.key)) {
    throw new Error("JSON Patch source path does not exist");
  }
  return location.value;
}

export function applyJsonPatch(documentValue, patch) {
  if (!Array.isArray(patch) || patch.length > MAX_PATCH_OPERATIONS) throw new Error("JSON Patch operation list is invalid");
  let documentCopy = cloneJson(documentValue);
  for (const operation of patch) {
    if (!operation || typeof operation !== "object" || typeof operation.op !== "string") {
      throw new Error("JSON Patch operation is invalid");
    }
    const tokens = decodePointer(operation.path);
    if (operation.op === "add") {
      const value = cloneJson(operation.value);
      if (!tokens.length) documentCopy = value;
      else {
        const location = locate(documentCopy, tokens, { allowAppend: true });
        if (Array.isArray(location.parent)) {
          const index = location.key === "-" ? location.parent.length : location.key;
          location.parent.splice(index, 0, value);
        } else location.parent[location.key] = value;
      }
    } else if (operation.op === "remove") {
      if (!tokens.length) documentCopy = null;
      else {
        const location = locate(documentCopy, tokens);
        if (location.value === undefined && !Object.hasOwn(location.parent, location.key)) throw new Error("JSON Patch remove path does not exist");
        if (Array.isArray(location.parent)) location.parent.splice(location.key, 1);
        else delete location.parent[location.key];
      }
    } else if (operation.op === "replace") {
      if (!tokens.length) documentCopy = cloneJson(operation.value);
      else {
        const location = locate(documentCopy, tokens);
        if (location.value === undefined && !Object.hasOwn(location.parent, location.key)) throw new Error("JSON Patch replace path does not exist");
        location.parent[location.key] = cloneJson(operation.value);
      }
    } else if (operation.op === "copy" || operation.op === "move") {
      const source = cloneJson(readPointer(documentCopy, operation.from));
      if (operation.op === "move") documentCopy = applyJsonPatch(documentCopy, [{ op: "remove", path: operation.from }]);
      documentCopy = applyJsonPatch(documentCopy, [{ op: "add", path: operation.path, value: source }]);
    } else if (operation.op === "test") {
      if (!valuesEqual(readPointer(documentCopy, operation.path), operation.value)) throw new Error("JSON Patch test failed");
    } else throw new Error("JSON Patch operation is unsupported");
  }
  return documentCopy;
}

export function parseRealtimeFrame(data) {
  if (typeof data !== "string" || new TextEncoder().encode(data).byteLength > MAX_FRAME_BYTES) {
    throw new Error("Realtime frame is not bounded JSON text");
  }
  const value = JSON.parse(data);
  if (!value || typeof value !== "object" || Array.isArray(value) || typeof value.type !== "string") {
    throw new Error("Realtime frame envelope is invalid");
  }
  if (![REALTIME_SCHEMA, MEDIA_SIGNAL_SCHEMA].includes(value.schema)) throw new Error("Realtime frame schema is unsupported");
  return value;
}

export class RealtimeStreamStore {
  constructor() {
    this.serverEpoch = null;
    this.cursors = new Map();
    this.documents = new Map();
  }

  resume() {
    return Object.freeze({
      server_epoch: this.serverEpoch,
      cursors: Object.freeze(Object.fromEntries(this.cursors)),
    });
  }

  acceptSession(serverEpoch, resetStreams = []) {
    const epoch = safeText(serverEpoch, "", 256);
    if (!epoch) throw new Error("Realtime session epoch is invalid");
    if (this.serverEpoch !== null && this.serverEpoch !== epoch) {
      this.cursors.clear();
      this.documents.clear();
    }
    this.serverEpoch = epoch;
    for (const stream of resetStreams) this.reset(stream);
  }

  reset(stream) {
    this.cursors.delete(stream);
    this.documents.delete(stream);
  }

  apply(message, expectedGeneration = null) {
    if (!["stream.snapshot", "stream.delta"].includes(message?.type)) return Object.freeze({ status: "ignored" });
    const stream = safeText(message.stream, "", 128);
    if (!stream || message.server_epoch !== this.serverEpoch) return Object.freeze({ status: "reset", stream });
    if (!Number.isSafeInteger(message.sequence) || message.sequence <= 0) throw new Error("Realtime stream sequence is invalid");
    const previousSequence = this.cursors.get(stream) ?? 0;
    if (message.sequence <= previousSequence) return Object.freeze({ status: "duplicate", stream });
    if (expectedGeneration !== null && message.generation !== expectedGeneration) {
      return Object.freeze({ status: "stale_generation", stream });
    }
    const payload = message.payload ?? {};
    if (!Number.isSafeInteger(payload.revision) || payload.revision <= 0) throw new Error("Realtime stream revision is invalid");
    if (message.type === "stream.snapshot") {
      const value = cloneJson(payload.value);
      this.documents.set(stream, Object.freeze({ revision: payload.revision, value, generation: message.generation }));
      this.cursors.set(stream, message.sequence);
      return Object.freeze({ status: "applied", kind: "snapshot", stream, revision: payload.revision, value });
    }
    const current = this.documents.get(stream);
    if (!current || payload.base_revision !== current.revision) {
      return Object.freeze({
        status: "resync",
        stream,
        knownRevision: current?.revision ?? 0,
      });
    }
    const value = applyJsonPatch(current.value, payload.patch);
    this.documents.set(stream, Object.freeze({ revision: payload.revision, value, generation: message.generation }));
    this.cursors.set(stream, message.sequence);
    return Object.freeze({ status: "applied", kind: "delta", stream, revision: payload.revision, value });
  }
}

function requestId(prefix) {
  const suffix = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}-${suffix}`;
}

export class RealtimeSessionClient {
  constructor({
    baseUrl,
    restClient,
    clientId,
    webSocketFactory,
    setTimer = globalThis.setTimeout?.bind(globalThis),
    clearTimer = globalThis.clearTimeout?.bind(globalThis),
    random = Math.random,
    onState = () => {},
    onEnvelope = () => {},
  }) {
    if (!restClient || typeof restClient.request !== "function") throw new TypeError("Realtime session requires a REST client");
    this.baseUrl = baseUrl;
    this.restClient = restClient;
    this.clientId = clientId;
    this.webSocketFactory = webSocketFactory ?? ((url, protocol) => new WebSocket(url, protocol));
    this.setTimer = setTimer;
    this.clearTimer = clearTimer;
    this.random = random;
    this.onState = onState;
    this.onEnvelope = onEnvelope;
    this.store = new RealtimeStreamStore();
    this.discovery = null;
    this.socket = null;
    this.session = null;
    this.generation = 0;
    this.reconnectAttempt = 0;
    this.reconnectTimer = null;
    this.stopped = true;
    this.state = "idle";
  }

  emitState(state, detail = null) {
    this.state = state;
    this.onState(Object.freeze({ state, detail, attempt: this.reconnectAttempt }));
  }

  async start(discovery) {
    this.stop();
    this.discovery = discovery;
    this.stopped = false;
    this.generation += 1;
    this.reconnectAttempt = 0;
    return this.connect(this.generation);
  }

  async connect(generation = this.generation) {
    if (this.stopped || generation !== this.generation) return null;
    this.emitState("ticketing");
    const headers = new Headers({ "Content-Type": "application/json" });
    const ticketPayload = buildRealtimeTicketRequest(this.clientId);
    const response = await this.restClient.request(
      this.discovery.ticketEndpoint,
      { method: "POST", headers, body: JSON.stringify(ticketPayload) },
      [200, 201],
    );
    if (this.stopped || generation !== this.generation) return null;
    let ticket = normalizeRealtimeTicket(response.body);
    this.emitState("socket-opening");
    const socket = this.webSocketFactory(
      buildWebSocketUrl(this.baseUrl, ticket.websocketEndpoint || this.discovery.websocketEndpoint),
      REALTIME_SUBPROTOCOL,
    );
    this.socket = socket;
    return new Promise((resolve, reject) => {
      let settled = false;
      const timeout = this.setTimer(() => {
        if (settled) return;
        settled = true;
        ticket = null;
        try { socket.close(4408, "session authentication timeout"); } catch { /* already closed */ }
        reject(new Error("Realtime session authentication timed out"));
      }, 3500);
      const fail = (error) => {
        if (settled) return;
        settled = true;
        this.clearTimer(timeout);
        ticket = null;
        reject(error instanceof Error ? error : new Error("Realtime WebSocket connection failed"));
      };
      socket.addEventListener("open", () => {
        if (this.stopped || generation !== this.generation) return fail(new Error("Realtime session was replaced"));
        this.emitState("authenticating");
        const resume = this.store.resume();
        socket.send(JSON.stringify({
          schema: REALTIME_SCHEMA,
          type: "session.open",
          request_id: requestId("session"),
          ticket: ticket.ticket,
          client: { id: this.clientId, name: "FastSim Web", version: "1.0" },
          resume,
        }));
        ticket = null;
      });
      socket.addEventListener("message", (event) => {
        if (this.stopped || generation !== this.generation || this.socket !== socket) return;
        let envelope;
        try { envelope = parseRealtimeFrame(event.data); } catch (error) { fail(error); return; }
        if (envelope.type === "session.accepted") {
          if (settled || envelope.schema !== REALTIME_SCHEMA) return;
          settled = true;
          this.clearTimer(timeout);
          this.store.acceptSession(envelope.server_epoch, envelope.resume?.reset_streams ?? []);
          this.session = Object.freeze({
            id: safeText(envelope.session_id, "", 256),
            serverEpoch: envelope.server_epoch,
            slotGeneration: Number.isSafeInteger(envelope.slot_generation) ? envelope.slot_generation : 0,
            limits: envelope.limits ?? {},
          });
          this.reconnectAttempt = 0;
          this.emitState("active", this.session);
          resolve(this.session);
          return;
        }
        if (!settled) {
          if (envelope.type === "error") fail(new Error(safeText(envelope.error?.message, "Realtime authentication failed")));
          return;
        }
        this.handleEnvelope(envelope);
      });
      socket.addEventListener("error", () => fail(new Error("Realtime WebSocket connection failed")));
      socket.addEventListener("close", (event) => {
        this.clearTimer(timeout);
        if (this.socket === socket) this.socket = null;
        if (!settled) fail(new Error(`Realtime WebSocket closed before acceptance (${event.code ?? 1006})`));
        if (!this.stopped && generation === this.generation) this.scheduleReconnect(event.code ?? 1006);
      });
    });
  }

  handleEnvelope(envelope) {
    if (envelope.schema === REALTIME_SCHEMA && envelope.type === "session.heartbeat") {
      this.send({
        schema: REALTIME_SCHEMA,
        type: "session.heartbeat_ack",
        request_id: requestId("heartbeat"),
        nonce: envelope.nonce,
      });
      return;
    }
    this.onEnvelope(envelope);
  }

  send(envelope) {
    if (!this.socket || this.socket.readyState !== 1) return false;
    const serialized = JSON.stringify(envelope);
    if (new TextEncoder().encode(serialized).byteLength > 256 * 1024) throw new Error("Realtime command is too large");
    this.socket.send(serialized);
    return true;
  }

  scheduleReconnect(code) {
    if (this.stopped || this.reconnectTimer !== null) return;
    const delayMs = reconnectDelayMs(this.reconnectAttempt, this.random);
    this.emitState("reconnecting", { code, delayMs });
    this.reconnectAttempt += 1;
    const generation = this.generation;
    this.reconnectTimer = this.setTimer(async () => {
      this.reconnectTimer = null;
      try { await this.connect(generation); } catch (error) {
        if (!this.stopped && generation === this.generation) {
          this.emitState("reconnect-failed", { message: safeText(error?.message, "Reconnect failed") });
          this.scheduleReconnect(1006);
        }
      }
    }, delayMs);
  }

  stop() {
    this.stopped = true;
    this.generation += 1;
    if (this.reconnectTimer !== null) this.clearTimer(this.reconnectTimer);
    this.reconnectTimer = null;
    const socket = this.socket;
    this.socket = null;
    this.session = null;
    if (socket) {
      try { socket.close(1000, "client disconnect"); } catch { /* already closed */ }
    }
    this.emitState("stopped");
  }
}

function normalizeCameraRequest(camera) {
  if (!camera || typeof camera.entityId !== "string") throw new Error("Media camera descriptor is invalid");
  return Object.freeze({
    entity_id: camera.entityId,
    max_fps: Math.max(1, Math.min(60, Number(camera.maxFps) || 30)),
    max_width: Math.max(160, Math.min(3840, Number(camera.maxWidth) || 1280)),
    max_height: Math.max(120, Math.min(2160, Number(camera.maxHeight) || 720)),
    target_bitrate_kbps: Math.max(250, Math.min(20_000, Number(camera.targetBitrateKbps) || 4000)),
  });
}

function sameCameras(left, right) {
  return JSON.stringify(left) === JSON.stringify(right);
}

export class RealtimeMediaClient {
  constructor({
    sendSignal,
    peerConnectionFactory,
    onState = () => {},
    onTrack = () => {},
    onTrackEnded = () => {},
    onMetadata = () => {},
  }) {
    if (typeof sendSignal !== "function") throw new TypeError("Media client requires a signaling sender");
    this.sendSignal = sendSignal;
    this.peerConnectionFactory = peerConnectionFactory ?? ((configuration) => new RTCPeerConnection(configuration));
    this.onState = onState;
    this.onTrack = onTrack;
    this.onTrackEnded = onTrackEnded;
    this.onMetadata = onMetadata;
    this.peer = null;
    this.peerId = null;
    this.revision = 0;
    this.generation = 0;
    this.desiredCameras = [];
    this.sentCameras = [];
    this.preferredCodecs = ["video/H264", "video/VP8"];
    this.negotiating = false;
    this.pendingRequestId = null;
    this.opened = false;
    this.trackDescriptors = new Map();
    this.iceQueue = [];
  }

  start(generation, cameras, preferredCodecs = this.preferredCodecs) {
    this.close({ signal: false });
    this.generation = generation;
    this.preferredCodecs = preferredCodecs.length ? [...preferredCodecs] : ["video/H264", "video/VP8"];
    this.desiredCameras = cameras.map(normalizeCameraRequest);
    this.sendOpen();
  }

  updateCameras(generation, cameras) {
    if (generation !== this.generation) {
      this.start(generation, cameras, this.preferredCodecs);
      return;
    }
    this.desiredCameras = cameras.map(normalizeCameraRequest);
    this.flushConfigure();
  }

  sendOpen() {
    if (this.negotiating || this.opened) return;
    this.negotiating = true;
    this.sentCameras = this.desiredCameras;
    this.pendingRequestId = requestId("media");
    this.sendSignal({
      schema: MEDIA_SIGNAL_SCHEMA,
      type: "media.open",
      request_id: this.pendingRequestId,
      expected_generation: this.generation,
      cameras: this.sentCameras,
      preferred_codecs: this.preferredCodecs,
    });
    this.onState(Object.freeze({ state: "negotiating", cameras: this.sentCameras.length }));
  }

  flushConfigure() {
    if (!this.opened) { this.sendOpen(); return; }
    if (this.negotiating || sameCameras(this.desiredCameras, this.sentCameras)) return;
    this.negotiating = true;
    this.sentCameras = this.desiredCameras;
    this.pendingRequestId = requestId("media-configure");
    this.sendSignal({
      schema: MEDIA_SIGNAL_SCHEMA,
      type: "media.configure",
      request_id: this.pendingRequestId,
      expected_generation: this.generation,
      peer_id: this.peerId,
      revision: this.revision,
      cameras: this.sentCameras,
    });
    this.onState(Object.freeze({ state: "negotiating", cameras: this.sentCameras.length }));
  }

  async handleSignal(message) {
    if (message?.schema !== MEDIA_SIGNAL_SCHEMA) return false;
    if (message.type === "media.offer") {
      await this.handleOffer(message);
      return true;
    }
    if (message.type === "media.ice") {
      if (!this.peer || message.peer_id !== this.peerId || message.revision !== this.revision) return true;
      await this.peer.addIceCandidate(message.candidate ?? null);
      return true;
    }
    if (message.type === "media.closed") {
      this.close({ signal: false });
      this.onState(Object.freeze({ state: "closed", reason: safeText(message.reason, "Server closed media") }));
      return true;
    }
    return false;
  }

  async handleOffer(message) {
    // The Server echoes the triggering open/configure request ID. A newer camera
    // selection supersedes any delayed offer from an earlier negotiation.
    if (message?.request_id !== this.pendingRequestId) return;
    if (
      typeof message.peer_id !== "string" || !Number.isSafeInteger(message.revision) || message.revision <= 0 ||
      typeof message.sdp !== "string" || !Array.isArray(message.tracks)
    ) throw new Error("Server returned an invalid media offer");
    const replacePeer = this.peer === null || this.peerId !== message.peer_id;
    if (replacePeer) this.replacePeer(message.peer_id, message.ice_servers ?? []);
    this.peerId = message.peer_id;
    this.revision = message.revision;
    this.trackDescriptors = new Map(message.tracks.map((track) => [String(track.mid), Object.freeze({
      entityId: track.entity_id,
      trackId: track.track_id,
      width: track.width,
      height: track.height,
      maxFps: track.max_fps,
      generation: this.generation,
    })]));
    await this.peer.setRemoteDescription({ type: "offer", sdp: message.sdp });
    const answer = await this.peer.createAnswer();
    await this.peer.setLocalDescription(answer);
    this.sendSignal({
      schema: MEDIA_SIGNAL_SCHEMA,
      type: "media.answer",
      request_id: requestId("media-answer"),
      peer_id: this.peerId,
      revision: this.revision,
      sdp: this.peer.localDescription?.sdp ?? answer.sdp,
    });
    this.pendingRequestId = null;
    this.opened = true;
    this.negotiating = false;
    this.onState(Object.freeze({ state: "active", cameras: message.tracks.length, peerId: this.peerId }));
    this.flushConfigure();
  }

  replacePeer(peerId, iceServers) {
    if (this.peer) this.peer.close();
    const peer = this.peerConnectionFactory({ iceServers });
    this.peer = peer;
    this.peerId = peerId;
    peer.addEventListener("icecandidate", (event) => {
      this.sendSignal({
        schema: MEDIA_SIGNAL_SCHEMA,
        type: "media.ice",
        request_id: requestId("media-ice"),
        peer_id: this.peerId,
        revision: this.revision,
        candidate: event.candidate?.toJSON?.() ?? null,
      });
    });
    peer.addEventListener("track", (event) => {
      const descriptor = this.trackDescriptors.get(String(event.transceiver?.mid));
      if (!descriptor || descriptor.generation !== this.generation) {
        event.track?.stop?.();
        return;
      }
      event.track.addEventListener?.("ended", () => this.onTrackEnded(descriptor.entityId));
      // aiortc may place every outbound video track in one shared WebRTC stream.
      // Binding that shared stream to multiple <video> elements makes each tile
      // render the stream's first video track.  Keep the transport track-to-camera
      // descriptor as the authority and expose one stream per received track.
      const stream = typeof globalThis.MediaStream === "function"
        ? new globalThis.MediaStream([event.track])
        : null;
      this.onTrack(descriptor.entityId, event.track, stream, descriptor);
    });
    peer.addEventListener("datachannel", (event) => {
      if (event.channel?.label !== "fastsim-camera-meta-v1") return;
      event.channel.addEventListener("message", (metadataEvent) => {
        try {
          const metadata = JSON.parse(metadataEvent.data);
          if (metadata?.generation === this.generation) this.onMetadata(metadata);
        } catch { /* Loss-tolerant metadata is informational. */ }
      });
    });
    const reportConnection = () => {
      const state = peer.connectionState ?? peer.iceConnectionState;
      this.onState(Object.freeze({ state, cameras: this.sentCameras.length }));
    };
    peer.addEventListener("connectionstatechange", reportConnection);
    peer.addEventListener("iceconnectionstatechange", reportConnection);
  }

  close({ signal = true } = {}) {
    if (signal && this.opened && this.peerId) {
      this.sendSignal({
        schema: MEDIA_SIGNAL_SCHEMA,
        type: "media.close",
        request_id: requestId("media-close"),
        peer_id: this.peerId,
        revision: this.revision,
      });
    }
    if (this.peer) this.peer.close();
    this.peer = null;
    this.peerId = null;
    this.revision = 0;
    this.negotiating = false;
    this.pendingRequestId = null;
    this.opened = false;
    this.trackDescriptors.clear();
    this.onState(Object.freeze({ state: "closed", cameras: 0 }));
  }
}
