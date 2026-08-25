const TERMINAL_OPERATION_STATES = new Set(["succeeded", "failed", "cancelled"]);
const ACTIVE_OPERATION_STATES = new Set(["queued", "running", "cancellation_requested"]);
const DATA_READY_LIFECYCLE_STATES = new Set(["prepared", "running", "paused"]);
const BACKEND_URL_STORAGE_KEY = "fastsim.web.backend_url.v1";
const BEARER_TOKEN_PATTERN = /^[-A-Za-z0-9._~+\/]+={0,}$/;
const HEALTH_REQUEST_DEADLINE_MS = 10_000;
const CAMERA_REQUEST_DEADLINE_MS = 10_000;
const QUERY_REQUEST_DEADLINE_MS = 40_000;
const MUTATION_REQUEST_DEADLINE_MS = 3_605_000;
const MAX_REQUEST_DEADLINE_MS = 86_405_000;

export function isTopLevelBrowsingContext(browserWindow) {
  try {
    const topWindow = browserWindow?.top;
    const selfWindow = browserWindow?.self;
    return Boolean(topWindow) && topWindow === selfWindow;
  } catch {
    return false;
  }
}

export function dataPlanePollingAllowed({
  hidden = false,
  connected = false,
  serverLive = false,
  applicationOpened = false,
  lifecycle = "cold",
  lifecycleBlocked = false,
} = {}) {
  return !hidden && connected && serverLive && applicationOpened && !lifecycleBlocked &&
    DATA_READY_LIFECYCLE_STATES.has(lifecycle);
}

export function pollingLanePolicy(snapshot = {}) {
  const controlPlane = !snapshot.hidden && Boolean(snapshot.connected) && Boolean(snapshot.serverLive);
  const dataPlane = dataPlanePollingAllowed(snapshot);
  return Object.freeze({
    health: !snapshot.hidden && Boolean(snapshot.connected),
    run: controlPlane && !snapshot.lifecycleBlocked,
    operations: controlPlane,
    simulation: dataPlane,
    plugins: dataPlane,
    control: dataPlane,
    scene: dataPlane,
    camera: dataPlane && snapshot.cameraEnabled !== false,
  });
}

export function normalizeBackendBaseUrl(raw, pageProtocol = "") {
  if (typeof raw !== "string" || raw.trim().length === 0 || raw.length > 2048) {
    throw new Error("FastSim Server URL is required and must be shorter than 2048 characters");
  }
  let parsed;
  try {
    parsed = new URL(raw.trim());
  } catch {
    throw new Error("FastSim Server URL must be an absolute http:// or https:// URL");
  }
  if (!["http:", "https:"].includes(parsed.protocol)) {
    throw new Error("FastSim Server URL must use http:// or https://");
  }
  if (parsed.username || parsed.password) {
    throw new Error("FastSim Server URL must not contain credentials");
  }
  if (parsed.search || parsed.hash || !["", "/"].includes(parsed.pathname)) {
    throw new Error("FastSim Server URL must contain only scheme, host, and optional port");
  }
  if (pageProtocol === "https:" && parsed.protocol !== "https:") {
    throw new Error("An HTTPS page must connect to an HTTPS FastSim Server");
  }
  return parsed.origin;
}

export function buildApiUrl(baseUrl, path) {
  const pathname = typeof path === "string" ? path.split("?", 1)[0] : "";
  if (
    !pathname.startsWith("/") || pathname.includes("//") || path.includes("\\") || path.includes("#") ||
    pathname.split("/").some((part) => part === "." || part === "..")
  ) {
    throw new Error("FastSim API path must be a canonical absolute path");
  }
  return new URL(path, `${normalizeBackendBaseUrl(baseUrl)}/`).href;
}

export function requestDeadlineMs(path, method = "GET") {
  const pathname = path.split("?", 1)[0];
  if (pathname.startsWith("/health/")) return HEALTH_REQUEST_DEADLINE_MS;
  if (/^\/api\/v1\/cameras\/[^/]+\/(?:rgb|png)$/.test(pathname)) return CAMERA_REQUEST_DEADLINE_MS;
  if (method.toUpperCase() === "POST") return MUTATION_REQUEST_DEADLINE_MS;
  return QUERY_REQUEST_DEADLINE_MS;
}

export function persistBackendBaseUrl(storage, baseUrl) {
  const normalized = normalizeBackendBaseUrl(baseUrl);
  try {
    storage.setItem(BACKEND_URL_STORAGE_KEY, normalized);
  } catch {
    // Persistence is optional. A privacy policy or quota must not block a connection.
  }
  return normalized;
}

export function loadPersistedBackendBaseUrl(storage, fallback = "http://127.0.0.1:8000") {
  try {
    const stored = storage.getItem(BACKEND_URL_STORAGE_KEY);
    return normalizeBackendBaseUrl(stored || fallback);
  } catch {
    return normalizeBackendBaseUrl(fallback);
  }
}

export class MemoryBearerToken {
  #value = "";

  set(raw) {
    const value = typeof raw === "string" ? raw : "";
    if (value && (value.length < 32 || value.length > 4096 || !BEARER_TOKEN_PATTERN.test(value))) {
      throw new Error("Bearer token must be a 32 to 4096 character RFC6750 b64token");
    }
    this.#value = value;
  }

  clear() { this.#value = ""; }

  get configured() { return this.#value.length > 0; }

  authorizationHeaders() {
    return this.#value ? { Authorization: `Bearer ${this.#value}` } : {};
  }
}

export function captureBearerToken(input, tokenVault) {
  const value = input.value;
  input.value = "";
  tokenVault.set(value);
  return tokenVault.configured;
}

export function clearBearerToken(input, tokenVault) {
  input.value = "";
  tokenVault.clear();
}

export function disconnectDirectTransport(input, tokenVault, invalidate) {
  invalidate();
  clearBearerToken(input, tokenVault);
}

export function directRequestOptions(options = {}, tokenVault = new MemoryBearerToken()) {
  const { headers: suppliedHeaders = {}, ...requestOptions } = options;
  const headers = new Headers(suppliedHeaders);
  for (const [name, value] of Object.entries(tokenVault.authorizationHeaders())) headers.set(name, value);
  return {
    ...requestOptions,
    headers,
    cache: "no-store",
    credentials: "omit",
    redirect: "error",
    referrerPolicy: "no-referrer",
    mode: "cors",
  };
}

export function clampRate(value, minimum, maximum, fallback) {
  const numeric = Number(value);
  return Number.isFinite(numeric) ? Math.min(maximum, Math.max(minimum, numeric)) : fallback;
}

export function extractClock(payload) {
  const value = payload?.state ?? payload;
  const tick = value?.sim_tick ?? value?.world?.sim_tick;
  const simTime = value?.sim_time_s ?? value?.world?.sim_time_s;
  const generation = value?.generation ?? value?.world?.generation;
  if (!Number.isInteger(tick) || tick < 0 || !Number.isFinite(simTime) || simTime < 0) return null;
  return { tick, simTime, generation: Number.isInteger(generation) ? generation : null };
}

export function computePerformance(previous, clock, wallMs) {
  const sample = { ...clock, wallMs };
  if (!previous || previous.generation !== clock.generation || wallMs <= previous.wallMs) {
    return { sample, tickFps: null, realTimeFactor: null };
  }
  const wallSeconds = (wallMs - previous.wallMs) / 1000;
  const tickDelta = clock.tick - previous.tick;
  const simDelta = clock.simTime - previous.simTime;
  if (tickDelta < 0 || simDelta < 0) return { sample, tickFps: null, realTimeFactor: null };
  return {
    sample,
    tickFps: tickDelta / wallSeconds,
    realTimeFactor: simDelta / wallSeconds,
  };
}

export function normalizeScene(catalogPayload, statePayload) {
  const catalog = catalogPayload ?? {};
  const state = statePayload?.state ?? statePayload ?? {};
  const descriptors = new Map((catalog.entities ?? []).map((item) => [item.entity_id, item]));
  const poses = new Map((state.entity_states ?? []).map((item) => [item.entity_id, item.pose]));
  const articulations = new Map((state.articulation_states ?? []).map((item) => [item.entity_id, item]));
  const identifiers = new Set([...descriptors.keys(), ...poses.keys(), ...articulations.keys()]);
  return [...identifiers].sort().map((entityId) => ({
    entityId,
    kind: descriptors.get(entityId)?.kind ?? entityId.split(".", 1)[0] ?? "entity",
    pose: poses.get(entityId) ?? null,
    articulation: articulations.get(entityId) ?? null,
  }));
}

export function parseAxisValues(raw, expectedCount, label) {
  const values = raw.split(",").map((item) => Number(item.trim()));
  if (values.length !== expectedCount || values.some((value) => !Number.isFinite(value))) {
    throw new Error(`${label} requires exactly ${expectedCount} finite comma-separated values`);
  }
  return values;
}

export function buildTrackRequest(target, commandSpace, startValues, finalValues, duration, preempt) {
  if (!target || !commandSpace) throw new Error("select a discovered target and command space first");
  const axes = commandSpace.axes?.map((axis) => axis.name) ?? [];
  const units = commandSpace.axes?.map((axis) => axis.units?.[0]) ?? [];
  if (!axes.length || units.some((unit) => typeof unit !== "string")) {
    throw new Error("the selected command space has no portable axes and units");
  }
  const start = parseAxisValues(startValues, axes.length, "Start values");
  const finish = parseAxisValues(finalValues, axes.length, "Final values");
  const seconds = Number(duration);
  if (!Number.isFinite(seconds) || seconds < 0.02 || seconds > 60) {
    throw new Error("duration must be between 0.02 and 60 seconds");
  }
  const controller = commandSpace.controller_ids?.[0];
  if (typeof controller !== "string") throw new Error("the selected command space has no controller");
  const semantics = Object.fromEntries(
    Object.entries(commandSpace.required_semantics ?? {}).map(([name, choices]) => [name, choices[0]]),
  );
  const frame = commandSpace.default_frame ?? undefined;
  const controlFrame = (time, values) => ({
    time_from_start_s: time,
    axes,
    values,
    units,
    ...(frame ? { frame } : {}),
  });
  return {
    tracks: [{
      entity_id: target.entity_id,
      resource_group: target.resource_group,
      controller,
      command_space: commandSpace.command_space_id,
      interpolation: commandSpace.supports_linear ? "linear" : "zero_order_hold",
      frames: [controlFrame(0, start), controlFrame(seconds, finish)],
      semantics,
    }],
    preempt: Boolean(preempt),
    timeout_s: Math.max(30, seconds + 5),
  };
}

export function observedStartValues(controlPayload, target, commandSpace) {
  const state = controlPayload?.state ?? controlPayload;
  const worldValues = state?.world?.values ?? {};
  const observations = state?.observation?.values ?? {};
  const axes = commandSpace?.axes?.map((axis) => axis.name) ?? [];
  if (!target || !axes.length) return null;

  const spaceStem = String(commandSpace.command_space_id ?? "").split("@", 1)[0].replaceAll(".", "_");
  const vectorKeys = [
    `${target.entity_id}.${spaceStem}`,
    `${target.entity_id}.joint_position`,
    `${target.binding_role ?? ""}.${spaceStem}`,
  ];
  for (const key of vectorKeys) {
    const value = worldValues[key]?.value;
    if (Array.isArray(value) && value.length === axes.length && value.every(Number.isFinite)) return [...value];
  }

  const scalarValues = axes.map((axis) => worldValues[`${target.entity_id}.${spaceStem}.${axis}`]?.value);
  if (scalarValues.every(Number.isFinite)) return scalarValues;

  for (const sample of Object.values(observations)) {
    const value = sample?.value;
    if (
      sample?.entity_id === target.entity_id && String(sample?.key ?? "").includes(spaceStem) &&
      Array.isArray(value) && value.length === axes.length && value.every(Number.isFinite)
    ) return [...value];
  }
  return null;
}

export function pngDimensions(bytes) {
  const data = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  const signature = [137, 80, 78, 71, 13, 10, 26, 10];
  if (data.length < 24 || signature.some((value, index) => data[index] !== value)) {
    throw new Error("camera endpoint did not return a PNG image");
  }
  const view = new DataView(data.buffer, data.byteOffset, data.byteLength);
  return { width: view.getUint32(16), height: view.getUint32(20) };
}

export class SingleFlightPollLane {
  constructor(task, timerApi = {}) {
    if (typeof task !== "function") throw new TypeError("poll lane task must be a function");
    this.task = task;
    this.setTimer = timerApi.setTimer ?? globalThis.setTimeout.bind(globalThis);
    this.clearTimer = timerApi.clearTimer ?? globalThis.clearTimeout.bind(globalThis);
    this.intervalMs = 1000;
    this.generation = 0;
    this.active = false;
    this.inFlight = false;
    this.timer = null;
    this.triggerPending = false;
    this.controller = null;
  }

  start(intervalMs, { immediate = true } = {}) {
    if (!Number.isFinite(intervalMs) || intervalMs <= 0) {
      throw new RangeError("poll interval must be a positive finite number");
    }
    this.generation += 1;
    this.active = true;
    this.intervalMs = intervalMs;
    this.triggerPending = immediate;
    this.#clearScheduled();
    this.controller?.abort(new Error("poll lane generation replaced"));
    if (!this.inFlight) this.#schedule(immediate ? 0 : intervalMs);
  }

  stop() {
    this.generation += 1;
    this.active = false;
    this.triggerPending = false;
    this.#clearScheduled();
    this.controller?.abort(new Error("poll lane stopped"));
  }

  trigger() {
    if (!this.active) return;
    this.triggerPending = true;
    this.#clearScheduled();
    if (!this.inFlight) this.#schedule(0);
  }

  #clearScheduled() {
    if (this.timer !== null) this.clearTimer(this.timer);
    this.timer = null;
  }

  #schedule(delayMs) {
    if (!this.active || this.inFlight || this.timer !== null) return;
    const generation = this.generation;
    this.timer = this.setTimer(() => {
      this.timer = null;
      void this.#run(generation);
    }, delayMs);
  }

  async #run(generation) {
    if (!this.active || this.inFlight || generation !== this.generation) {
      if (this.active && !this.inFlight) this.#schedule(0);
      return;
    }
    this.inFlight = true;
    this.triggerPending = false;
    const controller = new AbortController();
    this.controller = controller;
    const ticket = Object.freeze({
      generation,
      isCurrent: () => this.active && generation === this.generation,
      signal: controller.signal,
    });
    try {
      await this.task(ticket);
    } finally {
      if (this.controller === controller) this.controller = null;
      this.inFlight = false;
      if (this.active) this.#schedule(this.triggerPending ? 0 : this.intervalMs);
    }
  }
}

export function hasActiveLifecycleOperation(operations) {
  return Array.isArray(operations) && operations.some((operation) => (
    typeof operation?.kind === "string" && operation.kind.startsWith("lifecycle.") &&
    ACTIVE_OPERATION_STATES.has(operation.state)
  ));
}

export class LifecycleDataGate {
  constructor({ pauseData, resumeData }) {
    if (typeof pauseData !== "function" || typeof resumeData !== "function") {
      throw new TypeError("lifecycle data gate requires pauseData and resumeData callbacks");
    }
    this.pauseData = pauseData;
    this.resumeData = resumeData;
    this.generation = null;
    this.localLeases = new Set();
    this.remoteActive = false;
    this.blocked = false;
  }

  reset(generation) {
    this.generation = generation;
    this.localLeases.clear();
    this.remoteActive = false;
    this.blocked = false;
  }

  begin(generation) {
    if (generation !== this.generation) return null;
    const lease = Object.freeze({ generation, token: Symbol("lifecycle-data-gate") });
    this.localLeases.add(lease);
    this.#reconcile();
    return lease;
  }

  end(lease, generation) {
    if (generation !== this.generation || lease?.generation !== generation) return false;
    const removed = this.localLeases.delete(lease);
    if (removed) this.#reconcile();
    return removed;
  }

  syncOperations(operations, generation) {
    if (generation !== this.generation) return false;
    this.remoteActive = hasActiveLifecycleOperation(operations);
    this.#reconcile();
    return true;
  }

  get localActive() { return this.localLeases.size > 0; }

  #reconcile() {
    const shouldBlock = this.localLeases.size > 0 || this.remoteActive;
    if (shouldBlock === this.blocked) return;
    this.blocked = shouldBlock;
    if (shouldBlock) this.pauseData();
    else this.resumeData();
  }
}

export class ApiProblem extends Error {
  constructor(status, code, message, retryable = false) {
    super(`${code}: ${message}`);
    this.status = status;
    this.code = code;
    this.retryable = retryable;
  }
}

export class DirectFastSimClient {
  constructor(baseUrl, { tokenVault = new MemoryBearerToken(), fetchImpl } = {}) {
    if (fetchImpl === undefined && typeof globalThis.fetch === "function") {
      fetchImpl = globalThis.fetch.bind(globalThis);
    }
    if (typeof fetchImpl !== "function") throw new TypeError("a fetch implementation is required");
    this.baseUrl = normalizeBackendBaseUrl(baseUrl);
    this.tokenVault = tokenVault;
    this.fetchImpl = fetchImpl;
    this.controllers = new Set();
    this.closed = false;
    this.setTimer = globalThis.setTimeout.bind(globalThis);
    this.clearTimer = globalThis.clearTimeout.bind(globalThis);
  }

  async request(path, options = {}, accepted = [200]) {
    if (this.closed) throw new ApiProblem(0, "client_closed", "This FastSim Server connection is closed");
    const {
      deadlineMs = requestDeadlineMs(path, options.method ?? "GET"),
      signal: externalSignal,
      ...fetchOptions
    } = options;
    if (!Number.isFinite(deadlineMs) || deadlineMs <= 0 || deadlineMs > MAX_REQUEST_DEADLINE_MS) {
      throw new RangeError(`request deadline must be between 1 and ${MAX_REQUEST_DEADLINE_MS} milliseconds`);
    }

    const controller = new AbortController();
    this.controllers.add(controller);
    let timedOut = false;
    const forwardExternalAbort = () => {
      controller.abort(externalSignal?.reason ?? new Error("request aborted by caller"));
    };
    if (externalSignal?.aborted) forwardExternalAbort();
    else externalSignal?.addEventListener("abort", forwardExternalAbort, { once: true });
    const timeout = this.setTimer(() => {
      timedOut = true;
      controller.abort(new Error("FastSim Server request deadline exceeded"));
    }, deadlineMs);
    let rejectOnAbort;
    const abortPromise = new Promise((_, reject) => {
      rejectOnAbort = () => reject(controller.signal.reason ?? new Error("FastSim Server request aborted"));
      controller.signal.addEventListener("abort", rejectOnAbort, { once: true });
    });

    try {
      if (controller.signal.aborted) throw controller.signal.reason;
      const response = await Promise.race([Promise.resolve(this.fetchImpl(
        buildApiUrl(this.baseUrl, path),
        directRequestOptions({ ...fetchOptions, signal: controller.signal }, this.tokenVault),
      )), abortPromise]);
      const contentType = response.headers.get("content-type") ?? "";
      const body = await Promise.race([
        contentType.includes("json") ? response.json() : response.arrayBuffer(),
        abortPromise,
      ]);
      if (!accepted.includes(response.status)) {
        const error = body?.error ?? {};
        throw new ApiProblem(
          response.status,
          error.code ?? "http_error",
          error.message ?? `HTTP ${response.status}`,
          error.retryable,
        );
      }
      return { response, body };
    } catch (error) {
      if (error instanceof ApiProblem) throw error;
      if (timedOut) {
        throw new ApiProblem(0, "request_timeout", `FastSim Server request exceeded ${deadlineMs} ms`, true);
      }
      if (controller.signal.aborted) {
        throw new ApiProblem(0, "request_aborted", "FastSim Server request was aborted", true);
      }
      throw new ApiProblem(
        0,
        "network_error",
        `Cannot reach FastSim Server at ${this.baseUrl}: ${error?.message ?? "network request failed"}`,
        true,
      );
    } finally {
      this.clearTimer(timeout);
      externalSignal?.removeEventListener("abort", forwardExternalAbort);
      controller.signal.removeEventListener("abort", rejectOnAbort);
      this.controllers.delete(controller);
    }
  }

  abortAll(reason = new Error("FastSim Server connection invalidated")) {
    for (const controller of this.controllers) controller.abort(reason);
  }

  close() {
    this.closed = true;
    this.abortAll(new Error("FastSim Server connection closed"));
  }
}

async function request(path, options = {}, accepted = [200]) {
  if (!runtime.client || !runtime.connected) throw new ApiProblem(0, "disconnected", "Connect to a FastSim Server first");
  return runtime.client.request(path, options, accepted);
}

async function jsonGet(path, accepted = [200], options = {}) {
  return (await request(path, options, accepted)).body;
}

async function jsonPost(path, body = null, idempotencyKey = null) {
  const headers = {};
  const options = { method: "POST", headers };
  if (body !== null) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;
  return (await request(path, options, [202])).body;
}

function byId(id) { return document.getElementById(id); }

function replaceWithEmptyRow(body, columnCount, message) {
  const row = document.createElement("tr");
  const cell = document.createElement("td");
  cell.colSpan = columnCount;
  cell.className = "empty";
  cell.textContent = message;
  row.append(cell);
  body.replaceChildren(row);
}

const runtime = {
  connected: false,
  serverLive: false,
  client: null,
  backendBaseUrl: null,
  tokenVault: new MemoryBearerToken(),
  connectionGeneration: 0,
  applicationOpened: false,
  lifecycle: "cold",
  capabilities: null,
  targets: [],
  sceneCatalog: null,
  sceneState: null,
  controlState: null,
  previousClock: null,
  cameraUrl: null,
  pollCounter: 0,
  lastPluginInstances: [],
  lastConnectionError: null,
  lifecycleDataGate: null,
};

let pollingLanes = null;

runtime.lifecycleDataGate = new LifecycleDataGate({
  pauseData: () => {
    stopLifecycleSensitivePolling();
    updateControlAvailability();
  },
  resumeData: () => {
    ensureRunPolling();
    ensureDataPolling();
    updateControlAvailability();
  },
});
runtime.lifecycleDataGate.reset(runtime.connectionGeneration);

function ticketCurrent(ticket) { return ticket === null || ticket === undefined || ticket.isCurrent(); }

function connectionCurrent(generation) {
  return runtime.connected && generation === runtime.connectionGeneration;
}

function ticketRequestOptions(ticket) {
  return ticket?.signal ? { signal: ticket.signal } : {};
}

function dataPlaneRuntimeSnapshot() {
  return {
    hidden: document.hidden,
    connected: runtime.connected,
    serverLive: runtime.serverLive,
    applicationOpened: runtime.applicationOpened,
    lifecycle: runtime.lifecycle,
    lifecycleBlocked: runtime.lifecycleDataGate.blocked,
  };
}

function getPollingLanes() {
  if (pollingLanes === null) {
    pollingLanes = {
      connection: new SingleFlightPollLane(pollConnection),
      run: new SingleFlightPollLane(pollRunStatus),
      operations: new SingleFlightPollLane(pollOperations),
      simulation: new SingleFlightPollLane(pollSimulation),
      camera: new SingleFlightPollLane(pollCamera),
    };
  }
  return pollingLanes;
}

function appendEvent(message, kind = "") {
  const item = document.createElement("li");
  item.textContent = `${new Date().toLocaleTimeString()}  ${message}`;
  if (kind) item.className = kind;
  const log = byId("eventLog");
  log.prepend(item);
  while (log.children.length > 80) log.lastElementChild.remove();
}

function badge(element, text, kind) {
  element.textContent = text;
  element.className = `badge ${kind}`;
}

function updateControlAvailability() {
  for (const button of document.querySelectorAll("[data-action]")) {
    if (!runtime.connected || !runtime.serverLive) button.disabled = true;
    else if (runtime.lifecycleDataGate.blocked) button.disabled = true;
    else if (runtime.lifecycle === "closed") button.disabled = true;
    else if (runtime.lifecycle === "stopped" || runtime.lifecycle === "failed") {
      button.disabled = button.dataset.action !== "close";
    } else button.disabled = false;
  }
  byId("submitTrackButton").disabled = !(
    runtime.connected && runtime.serverLive && runtime.applicationOpened &&
    !runtime.lifecycleDataGate.blocked &&
    DATA_READY_LIFECYCLE_STATES.has(runtime.lifecycle) && runtime.targets.length &&
    byId("startValues").value.trim()
  );
}

function clearSimulationView(message = "Connect to a FastSim Server to receive scene-camera frames.") {
  stopDataPolling();
  runtime.applicationOpened = false;
  runtime.lifecycle = "cold";
  runtime.capabilities = null;
  runtime.targets = [];
  runtime.sceneCatalog = null;
  runtime.sceneState = null;
  runtime.controlState = null;
  runtime.previousClock = null;
  byId("runName").textContent = "—";
  byId("backend").textContent = "backend —";
  byId("lifecycle").textContent = "cold";
  byId("runId").textContent = "Run ID —";
  byId("tick").textContent = "—";
  byId("simTime").textContent = "sim time —";
  byId("fps").textContent = "—";
  byId("rtf").textContent = "—";
  byId("pluginHostState").textContent = "—";
  byId("pluginCount").textContent = "0 instances";
  badge(byId("sceneState"), "Waiting", "neutral");
  badge(byId("controlSupport"), "Waiting", "neutral");
  replaceWithEmptyRow(byId("entityRows"), 3, "No live scene state.");
  replaceWithEmptyRow(byId("operationRows"), 4, "No operations.");
  updateControlAvailability();
  resetCamera(message);
}

async function pollConnection(ticket = null) {
  if (!runtime.connected) return;
  const connectionGeneration = runtime.connectionGeneration;
  const requestOptions = ticketRequestOptions(ticket);
  try {
    const [live, ready] = await Promise.all([
      request("/health/live", requestOptions),
      request("/health/ready", requestOptions, [200, 503]),
    ]);
    if (!ticketCurrent(ticket) || !runtime.connected || connectionGeneration !== runtime.connectionGeneration) return;
    runtime.serverLive = live.response.status === 200;
    runtime.applicationOpened = ready.body?.application_opened === true;
    runtime.lastConnectionError = null;
    badge(byId("liveState"), "Live", "online");
    badge(
      byId("readyState"),
      ready.response.status === 200 ? "Ready" : "Run not ready",
      ready.response.status === 200 ? "online" : "warning",
    );
    badge(
      byId("connectionBadge"),
      ready.response.status === 200 ? "Connected · ready" : "Connected · cold",
      ready.response.status === 200 ? "online" : "warning",
    );
    updateControlAvailability();
    ensureControlPlanePolling();
    if (dataPlanePollingAllowed(dataPlaneRuntimeSnapshot())) ensureDataPolling();
    else stopDataPolling();
  } catch (error) {
    if (!ticketCurrent(ticket) || !runtime.connected || connectionGeneration !== runtime.connectionGeneration) return;
    const wasLive = runtime.serverLive;
    runtime.serverLive = false;
    runtime.applicationOpened = false;
    runtime.lifecycle = "cold";
    byId("lifecycle").textContent = "cold";
    const connectionLabel = error?.status === 401
      ? "Authentication failed"
      : error?.code === "browser_origin_forbidden"
        ? "Origin rejected"
        : error?.status === 426
          ? "TLS required"
          : "Server unreachable";
    badge(byId("liveState"), connectionLabel, "offline");
    badge(byId("readyState"), "Unknown", "offline");
    badge(byId("connectionBadge"), connectionLabel, "offline");
    stopDataPolling();
    updateControlAvailability();
    if (wasLive || runtime.lastConnectionError !== error.message) {
      appendEvent(`${wasLive ? "Connection lost" : "Connection failed"}: ${error.message}`, "error");
    }
    runtime.lastConnectionError = error.message;
  }
}

async function pollSimulation(ticket = null) {
  if (!dataPlanePollingAllowed(dataPlaneRuntimeSnapshot())) return;
  runtime.pollCounter += 1;
  const requestOptions = ticketRequestOptions(ticket);
  try {
    await pollPlugins(ticket);
    if (!ticketCurrent(ticket)) return;

    const [stateResult, controlResult, sceneResult] = await Promise.allSettled([
      jsonGet("/api/v1/state", [200], requestOptions),
      jsonGet("/api/v1/control/state?timeout_s=2", [200], requestOptions),
      jsonGet("/api/v1/scene/state", [200], requestOptions),
    ]);
    if (!ticketCurrent(ticket)) return;
    if (stateResult.status === "fulfilled") renderState(stateResult.value);
    else reportUnsupported("State", stateResult.reason);
    if (controlResult.status === "fulfilled") {
      runtime.controlState = controlResult.value;
      renderControlState();
    } else if (controlResult.reason?.status !== 501) {
      appendEvent(`Control state: ${controlResult.reason.message}`, "error");
    }
    if (sceneResult.status === "fulfilled") {
      runtime.sceneState = sceneResult.value;
      await ensureSceneCatalog(ticket);
      if (!ticketCurrent(ticket)) return;
      renderScene();
    } else {
      badge(byId("sceneState"), sceneResult.reason?.status === 501 ? "Unsupported" : "Unavailable", "warning");
    }
    await ensureCapabilitiesAndTargets(ticket);
  } catch (error) {
    if (!ticketCurrent(ticket)) return;
    appendEvent(`Data polling: ${error.message}`, "error");
  }
}

async function pollRunStatus(ticket = null, connectionGeneration = runtime.connectionGeneration) {
  if (
    !runtime.connected || !runtime.serverLive ||
    (runtime.lifecycleDataGate.blocked && ticket !== null)
  ) return null;
  try {
    const run = await jsonGet("/api/v1/run", [200], ticketRequestOptions(ticket));
    if (!ticketCurrent(ticket) || !connectionCurrent(connectionGeneration)) return null;
    renderRun(run);
    if (dataPlanePollingAllowed(dataPlaneRuntimeSnapshot())) ensureDataPolling();
    else stopDataPolling();
    return run;
  } catch (error) {
    if (!ticketCurrent(ticket) || !connectionCurrent(connectionGeneration)) return null;
    appendEvent(`Run status: ${error.message}`, "error");
    return null;
  }
}

function renderRun(run) {
  runtime.lifecycle = run.lifecycle_state ?? "unknown";
  byId("lifecycle").textContent = runtime.lifecycle;
  byId("runName").textContent = run.name ?? "Run";
  byId("backend").textContent = `backend ${run.backend ?? "—"}`;
  byId("runId").textContent = `Run ID ${run.run_id ?? "—"}`;
  updateControlAvailability();
}

function renderState(payload) {
  byId("rawState").textContent = JSON.stringify(payload, null, 2).slice(0, 30000);
  const clock = extractClock(payload);
  if (!clock) {
    badge(byId("connectionBadge"), "Invalid state clock", "offline");
    return;
  }
  const performance = computePerformance(runtime.previousClock, clock, performanceNow());
  runtime.previousClock = performance.sample;
  byId("tick").textContent = String(clock.tick);
  byId("simTime").textContent = `sim time ${clock.simTime.toFixed(3)} s`;
  byId("fps").textContent = performance.tickFps === null ? "—" : performance.tickFps.toFixed(1);
  byId("rtf").textContent = performance.realTimeFactor === null ? "—" : `${performance.realTimeFactor.toFixed(2)}×`;
}

function renderControlState() {
  refreshObservedStartValues();
  const clock = extractClock(runtime.controlState?.state?.world);
  const suffix = clock ? ` · control tick ${clock.tick}` : "";
  badge(byId("controlSupport"), `${runtime.targets.length} targets${suffix}`, "online");
}

function performanceNow() { return typeof performance === "undefined" ? Date.now() : performance.now(); }

async function ensureCapabilitiesAndTargets(ticket = null) {
  const requestOptions = ticketRequestOptions(ticket);
  if (runtime.capabilities === null) {
    const capabilities = await jsonGet("/api/v1/capabilities", [200], requestOptions);
    if (!ticketCurrent(ticket)) return;
    runtime.capabilities = capabilities;
  }
  if (runtime.targets.length === 0 && runtime.capabilities?.writes?.control !== false) {
    const targetPayload = await jsonGet("/api/v1/control/targets", [200], requestOptions);
    if (!ticketCurrent(ticket)) return;
    runtime.targets = targetPayload.targets ?? [];
    renderTargets();
  }
  const supported = runtime.capabilities?.writes?.control !== false;
  badge(byId("controlSupport"), supported ? `${runtime.targets.length} targets` : "Unsupported", supported ? "online" : "warning");
  updateControlAvailability();
}

async function ensureSceneCatalog(ticket = null) {
  const generation = runtime.sceneState?.state?.generation;
  if (runtime.sceneCatalog?.generation === generation) return;
  const catalog = await jsonGet(
    "/api/v1/scene/catalog?offset=0&limit=500",
    [200],
    ticketRequestOptions(ticket),
  );
  if (!ticketCurrent(ticket)) return;
  runtime.sceneCatalog = catalog;
}

function renderScene() {
  const rows = normalizeScene(runtime.sceneCatalog, runtime.sceneState);
  badge(byId("sceneState"), `${rows.length} entities`, rows.length ? "online" : "neutral");
  if (!rows.length) {
    replaceWithEmptyRow(byId("entityRows"), 3, "No published entity state.");
    return;
  }
  byId("entityRows").replaceChildren(...rows.map((row) => {
    const tr = document.createElement("tr");
    const identity = document.createElement("td");
    identity.textContent = `${row.kind} / ${row.entityId}`;
    const pose = document.createElement("td");
    pose.textContent = row.pose?.xyz_m?.map((value) => Number(value).toFixed(3)).join(", ") ?? "—";
    const joints = document.createElement("td");
    joints.textContent = row.articulation
      ? row.articulation.joint_ids.map((name, index) => `${name}=${Number(row.articulation.positions[index]).toFixed(3)} ${row.articulation.position_units[index]}`).join(" · ")
      : "—";
    tr.append(identity, pose, joints);
    return tr;
  }));
  refreshObservedStartValues();
}

function renderTargets() {
  const select = byId("targetSelect");
  select.replaceChildren();
  if (!runtime.targets.length) {
    select.add(new Option("No controllable robot, articulation, or object", ""));
    renderSpaces();
    return;
  }
  runtime.targets.forEach((target, index) => {
    select.add(new Option(`${target.entity_id} / ${target.resource_group}`, String(index)));
  });
  select.value = "0";
  renderSpaces();
}

function selectedTarget() {
  const index = Number(byId("targetSelect").value);
  return Number.isInteger(index) ? runtime.targets[index] : null;
}

function selectedSpace() {
  const target = selectedTarget();
  const index = Number(byId("spaceSelect").value);
  return target && Number.isInteger(index) ? target.command_spaces?.[index] : null;
}

function renderSpaces() {
  const target = selectedTarget();
  const select = byId("spaceSelect");
  select.replaceChildren();
  if (!target?.command_spaces?.length) {
    select.add(new Option("No portable command space", ""));
    byId("targetDescriptor").textContent = "This entity does not advertise a portable physical control target.";
    return;
  }
  target.command_spaces.forEach((space, index) => select.add(new Option(space.command_space_id, String(index))));
  select.value = "0";
  updateTargetEditor();
}

function updateTargetEditor() {
  const target = selectedTarget();
  const space = selectedSpace();
  if (!target || !space) return;
  const axisCount = space.axes?.length ?? 0;
  byId("targetValues").value = Array(axisCount).fill("0").join(", ");
  byId("targetDescriptor").textContent = JSON.stringify({
    entity_id: target.entity_id,
    resource_group: target.resource_group,
    command_space: space.command_space_id,
    axes: space.axes,
    controllers: space.controller_ids,
  }, null, 2);
  refreshObservedStartValues();
}

function refreshObservedStartValues() {
  const target = selectedTarget();
  const space = selectedSpace();
  if (!target || !space) return;
  const values = observedStartValues(runtime.controlState, target, space);
  if (values !== null) {
    byId("startValues").value = values.map((value) => Number(value).toFixed(6)).join(", ");
    byId("startValues").placeholder = "latest values from /api/v1/control/state";
  } else if (!byId("startValues").matches(":focus")) {
    byId("startValues").value = "";
    byId("startValues").placeholder = "unavailable; enter verified current values";
  }
  updateControlAvailability();
}

async function submitTrack() {
  const connectionGeneration = runtime.connectionGeneration;
  try {
    const payload = buildTrackRequest(
      selectedTarget(),
      selectedSpace(),
      byId("startValues").value,
      byId("targetValues").value,
      byId("trackDuration").value,
      byId("preemptControl").checked,
    );
    const submitted = await jsonPost("/api/v1/control/tracks", payload, `web-track-${crypto.randomUUID()}`);
    if (!connectionCurrent(connectionGeneration)) return;
    appendEvent(`Track accepted as ${submitted.operation_id}`, "success");
    void watchOperation(submitted.operation_id, connectionGeneration);
  } catch (error) {
    if (!connectionCurrent(connectionGeneration)) return;
    appendEvent(`Track rejected: ${error.message}`, "error");
  }
}

async function lifecycleAction(action) {
  if (action === "close" && !window.confirm("Terminally close this immutable Run? It cannot be reopened.")) return;
  const connectionGeneration = runtime.connectionGeneration;
  const gateLease = runtime.lifecycleDataGate.begin(connectionGeneration);
  if (gateLease === null) return;
  let acceptedKind = null;
  let reachedTerminal = false;
  try {
    const body = action === "step" ? { count: 1 } : null;
    const key = action === "close" ? `web-close-${crypto.randomUUID()}` : null;
    const submitted = await jsonPost(`/api/v1/run/${action}`, body, key);
    if (!connectionCurrent(connectionGeneration)) return;
    runtime.applicationOpened = true;
    acceptedKind = `lifecycle.${action}`;
    appendEvent(`${action} accepted as ${submitted.operation_id}`, "success");
    const operation = await watchOperation(submitted.operation_id, connectionGeneration);
    if (operation !== null && connectionCurrent(connectionGeneration)) {
      await pollRunStatus(null, connectionGeneration);
      reachedTerminal = true;
    }
  } catch (error) {
    if (!connectionCurrent(connectionGeneration)) return;
    appendEvent(`${action} failed: ${error.message}`, "error");
  } finally {
    if (acceptedKind !== null && !reachedTerminal && connectionCurrent(connectionGeneration)) {
      runtime.lifecycleDataGate.syncOperations(
        [{ kind: acceptedKind, state: "running" }],
        connectionGeneration,
      );
    }
    runtime.lifecycleDataGate.end(gateLease, connectionGeneration);
  }
}

async function watchOperation(operationId, connectionGeneration = runtime.connectionGeneration) {
  while (connectionCurrent(connectionGeneration)) {
    if (document.hidden) {
      await delay(500);
      continue;
    }
    try {
      const operation = await jsonGet(`/api/v1/operations/${encodeURIComponent(operationId)}`);
      if (!connectionCurrent(connectionGeneration)) return null;
      await pollOperations(null, connectionGeneration);
      if (!connectionCurrent(connectionGeneration)) return null;
      if (TERMINAL_OPERATION_STATES.has(operation.state)) {
        appendEvent(`${operation.kind} ${operation.state}`, operation.state === "succeeded" ? "success" : "error");
        return operation;
      }
    } catch (error) {
      if (!connectionCurrent(connectionGeneration)) return null;
      appendEvent(`Operation polling failed: ${error.message}`, "error");
      return null;
    }
    await delay(150);
  }
  return null;
}

async function pollOperations(ticket = null, connectionGeneration = runtime.connectionGeneration) {
  if (!runtime.connected || !runtime.serverLive) return;
  try {
    const payload = await jsonGet(
      "/api/v1/operations?offset=0&limit=200",
      [200],
      ticketRequestOptions(ticket),
    );
    if (!ticketCurrent(ticket) || !connectionCurrent(connectionGeneration)) return;
    const operations = payload.operations ?? [];
    if (
      runtime.lifecycleDataGate.remoteActive && !runtime.lifecycleDataGate.localActive &&
      !hasActiveLifecycleOperation(operations)
    ) {
      await pollRunStatus(null, connectionGeneration);
      if (!ticketCurrent(ticket) || !connectionCurrent(connectionGeneration)) return;
    }
    runtime.lifecycleDataGate.syncOperations(operations, connectionGeneration);
    renderOperations(operations);
  } catch (error) {
    if (!ticketCurrent(ticket) || !connectionCurrent(connectionGeneration)) return;
    appendEvent(`Operations: ${error.message}`, "error");
  }
}

function renderOperations(operations) {
  if (!operations.length) {
    replaceWithEmptyRow(byId("operationRows"), 4, "No operations.");
    return;
  }
  byId("operationRows").replaceChildren(...operations.map((operation) => {
    const tr = document.createElement("tr");
    const kind = document.createElement("td");
    kind.textContent = operation.kind;
    const state = document.createElement("td");
    state.textContent = operation.state;
    const identifier = document.createElement("td");
    const code = document.createElement("code");
    code.textContent = `${operation.operation_id.slice(0, 12)}…`;
    identifier.append(code);
    const action = document.createElement("td");
    if (ACTIVE_OPERATION_STATES.has(operation.state)) {
      const cancel = document.createElement("button");
      cancel.className = "compact danger secondary";
      cancel.textContent = "Cancel";
      cancel.addEventListener("click", () => void cancelOperation(operation.operation_id));
      action.append(cancel);
    }
    tr.append(kind, state, identifier, action);
    return tr;
  }));
}

async function cancelOperation(operationId) {
  const connectionGeneration = runtime.connectionGeneration;
  try {
    const operation = (await request(`/api/v1/operations/${encodeURIComponent(operationId)}`, { method: "DELETE" })).body;
    if (!connectionCurrent(connectionGeneration)) return;
    appendEvent(`Cancellation requested: ${operation.operation_id}`, "success");
    void watchOperation(operation.operation_id, connectionGeneration);
  } catch (error) {
    if (!connectionCurrent(connectionGeneration)) return;
    appendEvent(`Cancellation failed: ${error.message}`, "error");
  }
}

async function pollPlugins(ticket = null) {
  if (runtime.pollCounter % 4 !== 1) return;
  const requestOptions = ticketRequestOptions(ticket);
  try {
    const hostPayload = await jsonGet("/api/v1/plugins/status", [200], requestOptions);
    const host = hostPayload.status;
    const instances = host?.instances ?? [];
    const exactStatuses = await Promise.all(instances.slice(0, 32).map(async (instance) => {
      const name = encodeURIComponent(instance.instance);
      return jsonGet(`/api/v1/plugins/${name}/status`, [200], requestOptions);
    }));
    if (!ticketCurrent(ticket)) return;
    runtime.lastPluginInstances = exactStatuses;
    byId("pluginHostState").textContent = host?.state ?? "unavailable";
    byId("pluginCount").textContent = `${instances.length} instances · exact status ${runtime.lastPluginInstances.length}`;
  } catch (error) {
    if (!ticketCurrent(ticket)) return;
    byId("pluginHostState").textContent = error.status === 501 ? "unsupported" : "unavailable";
    byId("pluginCount").textContent = "0 instances";
  }
}

async function pollCamera(ticket = null) {
  if (!dataPlanePollingAllowed(dataPlaneRuntimeSnapshot()) || !byId("cameraEnabled").checked) return;
  const entity = byId("cameraEntity").value.trim();
  if (!/^sensors\.[A-Za-z][A-Za-z0-9_-]{0,127}$/.test(entity)) {
    resetCamera("Sensor ID must look like sensors.overview.");
    badge(byId("cameraState"), "Invalid entity", "offline");
    return;
  }
  try {
    const { response, body } = await request(
      `/api/v1/cameras/${entity}/png?timeout_s=3`,
      ticketRequestOptions(ticket),
    );
    if (!ticketCurrent(ticket)) return;
    const size = pngDimensions(body);
    if (size.width !== 1280 || size.height !== 720) {
      throw new Error(`expected 1280×720, received ${size.width}×${size.height}`);
    }
    const runId = response.headers.get("x-fastsim-run-id");
    const responseEntity = response.headers.get("x-fastsim-entity-id");
    if (!runId || responseEntity !== entity) throw new Error("camera identity headers are missing or inconsistent");
    if (runtime.cameraUrl) URL.revokeObjectURL(runtime.cameraUrl);
    runtime.cameraUrl = URL.createObjectURL(new Blob([body], { type: "image/png" }));
    byId("cameraImage").src = runtime.cameraUrl;
    byId("cameraImage").classList.add("visible");
    byId("cameraPlaceholder").hidden = true;
    badge(byId("cameraState"), "Live 1280×720", "online");
    byId("cameraMeta").textContent = `${runId} · ${entity} · generation ${response.headers.get("x-fastsim-generation")} · tick ${response.headers.get("x-fastsim-tick")}`;
  } catch (error) {
    if (!ticketCurrent(ticket)) return;
    resetCamera(error.status === 501 ? "Scene-camera PNG is unsupported by this Run." : error.message);
    badge(byId("cameraState"), error.status === 501 ? "Unsupported" : "Unavailable", "warning");
  }
}

function resetCamera(message) {
  if (runtime.cameraUrl) URL.revokeObjectURL(runtime.cameraUrl);
  runtime.cameraUrl = null;
  byId("cameraImage").removeAttribute("src");
  byId("cameraImage").classList.remove("visible");
  byId("cameraPlaceholder").hidden = false;
  byId("cameraPlaceholder").textContent = message;
  byId("cameraMeta").textContent = "No frame received.";
}

function reportUnsupported(label, error) {
  if (error?.status === 501) appendEvent(`${label} is unsupported by this Run.`);
  else appendEvent(`${label}: ${error?.message ?? error}`, "error");
}

function delay(milliseconds) { return new Promise((resolve) => setTimeout(resolve, milliseconds)); }

function pollingIntervals() {
  const stateHz = clampRate(byId("stateRate").value, 0.2, 10, 2);
  const cameraHz = clampRate(byId("cameraRate").value, 0.1, 5, 1);
  byId("stateRate").value = String(stateHz);
  byId("cameraRate").value = String(cameraHz);
  return { stateMs: 1000 / stateHz, cameraMs: 1000 / cameraHz };
}

function stopDataPolling() {
  if (pollingLanes === null) return;
  pollingLanes.simulation.stop();
  pollingLanes.camera.stop();
}

function stopLifecycleSensitivePolling() {
  if (pollingLanes !== null) pollingLanes.run.stop();
  stopDataPolling();
}

function stopAllPolling() {
  if (pollingLanes === null) return;
  pollingLanes.connection.stop();
  pollingLanes.run.stop();
  pollingLanes.operations.stop();
  stopDataPolling();
}

function ensureControlPlanePolling() {
  if (document.hidden || !runtime.connected || !runtime.serverLive) return;
  const lanes = getPollingLanes();
  ensureRunPolling();
  if (!lanes.operations.active) lanes.operations.start(250);
}

function ensureRunPolling() {
  if (
    document.hidden || !runtime.connected || !runtime.serverLive ||
    runtime.lifecycleDataGate.blocked
  ) return;
  const lanes = getPollingLanes();
  if (!lanes.run.active) lanes.run.start(1000);
}

function ensureDataPolling() {
  if (!dataPlanePollingAllowed(dataPlaneRuntimeSnapshot())) return;
  const lanes = getPollingLanes();
  const intervals = pollingIntervals();
  if (!lanes.simulation.active) lanes.simulation.start(intervals.stateMs);
  if (byId("cameraEnabled").checked && !lanes.camera.active) {
    lanes.camera.start(intervals.cameraMs);
  }
}

function restartPolling() {
  stopAllPolling();
  if (document.hidden || !runtime.connected) return;
  const lanes = getPollingLanes();
  const intervals = pollingIntervals();
  lanes.connection.start(1000);
  if (runtime.serverLive) {
    if (!runtime.lifecycleDataGate.blocked) lanes.run.start(1000);
    lanes.operations.start(250);
  }
  if (dataPlanePollingAllowed(dataPlaneRuntimeSnapshot())) {
    lanes.simulation.start(intervals.stateMs);
    if (byId("cameraEnabled").checked) lanes.camera.start(intervals.cameraMs);
  }
}

function renderConnectionControls() {
  byId("connectButton").disabled = runtime.connected;
  byId("disconnectButton").disabled = !runtime.connected;
  byId("backendUrl").disabled = runtime.connected;
  byId("bearerToken").disabled = runtime.connected;
  byId("tokenState").textContent = runtime.tokenVault.configured
    ? "Bearer token held in memory"
    : "No bearer token";
  byId("processSummary").textContent = runtime.connected && runtime.backendBaseUrl
    ? runtime.backendBaseUrl
    : "No FastSim Server selected";
  updateControlAvailability();
}

async function connectBackend() {
  stopAllPolling();
  runtime.client?.close();
  try {
    captureBearerToken(byId("bearerToken"), runtime.tokenVault);
    const baseUrl = normalizeBackendBaseUrl(byId("backendUrl").value, window.location.protocol);
    runtime.backendBaseUrl = persistBackendBaseUrl(window.localStorage, baseUrl);
    runtime.client = new DirectFastSimClient(baseUrl, { tokenVault: runtime.tokenVault });
    runtime.connected = true;
    runtime.serverLive = false;
    runtime.applicationOpened = false;
    runtime.lifecycle = "cold";
    runtime.connectionGeneration += 1;
    runtime.lifecycleDataGate.reset(runtime.connectionGeneration);
    badge(byId("connectionBadge"), "Connecting…", "warning");
    badge(byId("liveState"), "Checking", "neutral");
    badge(byId("readyState"), "Checking", "neutral");
    renderConnectionControls();
    appendEvent(`Connecting directly to ${baseUrl}.`);
    await pollConnection();
    if (runtime.connected) restartPolling();
  } catch (error) {
    runtime.client?.close();
    runtime.tokenVault.clear();
    runtime.client = null;
    runtime.connected = false;
    runtime.serverLive = false;
    badge(byId("connectionBadge"), "Disconnected", "offline");
    appendEvent(`Connection rejected: ${error.message}`, "error");
    renderConnectionControls();
  }
}

function disconnectBackend() {
  const previous = runtime.backendBaseUrl;
  disconnectDirectTransport(byId("bearerToken"), runtime.tokenVault, () => {
    stopAllPolling();
    runtime.connectionGeneration += 1;
    runtime.lifecycleDataGate.reset(runtime.connectionGeneration);
    runtime.connected = false;
    runtime.client?.close();
  });
  runtime.serverLive = false;
  runtime.lastConnectionError = null;
  runtime.applicationOpened = false;
  runtime.client = null;
  badge(byId("connectionBadge"), "Disconnected", "offline");
  badge(byId("liveState"), "Not connected", "neutral");
  badge(byId("readyState"), "Not connected", "neutral");
  clearSimulationView("Client disconnected. The FastSim Run was not stopped or closed.");
  renderConnectionControls();
  appendEvent(`Disconnected from ${previous ?? "FastSim Server"}. The simulation was left unchanged.`, "success");
}

function bootstrap() {
  clearSimulationView();
  byId("backendUrl").value = loadPersistedBackendBaseUrl(window.localStorage);
  renderConnectionControls();
  byId("connectButton").addEventListener("click", () => void connectBackend());
  byId("disconnectButton").addEventListener("click", disconnectBackend);
  for (const button of document.querySelectorAll("[data-action]")) {
    button.addEventListener("click", () => void lifecycleAction(button.dataset.action));
  }
  byId("targetSelect").addEventListener("change", renderSpaces);
  byId("spaceSelect").addEventListener("change", updateTargetEditor);
  byId("startValues").addEventListener("input", updateControlAvailability);
  byId("submitTrackButton").addEventListener("click", () => void submitTrack());
  byId("refreshOperationsButton").addEventListener("click", () => void pollOperations());
  byId("clearEventsButton").addEventListener("click", () => { byId("eventLog").replaceChildren(); });
  byId("stateRate").addEventListener("change", restartPolling);
  byId("cameraRate").addEventListener("change", restartPolling);
  byId("cameraEnabled").addEventListener("change", () => {
    if (!byId("cameraEnabled").checked) {
      getPollingLanes().camera.stop();
      resetCamera("Camera polling is disabled.");
    } else {
      ensureDataPolling();
      getPollingLanes().camera.trigger();
    }
  });
  document.addEventListener("visibilitychange", restartPolling);
  window.addEventListener("beforeunload", () => {
    stopAllPolling();
    runtime.client?.close();
    runtime.tokenVault.clear();
    if (runtime.cameraUrl) URL.revokeObjectURL(runtime.cameraUrl);
  });
}

function renderEmbeddingBlocked() {
  const panel = byId("embeddingBlocked");
  document.querySelector("main").replaceChildren(panel);
  panel.classList.add("toolbar");
  panel.hidden = false;
  badge(byId("connectionBadge"), "Embedded page blocked", "offline");
  byId("processSummary").textContent = "Open this control plane in a top-level tab";
}

if (typeof document !== "undefined") {
  if (isTopLevelBrowsingContext(window)) bootstrap();
  else renderEmbeddingBlocked();
}
