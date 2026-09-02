import {
  MEDIA_SIGNAL_SCHEMA,
  REALTIME_CHANNELS,
  REALTIME_SCHEMA,
  RUN_SCOPED_CHANNELS,
  RealtimeMediaClient,
  RealtimeSessionClient,
  chooseTransportPlan,
  normalizeTransportCapabilities,
} from "./realtime.mjs";
import {
  BoundedTimeSeries,
  drawTimeSeriesChart,
  jointCurveOptions,
  normalizeProcessMetrics,
} from "./live_charts.mjs";

export {
  RealtimeMediaClient,
  RealtimeSessionClient,
  RealtimeStreamStore,
  applyJsonPatch,
  buildRealtimeTicketRequest,
  buildWebSocketUrl,
  chooseTransportPlan,
  normalizeRealtimeTicket,
  normalizeTransportCapabilities,
  reconnectDelayMs,
} from "./realtime.mjs";

const TERMINAL_OPERATION_STATES = new Set(["succeeded", "failed", "cancelled"]);
const ACTIVE_OPERATION_STATES = new Set(["queued", "running", "cancellation_requested"]);
const DATA_READY_LIFECYCLE_STATES = new Set(["prepared", "running", "paused"]);
const BACKEND_URL_STORAGE_KEY = "fastsim.web.backend_url.v1";
const BEARER_TOKEN_STORAGE_KEY = "fastsim.web.bearer_token.v1";
const CONFIG_PATH_STORAGE_KEY = "fastsim.web.config_path.v1";
const BEARER_TOKEN_PATTERN = /^[-A-Za-z0-9._~+\/]+={0,}$/;
const HEALTH_REQUEST_DEADLINE_MS = 10_000;
const CAMERA_REQUEST_DEADLINE_MS = 10_000;
const QUERY_REQUEST_DEADLINE_MS = 40_000;
const MUTATION_REQUEST_DEADLINE_MS = 3_605_000;
const MAX_REQUEST_DEADLINE_MS = 86_405_000;
const LAUNCH_STATUS_SCHEMA = "fastsim-launch-status/1";
const LAUNCH_REQUEST_SCHEMA = "fastsim-run-launch/1";
const LAUNCH_SLOT_STATES = new Set(["idle", "launching", "active", "closing", "quarantined"]);
const LAUNCH_TARGET_STATES = new Set(["open", "prepared", "running"]);
const CONFIG_FILE_FORMATS = new Set([".yaml", ".yml", ".json", ".toml"]);
const ARTIFACT_TYPES = new Set(["recording", "video", "data", "table", "image", "text", "log", "report"]);
const ARTIFACT_PATH_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}(\/[A-Za-z0-9][A-Za-z0-9._-]{0,127})*$/;
const TEXT_PREVIEW_BYTES = 1024 * 1024;
const BLOB_DOWNLOAD_BYTES = 64 * 1024 * 1024;
const ARTIFACT_DOWNLOAD_CHUNK_BYTES = 16 * 1024 * 1024;
const LAUNCH_ROOT_PATTERN = /^[A-Za-z][A-Za-z0-9_-]{0,63}$/;
const CAMERA_ENTITY_PATTERN = /^sensors\.[A-Za-z][A-Za-z0-9_-]{0,127}$/;
const SERVER_LOG_LEVELS = new Set(["debug", "info", "warning", "error"]);
const CONTROL_APPLIED_BATCH_SCHEMA = "fastsim-control-applied-batch/1";
const LIVE_CHART_HISTORY_LIMIT = 600;
const RUN_SCOPED_STREAMS = Object.freeze([
  "state",
  "scene/scenario",
  "scene/catalog",
  "scene/state",
  "control_state",
  "control_applied",
  "plugin/status",
  "plugin/event",
]);
const LIFECYCLE_ACTIONS_BY_STATE = Object.freeze({
  open: new Set(["prepare", "close"]),
  prepared: new Set(["start", "reset", "close"]),
  running: new Set(["pause", "reset", "stop", "close"]),
  paused: new Set(["resume", "step", "reset", "stop", "close"]),
  stopped: new Set(["close"]),
  failed: new Set(["close"]),
});
const KNOWN_LIFECYCLE_ACTIONS = new Set(["prepare", "start", "pause", "resume", "step", "reset", "stop", "close"]);
const SLOT_GUARDED_POST_PATHS = new Set([
  "/api/v1/run/prepare",
  "/api/v1/run/start",
  "/api/v1/run/pause",
  "/api/v1/run/resume",
  "/api/v1/run/step",
  "/api/v1/run/reset",
  "/api/v1/run/stop",
  "/api/v1/run/close",
  "/api/v1/control/joint-paths",
  "/api/v1/control/tracks",
]);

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
  launchSlotState = "active",
  lifecycle = "cold",
  lifecycleBlocked = false,
} = {}) {
  return !hidden && connected && serverLive && applicationOpened && launchSlotState === "active" && !lifecycleBlocked &&
    DATA_READY_LIFECYCLE_STATES.has(lifecycle);
}

export function pollingLanePolicy(snapshot = {}) {
  const controlPlane = !snapshot.hidden && Boolean(snapshot.connected) && Boolean(snapshot.serverLive);
  const dataPlane = dataPlanePollingAllowed(snapshot);
  const slotState = snapshot.launchSlotState ?? "active";
  return Object.freeze({
    health: !snapshot.hidden && Boolean(snapshot.connected),
    launch: controlPlane,
    run: controlPlane && slotState === "active" && !snapshot.lifecycleBlocked,
    operations: controlPlane,
    logs: controlPlane,
    simulation: dataPlane,
    plugins: dataPlane,
    control: dataPlane,
    scene: dataPlane,
    camera: dataPlane && snapshot.cameraEnabled !== false,
  });
}

export function lifecycleActionAllowed({
  connected = false,
  serverLive = false,
  launchSlotState = "unknown",
  launchGeneration = 0,
  lifecycle = "cold",
  lifecycleBlocked = false,
  action = "",
  allowedLifecycleActions = null,
} = {}) {
  if (
    !connected || !serverLive || launchSlotState !== "active" ||
    !Number.isSafeInteger(launchGeneration) || launchGeneration <= 0 ||
    lifecycleBlocked || lifecycle === "closed"
  ) {
    return false;
  }
  if (!KNOWN_LIFECYCLE_ACTIONS.has(action)) return false;
  if (Array.isArray(allowedLifecycleActions)) {
    return allowedLifecycleActions.includes(action);
  }
  return LIFECYCLE_ACTIONS_BY_STATE[lifecycle]?.has(action) === true;
}

export function isLoopbackBackendHostname(hostname) {
  if (typeof hostname !== "string") return false;
  const normalized = hostname.toLowerCase();
  if (normalized === "localhost" || normalized === "[::1]") return true;
  const octets = normalized.split(".");
  return octets.length === 4 && octets[0] === "127" && octets.every((octet) => (
    /^\d{1,3}$/.test(octet) && Number(octet) >= 0 && Number(octet) <= 255
  ));
}

export function connectionHealthPresentation(readyStatus, readyBody = {}) {
  const applicationOpened = readyBody?.application_opened === true;
  if (readyStatus === 200 && applicationOpened) {
    return Object.freeze({
      readyLabel: "Ready",
      readyKind: "online",
      connectionLabel: "Connected",
      connectionKind: "online",
    });
  }
  if (readyStatus === 200) {
    return Object.freeze({
      readyLabel: "Run cold",
      readyKind: "warning",
      connectionLabel: "Connected",
      connectionKind: "warning",
    });
  }
  return Object.freeze({
    readyLabel: "Run not ready",
    readyKind: "warning",
    connectionLabel: "Connected",
    connectionKind: "warning",
  });
}

export function serverSelectionPresentation({ connected = false, serverLive = false, backendBaseUrl = null } = {}) {
  if (connected && serverLive && typeof backendBaseUrl === "string" && backendBaseUrl) {
    return Object.freeze({ value: backendBaseUrl, state: "connected" });
  }
  if (connected) return Object.freeze({ value: "Checking connection", state: "checking" });
  return Object.freeze({ value: "Not selected", state: "idle" });
}

const PUBLIC_PROBLEM_MESSAGE_LIMIT = 1024;
const PROBLEM_CONTROL_CHARACTERS = /[\u0000-\u001f\u007f-\u009f]/g;
const PROBLEM_BIDI_CONTROLS = /[\u202a-\u202e\u2066-\u2069]/g;

export function sanitizeServerProblemMessage(value) {
  if (typeof value !== "string") return "The Server did not provide a diagnostic message.";
  const sanitized = value
    .replace(PROBLEM_BIDI_CONTROLS, "")
    .replace(PROBLEM_CONTROL_CHARACTERS, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!sanitized) return "The Server did not provide a diagnostic message.";
  if (sanitized.length <= PUBLIC_PROBLEM_MESSAGE_LIMIT) return sanitized;
  return `${sanitized.slice(0, PUBLIC_PROBLEM_MESSAGE_LIMIT)} [truncated]`;
}

export function safeBrowserOrigin(value) {
  if (typeof value !== "string" || !value || value.length > 2048) return null;
  try {
    const parsed = new URL(value);
    if (!["http:", "https:"].includes(parsed.protocol)) return null;
    if (parsed.username || parsed.password || parsed.search || parsed.hash) return null;
    if (parsed.pathname !== "/" || parsed.origin !== value) return null;
    return parsed.origin;
  } catch {
    return null;
  }
}

export function connectionProblemPresentation(
  error = {},
  backendBaseUrl = "",
  browserOrigin = globalThis.location?.origin,
) {
  const address = typeof backendBaseUrl === "string" && backendBaseUrl ? backendBaseUrl : "the selected address";
  if (error?.status === 401) {
    return Object.freeze({
      title: "Authentication failed",
      detail: `FastSim Server at ${address} rejected the bearer token. Update the token and connect again.`,
    });
  }
  if (error?.code === "browser_origin_forbidden") {
    const serverMessage = sanitizeServerProblemMessage(error?.serverMessage ?? error?.message);
    const origin = safeBrowserOrigin(browserOrigin);
    return Object.freeze({
      title: "Browser request rejected",
      detail: `FastSim Server at ${address} rejected this browser request. ` +
        `Server detail: ${serverMessage}.` +
        (origin ? ` Current Web Client origin: ${origin}.` : ""),
    });
  }
  if (error?.status === 426) {
    return Object.freeze({
      title: "Secure connection required",
      detail: `FastSim Server at ${address} requires HTTPS. Enter its secure URL and connect again.`,
    });
  }
  return Object.freeze({
    title: "Server unavailable",
    detail: `No FastSim Server responded at ${address}. Check the address and start the Server, then connect again.`,
  });
}

export function realtimeGenerationChange(envelope = {}) {
  const candidate = envelope?.payload?.generation ?? envelope?.generation;
  if (!Number.isSafeInteger(candidate) || candidate < 0) {
    throw new Error("generation.changed did not contain a valid slot generation");
  }
  return candidate;
}

export function realtimeRunScopeGeneration(launchStatus, currentGeneration = 0) {
  if (launchStatus?.slotState === "active") {
    const generation = launchStatus.generation;
    return Number.isSafeInteger(generation) && generation > 0 ? generation : 0;
  }
  if (launchStatus?.slotState === "launching") {
    return Number.isSafeInteger(currentGeneration) && currentGeneration > 0 ? currentGeneration : 0;
  }
  return 0;
}

export function requireActiveSlotGeneration(launchStatus, expectedGeneration = null) {
  const generation = launchStatus?.generation;
  if (
    launchStatus?.slotState !== "active" ||
    !Number.isSafeInteger(generation) || generation <= 0
  ) {
    throw new Error("Run writes require an active positive slot generation");
  }
  if (expectedGeneration !== null && generation !== expectedGeneration) {
    throw new Error(`Run slot generation changed from ${expectedGeneration} to ${generation} before submission`);
  }
  return generation;
}

export function runMutationHeaders(launchStatus, expectedGeneration = null, suppliedHeaders = {}) {
  const headers = new Headers(suppliedHeaders);
  headers.set(
    "X-FastSim-Slot-Generation",
    String(requireActiveSlotGeneration(launchStatus, expectedGeneration)),
  );
  return headers;
}

export function artifactGenerationHeaders(generation, suppliedHeaders = {}) {
  if (!Number.isSafeInteger(generation) || generation <= 0) {
    throw new Error("Run artifact reads require a positive slot generation");
  }
  const headers = new Headers(suppliedHeaders);
  headers.set("X-FastSim-Slot-Generation", String(generation));
  return headers;
}

export function artifactApiPath(name) {
  if (typeof name !== "string" || !ARTIFACT_PATH_PATTERN.test(name)) {
    throw new Error("Run artifact name is invalid");
  }
  return `/api/v1/run/artifacts/${name.split("/").map(encodeURIComponent).join("/")}`;
}

export function normalizeArtifactCatalog(payload, expectedGeneration) {
  if (payload?.schema !== "fastsim-run-artifacts/1") throw new Error("Run artifact catalog schema is invalid");
  if (
    !Number.isSafeInteger(payload.slot_generation) || payload.slot_generation <= 0 ||
    payload.slot_generation !== expectedGeneration
  ) {
    throw new Error("Run artifact catalog generation is stale");
  }
  if (!Array.isArray(payload.artifacts) || payload.artifacts.length > 4096) {
    throw new Error("Run artifact catalog is not a bounded sequence");
  }
  const artifacts = payload.artifacts.map((item) => {
    if (
      !item || typeof item !== "object" || typeof item.name !== "string" ||
      !ARTIFACT_PATH_PATTERN.test(item.name) || !ARTIFACT_TYPES.has(item.type) ||
      typeof item.media_type !== "string" || item.media_type.length > 128 ||
      !Number.isSafeInteger(item.size_bytes) || item.size_bytes <= 0 ||
      item.status !== "committed" || typeof item.preview_supported !== "boolean"
    ) {
      throw new Error("Run artifact descriptor is invalid");
    }
    return Object.freeze({
      name: item.name,
      type: item.type,
      mediaType: item.media_type,
      sizeBytes: item.size_bytes,
      status: item.status,
      previewSupported: item.preview_supported && item.size_bytes <= BLOB_DOWNLOAD_BYTES,
    });
  });
  return Object.freeze({
    generation: payload.slot_generation,
    artifacts: Object.freeze(artifacts),
    truncated: payload.truncated === true,
    limit: Number.isSafeInteger(payload.limit) ? payload.limit : artifacts.length,
  });
}

export function normalizePluginDiagnostics(hostPayload, exactPayloads = [], eventPayload = {}) {
  const host = hostPayload?.status ?? hostPayload;
  const statuses = exactPayloads
    .slice(0, 32)
    .map((item) => item?.status ?? item)
    .filter((item) => item && typeof item.instance === "string" && item.instance.length <= 128);
  const failures = [];
  for (const failure of [...(Array.isArray(host?.failures) ? host.failures : []), ...statuses.map((item) => item.failure)]) {
    if (!failure || typeof failure !== "object") continue;
    failures.push(Object.freeze({
      instance: String(failure.instance ?? "unknown").slice(0, 128),
      phase: String(failure.phase ?? "unknown").slice(0, 128),
      errorType: String(failure.error_type ?? "error").slice(0, 128),
      fatal: failure.fatal === true,
    }));
    if (failures.length >= 64) break;
  }
  const events = (Array.isArray(eventPayload?.events) ? eventPayload.events : [])
    .slice(0, 200)
    .filter((item) => item && Number.isSafeInteger(item.sequence) && item.sequence > 0)
    .map((item) => Object.freeze({
      sequence: item.sequence,
      instance: String(item.instance ?? "unknown").slice(0, 128),
      topic: String(item.topic ?? "event").slice(0, 128),
      payload: item.payload ?? null,
    }));
  return Object.freeze({ host: host ?? null, statuses: Object.freeze(statuses), failures: Object.freeze(failures), events: Object.freeze(events) });
}

export function artifactByteRanges(totalBytes, chunkBytes = ARTIFACT_DOWNLOAD_CHUNK_BYTES) {
  if (!Number.isSafeInteger(totalBytes) || totalBytes <= 0) {
    throw new RangeError("artifact byte length must be a positive safe integer");
  }
  if (!Number.isSafeInteger(chunkBytes) || chunkBytes <= 0 || chunkBytes > BLOB_DOWNLOAD_BYTES) {
    throw new RangeError("artifact chunk length is invalid");
  }
  const ranges = [];
  for (let start = 0; start < totalBytes; start += chunkBytes) {
    ranges.push(Object.freeze({ start, end: Math.min(totalBytes - 1, start + chunkBytes - 1) }));
  }
  return Object.freeze(ranges);
}

export function mutationRequestHeaders(
  path,
  method,
  launchStatus,
  expectedGeneration = null,
  suppliedHeaders = {},
) {
  if (String(method).toUpperCase() !== "POST" || !SLOT_GUARDED_POST_PATHS.has(path)) {
    return new Headers(suppliedHeaders);
  }
  if (expectedGeneration === null) {
    throw new Error("Run-dependent writes require an expected slot generation");
  }
  return runMutationHeaders(launchStatus, expectedGeneration, suppliedHeaders);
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
  if (parsed.protocol === "http:" && !isLoopbackBackendHostname(parsed.hostname)) {
    throw new Error("A non-loopback FastSim Server must use https://; HTTP is allowed only for localhost, 127.0.0.0/8, or [::1]");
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
  if (/^\/api\/v1\/cameras\/[^/]+\/(?:rgb|png|jpeg)$/.test(pathname)) return CAMERA_REQUEST_DEADLINE_MS;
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

export function persistTextPreference(storage, key, value, maximum = 4096) {
  const text = typeof value === "string" ? value : "";
  if (!key || text.length > maximum || text.includes("\0")) return "";
  try {
    if (text) storage.setItem(key, text);
    else storage.removeItem(key);
  } catch {
    // Browser persistence is optional and must never block the control plane.
  }
  return text;
}

export function loadTextPreference(storage, key, fallback = "", maximum = 4096) {
  try {
    const value = storage.getItem(key);
    return typeof value === "string" && value.length <= maximum && !value.includes("\0") ? value : fallback;
  } catch {
    return fallback;
  }
}

function configSuffix(filename) {
  const lower = String(filename).toLowerCase();
  return [...CONFIG_FILE_FORMATS].find((suffix) => lower.endsWith(suffix)) ?? null;
}

function normalizeAdvertisedFormats(formats) {
  if (!Array.isArray(formats) || formats.length === 0) {
    throw new Error("FastSim Server did not advertise any upload configuration formats");
  }
  const normalized = formats.map((format) => String(format).toLowerCase());
  if (new Set(normalized).size !== normalized.length || normalized.some((format) => !CONFIG_FILE_FORMATS.has(format))) {
    throw new Error("FastSim Server advertised an invalid upload configuration format");
  }
  return normalized;
}

function normalizeUploadLimit(maxBytes) {
  if (!Number.isSafeInteger(maxBytes) || maxBytes <= 0) {
    throw new Error("FastSim Server did not advertise a valid upload size limit");
  }
  return maxBytes;
}

export function normalizeLaunchStatus(payload) {
  if (!payload || typeof payload !== "object" || payload.schema !== LAUNCH_STATUS_SCHEMA) {
    throw new Error(`launch discovery must use schema ${LAUNCH_STATUS_SCHEMA}`);
  }
  if (!LAUNCH_SLOT_STATES.has(payload.slot_state)) {
    throw new Error("launch discovery contains an invalid slot_state");
  }
  if (!Number.isInteger(payload.generation) || payload.generation < 0) {
    throw new Error("launch discovery contains an invalid generation");
  }

  const serverPath = payload.sources?.server_path;
  const upload = payload.sources?.upload;
  if (typeof serverPath?.enabled !== "boolean" || !Array.isArray(serverPath?.roots)) {
    throw new Error("launch discovery contains an invalid server_path source");
  }
  const roots = serverPath.roots.map((root) => String(root));
  if (
    new Set(roots).size !== roots.length ||
    roots.some((root) => !LAUNCH_ROOT_PATTERN.test(root))
  ) {
    throw new Error("launch discovery contains invalid server root aliases");
  }
  if (typeof upload?.enabled !== "boolean") {
    throw new Error("launch discovery contains an invalid upload source");
  }
  const formats = normalizeAdvertisedFormats(upload.formats);
  let maxBytes;
  if (upload.enabled) {
    maxBytes = normalizeUploadLimit(upload.max_bytes);
  } else if (Number.isSafeInteger(upload.max_bytes) && upload.max_bytes >= 0) {
    maxBytes = upload.max_bytes;
  } else {
    throw new Error("FastSim Server advertised an invalid disabled upload size limit");
  }

  return Object.freeze({
    schema: LAUNCH_STATUS_SCHEMA,
    slotState: payload.slot_state,
    generation: payload.generation,
    serverPath: Object.freeze({ enabled: serverPath.enabled, roots: Object.freeze(roots) }),
    upload: Object.freeze({ enabled: upload.enabled, formats: Object.freeze(formats), maxBytes }),
  });
}

export function launchDisplayState(status, errorMessage = "") {
  if (errorMessage) return Object.freeze({ state: "error", label: "Error", detail: errorMessage });
  if (!status) return Object.freeze({ state: "idle", label: "Idle", detail: "Connect to discover launch sources." });
  const slotState = status?.slotState ?? "idle";
  if (slotState === "active") {
    return Object.freeze({ state: "active", label: "Active", detail: `Run generation ${status.generation} is active.` });
  }
  if (slotState === "launching") {
    return Object.freeze({ state: "launching", label: "Launching", detail: `Run slot generation ${status.generation} is launching.` });
  }
  if (slotState === "closing") {
    return Object.freeze({ state: "closing", label: "Closing", detail: `Run slot generation ${status.generation} is closing.` });
  }
  if (slotState === "quarantined") {
    return Object.freeze({ state: "error", label: "Error", detail: "The Server Run slot is quarantined and requires operator recovery." });
  }
  return Object.freeze({ state: "idle", label: "Idle", detail: `Run slot generation ${status?.generation ?? 0} is available.` });
}

export function launchTransitionRequiresRunReset(previousStatus, nextStatus) {
  if (!previousStatus || !nextStatus) return false;
  const previousOwnedRun = previousStatus.slotState === "active" || previousStatus.slotState === "closing";
  const generationReplaced = previousOwnedRun && previousStatus.generation !== nextStatus.generation;
  const runDeparted = ["idle", "quarantined"].includes(nextStatus.slotState) &&
    !["idle", "quarantined"].includes(previousStatus.slotState);
  return generationReplaced || runDeparted;
}

export function runDiscoveryRequiresInvalidation(previousStatus, nextStatus) {
  if (!nextStatus) return false;
  if (!previousStatus) return true;
  return previousStatus.generation !== nextStatus.generation || (
    nextStatus.slotState === "launching" && previousStatus.slotState !== "launching"
  );
}

export function activeRunResponseCurrent(status, expectedGeneration) {
  return status?.slotState === "active" && Number.isSafeInteger(expectedGeneration) &&
    expectedGeneration > 0 && status.generation === expectedGeneration;
}

export function controlSupportPresentation(capabilities, capabilityGeneration, activeGeneration) {
  if (!Number.isSafeInteger(activeGeneration) || activeGeneration <= 0) {
    return Object.freeze({ label: "Waiting", kind: "neutral", supported: false, resolved: false });
  }
  if (capabilities === null || capabilityGeneration !== activeGeneration) {
    return Object.freeze({ label: "Discovering", kind: "neutral", supported: false, resolved: false });
  }
  const supported = capabilities?.writes?.control === true;
  return Object.freeze({
    label: supported ? "Supported" : "Unsupported",
    kind: supported ? "online" : "warning",
    supported,
    resolved: true,
  });
}

export function normalizeRelativeConfigPath(rawPath, formats = [...CONFIG_FILE_FORMATS]) {
  if (
    typeof rawPath !== "string" || rawPath.length === 0 ||
    new TextEncoder().encode(rawPath).byteLength > 4096
  ) {
    throw new Error("relative configuration path is required and must be at most 4096 UTF-8 bytes");
  }
  if (
    rawPath !== rawPath.trim() || rawPath.startsWith("/") || /^[A-Za-z]:/.test(rawPath) ||
    rawPath.includes("\\") || /[\0-\x1f\x7f]/.test(rawPath)
  ) {
    throw new Error("configuration path must be a clean relative POSIX path");
  }
  const segments = rawPath.split("/");
  if (segments.some((segment) => segment === "" || segment === "." || segment === "..")) {
    throw new Error("configuration path must not contain empty, dot, or parent segments");
  }
  const advertised = normalizeAdvertisedFormats(formats);
  const suffix = configSuffix(rawPath);
  if (suffix === null || !advertised.includes(suffix)) {
    throw new Error(`configuration path must end in ${advertised.join(", ")}`);
  }
  return rawPath;
}

function normalizeLaunchTargetState(targetState) {
  if (!LAUNCH_TARGET_STATES.has(targetState)) {
    throw new Error("launch target_state must be open, prepared, or running");
  }
  return targetState;
}

function normalizeUploadFilename(rawFilename, formats) {
  if (
    typeof rawFilename !== "string" || rawFilename.length === 0 || new TextEncoder().encode(rawFilename).byteLength > 255 ||
    rawFilename !== rawFilename.trim() || rawFilename === "." || rawFilename === ".." ||
    rawFilename.includes("/") || rawFilename.includes("\\") || /[\0-\x1f\x7f]/.test(rawFilename)
  ) {
    throw new Error("upload filename must be a clean configuration basename");
  }
  const advertised = normalizeAdvertisedFormats(formats);
  const suffix = configSuffix(rawFilename);
  if (suffix === null || !advertised.includes(suffix)) {
    throw new Error(`upload filename must end in ${advertised.join(", ")}`);
  }
  return rawFilename;
}

export function buildServerPathLaunchRequest(root, config, targetState = "running", allowedRoots = null, formats = [...CONFIG_FILE_FORMATS]) {
  if (typeof root !== "string" || !LAUNCH_ROOT_PATTERN.test(root)) {
    throw new Error("select an authorized server root");
  }
  if (Array.isArray(allowedRoots) && !allowedRoots.includes(root)) {
    throw new Error("selected server root is not authorized by this Server");
  }
  return {
    schema: LAUNCH_REQUEST_SCHEMA,
    source: { kind: "server_path", root, config: normalizeRelativeConfigPath(config, formats) },
    target_state: normalizeLaunchTargetState(targetState),
  };
}

export function buildUploadLaunchRequest(filename, content, targetState = "running", { formats = [...CONFIG_FILE_FORMATS], maxBytes } = {}) {
  const safeFilename = normalizeUploadFilename(filename, formats);
  if (typeof content !== "string" || content.includes("\0")) {
    throw new Error("uploaded configuration must be NUL-free UTF-8 text");
  }
  const limit = normalizeUploadLimit(maxBytes);
  const byteLength = new TextEncoder().encode(content).byteLength;
  if (byteLength === 0 || byteLength > limit) {
    throw new Error(`uploaded configuration must contain 1 to ${limit} UTF-8 bytes`);
  }
  return {
    schema: LAUNCH_REQUEST_SCHEMA,
    source: { kind: "upload", filename: safeFilename, content },
    target_state: normalizeLaunchTargetState(targetState),
  };
}

export async function readConfigUploadFile(file, { formats = [...CONFIG_FILE_FORMATS], maxBytes } = {}) {
  if (!file || typeof file.arrayBuffer !== "function") throw new Error("select exactly one configuration file");
  const filename = normalizeUploadFilename(file.name, formats);
  const limit = normalizeUploadLimit(maxBytes);
  if (!Number.isSafeInteger(file.size) || file.size <= 0 || file.size > limit) {
    throw new Error(`configuration file must contain 1 to ${limit} bytes`);
  }
  const bytes = new Uint8Array(await file.arrayBuffer());
  if (bytes.byteLength === 0 || bytes.byteLength > limit) {
    throw new Error(`configuration file must contain 1 to ${limit} bytes`);
  }
  let content;
  try {
    content = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    throw new Error("configuration file must contain valid UTF-8 text");
  }
  if (content.includes("\0")) throw new Error("configuration file must not contain NUL bytes");
  return Object.freeze({ filename, content, byteLength: bytes.byteLength });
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

  get value() { return this.#value; }

  authorizationHeaders() {
    return this.#value ? { Authorization: `Bearer ${this.#value}` } : {};
  }
}

export function captureBearerToken(input, tokenVault) {
  const value = input.dataset?.masked === "true" ? tokenVault.value : input.value;
  tokenVault.set(value);
  maskBearerTokenInput(input, tokenVault);
  return tokenVault.configured;
}

export function maskedBearerToken(value, leading = 6, trailing = 4) {
  if (!value) return "";
  if (value.length <= leading + trailing) return "*".repeat(value.length);
  return `${value.slice(0, leading)}${"*".repeat(Math.min(12, value.length - leading - trailing))}${value.slice(-trailing)}`;
}

export function maskBearerTokenInput(input, tokenVault) {
  input.value = maskedBearerToken(tokenVault.value);
  if (input.dataset) input.dataset.masked = tokenVault.configured ? "true" : "false";
}

export function revealBearerTokenInput(input, tokenVault) {
  input.value = tokenVault.value;
  if (input.dataset) input.dataset.masked = "false";
}

export function clearBearerToken(input, tokenVault) {
  input.value = "";
  tokenVault.clear();
}

export function disconnectDirectTransport(input, tokenVault, invalidate) {
  invalidate();
  maskBearerTokenInput(input, tokenVault);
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

export function tooltipViewportPosition({
  anchorX,
  anchorY,
  tooltipWidth,
  tooltipHeight,
  viewportWidth,
  viewportHeight,
  offset = 14,
  edge = 8,
} = {}) {
  const values = [anchorX, anchorY, tooltipWidth, tooltipHeight, viewportWidth, viewportHeight, offset, edge];
  if (values.some((value) => !Number.isFinite(value)) || tooltipWidth < 0 || tooltipHeight < 0 ||
      viewportWidth <= 0 || viewportHeight <= 0 || offset < 0 || edge < 0) {
    throw new Error("tooltip placement requires finite viewport geometry");
  }
  const maximumLeft = Math.max(edge, viewportWidth - edge - tooltipWidth);
  const maximumTop = Math.max(edge, viewportHeight - edge - tooltipHeight);
  let left = anchorX + offset;
  let top = anchorY + offset;
  if (left + tooltipWidth > viewportWidth - edge) left = anchorX - offset - tooltipWidth;
  if (top + tooltipHeight > viewportHeight - edge) top = anchorY - offset - tooltipHeight;
  return Object.freeze({
    left: Math.min(maximumLeft, Math.max(edge, left)),
    top: Math.min(maximumTop, Math.max(edge, top)),
  });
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
  const articulationDescriptors = new Map(
    (catalog.articulations ?? []).map((item) => [item.entity_id, item]),
  );
  const poses = new Map((state.entity_states ?? []).map((item) => [item.entity_id, item.pose]));
  const articulations = new Map((state.articulation_states ?? []).map((item) => [item.entity_id, item]));
  const identifiers = new Set([...descriptors.keys(), ...poses.keys(), ...articulations.keys()]);
  return [...identifiers].sort().map((entityId) => {
    const descriptor = descriptors.get(entityId);
    const articulation = articulations.get(entityId) ?? null;
    const jointDescriptors = new Map(
      (articulationDescriptors.get(entityId)?.joints ?? []).map((joint) => [joint.joint_id, joint]),
    );
    const authoredName = typeof descriptor?.authored_name === "string"
      ? descriptor.authored_name.trim()
      : "";
    const fallbackName = String(entityId).split(/[./]/).filter(Boolean).at(-1) ?? String(entityId);
    return {
      entityId,
      displayName: authoredName && authoredName !== entityId ? authoredName : fallbackName,
      kind: descriptor?.kind ?? entityId.split(".", 1)[0] ?? "entity",
      pose: poses.get(entityId) ?? null,
      articulation,
      joints: (articulation?.joint_ids ?? []).map((jointId) => {
        const jointDescriptor = jointDescriptors.get(jointId);
        const jointAuthoredName = typeof jointDescriptor?.authored_name === "string"
          ? jointDescriptor.authored_name.trim()
          : "";
        return {
          jointId,
          displayName: jointAuthoredName && jointAuthoredName !== jointId
            ? jointAuthoredName
            : String(jointId).split(/[./:]/).filter(Boolean).at(-1) ?? String(jointId),
        };
      }),
    };
  });
}

const SCENE_GROUP_DEFINITIONS = Object.freeze([
  Object.freeze({ id: "robots", label: "Robots" }),
  Object.freeze({ id: "objects", label: "Objects" }),
  Object.freeze({ id: "articulations", label: "Articulations" }),
  Object.freeze({ id: "sensors", label: "Sensors" }),
  Object.freeze({ id: "environment", label: "Environment" }),
  Object.freeze({ id: "lights", label: "Lights" }),
  Object.freeze({ id: "other", label: "Other" }),
]);

function sceneGroupId(row) {
  const kind = String(row?.kind ?? "").toLowerCase();
  const entityId = String(row?.entityId ?? "").toLowerCase();
  const root = entityId.split(/[./]/, 1)[0];
  if (kind.includes("robot") || root === "robot" || root === "robots") return "robots";
  if (kind.includes("articulation") || root === "articulation" || root === "articulations") {
    return "articulations";
  }
  if (
    kind.includes("sensor") || kind.includes("camera") || kind.includes("lidar") ||
    root === "sensor" || root === "sensors"
  ) return "sensors";
  if (
    kind.includes("rigid") || kind.includes("object") || kind.includes("deformable") ||
    kind.includes("fluid") || kind.includes("particle") || root === "object" || root === "objects"
  ) return "objects";
  if (
    kind.includes("environment") || kind.includes("scene") || kind.includes("terrain") ||
    kind.includes("ground") || ["environment", "environments", "scene", "world"].includes(root)
  ) return "environment";
  if (kind.includes("light") || root === "light" || root === "lights") return "lights";
  return "other";
}

export function groupSceneRows(rows) {
  const groups = SCENE_GROUP_DEFINITIONS.map((definition, order) => ({
    ...definition,
    order,
    rows: [],
  }));
  const byId = new Map(groups.map((group) => [group.id, group]));
  for (const row of Array.isArray(rows) ? rows : []) byId.get(sceneGroupId(row)).rows.push(row);
  return Object.freeze(groups
    .sort((left, right) => Number(left.rows.length === 0) - Number(right.rows.length === 0) || left.order - right.order)
    .map((group) => Object.freeze({
      id: group.id,
      label: group.label,
      rows: Object.freeze([...group.rows]),
    })));
}

function boundedCameraLabel(value, fallback) {
  return typeof value === "string" && value.trim()
    ? value.replace(/[\0-\x1f\x7f]+/g, " ").trim().slice(0, 128)
    : fallback;
}

function cameraSignals(value) {
  if (!value || typeof value !== "object") return false;
  const kind = String(value.kind ?? value.entity_kind ?? "").toLowerCase();
  const identity = String(value.component_identity ?? value.component?.identity ?? "").toLowerCase();
  const sensorType = String(value.semantics?.sensor_type ?? "").toLowerCase();
  const capabilities = Array.isArray(value.capabilities) ? value.capabilities : [];
  const modalities = Array.isArray(value.params?.modalities) ? value.params.modalities : [];
  return kind.includes("camera") || identity.includes("camera") || sensorType === "camera" ||
    capabilities.some((item) => typeof item === "string" && item.toLowerCase().includes("camera")) ||
    modalities.includes("rgb") || value.semantics?.channels?.rgb !== undefined;
}

export function discoverCameraEntities(catalogPayload, scenarioPayload) {
  const discovered = new Map();
  const catalogEntities = Array.isArray(catalogPayload?.entities)
    ? catalogPayload.entities.slice(0, 4096)
    : [];
  for (const entity of catalogEntities) {
    const entityId = entity?.entity_id ?? entity?.id;
    if (
      typeof entityId !== "string" || !CAMERA_ENTITY_PATTERN.test(entityId) ||
      entity?.enabled === false || !cameraSignals(entity)
    ) continue;
    discovered.set(entityId, Object.freeze({
      entityId,
      label: boundedCameraLabel(entity.authored_name, entityId),
      width: null,
      height: null,
    }));
  }

  const scene = scenarioPayload?.scene ?? scenarioPayload;
  const sensors = scene?.sensors;
  if (sensors && typeof sensors === "object" && !Array.isArray(sensors)) {
    for (const [name, sensor] of Object.entries(sensors).slice(0, 512)) {
      const entityId = sensor?.id ?? `sensors.${name}`;
      if (
        typeof entityId !== "string" || !CAMERA_ENTITY_PATTERN.test(entityId) ||
        sensor?.enabled === false || !cameraSignals(sensor)
      ) continue;
      const width = Number.isSafeInteger(sensor?.params?.width_px) && sensor.params.width_px > 0
        ? sensor.params.width_px
        : null;
      const height = Number.isSafeInteger(sensor?.params?.height_px) && sensor.params.height_px > 0
        ? sensor.params.height_px
        : null;
      discovered.set(entityId, Object.freeze({
        entityId,
        label: boundedCameraLabel(sensor.authored_name ?? name, entityId),
        width,
        height,
      }));
    }
  }
  return Object.freeze([...discovered.values()].sort((left, right) => left.entityId.localeCompare(right.entityId)));
}

export function reconcileCameraSelection(cameras, selectedIds = [], previousCameraIds = []) {
  const available = cameras.map((camera) => camera.entityId);
  const selected = new Set(selectedIds);
  const previous = previousCameraIds.filter((entityId) => CAMERA_ENTITY_PATTERN.test(entityId));
  if (!previous.length || previous.every((entityId) => selected.has(entityId))) {
    return Object.freeze([...available]);
  }
  return Object.freeze(available.filter((entityId) => selected.has(entityId)));
}

export function selectedCameraRequestIds(cameras, selectedIds, enabled = true) {
  if (!enabled) return Object.freeze([]);
  const selected = new Set(selectedIds);
  return Object.freeze(cameras
    .map((camera) => camera.entityId)
    .filter((entityId) => CAMERA_ENTITY_PATTERN.test(entityId) && selected.has(entityId)));
}

export function selectCameraImageCodec(capabilities) {
  return capabilities?.reads?.camera_jpeg === true
    ? Object.freeze({ format: "jpeg", mediaType: "image/jpeg", query: "quality=85&timeout_s=3" })
    : Object.freeze({ format: "png", mediaType: "image/png", query: "timeout_s=3" });
}

export function cameraResponseMetadata(headers, expectedEntityId) {
  const entityId = headers?.get?.("x-fastsim-entity-id");
  const runId = headers?.get?.("x-fastsim-run-id");
  const width = Number(headers?.get?.("x-fastsim-width"));
  const height = Number(headers?.get?.("x-fastsim-height"));
  if (!runId || entityId !== expectedEntityId) {
    throw new Error("camera identity headers are missing or inconsistent");
  }
  if (!Number.isSafeInteger(width) || !Number.isSafeInteger(height) || width <= 0 || height <= 0) {
    throw new Error("camera dimension headers are missing or invalid");
  }
  return Object.freeze({
    entityId,
    runId,
    width,
    height,
    generation: headers.get("x-fastsim-generation"),
    tick: headers.get("x-fastsim-tick"),
  });
}

export function normalizeServerLogPage(payload, expectedAfterSequence) {
  if (payload?.schema !== "fastsim-log-page/1") throw new Error("Server log page schema is invalid");
  if (!Number.isSafeInteger(expectedAfterSequence) || expectedAfterSequence < 0) {
    throw new Error("Server log cursor is invalid");
  }
  if (payload.after_sequence !== expectedAfterSequence || !Array.isArray(payload.entries) || payload.entries.length > 500) {
    throw new Error("Server log page does not match its bounded cursor request");
  }
  let previous = expectedAfterSequence;
  const entries = payload.entries.map((entry) => {
    if (
      !Number.isSafeInteger(entry?.sequence) || entry.sequence <= previous ||
      !Number.isFinite(entry?.timestamp) || !SERVER_LOG_LEVELS.has(entry?.level) ||
      typeof entry?.source !== "string" || !entry.source || entry.source.length > 128 ||
      typeof entry?.event !== "string" || !entry.event || entry.event.length > 128 ||
      typeof entry?.message !== "string" || entry.message.length > 1024 ||
      (entry.generation !== undefined && (!Number.isSafeInteger(entry.generation) || entry.generation <= 0))
    ) throw new Error("Server log entry is invalid or out of order");
    previous = entry.sequence;
    return Object.freeze({
      sequence: entry.sequence,
      timestamp: entry.timestamp,
      level: entry.level,
      source: entry.source,
      event: entry.event,
      message: entry.message,
      runId: typeof entry.run_id === "string" ? entry.run_id.slice(0, 256) : null,
      generation: entry.generation ?? null,
    });
  });
  if (
    !Number.isSafeInteger(payload.next_after_sequence) || payload.next_after_sequence < previous ||
    typeof payload.dropped_before !== "boolean" || typeof payload.has_more !== "boolean" ||
    !Number.isSafeInteger(payload.oldest_sequence) || payload.oldest_sequence < 0 ||
    !Number.isSafeInteger(payload.latest_sequence) || payload.latest_sequence < 0
  ) throw new Error("Server log page cursor metadata is invalid");
  return Object.freeze({
    entries: Object.freeze(entries),
    nextAfterSequence: payload.next_after_sequence,
    oldestSequence: payload.oldest_sequence,
    latestSequence: payload.latest_sequence,
    droppedBefore: payload.dropped_before,
    hasMore: payload.has_more,
  });
}

export function axisEditorValidation(rawValues, expectedCount) {
  if (!Number.isSafeInteger(expectedCount) || expectedCount < 0) {
    throw new Error("axis editor expected count must be a non-negative safe integer");
  }
  const source = Array.isArray(rawValues) ? rawValues : [];
  const values = source.map((item) => {
    if (typeof item === "number") return item;
    if (typeof item !== "string" || item.trim() === "") return Number.NaN;
    return Number(item.trim());
  });
  const validCount = values.filter(Number.isFinite).length;
  const valid = source.length === expectedCount && validCount === expectedCount;
  return Object.freeze({
    valid,
    validCount,
    expectedCount,
    values: Object.freeze(values),
    message: valid
      ? "Ready."
      : `Enter ${expectedCount} finite target values (${validCount}/${expectedCount} valid).`,
  });
}

export function parseAxisValues(raw, expectedCount, label) {
  const source = Array.isArray(raw)
    ? raw
    : typeof raw === "string"
      ? raw.split(",")
      : [];
  const validation = axisEditorValidation(source, expectedCount);
  if (!validation.valid) {
    throw new Error(`${label} requires exactly ${expectedCount} finite comma-separated values`);
  }
  return [...validation.values];
}

export function buildTrackRequest(target, commandSpace, startValues, finalValues, duration, preempt) {
  if (!target || !commandSpace) throw new Error("select a discovered target and command space first");
  const axes = commandSpace.axes?.map((axis) => axis.name) ?? [];
  const units = commandSpace.axes?.map((axis) => axis.units?.[0]) ?? [];
  if (!axes.length || units.some((unit) => typeof unit !== "string")) {
    throw new Error("the selected command space has no portable axes and units");
  }
  const finish = parseAxisValues(finalValues, axes.length, "Final values");
  const rawDuration = typeof duration === "string" ? duration.trim() : duration;
  const hasDuration = rawDuration !== "" && rawDuration !== null && rawDuration !== undefined;
  const seconds = hasDuration ? Number(rawDuration) : null;
  if (hasDuration && (!Number.isFinite(seconds) || seconds < 0.02 || seconds > 60)) {
    throw new Error("trajectory duration must be empty or between 0.02 and 60 seconds");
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
  const frames = hasDuration
    ? [
        controlFrame(0, parseAxisValues(startValues, axes.length, "Start values")),
        controlFrame(seconds, finish),
      ]
    : [controlFrame(0, finish)];
  return {
    tracks: [{
      entity_id: target.entity_id,
      resource_group: target.resource_group,
      controller,
      command_space: commandSpace.command_space_id,
      interpolation: hasDuration && commandSpace.supports_linear ? "linear" : "zero_order_hold",
      frames,
      semantics,
    }],
    preempt: Boolean(preempt),
    timeout_s: hasDuration ? Math.max(30, seconds + 5) : 30,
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

  const scalarValues = axes.map((axis) => {
    const raw = worldValues[`${target.entity_id}.${spaceStem}.${axis}`]?.value;
    return Array.isArray(raw) && raw.length === 1 ? raw[0] : raw;
  });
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

export function appliedJointCommandSamples(payload) {
  const envelopePayload = payload?.payload ?? payload;
  const frame = envelopePayload?.frame ?? envelopePayload?.applied_frame ?? envelopePayload;
  const simTime = frame?.apply_sim_time_s;
  const commands = Array.isArray(frame?.commands) ? frame.commands : [];
  if (typeof simTime !== "number" || !Number.isFinite(simTime)) return Object.freeze([]);
  const samples = [];
  for (const command of commands) {
    const resource = command?.resource ?? {};
    const entityId = String(command?.entity_id ?? resource?.entity_id?.value ?? resource?.entity_id ?? "");
    const resourceGroup = String(command?.resource_group ?? resource?.group?.value ?? resource?.group ?? "");
    const commandSpace = String(command?.command_space?.value ?? command?.command_space ?? "");
    const axes = Array.isArray(command?.axes) ? command.axes : [];
    const values = Array.isArray(command?.values) ? command.values : [];
    const units = Array.isArray(command?.units) ? command.units : [];
    axes.forEach((axis, index) => {
      const value = values[index];
      if (
        !entityId || !resourceGroup || typeof axis !== "string" ||
        typeof value !== "number" || !Number.isFinite(value)
      ) return;
      samples.push(Object.freeze({
        time: simTime,
        entityId,
        resourceGroup,
        commandSpace,
        axis,
        value,
        unit: typeof units[index] === "string" ? units[index] : "",
      }));
    });
  }
  return Object.freeze(samples);
}

export function appliedControlBatchItems(payload) {
  if (payload?.schema !== CONTROL_APPLIED_BATCH_SCHEMA || !Array.isArray(payload.items)) {
    throw new Error(`applied control stream must use schema ${CONTROL_APPLIED_BATCH_SCHEMA}`);
  }
  return Object.freeze([...payload.items]);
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

export function operationCanCancel(operation) {
  return Boolean(operation) && ACTIVE_OPERATION_STATES.has(operation.state) && operation.cancellable !== false;
}

export function operationFailureDetail(operation) {
  const rawCode = typeof operation?.error_code === "string" ? operation.error_code : "operation_failed";
  const code = /^[A-Za-z0-9_.-]{1,128}$/.test(rawCode) ? rawCode : "operation_failed";
  const resultMessage = typeof operation?.result?.message === "string"
    ? operation.result.message
    : "";
  const diagnostics = operation?.result?.diagnostics;
  const first = Array.isArray(diagnostics) ? diagnostics[0] : null;
  const diagnosticMessage = typeof first === "string"
    ? first
    : first && typeof first === "object" && typeof first.message === "string"
      ? first.message
      : "";
  const rawMessage = resultMessage || diagnosticMessage;
  const message = rawMessage.replace(/[\0-\x1f\x7f]+/g, " ").trim().slice(0, 1024);
  return message ? `${code}: ${message}` : code;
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
    const serverMessage = typeof message === "string" ? message : String(message);
    super(`${code}: ${serverMessage}`);
    this.status = status;
    this.code = code;
    this.serverMessage = serverMessage;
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
      responseMode = "auto",
      signal: externalSignal,
      ...fetchOptions
    } = options;
    if (!Number.isFinite(deadlineMs) || deadlineMs <= 0 || deadlineMs > MAX_REQUEST_DEADLINE_MS) {
      throw new RangeError(`request deadline must be between 1 and ${MAX_REQUEST_DEADLINE_MS} milliseconds`);
    }
    if (!["auto", "arrayBuffer"].includes(responseMode)) {
      throw new RangeError("response mode must be auto or arrayBuffer");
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
      const acceptedResponse = accepted.includes(response.status);
      const parseJson = contentType.includes("json") && (responseMode === "auto" || !acceptedResponse);
      const body = await Promise.race([
        parseJson ? response.json() : response.arrayBuffer(),
        abortPromise,
      ]);
      if (!acceptedResponse) {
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

async function jsonPost(path, body = null, idempotencyKey = null, expectedSlotGeneration = null) {
  const headers = mutationRequestHeaders(
    path,
    "POST",
    runtime.launchStatus,
    expectedSlotGeneration,
  );
  const options = { method: "POST", headers };
  if (body !== null) {
    headers.set("Content-Type", "application/json");
    options.body = JSON.stringify(body);
  }
  if (idempotencyKey) headers.set("Idempotency-Key", idempotencyKey);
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

function replaceListMessage(body, message) {
  const item = document.createElement("li");
  item.className = "muted";
  item.textContent = message;
  body.replaceChildren(item);
}

const runtime = {
  connected: false,
  connecting: false,
  serverLive: false,
  client: null,
  backendBaseUrl: null,
  tokenVault: new MemoryBearerToken(),
  connectionGeneration: 0,
  applicationOpened: false,
  lifecycle: "cold",
  allowedLifecycleActions: null,
  transportCapabilities: null,
  capabilities: null,
  capabilitiesGeneration: 0,
  capabilitiesRequest: null,
  transportDiscovery: null,
  transportPlan: null,
  realtimeSession: null,
  realtimeSubscriptions: new Map(),
  realtimeRequestChannels: new Map(),
  realtimeEnvelopeQueue: Promise.resolve(),
  realtimeGeneration: 0,
  realtimeOperations: new Map(),
  realtimeOperationWaiters: new Map(),
  mediaClient: null,
  mediaState: "idle",
  mediaMetadata: new Map(),
  webRtcStreams: new Map(),
  clientId: null,
  targets: [],
  targetsGeneration: 0,
  targetsRequest: null,
  sceneCatalog: null,
  sceneState: null,
  scenarioScene: null,
  controlState: null,
  observedControlValues: null,
  trackSubmitting: false,
  previousClock: null,
  cameras: [],
  selectedCameraIds: new Set(),
  cameraFrames: new Map(),
  cameraTiles: new Map(),
  cameraDiscoveryGeneration: 0,
  logCursor: 0,
  realtimeLogSequences: new Set(),
  logDisplayGeneration: 0,
  logsSupported: null,
  pollCounter: 0,
  lastPluginInstances: [],
  lastPluginHost: null,
  pluginEvents: [],
  pluginEventCursor: 0,
  pluginGeneration: 0,
  artifacts: [],
  artifactGeneration: 0,
  artifactPreviewUrl: null,
  activeConsolePanel: "consolePaneEvents",
  jointOptions: [],
  jointStateSeries: new BoundedTimeSeries(LIVE_CHART_HISTORY_LIMIT),
  jointCommandSeries: new BoundedTimeSeries(LIVE_CHART_HISTORY_LIMIT),
  latestAppliedCommands: new Map(),
  jointCommandBreakPending: false,
  jointCommandGapCount: 0,
  lastAppliedStreamError: null,
  performanceSeries: {
    fps: new BoundedTimeSeries(LIVE_CHART_HISTORY_LIMIT),
    cpu: new BoundedTimeSeries(LIVE_CHART_HISTORY_LIMIT),
    gpu: new BoundedTimeSeries(LIVE_CHART_HISTORY_LIMIT),
    ram: new BoundedTimeSeries(LIVE_CHART_HISTORY_LIMIT),
  },
  metricsSupported: null,
  lastMetricsError: null,
  lastConnectionError: null,
  launchStatus: null,
  launchSlotState: "unknown",
  launchSubmitError: "",
  launchDiscoveryError: "",
  launchLocallySubmitting: false,
  lifecycleDataGate: null,
};

let pollingLanes = null;

runtime.lifecycleDataGate = new LifecycleDataGate({
  pauseData: () => {
    stopLifecycleSensitivePolling();
    updateControlAvailability();
    updateLaunchAvailability();
  },
  resumeData: () => {
    ensureRunPolling();
    ensureDataPolling();
    syncMediaSelection();
    updateControlAvailability();
    updateLaunchAvailability();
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
    launchSlotState: runtime.launchSlotState,
    lifecycle: runtime.lifecycle,
    lifecycleBlocked: runtime.lifecycleDataGate.blocked,
  };
}

function activeRunGeneration() {
  const status = runtime.launchStatus;
  return activeRunResponseCurrent(status, status?.generation) ? status.generation : 0;
}

function renderControlSupport() {
  const presentation = controlSupportPresentation(
    runtime.capabilities,
    runtime.capabilitiesGeneration,
    activeRunGeneration(),
  );
  badge(byId("controlSupport"), presentation.label, presentation.kind);
  summaryValue(byId("controlTargetCount"), String(runtime.targets.length), {
    empty: runtime.targets.length === 0,
  });
  return presentation;
}

function invalidateRunDiscovery() {
  runtime.capabilities = null;
  runtime.capabilitiesGeneration = 0;
  runtime.capabilitiesRequest = null;
  runtime.targets = [];
  runtime.targetsGeneration = 0;
  runtime.targetsRequest = null;
  renderTargets();
  renderControlSupport();
  updateControlAvailability();
}

function realtimeActive() {
  return runtime.realtimeSession?.state === "active";
}

function realtimeStateChannelActive() {
  return realtimeActive() && runtime.transportPlan?.realtime === true;
}

function snapshotCameraActive() {
  return runtime.transportPlan?.media === "snapshot";
}

function newWebClientId() {
  const suffix = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `web-client-${suffix}`;
}

function renderTransportState(label, kind, detail = "") {
  const state = byId("transportState");
  if (state) badge(state, label, kind);
  const copy = byId("transportDetail");
  if (copy) summaryValue(copy, detail || label, { empty: kind === "neutral", tone: kind });
}

function renderTransportWarning(warning = null, installHint = "") {
  const panel = byId("transportWarning");
  if (!panel) return;
  panel.hidden = warning === null;
  byId("transportWarningText").textContent = warning
    ? `${warning.code}: ${warning.message}`
    : "";
  const hint = byId("transportInstallHint");
  hint.hidden = !installHint;
  hint.textContent = installHint;
}

function mediaCameraRequests({ includeHidden = false } = {}) {
  if (!includeHidden && document.hidden) return [];
  if (!byId("cameraEnabled").checked) return [];
  if (runtime.lifecycleDataGate.blocked) return [];
  const selected = new Set(selectedCameraRequestIds(runtime.cameras, runtime.selectedCameraIds));
  return runtime.cameras
    .filter((camera) => selected.has(camera.entityId))
    .slice(0, runtime.transportDiscovery?.media.maxCameras ?? 8)
    .map((camera) => ({
      entityId: camera.entityId,
      maxFps: clampRate(byId("cameraRate").value, 1, 60, 30),
      maxWidth: camera.width ?? 1280,
      maxHeight: camera.height ?? 720,
      targetBitrateKbps: 4000,
    }));
}

function syncMediaSelection() {
  // Lifecycle operations temporarily close the ordinary data-plane read gate,
  // but they do not change the selected cameras.  Keep the existing peer and
  // its last rendered frame instead of negotiating an empty camera set and
  // immediately adding the same tracks again after pause/step/reset.
  if (runtime.lifecycleDataGate.blocked) return;
  if (
    !realtimeActive() || runtime.transportPlan?.media !== "webrtc" ||
    !Number.isSafeInteger(runtime.realtimeGeneration) || runtime.realtimeGeneration <= 0
  ) return;
  const cameras = mediaCameraRequests();
  if (!runtime.mediaClient.opened && cameras.length === 0) return;
  if (runtime.mediaClient.generation !== runtime.realtimeGeneration) {
    runtime.mediaClient.start(
      runtime.realtimeGeneration,
      cameras,
      runtime.transportDiscovery.media.codecs,
    );
  } else runtime.mediaClient.updateCameras(runtime.realtimeGeneration, cameras);
}

function installMediaStream(entityId, track, stream, descriptor) {
  if (
    descriptor.generation !== runtime.realtimeGeneration ||
    !runtime.selectedCameraIds.has(entityId)
  ) {
    track?.stop?.();
    return;
  }
  runtime.webRtcStreams.set(entityId, { track, stream, descriptor });
  revokeCameraFrame(entityId);
  runtime.cameraFrames.set(entityId, {
    transport: "webrtc",
    status: "Live",
    kind: "online",
    meta: `${descriptor.width}×${descriptor.height} WebRTC · generation ${descriptor.generation}`,
    error: "",
  });
  updateCameraTile(entityId);
  updateCameraSummary();
}

function removeMediaStream(entityId) {
  runtime.webRtcStreams.delete(entityId);
  const frame = runtime.cameraFrames.get(entityId);
  if (frame?.transport === "webrtc") runtime.cameraFrames.delete(entityId);
  updateCameraTile(entityId);
  updateCameraSummary();
}

function applyCameraMetadata(metadata) {
  const entityId = metadata?.entity_id;
  if (
    typeof entityId !== "string" || metadata.generation !== runtime.realtimeGeneration ||
    !runtime.selectedCameraIds.has(entityId)
  ) return;
  runtime.mediaMetadata.set(entityId, metadata);
  // Metadata can arrive at camera cadence. Keep it as the latest sample and
  // let the one-second presentation-FPS sampler update the visible footer.
  // Two writers previously alternated between a tick-only and FPS label,
  // causing continuous text reflow and visible flashing.
}

function handleMediaState(update) {
  runtime.mediaState = update.state;
  if (["active", "connected", "completed"].includes(update.state)) {
    renderTransportState("WSS + WebRTC", "online", `${update.cameras ?? 0} camera track${update.cameras === 1 ? "" : "s"}`);
    return;
  }
  if (["negotiating", "connecting", "checking", "new"].includes(update.state)) {
    renderTransportState("Media negotiating", "warning", `${update.cameras ?? 0} selected cameras`);
    return;
  }
  if (!["failed", "disconnected"].includes(update.state)) return;
  const reason = Object.freeze({ code: "media_negotiation_failed", message: `WebRTC ${update.state}.` });
  runtime.mediaClient?.close();
  runtime.webRtcStreams.clear();
  runtime.mediaMetadata.clear();
  if (runtime.transportDiscovery?.media.requestedMode === "webrtc") {
    renderTransportState("WebRTC error", "offline", `${reason.message} Retry media; snapshots are disabled by explicit mode.`);
    renderTransportWarning(reason, runtime.transportPlan?.installHint ?? "");
    resetCamera("WebRTC media failed. Retry after checking the Server media provider and network path.");
  } else {
    runtime.transportPlan = Object.freeze({ ...runtime.transportPlan, media: "snapshot", warning: reason, reason });
    renderTransportState("WSS + snapshots", "warning", "State is realtime; cameras use compatibility snapshots.");
    renderTransportWarning(reason, runtime.transportPlan.installHint ?? "");
    ensureDataPolling();
  }
}

function realtimeRequestId(prefix) {
  const suffix = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}-${suffix}`;
}

function subscriptionOptions(channel) {
  if (channel === "state") return { max_hz: clampRate(byId("stateRate").value, 0.2, 10, 2), delta: true };
  if (channel === "control_state") return { max_hz: 20, delta: true };
  if (channel === "control_applied") return { max_hz: 30, delta: false };
  if (channel === "metrics") return { max_hz: 1, delta: false };
  if (channel === "scene") return { max_hz: Math.min(30, clampRate(byId("stateRate").value, 0.2, 10, 2)), delta: true };
  if (channel === "plugin") return { delta: true };
  return { delta: true };
}

function openRealtimeSubscription(channel, generation = runtime.realtimeGeneration) {
  if (!realtimeActive() || !runtime.transportDiscovery.realtime.channels.includes(channel)) return;
  if (runtime.realtimeSubscriptions.has(channel)) return;
  if ([...runtime.realtimeRequestChannels.values()].some((pending) => pending.channel === channel && !pending.cancelled)) return;
  if (RUN_SCOPED_CHANNELS.has(channel) && (!Number.isSafeInteger(generation) || generation <= 0)) return;
  const requestId = realtimeRequestId(`subscribe-${channel.replaceAll("_", "-")}`);
  runtime.realtimeRequestChannels.set(requestId, { channel, generation });
  const envelope = {
    schema: REALTIME_SCHEMA,
    type: "subscription.open",
    request_id: requestId,
    channel,
    options: subscriptionOptions(channel),
  };
  if (RUN_SCOPED_CHANNELS.has(channel)) envelope.expected_generation = generation;
  runtime.realtimeSession.send(envelope);
}

function closeRealtimeSubscription(channel) {
  const subscription = runtime.realtimeSubscriptions.get(channel);
  runtime.realtimeSubscriptions.delete(channel);
  for (const [requestId, pending] of runtime.realtimeRequestChannels) {
    if (pending.channel === channel) runtime.realtimeRequestChannels.set(requestId, { ...pending, cancelled: true });
  }
  if (subscription && realtimeActive()) {
    runtime.realtimeSession.send({
      schema: REALTIME_SCHEMA,
      type: "subscription.close",
      request_id: realtimeRequestId(`unsubscribe-${channel.replaceAll("_", "-")}`),
      subscription_id: subscription.id,
    });
  }
}

function subscribeRealtimeChannels(generation) {
  for (const channel of ["run", "operation", "log"]) openRealtimeSubscription(channel, generation);
  if (Number.isSafeInteger(generation) && generation > 0) {
    for (const channel of ["state", "scene", "control_state", "plugin"]) {
      openRealtimeSubscription(channel, generation);
    }
  }
}

export function resetRunScopedRealtimeStreams(store) {
  if (!store || typeof store.reset !== "function") {
    throw new TypeError("run-scoped stream reset requires a realtime store");
  }
  for (const stream of RUN_SCOPED_STREAMS) store.reset(stream);
}

function replaceRunScopedSubscriptions(generation) {
  for (const channel of RUN_SCOPED_CHANNELS) closeRealtimeSubscription(channel);
  resetRunScopedRealtimeStreams(runtime.realtimeSession?.store);
  runtime.realtimeGeneration = Number.isSafeInteger(generation) && generation > 0 ? generation : 0;
  runtime.mediaClient?.close();
  runtime.webRtcStreams.clear();
  runtime.mediaMetadata.clear();
  if (runtime.realtimeGeneration > 0) {
    for (const channel of ["state", "scene", "control_state", "plugin"]) {
      openRealtimeSubscription(channel, runtime.realtimeGeneration);
    }
  }
  reconcileLiveChartData();
}

function streamChannel(stream) {
  if (["run", "state", "control_state", "control_applied", "operation", "log", "metrics"].includes(stream)) return stream;
  if (stream.startsWith("scene/")) return "scene";
  if (stream.startsWith("plugin/")) return "plugin";
  return null;
}

function expectedStreamGeneration(stream) {
  const channel = streamChannel(stream);
  return channel && RUN_SCOPED_CHANNELS.has(channel) ? runtime.realtimeGeneration : 0;
}

function applyRealtimeLaunchAndRun(value) {
  if (!value?.launch) return;
  const status = normalizeLaunchStatus(value.launch);
  const previousStatus = runtime.launchStatus;
  const generationChanged = previousStatus?.generation !== status.generation;
  const discoveryInvalidated = runDiscoveryRequiresInvalidation(previousStatus, status);
  const preserved = {
    discovery: runtime.transportDiscovery,
    plan: runtime.transportPlan,
  };
  if (launchTransitionRequiresRunReset(previousStatus, status)) {
    clearSimulationView(status.slotState === "idle"
      ? "The remote Run closed. Launch another configuration when ready."
      : `The remote Run changed to generation ${status.generation}; stale data and media were cleared.`);
    runtime.transportDiscovery = preserved.discovery;
    runtime.transportPlan = preserved.plan;
  }
  runtime.launchStatus = status;
  runtime.launchSlotState = status.slotState;
  runtime.launchDiscoveryError = "";
  if (discoveryInvalidated) invalidateRunDiscovery();
  if (generationChanged) {
    switchDisplayedLogGeneration(status.generation);
    runtime.pluginEvents = [];
    runtime.pluginGeneration = status.generation;
    resetArtifactPreview();
  }
  const scopedGeneration = realtimeRunScopeGeneration(status, runtime.realtimeGeneration);
  if (scopedGeneration !== runtime.realtimeGeneration) replaceRunScopedSubscriptions(scopedGeneration);
  if (status.slotState === "active" && value.run) {
    runtime.applicationOpened = value.run.application_opened === true || value.run.lifecycle_state !== "cold";
    renderRun(value.run);
  } else {
    runtime.applicationOpened = false;
    runtime.lifecycle = "cold";
    byId("lifecycle").textContent = "cold";
  }
  renderLaunchSources();
  renderLaunchPresentation();
  updateLaunchAvailability();
  updateControlAvailability();
  updateArtifactAvailability();
  if (dataPlanePollingAllowed(dataPlaneRuntimeSnapshot())) {
    if (snapshotCameraActive()) ensureDataPolling();
    else syncMediaSelection();
  }
}

function refreshRealtimeCameraDiscovery() {
  const previousCameraIds = runtime.cameras.map((camera) => camera.entityId);
  runtime.cameras = discoverCameraEntities(runtime.sceneCatalog, runtime.scenarioScene);
  runtime.selectedCameraIds = new Set(reconcileCameraSelection(
    runtime.cameras,
    runtime.selectedCameraIds,
    previousCameraIds,
  ));
  runtime.cameraDiscoveryGeneration = runtime.realtimeGeneration;
  renderCameraPicker();
  renderCameraTiles();
  if (snapshotCameraActive()) ensureDataPolling();
  else syncMediaSelection();
}

function applyRealtimeOperation(value) {
  const incoming = Array.isArray(value?.operations)
    ? value.operations
    : value?.operation
      ? [value.operation]
      : [];
  for (const operation of incoming) {
    if (typeof operation?.operation_id === "string") {
      runtime.realtimeOperations.set(operation.operation_id, operation);
      if (TERMINAL_OPERATION_STATES.has(operation.state)) {
        const waiter = runtime.realtimeOperationWaiters.get(operation.operation_id);
        if (waiter) {
          runtime.realtimeOperationWaiters.delete(operation.operation_id);
          waiter.resolve(operation);
        }
      }
    }
  }
  const operations = [...runtime.realtimeOperations.values()].slice(-200).reverse();
  runtime.lifecycleDataGate.syncOperations(operations, runtime.connectionGeneration);
  renderOperations(operations);
}

function applyRealtimePlugin(stream, value) {
  if (stream === "plugin/status") {
    const host = value?.status ?? value;
    const diagnostics = normalizePluginDiagnostics({ status: host }, (host?.instances ?? []).map((status) => ({ status })), {});
    runtime.lastPluginHost = host;
    runtime.lastPluginInstances = [...diagnostics.statuses];
    renderPluginSummary(host?.state ?? "Unavailable", host?.instances?.length ?? 0, runtime.lastPluginInstances.length);
    renderPluginDiagnostics(diagnostics.failures);
  } else if (stream === "plugin/event") {
    const incoming = Array.isArray(value?.events)
      ? value.events
      : value?.event
        ? [value.event]
        : Number.isSafeInteger(value?.sequence)
          ? [value]
          : [];
    const bySequence = new Map(runtime.pluginEvents.map((event) => [event.sequence, event]));
    for (const event of incoming) {
      if (Number.isSafeInteger(event?.sequence) && event.sequence > 0) bySequence.set(event.sequence, event);
    }
    runtime.pluginEvents = [...bySequence.values()].sort((left, right) => left.sequence - right.sequence).slice(-200);
    const diagnostics = normalizePluginDiagnostics({ status: runtime.lastPluginHost }, [], {});
    renderPluginDiagnostics(diagnostics.failures);
  }
}

function applyRealtimeLog(value) {
  if (value?.schema === "fastsim-log-page/1") {
    const page = normalizeServerLogPage(value, runtime.logCursor);
    if (page.droppedBefore) appendLogDropNotice(page.oldestSequence);
    for (const entry of page.entries) {
      if (runtime.realtimeLogSequences.has(entry.sequence)) continue;
      rememberRealtimeLogSequence(entry.sequence);
      appendServerLogEntry(entry);
    }
    runtime.logCursor = page.nextAfterSequence;
    return;
  }
  const entry = value?.entry ?? value;
  if (entry && typeof entry === "object") {
    if (Number.isSafeInteger(entry.sequence) && runtime.realtimeLogSequences.has(entry.sequence)) return;
    if (Number.isSafeInteger(entry.sequence)) rememberRealtimeLogSequence(entry.sequence);
    appendServerLogEntry({
      sequence: entry.sequence ?? 0,
      timestamp: entry.timestamp ?? Date.now() / 1000,
      level: SERVER_LOG_LEVELS.has(entry.level) ? entry.level : "info",
      source: String(entry.source ?? "server").slice(0, 128),
      event: String(entry.event ?? "log").slice(0, 128),
      message: String(entry.message ?? "").slice(0, 1024),
      generation: entry.generation ?? null,
    });
  }
}

function rememberRealtimeLogSequence(sequence) {
  runtime.realtimeLogSequences.add(sequence);
  while (runtime.realtimeLogSequences.size > 4096) {
    runtime.realtimeLogSequences.delete(runtime.realtimeLogSequences.values().next().value);
  }
}

function renderRealtimeStream(stream, value) {
  if (stream === "run") applyRealtimeLaunchAndRun(value);
  else if (stream === "state") renderState(value);
  else if (stream === "control_state") {
    runtime.controlState = value;
    renderControlState();
  } else if (stream === "control_applied") {
    applyControlAppliedFrame(value);
  } else if (stream === "metrics") {
    applyProcessMetrics(value);
  } else if (stream === "scene/scenario") {
    runtime.scenarioScene = value;
    refreshRealtimeCameraDiscovery();
  } else if (stream === "scene/catalog") {
    runtime.sceneCatalog = value;
    refreshRealtimeCameraDiscovery();
    if (runtime.sceneState) renderScene();
  } else if (stream === "scene/state") {
    runtime.sceneState = value;
    renderScene();
  } else if (stream.startsWith("plugin/")) applyRealtimePlugin(stream, value);
  else if (stream === "operation") applyRealtimeOperation(value);
  else if (stream === "log") applyRealtimeLog(value);
}

async function handleRealtimeEnvelope(envelope) {
  if (envelope.schema === MEDIA_SIGNAL_SCHEMA) {
    try { await runtime.mediaClient.handleSignal(envelope); } catch (error) {
      handleMediaState({ state: "failed" });
      appendEvent(`WebRTC signaling failed: ${error.message}`, "error");
    }
    return;
  }
  if (envelope.type === "subscription.accepted") {
    const pending = runtime.realtimeRequestChannels.get(envelope.request_id);
    if (!pending) return;
    runtime.realtimeRequestChannels.delete(envelope.request_id);
    if (pending.cancelled) {
      runtime.realtimeSession.send({
        schema: REALTIME_SCHEMA,
        type: "subscription.close",
        request_id: realtimeRequestId(`unsubscribe-${pending.channel.replaceAll("_", "-")}`),
        subscription_id: envelope.subscription_id,
      });
      return;
    }
    runtime.realtimeSubscriptions.set(pending.channel, {
      id: envelope.subscription_id,
      generation: pending.generation,
      streams: envelope.streams ?? [],
    });
    return;
  }
  if (envelope.type === "subscription.ended") {
    for (const [channel, subscription] of runtime.realtimeSubscriptions) {
      if (subscription.id === envelope.subscription_id) runtime.realtimeSubscriptions.delete(channel);
    }
    return;
  }
  if (envelope.type === "stream.reset") {
    runtime.realtimeSession.store.reset(envelope.stream);
    return;
  }
  if (["stream.snapshot", "stream.delta"].includes(envelope.type)) {
    const result = runtime.realtimeSession.store.apply(envelope, expectedStreamGeneration(envelope.stream));
    if (result.status === "resync") {
      runtime.realtimeSession.send({
        schema: REALTIME_SCHEMA,
        type: "stream.resync",
        request_id: realtimeRequestId("resync"),
        stream: result.stream,
        known_revision: result.knownRevision,
      });
    } else if (result.status === "applied") renderRealtimeStream(result.stream, result.value);
    return;
  }
  if (envelope.type === "generation.changed") {
    replaceRunScopedSubscriptions(realtimeGenerationChange(envelope));
    return;
  }
  if (envelope.type === "error") {
    const pending = runtime.realtimeRequestChannels.get(envelope.request_id);
    if (pending) runtime.realtimeRequestChannels.delete(envelope.request_id);
    const message = `${envelope.error?.code ?? "realtime_error"}: ${envelope.error?.message ?? "Realtime request failed"}`;
    appendEvent(message, "error");
    if (pending?.channel === "control_applied") {
      badge(byId("jointChartState"), "Command stream unavailable", "warning");
      byId("jointChartState").title = envelope.error?.message ?? "The applied-control stream could not be opened.";
    } else if (pending?.channel === "metrics") {
      badge(byId("performanceChartState"), "Metrics unavailable", "warning");
    }
    if (["media_provider_unavailable", "media_negotiation_failed", "webrtc_extra_missing"].includes(envelope.error?.code)) {
      handleMediaState({ state: "failed" });
    }
  }
}

function handleRealtimeSessionState(update) {
  if (update.state === "active") {
    stopAllPolling();
    runtime.realtimeSubscriptions.clear();
    runtime.realtimeRequestChannels.clear();
    runtime.realtimeGeneration = update.detail?.slotGeneration ?? 0;
    renderTransportState(
      runtime.transportPlan?.media === "webrtc" ? "WSS connected" : "WSS + snapshots",
      "online",
      `Session ${String(update.detail?.id ?? "").slice(0, 12) || "active"}`,
    );
    subscribeRealtimeChannels(runtime.realtimeGeneration);
    reconcileLiveChartData();
    if (
      runtime.transportPlan?.media === "webrtc" &&
      runtime.launchStatus?.generation === runtime.realtimeGeneration
    ) syncMediaSelection();
    else ensureDataPolling();
  } else if (update.state === "reconnecting" || update.state === "reconnect-failed") {
    runtime.mediaClient?.close({ signal: false });
    runtime.serverLive = false;
    badge(byId("connectionBadge"), "Reconnecting", "warning");
    renderTransportState("WSS reconnecting", "warning", update.detail?.message ?? `Retry in ${update.detail?.delayMs ?? 0} ms`);
    renderConnectionControls();
    if (runtime.connected && !document.hidden && !getPollingLanes().connection.active) {
      getPollingLanes().connection.start(1000);
    }
  } else if (["ticketing", "socket-opening", "authenticating"].includes(update.state)) {
    renderTransportState("Opening WSS", "warning", update.state.replaceAll("-", " "));
  }
}

function stopRealtimeTransport() {
  runtime.mediaClient?.close();
  runtime.realtimeSession?.stop();
  runtime.mediaClient = null;
  runtime.realtimeSession = null;
  runtime.realtimeSubscriptions.clear();
  runtime.realtimeRequestChannels.clear();
  for (const waiter of runtime.realtimeOperationWaiters.values()) waiter.resolve(null);
  runtime.realtimeOperationWaiters.clear();
  runtime.realtimeGeneration = 0;
  runtime.webRtcStreams.clear();
  runtime.mediaMetadata.clear();
}

async function startRealtimeTransport() {
  const discovery = runtime.transportDiscovery;
  runtime.clientId ??= newWebClientId();
  const session = new RealtimeSessionClient({
    baseUrl: runtime.backendBaseUrl,
    restClient: runtime.client,
    clientId: runtime.clientId,
    onState: handleRealtimeSessionState,
    onEnvelope: (envelope) => {
      runtime.realtimeEnvelopeQueue = runtime.realtimeEnvelopeQueue
        .then(() => handleRealtimeEnvelope(envelope))
        .catch((error) => appendEvent(`Realtime message rejected: ${error.message}`, "error"));
    },
  });
  const media = new RealtimeMediaClient({
    sendSignal: (envelope) => session.send(envelope),
    onState: handleMediaState,
    onTrack: installMediaStream,
    onTrackEnded: removeMediaStream,
    onMetadata: applyCameraMetadata,
  });
  runtime.realtimeSession = session;
  runtime.mediaClient = media;
  await session.start(discovery.realtime);
}

async function discoverTransport() {
  const capabilities = await jsonGet("/api/v1/capabilities");
  runtime.transportCapabilities = capabilities;
  runtime.transportDiscovery = normalizeTransportCapabilities(capabilities);
  runtime.transportPlan = chooseTransportPlan(runtime.transportDiscovery);
  renderTransportWarning(runtime.transportPlan.warning, runtime.transportPlan.installHint);
  if (runtime.transportPlan.fatal) {
    const reason = runtime.transportPlan.reason;
    renderTransportState("Transport unavailable", "offline", `${reason.code}: ${reason.message}`);
    renderTransportWarning(reason, runtime.transportPlan.installHint);
    resetCamera(runtime.transportPlan.installHint
      ? `${reason.message} Install with: ${runtime.transportPlan.installHint}`
      : reason.message);
    return false;
  }
  if (runtime.transportPlan.realtime) {
    try {
      await startRealtimeTransport();
      return true;
    } catch (error) {
      stopRealtimeTransport();
      const reason = Object.freeze({ code: "realtime_unavailable", message: error.message });
      if (runtime.transportDiscovery.media.requestedMode === "webrtc") {
        runtime.transportPlan = Object.freeze({ ...runtime.transportPlan, fatal: true, media: "unavailable", reason });
        renderTransportState("WSS unavailable", "offline", error.message);
        renderTransportWarning(reason, runtime.transportPlan.installHint);
        resetCamera("Realtime session failed; explicit WebRTC mode forbids snapshot fallback.");
        return false;
      }
      const snapshotReady = runtime.transportDiscovery.media.snapshot.jpeg;
      runtime.transportPlan = Object.freeze({
        ...runtime.transportPlan,
        realtime: false,
        media: snapshotReady ? "snapshot" : "unavailable",
        fatal: !snapshotReady,
        warning: reason,
        reason,
      });
      renderTransportWarning(reason, runtime.transportPlan.installHint);
      if (!snapshotReady) return false;
    }
  }
  renderTransportState("REST compatibility", "warning", "Periodic state and snapshot transport are active.");
  return false;
}

function getPollingLanes() {
  if (pollingLanes === null) {
    pollingLanes = {
      connection: new SingleFlightPollLane(pollConnection),
      launch: new SingleFlightPollLane(pollLaunchStatus),
      run: new SingleFlightPollLane(pollRunStatus),
      operations: new SingleFlightPollLane(pollOperations),
      logs: new SingleFlightPollLane(pollLogs),
      simulation: new SingleFlightPollLane(pollSimulation),
      camera: new SingleFlightPollLane(pollCamera),
      metrics: new SingleFlightPollLane(pollProcessMetrics),
    };
  }
  return pollingLanes;
}

function appendEvent(message, kind = "") {
  const level = kind === "error" ? "ERROR" : kind === "success" ? "OK" : "INFO";
  const item = document.createElement("li");
  const time = document.createElement("time");
  time.className = "log-time";
  time.dateTime = new Date().toISOString();
  time.textContent = new Date().toLocaleTimeString();
  const levelElement = document.createElement("span");
  levelElement.className = "log-level";
  levelElement.textContent = level;
  const source = document.createElement("span");
  source.className = "log-source";
  source.textContent = "web";
  const eventName = document.createElement("span");
  eventName.className = "log-event";
  eventName.textContent = kind === "error" ? "client.error" : kind === "success" ? "client.ready" : "client.info";
  const content = document.createElement("span");
  content.className = "log-message";
  content.textContent = message;
  item.append(time, levelElement, source, eventName, content);
  if (kind) item.className = kind;
  const log = byId("eventLog");
  const pinnedToBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
  log.append(item);
  while (log.children.length > 500) log.firstElementChild.remove();
  if (pinnedToBottom) log.scrollTop = log.scrollHeight;
}

function appendServerLogEntry(entry) {
  const item = document.createElement("li");
  item.className = `server-log ${entry.level === "error" ? "error" : entry.level === "warning" ? "warning" : ""}`.trim();
  item.dataset.sequence = String(entry.sequence);
  if (entry.generation !== null) item.dataset.generation = String(entry.generation);
  const time = document.createElement("time");
  time.className = "log-time";
  const timestamp = new Date(entry.timestamp * 1000);
  time.dateTime = Number.isNaN(timestamp.getTime()) ? "" : timestamp.toISOString();
  time.textContent = Number.isNaN(timestamp.getTime()) ? "—" : timestamp.toLocaleTimeString();
  const level = document.createElement("span");
  level.className = "log-level";
  level.textContent = entry.level.toUpperCase();
  const source = document.createElement("span");
  source.className = "log-source";
  source.textContent = entry.source;
  const eventName = document.createElement("span");
  eventName.className = "log-event";
  eventName.textContent = entry.event;
  const message = document.createElement("span");
  message.className = "log-message";
  message.textContent = entry.message;
  item.append(time, level, source, eventName, message);
  const log = byId("eventLog");
  const pinnedToBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
  log.append(item);
  while (log.children.length > 500) log.firstElementChild.remove();
  if (pinnedToBottom) log.scrollTop = log.scrollHeight;
}

function appendLogDropNotice(oldestSequence) {
  appendServerLogEntry({
    sequence: Math.max(0, oldestSequence - 1),
    timestamp: Date.now() / 1000,
    level: "warning",
    source: "server.logs",
    event: "history.dropped",
    message: `Earlier log entries were overwritten before sequence ${oldestSequence}.`,
    generation: runtime.logDisplayGeneration || null,
  });
}

function switchDisplayedLogGeneration(generation) {
  if (runtime.logDisplayGeneration === generation) return;
  runtime.logDisplayGeneration = generation;
  for (const item of byId("eventLog").querySelectorAll(".server-log")) item.remove();
}

async function pollLogs(ticket = null) {
  if (!runtime.connected || !runtime.serverLive || runtime.logsSupported === false) return;
  const connectionGeneration = runtime.connectionGeneration;
  const displayGeneration = runtime.logDisplayGeneration;
  const afterSequence = runtime.logCursor;
  try {
    const payload = await jsonGet(
      `/api/v1/logs?after_sequence=${afterSequence}&limit=500&wait_s=20`,
      [200],
      ticketRequestOptions(ticket),
    );
    if (
      !ticketCurrent(ticket) || !connectionCurrent(connectionGeneration) ||
      runtime.logDisplayGeneration !== displayGeneration
    ) return;
    const page = normalizeServerLogPage(payload, afterSequence);
    runtime.logsSupported = true;
    if (page.droppedBefore) appendLogDropNotice(page.oldestSequence);
    for (const entry of page.entries) {
      if (entry.generation !== null && displayGeneration > 0 && entry.generation !== displayGeneration) continue;
      appendServerLogEntry(entry);
    }
    runtime.logCursor = page.nextAfterSequence;
    if (page.hasMore) getPollingLanes().logs.trigger();
  } catch (error) {
    if (!ticketCurrent(ticket) || !connectionCurrent(connectionGeneration)) return;
    if (error?.status === 404 || error?.status === 501) {
      runtime.logsSupported = false;
      getPollingLanes().logs.stop();
      appendEvent("Server log stream is unavailable on this Server.");
      return;
    }
    appendEvent(`Server logs: ${error.message}`, "error");
  }
}

function operationDisplayName(kind) {
  const names = {
    "lifecycle.launch": "Run launch",
    "lifecycle.prepare": "Run prepare",
    "lifecycle.start": "Run start",
    "lifecycle.pause": "Run pause",
    "lifecycle.resume": "Run resume",
    "lifecycle.step": "Simulation step",
    "lifecycle.reset": "Run reset",
    "lifecycle.stop": "Run stop",
    "lifecycle.close": "Run close",
  };
  if (typeof kind !== "string") return "Operation";
  return names[kind] ?? kind.replace(/[._-]+/g, " ").replace(/^./, (value) => value.toUpperCase());
}

function badge(element, text, kind) {
  element.textContent = text;
  element.className = `badge ${kind}`;
}

function metric(element, text, { empty = false } = {}) {
  element.textContent = text;
  element.classList.toggle("metric-empty", empty);
}

function summaryValue(element, text, { empty = false, tone = "" } = {}) {
  element.textContent = text;
  element.classList.toggle("summary-empty", empty);
  if (tone) element.dataset.tone = tone;
  else delete element.dataset.tone;
}

function stateTone(value) {
  const state = String(value ?? "").toLowerCase();
  if (["running", "ready", "active", "online", "completed", "succeeded"].includes(state)) return "online";
  if (["starting", "stopping", "waiting", "paused", "pending", "degraded"].includes(state)) return "warning";
  if (["failed", "error", "offline", "unavailable", "fatal"].includes(state)) return "error";
  return "neutral";
}

function clearConnectionProblem() {
  byId("connectionProblem").hidden = true;
  byId("connectionProblemTitle").textContent = "";
  byId("connectionProblemDetail").textContent = "";
  byId("backendUrl").setAttribute("aria-invalid", "false");
}

function showConnectionProblem(problem) {
  byId("connectionProblemTitle").textContent = problem.title;
  byId("connectionProblemDetail").textContent = problem.detail;
  byId("connectionProblem").hidden = false;
  byId("backendUrl").setAttribute("aria-invalid", "true");
}

function updateControlAvailability() {
  for (const button of document.querySelectorAll("[data-action]")) {
    button.disabled = !lifecycleActionAllowed({
      connected: runtime.connected,
      serverLive: runtime.serverLive,
      launchSlotState: runtime.launchSlotState,
      launchGeneration: runtime.launchStatus?.generation ?? 0,
      lifecycle: runtime.lifecycle,
      lifecycleBlocked: runtime.lifecycleDataGate.blocked,
      action: button.dataset.action,
      allowedLifecycleActions: runtime.allowedLifecycleActions,
    });
  }
  const space = selectedSpace();
  const targetValidation = axisEditorValidation(targetEditorRawValues(), space?.axes?.length ?? 0);
  renderTargetValidation(targetValidation);
  byId("submitTrackButton").disabled = !(
    runtime.connected && runtime.serverLive && runtime.launchSlotState === "active" && runtime.applicationOpened &&
    Number.isSafeInteger(runtime.launchStatus?.generation) && runtime.launchStatus.generation > 0 &&
    !runtime.lifecycleDataGate.blocked && !runtime.trackSubmitting &&
    DATA_READY_LIFECYCLE_STATES.has(runtime.lifecycle) && runtime.targets.length &&
    Array.isArray(runtime.observedControlValues) && runtime.observedControlValues.length > 0 && targetValidation.valid
  );
}

function selectedLaunchSource() {
  return byId("launchSourceUpload").checked ? "upload" : "server_path";
}

function clearLaunchInputs({ clearPath = false } = {}) {
  byId("launchConfigFile").value = "";
  if (clearPath) byId("launchConfigPath").value = "";
}

function syncLaunchSourceFields() {
  const uploadSelected = selectedLaunchSource() === "upload";
  byId("launchServerFields").hidden = uploadSelected;
  byId("launchUploadFields").hidden = !uploadSelected;
  runtime.launchSubmitError = "";
  renderLaunchPresentation();
  updateLaunchAvailability();
}

function renderLaunchPresentation() {
  const error = runtime.launchSubmitError || runtime.launchDiscoveryError;
  const status = runtime.launchLocallySubmitting && runtime.launchStatus
    ? { ...runtime.launchStatus, slotState: "launching" }
    : runtime.launchStatus;
  const presentation = launchDisplayState(status, error);
  const badgeKind = presentation.state === "active"
    ? "online"
    : presentation.state === "launching" || presentation.state === "closing"
      ? "warning"
      : presentation.state === "error"
        ? "offline"
        : "neutral";
  badge(byId("launchState"), presentation.label, badgeKind);
  byId("launchDetail").textContent = presentation.detail;
}

function renderLaunchSources() {
  const status = runtime.launchStatus;
  const rootSelect = byId("launchRoot");
  const previousRoot = rootSelect.value;
  rootSelect.replaceChildren();
  for (const root of status?.serverPath.roots ?? []) rootSelect.add(new Option(root, root));
  if (previousRoot && status?.serverPath.roots.includes(previousRoot)) rootSelect.value = previousRoot;
  if (rootSelect.options.length === 0) rootSelect.add(new Option("No authorized roots", ""));

  const formats = status?.upload.formats ?? [...CONFIG_FILE_FORMATS];
  byId("launchConfigFile").accept = formats.join(",");
  const maxBytes = status?.upload.maxBytes;
  byId("launchUploadLimit").textContent = status?.upload.enabled === false
    ? "Configuration upload is disabled by this Server."
    : maxBytes
      ? `${formats.join(", ")} · maximum ${(maxBytes / (1024 * 1024)).toFixed(1)} MiB · UTF-8 text only`
      : "The Server advertises the accepted formats and size limit after connection.";

  byId("launchSourceServer").disabled = status?.serverPath.enabled !== true;
  byId("launchSourceUpload").disabled = status?.upload.enabled !== true;
  if (selectedLaunchSource() === "server_path" && status?.serverPath.enabled !== true && status?.upload.enabled === true) {
    byId("launchSourceUpload").checked = true;
  } else if (selectedLaunchSource() === "upload" && status?.upload.enabled !== true && status?.serverPath.enabled === true) {
    byId("launchSourceServer").checked = true;
  }
  const uploadSelected = selectedLaunchSource() === "upload";
  byId("launchServerFields").hidden = uploadSelected;
  byId("launchUploadFields").hidden = !uploadSelected;
}

function updateLaunchAvailability() {
  const status = runtime.launchStatus;
  const idle = status?.slotState === "idle";
  const available = runtime.connected && runtime.serverLive && idle &&
    !runtime.launchLocallySubmitting && !runtime.lifecycleDataGate.blocked;
  byId("launchSourceFields").disabled = !available;

  const uploadSelected = selectedLaunchSource() === "upload";
  const sourceEnabled = uploadSelected ? status?.upload.enabled === true : status?.serverPath.enabled === true;
  byId("launchRoot").disabled = !available || uploadSelected || status?.serverPath.enabled !== true;
  byId("launchConfigPath").disabled = !available || uploadSelected || status?.serverPath.enabled !== true;
  byId("launchConfigFile").disabled = !available || !uploadSelected || status?.upload.enabled !== true;
  byId("launchTargetState").disabled = !available;
  const hasInput = uploadSelected
    ? byId("launchConfigFile").files?.length === 1
    : Boolean(byId("launchRoot").value && byId("launchConfigPath").value);
  byId("launchButton").disabled = !(available && sourceEnabled && hasInput);
}

function resetLaunchView() {
  runtime.launchStatus = null;
  runtime.launchSlotState = "unknown";
  runtime.launchSubmitError = "";
  runtime.launchDiscoveryError = "";
  runtime.launchLocallySubmitting = false;
  clearLaunchInputs();
  byId("launchSourceServer").checked = true;
  byId("launchTargetState").value = "running";
  renderLaunchSources();
  renderLaunchPresentation();
  updateLaunchAvailability();
}

function clearSimulationView(message = "Connect to a FastSim Server to receive scene-camera frames.") {
  stopDataPolling();
  runtime.applicationOpened = false;
  runtime.lifecycle = "cold";
  runtime.allowedLifecycleActions = null;
  runtime.capabilities = null;
  runtime.capabilitiesGeneration = 0;
  runtime.capabilitiesRequest = null;
  runtime.targets = [];
  runtime.targetsGeneration = 0;
  runtime.targetsRequest = null;
  runtime.sceneCatalog = null;
  runtime.sceneState = null;
  runtime.scenarioScene = null;
  runtime.controlState = null;
  runtime.observedControlValues = null;
  runtime.trackSubmitting = false;
  runtime.previousClock = null;
  runtime.pollCounter = 0;
  runtime.lastPluginInstances = [];
  runtime.lastPluginHost = null;
  runtime.pluginEvents = [];
  runtime.pluginEventCursor = 0;
  runtime.pluginGeneration = 0;
  runtime.cameras = [];
  runtime.selectedCameraIds = new Set();
  runtime.cameraDiscoveryGeneration = 0;
  runtime.artifacts = [];
  runtime.artifactGeneration = 0;
  clearJointChartHistory();
  clearPerformanceHistory();
  badge(byId("jointChartState"), "Inactive", "neutral");
  metric(byId("runName"), "No active run", { empty: true });
  metric(byId("backend"), "Not selected", { empty: true });
  byId("lifecycle").textContent = "cold";
  summaryValue(byId("runId"), "None", { empty: true });
  metric(byId("tick"), "Waiting", { empty: true });
  metric(byId("simTime"), "Waiting", { empty: true });
  metric(byId("fps"), "Waiting", { empty: true });
  metric(byId("rtf"), "Waiting", { empty: true });
  byId("rawState").textContent = "—";
  renderPluginSummary("Unavailable", 0, 0);
  badge(byId("sceneState"), "Waiting", "neutral");
  badge(byId("controlSupport"), "Waiting", "neutral");
  summaryValue(byId("controlTargetCount"), "0", { empty: true });
  summaryValue(byId("controlTick"), "Waiting", { empty: true });
  renderSceneGroups([]);
  replaceWithEmptyRow(byId("operationRows"), 4, "No operations.");
  replaceWithEmptyRow(byId("pluginRows"), 4, "No plugin status.");
  replaceWithEmptyRow(byId("artifactRows"), 5, "No committed outputs.");
  replaceListMessage(byId("pluginFailureList"), "No plugin failures.");
  replaceListMessage(byId("pluginEventList"), "No plugin events.");
  renderArtifactSummary(null, 0);
  resetArtifactPreview();
  setTrackSubmitState("Not submitted", "neutral");
  renderTargets();
  renderJointOptions();
  renderJointChart();
  renderPerformanceCharts();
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
    runtime.connecting = false;
    runtime.applicationOpened = ready.body?.application_opened === true;
    runtime.lastConnectionError = null;
    const healthPresentation = connectionHealthPresentation(ready.response.status, ready.body);
    badge(byId("liveState"), "Live", "online");
    badge(byId("readyState"), healthPresentation.readyLabel, healthPresentation.readyKind);
    badge(byId("connectionBadge"), healthPresentation.connectionLabel, healthPresentation.connectionKind);
    renderConnectionControls();
    updateControlAvailability();
    if (!realtimeStateChannelActive() && pollingLanes?.connection.active) ensureControlPlanePolling();
    if (dataPlanePollingAllowed(dataPlaneRuntimeSnapshot())) ensureDataPolling();
    else stopDataPolling();
    return true;
  } catch (error) {
    if (!ticketCurrent(ticket) || !runtime.connected || connectionGeneration !== runtime.connectionGeneration) return;
    const wasLive = runtime.serverLive;
    const problem = connectionProblemPresentation(error, runtime.backendBaseUrl);
    const connectionLabel = problem.title === "Server unavailable" ? "Server unreachable" : problem.title;
    const detail = `${wasLive ? "Connection lost" : "Connection failed"}: ${error.message}`;
    stopAllPolling();
    stopRealtimeTransport();
    runtime.client?.close();
    runtime.tokenVault.clear();
    runtime.client = null;
    runtime.connected = false;
    runtime.connecting = false;
    runtime.serverLive = false;
    runtime.applicationOpened = false;
    runtime.lifecycle = "cold";
    runtime.transportCapabilities = null;
    runtime.transportDiscovery = null;
    runtime.transportPlan = null;
    runtime.connectionGeneration += 1;
    runtime.lifecycleDataGate.reset(runtime.connectionGeneration);
    runtime.lastConnectionError = error.message;
    resetLaunchView();
    clearSimulationView("FastSim Server is unavailable. Check the URL and start the Server before reconnecting.");
    badge(byId("liveState"), connectionLabel, "offline");
    badge(byId("readyState"), "Not connected", "neutral");
    badge(byId("connectionBadge"), connectionLabel, "offline");
    renderTransportState("Offline", "neutral", "Reconnect after the FastSim Server is available.");
    renderTransportWarning();
    renderConnectionControls();
    showConnectionProblem(problem);
    appendEvent(detail, "error");
    return false;
  }
}

async function pollLaunchStatus(ticket = null, connectionGeneration = runtime.connectionGeneration) {
  if (!runtime.connected || !runtime.serverLive) return null;
  try {
    const payload = await jsonGet("/api/v1/launch", [200], ticketRequestOptions(ticket));
    if (!ticketCurrent(ticket) || !connectionCurrent(connectionGeneration)) return null;
    const status = normalizeLaunchStatus(payload);
    const previousStatus = runtime.launchStatus;
    const generationChanged = previousStatus?.generation !== status.generation;
    const discoveryInvalidated = runDiscoveryRequiresInvalidation(previousStatus, status);
    const artifactRefreshBoundary = Number.isSafeInteger(status.generation) && status.generation > 0 && (
      previousStatus?.slotState !== status.slotState && ["active", "idle"].includes(status.slotState)
    );
    runtime.launchStatus = status;
    runtime.launchSlotState = status.slotState;
    runtime.launchDiscoveryError = "";
    if (discoveryInvalidated) invalidateRunDiscovery();
    if (launchTransitionRequiresRunReset(previousStatus, status)) {
      getPollingLanes().run.stop();
      clearSimulationView(["idle", "quarantined"].includes(status.slotState)
        ? status.slotState === "idle"
          ? "The remote Run closed. Launch another configuration when ready."
          : "The remote Run slot is quarantined; data polling remains disabled."
        : `The remote Run changed to generation ${status.generation}; stale Run data was cleared.`);
    }
    if (generationChanged) {
      switchDisplayedLogGeneration(status.generation);
      if (pollingLanes?.logs.active) {
        pollingLanes.logs.stop();
        if (runtime.connected && runtime.serverLive && !document.hidden) pollingLanes.logs.start(50);
      }
      runtime.pluginEventCursor = 0;
      runtime.pluginEvents = [];
      runtime.pluginGeneration = status.generation;
      runtime.artifacts = [];
      runtime.artifactGeneration = 0;
      resetArtifactPreview();
    }
    if (status.slotState === "active") {
      runtime.launchSubmitError = "";
      ensureRunPolling();
    } else {
      runtime.applicationOpened = false;
      getPollingLanes().run.stop();
      stopDataPolling();
    }
    renderLaunchSources();
    renderLaunchPresentation();
    updateLaunchAvailability();
    updateControlAvailability();
    updateArtifactAvailability();
    if (artifactRefreshBoundary) await refreshArtifacts(ticket, { silent: true });
    return status;
  } catch (error) {
    if (!ticketCurrent(ticket) || !connectionCurrent(connectionGeneration)) return null;
    runtime.launchDiscoveryError = `Launch discovery failed: ${error.message}`;
    renderLaunchPresentation();
    updateLaunchAvailability();
    return null;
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
    if (!ticketCurrent(ticket)) return;
    await ensureCameraDiscovery(ticket);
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
  runtime.allowedLifecycleActions = Array.isArray(run.allowed_lifecycle_actions)
    ? run.allowed_lifecycle_actions.filter((action) => KNOWN_LIFECYCLE_ACTIONS.has(action))
    : null;
  byId("lifecycle").textContent = runtime.lifecycle;
  metric(byId("runName"), run.name ?? "Unnamed run");
  metric(byId("backend"), run.backend ?? "Not reported", { empty: run.backend == null });
  summaryValue(byId("runId"), run.run_id ?? "None", { empty: run.run_id == null });
  byId("runId").title = run.run_id ?? "";
  updateControlAvailability();
}

function renderState(payload) {
  byId("rawState").textContent = JSON.stringify(payload, null, 2).slice(0, 30000);
  const clock = extractClock(payload);
  if (!clock) {
    badge(byId("connectionBadge"), "Invalid state clock", "offline");
    return;
  }
  if (
    runtime.previousClock && runtime.previousClock.generation === clock.generation &&
    (clock.tick < runtime.previousClock.tick || clock.simTime < runtime.previousClock.simTime)
  ) clearJointChartHistory();
  const performance = computePerformance(runtime.previousClock, clock, performanceNow());
  runtime.previousClock = performance.sample;
  metric(byId("tick"), String(clock.tick));
  metric(byId("simTime"), `${clock.simTime.toFixed(3)} s`);
  metric(byId("fps"), performance.tickFps === null ? "Sampling" : performance.tickFps.toFixed(1), {
    empty: performance.tickFps === null,
  });
  metric(byId("rtf"), performance.realTimeFactor === null ? "Sampling" : `${performance.realTimeFactor.toFixed(2)}×`, {
    empty: performance.realTimeFactor === null,
  });
  samplePerformanceFps(performance);
  if (realtimeStateChannelActive() && runtime.targetsGeneration !== activeRunGeneration()) {
    void ensureCapabilitiesAndTargets().catch((error) => appendEvent(`Control discovery: ${error.message}`, "error"));
  }
}

function renderControlState() {
  if (byId("leftPaneControl")?.hidden === false) refreshObservedStartValues();
  const clock = extractClock(runtime.controlState?.state?.world);
  renderControlSupport();
  summaryValue(byId("controlTick"), clock ? String(clock.tick) : "Waiting", { empty: clock === null });
  sampleSelectedJointState(clock);
}

function performanceNow() { return typeof performance === "undefined" ? Date.now() : performance.now(); }

function consoleDockVisible() { return !document.body.classList.contains("console-collapsed"); }

function jointPanelActive() {
  return runtime.activeConsolePanel === "consolePaneJoints" && consoleDockVisible() && !document.hidden;
}

function performancePanelActive() {
  return runtime.activeConsolePanel === "consolePanePerformance" && consoleDockVisible() && !document.hidden;
}

function selectedJointOption() {
  const key = byId("jointSeriesSelect")?.value ?? "";
  return runtime.jointOptions.find((option) => option.key === key) ?? null;
}

function clearJointChartHistory() {
  runtime.jointStateSeries.clear();
  runtime.jointCommandSeries.clear();
  runtime.latestAppliedCommands.clear();
  runtime.jointCommandBreakPending = false;
  runtime.jointCommandGapCount = 0;
  runtime.lastAppliedStreamError = null;
  byId("jointChartState").title = "";
}

function renderJointOptions() {
  const select = byId("jointSeriesSelect");
  if (!select) return;
  const previous = select.value;
  runtime.jointOptions = [...jointCurveOptions(runtime.targets)];
  select.replaceChildren();
  if (!runtime.jointOptions.length) {
    select.add(new Option("No joint-position target discovered", ""));
    select.disabled = true;
    clearJointChartHistory();
    renderJointChart("No joint-position target is available in this Run.");
    return;
  }
  for (const option of runtime.jointOptions) select.add(new Option(option.label, option.key));
  select.disabled = false;
  select.value = runtime.jointOptions.some((option) => option.key === previous) ? previous : runtime.jointOptions[0].key;
  if (select.value !== previous) clearJointChartHistory();
  renderJointChart();
}

function sampleSelectedJointState(clock = null) {
  if (!jointPanelActive()) return;
  const option = selectedJointOption();
  if (!option) return renderJointChart("Choose a joint to begin live sampling.");
  const target = runtime.targets[option.targetIndex];
  const space = target?.command_spaces?.[option.spaceIndex];
  const values = observedStartValues(runtime.controlState, target, space);
  const sampleClock = clock ?? extractClock(runtime.controlState?.state?.world);
  const value = values?.[option.axisIndex];
  if (sampleClock && Number.isFinite(value)) runtime.jointStateSeries.append({ time: sampleClock.simTime, value });
  renderJointChart();
}

function applyControlAppliedFrame(payload) {
  if (!jointPanelActive()) return;
  const option = selectedJointOption();
  if (!option) return;
  let frames;
  try {
    frames = appliedControlBatchItems(payload);
    runtime.lastAppliedStreamError = null;
  } catch (error) {
    badge(byId("jointChartState"), "Invalid command stream", "offline");
    if (runtime.lastAppliedStreamError !== error.message) appendEvent(`Applied control stream: ${error.message}`, "error");
    runtime.lastAppliedStreamError = error.message;
    return;
  }
  for (const frame of frames) {
    if (frame?.kind === "gap") {
      const itemCount = Number.isSafeInteger(frame.item_count) && frame.item_count > 0 ? frame.item_count : 1;
      runtime.jointCommandGapCount += itemCount;
      runtime.jointCommandBreakPending = true;
      badge(byId("jointChartState"), `Gap: ${runtime.jointCommandGapCount} frame${runtime.jointCommandGapCount === 1 ? "" : "s"}`, "warning");
      const firstTick = Number.isSafeInteger(frame.first_tick) ? frame.first_tick : "?";
      const lastTick = Number.isSafeInteger(frame.last_tick) ? frame.last_tick : "?";
      byId("jointChartState").title = `Applied-control data was dropped between ticks ${firstTick} and ${lastTick}.`;
      continue;
    }
    const samples = appliedJointCommandSamples(frame);
    for (const sample of samples) {
      const key = `${sample.entityId}\u0000${sample.resourceGroup}\u0000${sample.axis}`;
      runtime.latestAppliedCommands.set(key, sample);
      if (
        sample.entityId === option.entityId && sample.resourceGroup === option.resourceGroup &&
        sample.axis === option.axis && (!sample.commandSpace || sample.commandSpace === option.commandSpace)
      ) {
        runtime.jointCommandSeries.append({
          time: sample.time,
          value: sample.value,
          breakBefore: runtime.jointCommandBreakPending,
        });
        runtime.jointCommandBreakPending = false;
      }
    }
  }
  renderJointChart();
}

function renderJointChart(message = "") {
  const canvas = byId("jointChartCanvas");
  const empty = byId("jointChartEmpty");
  if (!canvas || !empty) return;
  const option = selectedJointOption();
  const series = [
    { label: "Command", color: "#ef8d62", samples: runtime.jointCommandSeries.values() },
    { label: "State", color: "#4ca5e8", samples: runtime.jointStateSeries.values() },
  ];
  const hasSamples = series.some((entry) => entry.samples.length);
  empty.hidden = hasSamples;
  if (!hasSamples) {
    empty.textContent = message || (jointPanelActive()
      ? "Waiting for applied commands and measured joint state."
      : "Open Joint Curves to start live sampling.");
    const context = canvas.getContext?.("2d");
    context?.clearRect(0, 0, canvas.width, canvas.height);
    return;
  }
  drawTimeSeriesChart(canvas, {
    series,
    xLabel: "Simulation time (s)",
    yLabel: option?.unit ? `Position (${option.unit})` : "Position",
  });
}

function clearPerformanceHistory() {
  for (const series of Object.values(runtime.performanceSeries)) series.clear();
  runtime.performanceOriginS = null;
  runtime.lastMetricsError = null;
  byId("performancePid").textContent = "PID —";
  byId("performanceFpsValue").textContent = "—";
  byId("performanceCpuValue").textContent = "—";
  byId("performanceGpuValue").textContent = "—";
  byId("performanceGpuValue").title = "";
  byId("performanceRamValue").textContent = "—";
  badge(byId("performanceChartState"), "Inactive", "neutral");
}

function performanceElapsedTime(sampledAt) {
  runtime.performanceOriginS ??= sampledAt;
  return Math.max(0, sampledAt - runtime.performanceOriginS);
}

function formatMebibytes(bytes) { return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`; }

function applyProcessMetrics(payload) {
  if (!performancePanelActive()) return;
  let metrics;
  try { metrics = normalizeProcessMetrics(payload); } catch (error) {
    badge(byId("performanceChartState"), "Invalid metrics", "offline");
    if (runtime.lastMetricsError !== error.message) appendEvent(`Performance metrics: ${error.message}`, "error");
    runtime.lastMetricsError = error.message;
    return;
  }
  runtime.metricsSupported = true;
  runtime.lastMetricsError = null;
  const time = performanceElapsedTime(metrics.sampledAt);
  runtime.performanceSeries.cpu.append({ time, value: metrics.cpuPercent });
  runtime.performanceSeries.ram.append({ time, value: metrics.rssBytes / (1024 * 1024) });
  if (metrics.gpuMemoryBytes !== null) {
    runtime.performanceSeries.gpu.append({ time, value: metrics.gpuMemoryBytes / (1024 * 1024) });
  }
  byId("performancePid").textContent = `PID ${metrics.pid}`;
  byId("performanceCpuValue").textContent = `${metrics.cpuPercent.toFixed(1)}%`;
  byId("performanceRamValue").textContent = formatMebibytes(metrics.rssBytes);
  byId("performanceGpuValue").textContent = metrics.gpuMemoryBytes === null
    ? "Unavailable"
    : formatMebibytes(metrics.gpuMemoryBytes);
  byId("performanceGpuValue").title = metrics.gpuMemoryUnavailableReason ?? "";
  badge(byId("performanceChartState"), "Live at 1 Hz", "online");
  renderPerformanceCharts();
}

function samplePerformanceFps(performanceSample) {
  if (!performancePanelActive() || performanceSample.tickFps === null) return;
  const sampledAt = Date.now() / 1000;
  runtime.performanceSeries.fps.append({ time: performanceElapsedTime(sampledAt), value: performanceSample.tickFps });
  byId("performanceFpsValue").textContent = `${performanceSample.tickFps.toFixed(1)} Hz`;
  renderPerformanceCharts();
}

function renderPerformanceCharts() {
  if (!performancePanelActive()) return;
  const definitions = [
    ["performanceFpsChart", runtime.performanceSeries.fps, "Tick rate (Hz)"],
    ["performanceCpuChart", runtime.performanceSeries.cpu, "CPU (%)"],
    ["performanceGpuChart", runtime.performanceSeries.gpu, "GPU memory (MiB)"],
    ["performanceRamChart", runtime.performanceSeries.ram, "Memory (MiB)"],
  ];
  for (const [id, series, label] of definitions) {
    drawTimeSeriesChart(byId(id), {
      series: [{ label, color: "#4ca5e8", samples: series.values() }],
      xLabel: "Wall time (s)",
      yLabel: label,
    });
  }
}

async function pollProcessMetrics(ticket = null) {
  if (!performancePanelActive() || !runtime.connected || !runtime.serverLive || runtime.metricsSupported === false) return;
  try {
    const payload = await jsonGet("/api/v1/metrics/process", [200], ticketRequestOptions(ticket));
    if (!ticketCurrent(ticket) || !performancePanelActive()) return;
    applyProcessMetrics(payload);
  } catch (error) {
    if (!ticketCurrent(ticket) || !performancePanelActive()) return;
    if (error?.status === 404 || error?.status === 501) {
      runtime.metricsSupported = false;
      getPollingLanes().metrics.stop();
      badge(byId("performanceChartState"), "Unsupported", "warning");
      return;
    }
    badge(byId("performanceChartState"), "Unavailable", "offline");
    if (runtime.lastMetricsError !== error.message) appendEvent(`Performance metrics: ${error.message}`, "error");
    runtime.lastMetricsError = error.message;
  }
}

function reconcileLiveChartData() {
  const metricsRealtime = realtimeActive() && runtime.transportDiscovery?.realtime.channels.includes("metrics");
  if (performancePanelActive() && runtime.connected && runtime.serverLive) {
    badge(byId("performanceChartState"), "Sampling", "warning");
    if (metricsRealtime) {
      getPollingLanes().metrics.stop();
      openRealtimeSubscription("metrics", 0);
    } else if (runtime.metricsSupported !== false && !getPollingLanes().metrics.active) {
      getPollingLanes().metrics.start(1000);
    }
  } else {
    getPollingLanes().metrics.stop();
    closeRealtimeSubscription("metrics");
    if (!performancePanelActive()) badge(byId("performanceChartState"), "Inactive", "neutral");
  }

  const appliedRealtime = realtimeActive() && runtime.transportDiscovery?.realtime.channels.includes("control_applied");
  if (jointPanelActive() && runtime.connected && runtime.serverLive && runtime.realtimeGeneration > 0) {
    if (appliedRealtime) {
      openRealtimeSubscription("control_applied", runtime.realtimeGeneration);
      if (runtime.jointCommandGapCount > 0) {
        badge(
          byId("jointChartState"),
          `Gap: ${runtime.jointCommandGapCount} frame${runtime.jointCommandGapCount === 1 ? "" : "s"}`,
          "warning",
        );
      } else badge(byId("jointChartState"), "Live", "online");
    } else {
      badge(byId("jointChartState"), "Command stream unavailable", "warning");
    }
    sampleSelectedJointState();
  } else {
    closeRealtimeSubscription("control_applied");
    if (!jointPanelActive()) badge(byId("jointChartState"), "Inactive", "neutral");
  }
}

async function ensureCapabilitiesAndTargets(ticket = null) {
  const generation = activeRunGeneration();
  if (generation <= 0) {
    renderControlSupport();
    updateControlAvailability();
    return;
  }
  const connectionGeneration = runtime.connectionGeneration;
  if (runtime.capabilitiesGeneration !== generation) {
    if (runtime.capabilitiesRequest?.generation !== generation) {
      const promise = jsonGet("/api/v1/capabilities", [200]);
      runtime.capabilitiesRequest = { generation, promise };
    }
    const request = runtime.capabilitiesRequest;
    try {
      const capabilities = await request.promise;
      if (
        runtime.capabilitiesRequest === request && connectionCurrent(connectionGeneration) &&
        activeRunResponseCurrent(runtime.launchStatus, generation)
      ) {
        runtime.capabilities = capabilities;
        runtime.capabilitiesGeneration = generation;
      }
    } finally {
      if (runtime.capabilitiesRequest === request) runtime.capabilitiesRequest = null;
    }
  }
  if (!connectionCurrent(connectionGeneration) || !activeRunResponseCurrent(runtime.launchStatus, generation)) return;

  if (runtime.capabilities?.writes?.control !== true) {
    runtime.targets = [];
    runtime.targetsGeneration = generation;
    renderTargets();
  } else if (runtime.targetsGeneration !== generation) {
    if (runtime.targetsRequest?.generation !== generation) {
      const promise = jsonGet("/api/v1/control/targets", [200]);
      runtime.targetsRequest = { generation, promise };
    }
    const request = runtime.targetsRequest;
    try {
      const targetPayload = await request.promise;
      if (
        runtime.targetsRequest === request && connectionCurrent(connectionGeneration) &&
        activeRunResponseCurrent(runtime.launchStatus, generation)
      ) {
        runtime.targets = Array.isArray(targetPayload.targets) ? targetPayload.targets : [];
        runtime.targetsGeneration = generation;
        renderTargets();
      }
    } finally {
      if (runtime.targetsRequest === request) runtime.targetsRequest = null;
    }
  }
  renderControlSupport();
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

async function ensureCameraDiscovery(ticket = null) {
  const slotGeneration = runtime.launchStatus?.generation ?? 0;
  if (!Number.isSafeInteger(slotGeneration) || slotGeneration <= 0) return;
  if (runtime.cameraDiscoveryGeneration === slotGeneration) return;
  let scenarioScene = null;
  if (runtime.capabilities?.reads?.scenario !== false) {
    try {
      scenarioScene = await jsonGet(
        "/api/v1/scenario/scene",
        [200],
        ticketRequestOptions(ticket),
      );
    } catch (error) {
      if (error?.status !== 501 && error?.status !== 404) throw error;
    }
  }
  if (!ticketCurrent(ticket) || runtime.launchStatus?.generation !== slotGeneration) return;
  const previousCameraIds = runtime.cameras.map((camera) => camera.entityId);
  runtime.scenarioScene = scenarioScene;
  runtime.cameras = discoverCameraEntities(runtime.sceneCatalog, scenarioScene);
  runtime.selectedCameraIds = new Set(reconcileCameraSelection(
    runtime.cameras,
    runtime.selectedCameraIds,
    previousCameraIds,
  ));
  runtime.cameraDiscoveryGeneration = slotGeneration;
  renderCameraPicker();
  renderCameraTiles();
}

function renderScene() {
  const rows = normalizeScene(runtime.sceneCatalog, runtime.sceneState);
  badge(byId("sceneState"), `${rows.length} entities`, rows.length ? "online" : "neutral");
  renderSceneGroups(rows);
  if (rows.length) refreshObservedStartValues();
}

function sceneTableRow(row) {
  const tr = document.createElement("tr");
  const identity = document.createElement("td");
  const identityBlock = document.createElement("span");
  identityBlock.className = "scene-entity-identity";
  const entityName = document.createElement("span");
  entityName.className = "scene-entity-name";
  entityName.textContent = row.displayName;
  entityName.title = `Canonical entity ID: ${row.entityId}`;
  identityBlock.append(entityName);
  identity.append(identityBlock);

  const pose = document.createElement("td");
  const xyz = Array.isArray(row.pose?.xyz_m) ? row.pose.xyz_m.slice(0, 3) : [];
  if (xyz.length === 3) {
    const vector = document.createElement("span");
    vector.className = "scene-vector";
    for (const [index, axis] of ["X", "Y", "Z"].entries()) {
      const item = document.createElement("span");
      item.className = `scene-axis scene-axis-${axis.toLowerCase()}`;
      const label = document.createElement("span");
      label.className = "scene-axis-label";
      label.textContent = axis;
      const value = document.createElement("span");
      value.className = "scene-axis-value";
      value.textContent = Number.isFinite(Number(xyz[index])) ? Number(xyz[index]).toFixed(3) : "—";
      item.append(label, value);
      vector.append(item);
    }
    pose.append(vector);
  } else {
    pose.textContent = "—";
  }

  const joints = document.createElement("td");
  const jointIds = Array.isArray(row.articulation?.joint_ids) ? row.articulation.joint_ids : [];
  if (jointIds.length) {
    const list = document.createElement("span");
    list.className = "scene-joint-list";
    jointIds.forEach((canonicalName, index) => {
      const item = document.createElement("span");
      item.className = "scene-joint";
      const jointName = document.createElement("span");
      jointName.className = "scene-joint-name";
      jointName.textContent = row.joints?.[index]?.displayName ?? canonicalName;
      jointName.title = `Canonical joint ID: ${row.joints?.[index]?.jointId ?? canonicalName}`;
      const value = document.createElement("span");
      value.className = "scene-joint-value";
      const numeric = Number(row.articulation.positions?.[index]);
      value.textContent = Number.isFinite(numeric) ? numeric.toFixed(3) : "—";
      const unit = document.createElement("span");
      unit.className = "scene-joint-unit";
      unit.textContent = row.articulation.position_units?.[index] ?? "";
      item.append(jointName, value, unit);
      list.append(item);
    });
    joints.append(list);
  } else {
    joints.textContent = "—";
  }
  tr.append(identity, pose, joints);
  return tr;
}

function renderSceneGroups(rows) {
  const groups = groupSceneRows(rows);
  byId("sceneGroups").replaceChildren(...groups.map((group) => {
    const section = document.createElement("section");
    section.className = "scene-group";
    section.dataset.group = group.id;
    section.dataset.empty = group.rows.length ? "false" : "true";
    section.setAttribute("aria-labelledby", `sceneGroupHeading-${group.id}`);

    const header = document.createElement("div");
    header.className = "scene-group-header";
    const heading = document.createElement("h3");
    heading.id = `sceneGroupHeading-${group.id}`;
    heading.textContent = group.label;
    const count = document.createElement("span");
    count.className = "scene-group-count";
    count.textContent = String(group.rows.length);
    count.setAttribute("aria-label", `${group.rows.length} entities`);
    header.append(heading, count);
    section.append(header);

    if (group.rows.length) {
      const tableWrap = document.createElement("div");
      tableWrap.className = "scene-group-table";
      const table = document.createElement("table");
      const tableHead = document.createElement("thead");
      const headRow = document.createElement("tr");
      for (const label of ["Entity", "Pose XYZ", "Joints"]) {
        const th = document.createElement("th");
        th.textContent = label;
        headRow.append(th);
      }
      tableHead.append(headRow);
      const body = document.createElement("tbody");
      body.replaceChildren(...group.rows.map(sceneTableRow));
      table.append(tableHead, body);
      tableWrap.append(table);
      section.append(tableWrap);
    }
    return section;
  }));
}

function renderTargets() {
  const select = byId("targetSelect");
  select.replaceChildren();
  if (!runtime.targets.length) {
    select.add(new Option("No controllable robot, articulation, or object", ""));
    renderSpaces();
    renderJointOptions();
    return;
  }
  runtime.targets.forEach((target, index) => {
    select.add(new Option(`${target.entity_id} / ${target.resource_group}`, String(index)));
  });
  select.value = "0";
  renderSpaces();
  renderJointOptions();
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
    clearControlEditor("Select a controllable target and command space.");
    return;
  }
  target.command_spaces.forEach((space, index) => select.add(new Option(space.command_space_id, String(index))));
  select.value = "0";
  updateTargetEditor();
}

function setTrackSubmitState(text, kind) {
  badge(byId("trackSubmitState"), text, kind);
}

function clearControlEditor(message) {
  runtime.observedControlValues = null;
  const empty = document.createElement("span");
  empty.className = "axis-values-empty";
  empty.textContent = message;
  byId("startValues").replaceChildren(empty);
  badge(byId("startValuesState"), "Not observed", "neutral");
  byId("copyStartValuesButton").disabled = true;
  byId("targetValues").replaceChildren();
  badge(byId("targetValuesState"), "Waiting", "neutral");
  const help = byId("targetValuesHelp");
  help.className = "field-message";
  help.textContent = message;
  setTrackSubmitState("Not submitted", "neutral");
}

function targetEditorRawValues() {
  return [...byId("targetValues").querySelectorAll("input[data-axis-index]")].map((input) => input.value);
}

function renderTargetValidation(validation) {
  const space = selectedSpace();
  const help = byId("targetValuesHelp");
  if (!space?.axes?.length) {
    badge(byId("targetValuesState"), "Waiting", "neutral");
    help.className = "field-message";
    help.hidden = false;
    help.textContent = "Select a target and command space.";
    return;
  }
  const inputs = [...byId("targetValues").querySelectorAll("input[data-axis-index]")];
  inputs.forEach((input) => {
    const valid = input.value.trim() !== "" && Number.isFinite(Number(input.value));
    input.setAttribute("aria-invalid", valid ? "false" : "true");
  });
  badge(
    byId("targetValuesState"),
    validation.valid ? "Ready" : `${validation.validCount}/${validation.expectedCount}`,
    validation.valid ? "online" : "warning",
  );
  help.className = `field-message ${validation.valid ? "success" : "error"}`;
  help.hidden = validation.valid;
  help.textContent = validation.valid ? "" : validation.message;
}

function renderObservedControlValues(space, values) {
  const output = byId("startValues");
  if (values === null) {
    const empty = document.createElement("span");
    empty.className = "axis-values-empty";
    empty.textContent = "No matching values in the latest control state.";
    output.replaceChildren(empty);
    badge(byId("startValuesState"), "Unavailable", "warning");
    byId("copyStartValuesButton").disabled = true;
    return;
  }
  output.replaceChildren(...space.axes.map((axis, index) => {
    const row = document.createElement("span");
    row.className = "axis-current-row";
    const name = document.createElement("span");
    name.className = "axis-name";
    name.textContent = axis.name;
    name.title = axis.name;
    const value = document.createElement("span");
    value.className = "axis-current-value";
    value.textContent = Number(values[index]).toFixed(6);
    const unit = document.createElement("span");
    unit.className = "axis-unit";
    unit.textContent = axis.units?.[0] ?? "—";
    row.append(name, value, unit);
    return row;
  }));
  badge(byId("startValuesState"), "Live", "online");
  byId("copyStartValuesButton").disabled = false;
}

async function copyObservedControlValues() {
  const space = selectedSpace();
  const values = runtime.observedControlValues;
  if (!space?.axes?.length || !Array.isArray(values) || values.length !== space.axes.length) return;
  const copy = space.axes.map((axis, index) => (
    `${axis.name}\t${Number(values[index]).toFixed(6)}\t${axis.units?.[0] ?? ""}`
  )).join("\n");
  try {
    if (typeof navigator.clipboard?.writeText !== "function") throw new Error("Clipboard API is unavailable");
    await navigator.clipboard.writeText(copy);
    badge(byId("startValuesState"), "Copied", "online");
  } catch (error) {
    badge(byId("startValuesState"), "Copy failed", "offline");
    appendEvent(`Copy current values: ${error.message}`, "error");
  }
}

function updateTargetEditor() {
  const target = selectedTarget();
  const space = selectedSpace();
  if (!target || !space?.axes?.length) {
    clearControlEditor("Select a target and command space.");
    updateControlAvailability();
    return;
  }
  runtime.observedControlValues = observedStartValues(runtime.controlState, target, space);
  renderObservedControlValues(space, runtime.observedControlValues);
  byId("targetValues").replaceChildren(...space.axes.map((axis, index) => {
    const label = document.createElement("label");
    label.className = "axis-target-row";
    label.htmlFor = `targetAxisValue${index}`;
    const name = document.createElement("span");
    name.className = "axis-name";
    name.textContent = axis.name;
    name.title = axis.name;
    const input = document.createElement("input");
    input.id = `targetAxisValue${index}`;
    input.type = "number";
    input.step = "any";
    input.inputMode = "decimal";
    input.autocomplete = "off";
    input.dataset.axisIndex = String(index);
    input.dataset.edited = "false";
    input.value = runtime.observedControlValues === null ? "" : Number(runtime.observedControlValues[index]).toFixed(6);
    input.setAttribute("aria-label", `Target ${axis.name} in ${axis.units?.[0] ?? "the advertised unit"}`);
    input.setAttribute("aria-describedby", "targetValuesHelp");
    input.addEventListener("input", () => {
      input.dataset.edited = "true";
      if (!runtime.trackSubmitting) setTrackSubmitState("Edited", "neutral");
      updateControlAvailability();
    });
    const unit = document.createElement("span");
    unit.className = "axis-unit";
    unit.textContent = axis.units?.[0] ?? "—";
    label.append(name, input, unit);
    return label;
  }));
  byId("targetDescriptor").textContent = JSON.stringify({
    entity_id: target.entity_id,
    resource_group: target.resource_group,
    command_space: space.command_space_id,
    axes: space.axes,
    controllers: space.controller_ids,
  }, null, 2);
  setTrackSubmitState("Not submitted", "neutral");
  updateControlAvailability();
}

function refreshObservedStartValues() {
  const target = selectedTarget();
  const space = selectedSpace();
  if (!target || !space?.axes?.length) return;
  const values = observedStartValues(runtime.controlState, target, space);
  runtime.observedControlValues = values;
  renderObservedControlValues(space, values);
  if (values !== null) {
    [...byId("targetValues").querySelectorAll("input[data-axis-index]")].forEach((input, index) => {
      if (input.dataset.edited !== "true") input.value = Number(values[index]).toFixed(6);
    });
  }
  updateControlAvailability();
}

async function submitTrack() {
  const connectionGeneration = runtime.connectionGeneration;
  runtime.trackSubmitting = true;
  setTrackSubmitState("Submitting", "warning");
  updateControlAvailability();
  try {
    const expectedSlotGeneration = requireActiveSlotGeneration(runtime.launchStatus);
    const payload = buildTrackRequest(
      selectedTarget(),
      selectedSpace(),
      runtime.observedControlValues,
      targetEditorRawValues(),
      byId("trackDuration").value,
      byId("preemptControl").checked,
    );
    const submitted = await jsonPost(
      "/api/v1/control/tracks",
      payload,
      `web-track-${crypto.randomUUID()}`,
      expectedSlotGeneration,
    );
    if (!connectionCurrent(connectionGeneration)) return;
    setTrackSubmitState("Accepted", "online");
    void watchOperation(submitted.operation_id, connectionGeneration);
  } catch (error) {
    if (!connectionCurrent(connectionGeneration)) return;
    setTrackSubmitState("Rejected", "offline");
    appendEvent(`Track rejected: ${error.message}`, "error");
  } finally {
    runtime.trackSubmitting = false;
    if (connectionCurrent(connectionGeneration)) updateControlAvailability();
  }
}

async function launchRun() {
  const connectionGeneration = runtime.connectionGeneration;
  const status = runtime.launchStatus;
  if (!status || status.slotState !== "idle") return;
  const gateLease = runtime.lifecycleDataGate.begin(connectionGeneration);
  if (gateLease === null) return;
  runtime.launchLocallySubmitting = true;
  runtime.launchSubmitError = "";
  renderLaunchPresentation();
  updateLaunchAvailability();

  let acceptedKind = null;
  let reachedTerminal = false;
  let requestPayload = null;
  try {
    const targetState = byId("launchTargetState").value;
    if (selectedLaunchSource() === "upload") {
      const files = byId("launchConfigFile").files;
      if (!files || files.length !== 1) throw new Error("select exactly one configuration file");
      const uploaded = await readConfigUploadFile(files[0], {
        formats: status.upload.formats,
        maxBytes: status.upload.maxBytes,
      });
      if (!connectionCurrent(connectionGeneration)) return;
      requestPayload = buildUploadLaunchRequest(uploaded.filename, uploaded.content, targetState, {
        formats: status.upload.formats,
        maxBytes: status.upload.maxBytes,
      });
      byId("launchConfigFile").value = "";
    } else {
      requestPayload = buildServerPathLaunchRequest(
        byId("launchRoot").value,
        byId("launchConfigPath").value,
        targetState,
        status.serverPath.roots,
        status.upload.formats,
      );
    }

    const submitted = await jsonPost(
      "/api/v1/run/launch",
      requestPayload,
      `web-launch-${crypto.randomUUID()}`,
    );
    requestPayload = null;
    if (!connectionCurrent(connectionGeneration)) return;
    acceptedKind = "lifecycle.launch";
    const operation = await watchOperation(submitted.operation_id, connectionGeneration);
    if (operation !== null && connectionCurrent(connectionGeneration)) {
      reachedTerminal = true;
      if (!realtimeStateChannelActive()) await pollLaunchStatus(null, connectionGeneration);
      if (!connectionCurrent(connectionGeneration)) return;
      if (operation.state === "succeeded") {
        if (!realtimeStateChannelActive() && runtime.launchSlotState === "active") await pollRunStatus(null, connectionGeneration);
      } else {
        runtime.launchSubmitError = `Run launch failed: ${operationFailureDetail(operation)}`;
      }
    }
  } catch (error) {
    if (!connectionCurrent(connectionGeneration)) return;
    runtime.launchSubmitError = `Launch failed: ${error.message}`;
    appendEvent(runtime.launchSubmitError, "error");
  } finally {
    requestPayload = null;
    if (connectionCurrent(connectionGeneration)) {
      byId("launchConfigFile").value = "";
      if (acceptedKind !== null && !reachedTerminal) {
        runtime.lifecycleDataGate.syncOperations(
          [{ kind: acceptedKind, state: "running" }],
          connectionGeneration,
        );
      }
      runtime.launchLocallySubmitting = false;
      runtime.lifecycleDataGate.end(gateLease, connectionGeneration);
      renderLaunchPresentation();
      updateLaunchAvailability();
    } else {
      runtime.lifecycleDataGate.end(gateLease, connectionGeneration);
    }
  }
}

async function lifecycleAction(action) {
  if (!lifecycleActionAllowed({
    connected: runtime.connected,
    serverLive: runtime.serverLive,
    launchSlotState: runtime.launchSlotState,
    launchGeneration: runtime.launchStatus?.generation ?? 0,
    lifecycle: runtime.lifecycle,
    lifecycleBlocked: runtime.lifecycleDataGate.blocked,
    action,
    allowedLifecycleActions: runtime.allowedLifecycleActions,
  })) {
    updateControlAvailability();
    return;
  }
  if (action === "close" && !(await confirmWorkbenchAction({
    title: "Close this Run?",
    message: "Plugin post-processing will run, simulation resources will be released, and this Run cannot be reopened.",
    confirmLabel: "Terminal Close",
    dangerous: true,
  }))) return;
  const connectionGeneration = runtime.connectionGeneration;
  const gateLease = runtime.lifecycleDataGate.begin(connectionGeneration);
  if (gateLease === null) return;
  let acceptedKind = null;
  let reachedTerminal = false;
  try {
    const expectedSlotGeneration = requireActiveSlotGeneration(runtime.launchStatus);
    const body = action === "step" ? { count: 1 } : null;
    const key = action === "close" ? `web-close-${crypto.randomUUID()}` : null;
    const submitted = await jsonPost(`/api/v1/run/${action}`, body, key, expectedSlotGeneration);
    if (!connectionCurrent(connectionGeneration)) return;
    runtime.applicationOpened = true;
    acceptedKind = `lifecycle.${action}`;
    const operation = await watchOperation(submitted.operation_id, connectionGeneration);
    if (operation !== null && connectionCurrent(connectionGeneration)) {
      if (!realtimeStateChannelActive()) {
        await pollLaunchStatus(null, connectionGeneration);
        if (runtime.launchSlotState === "active") await pollRunStatus(null, connectionGeneration);
      }
      if (operation.state === "succeeded" && action === "reset") clearJointChartHistory();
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
  if (realtimeStateChannelActive()) {
    const current = runtime.realtimeOperations.get(operationId);
    if (current && TERMINAL_OPERATION_STATES.has(current.state)) return current;
    return new Promise((resolve) => {
      runtime.realtimeOperationWaiters.set(operationId, { resolve, connectionGeneration });
    });
  }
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
      if (!realtimeStateChannelActive()) await pollLaunchStatus(null, connectionGeneration);
      if (!ticketCurrent(ticket) || !connectionCurrent(connectionGeneration)) return;
      if (runtime.launchSlotState === "active") {
        if (!realtimeStateChannelActive()) await pollRunStatus(null, connectionGeneration);
        if (!ticketCurrent(ticket) || !connectionCurrent(connectionGeneration)) return;
      }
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
    if (operationCanCancel(operation)) {
      const cancel = document.createElement("button");
      cancel.className = "compact danger secondary";
      cancel.textContent = "Cancel";
      cancel.dataset.tooltip = "Request cancellation for this queued or running operation. Terminal state is reported asynchronously.";
      cancel.setAttribute("aria-label", `Cancel operation ${operation.operation_id}`);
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
    void watchOperation(operation.operation_id, connectionGeneration);
  } catch (error) {
    if (!connectionCurrent(connectionGeneration)) return;
    appendEvent(`Cancellation failed: ${error.message}`, "error");
  }
}

async function pollPlugins(ticket = null, { force = false } = {}) {
  if (!force && runtime.pollCounter % 4 !== 1) return;
  const requestOptions = ticketRequestOptions(ticket);
  try {
    const hostPayload = await jsonGet("/api/v1/plugins/status", [200], requestOptions);
    const host = hostPayload.status;
    const instances = host?.instances ?? [];
    const generation = runtime.launchStatus?.generation ?? 0;
    if (runtime.pluginGeneration !== generation) {
      runtime.pluginGeneration = generation;
      runtime.pluginEventCursor = 0;
      runtime.pluginEvents = [];
    }
    const [exactResults, eventResult] = await Promise.all([
      Promise.allSettled(instances.slice(0, 32).map(async (instance) => {
        const name = encodeURIComponent(instance.instance);
        return jsonGet(`/api/v1/plugins/${name}/status`, [200], requestOptions);
      })),
      jsonGet(
        `/api/v1/plugins/events?after_sequence=${runtime.pluginEventCursor}&limit=200`,
        [200],
        requestOptions,
      ).then((value) => ({ value }), (error) => ({ error })),
    ]);
    if (!ticketCurrent(ticket)) return;
    const eventPayload = eventResult.value ?? { events: [] };
    const exactStatuses = exactResults
      .filter((item) => item.status === "fulfilled")
      .map((item) => item.value);
    const diagnostics = normalizePluginDiagnostics(hostPayload, exactStatuses, eventPayload);
    runtime.lastPluginHost = diagnostics.host;
    runtime.lastPluginInstances = diagnostics.statuses;
    runtime.pluginEvents = [...runtime.pluginEvents, ...diagnostics.events].slice(-200);
    if (Number.isSafeInteger(eventPayload.next_after_sequence)) {
      runtime.pluginEventCursor = Math.max(runtime.pluginEventCursor, eventPayload.next_after_sequence);
    }
    renderPluginSummary(host?.state ?? "Unavailable", instances.length, runtime.lastPluginInstances.length);
    renderPluginDiagnostics(diagnostics.failures);
  } catch (error) {
    if (!ticketCurrent(ticket)) return;
    renderPluginSummary(error.status === 501 ? "Unsupported" : "Unavailable", 0, 0);
    replaceWithEmptyRow(byId("pluginRows"), 4, error.status === 501 ? "Plugin status is unsupported." : "Plugin status is unavailable.");
  }
}

function renderPluginSummary(state, instances, exact) {
  const normalizedState = String(state || "Unavailable");
  summaryValue(byId("pluginHostState"), normalizedState, {
    empty: ["unsupported", "unavailable"].includes(normalizedState.toLowerCase()),
    tone: stateTone(normalizedState),
  });
  summaryValue(byId("pluginCount"), String(instances), { empty: instances === 0 });
  summaryValue(byId("pluginExactCount"), String(exact), { empty: exact === 0 });
}

function renderPluginDiagnostics(failures = []) {
  if (!runtime.lastPluginInstances.length) {
    replaceWithEmptyRow(byId("pluginRows"), 4, "No plugin instances.");
  } else {
    byId("pluginRows").replaceChildren(...runtime.lastPluginInstances.map((status) => {
      const row = document.createElement("tr");
      const instance = document.createElement("td");
      const identity = document.createElement("code");
      identity.textContent = status.instance;
      instance.append(identity);
      const role = document.createElement("td");
      const roleValue = document.createElement("span");
      roleValue.className = "plugin-role-value";
      roleValue.textContent = status.role ?? "—";
      role.append(roleValue);
      const state = document.createElement("td");
      const stateValue = document.createElement("span");
      stateValue.className = "plugin-state-value";
      stateValue.dataset.tone = stateTone(status.state);
      stateValue.textContent = status.state ?? "unknown";
      state.append(stateValue);
      const tasks = document.createElement("td");
      const taskValue = document.createElement("span");
      taskValue.className = "plugin-task-value";
      taskValue.textContent = Number.isSafeInteger(status.active_task_count) ? String(status.active_task_count) : "—";
      tasks.append(taskValue);
      row.append(instance, role, state, tasks);
      return row;
    }));
  }
  if (!failures.length) {
    replaceListMessage(byId("pluginFailureList"), "No plugin failures.");
  } else {
    byId("pluginFailureList").replaceChildren(...failures.map((failure) => {
      const item = document.createElement("li");
      item.className = failure.fatal ? "error" : "warning";
      const instance = document.createElement("span");
      instance.className = "plugin-event-instance";
      instance.textContent = failure.instance;
      const phase = document.createElement("span");
      phase.className = "plugin-event-phase";
      phase.textContent = failure.phase;
      const type = document.createElement("span");
      type.className = "plugin-event-type";
      type.textContent = failure.errorType;
      item.append(instance, phase, type);
      if (failure.fatal) {
        const fatal = document.createElement("strong");
        fatal.textContent = "Fatal";
        item.append(fatal);
      }
      return item;
    }));
  }
  if (!runtime.pluginEvents.length) {
    replaceListMessage(byId("pluginEventList"), "No plugin events.");
  } else {
    byId("pluginEventList").replaceChildren(...[...runtime.pluginEvents].reverse().map((event) => {
      const item = document.createElement("li");
      const sequence = document.createElement("span");
      sequence.className = "plugin-event-sequence";
      sequence.textContent = `#${event.sequence}`;
      const instance = document.createElement("span");
      instance.className = "plugin-event-instance";
      instance.textContent = event.instance;
      const topic = document.createElement("span");
      topic.className = "plugin-event-topic";
      topic.textContent = event.topic;
      item.append(sequence, instance, topic);
      if (event.payload !== null) {
        const payload = document.createElement("span");
        payload.className = "plugin-event-payload";
        payload.textContent = JSON.stringify(event.payload).slice(0, 180);
        item.append(payload);
      }
      return item;
    }));
  }
}

function renderArtifactSummary(generation, count, { truncated = false, message = "" } = {}) {
  const validGeneration = Number.isSafeInteger(generation) && generation > 0;
  summaryValue(byId("artifactGenerationValue"), validGeneration ? String(generation) : "None", {
    empty: !validGeneration,
  });
  summaryValue(byId("artifactCountValue"), truncated ? `${count}+` : String(count), {
    empty: count === 0,
    tone: count > 0 ? "online" : "",
  });
  const status = byId("artifactSummary");
  status.hidden = !message;
  status.textContent = message;
}

function updateArtifactAvailability() {
  const generation = runtime.launchStatus?.generation ?? 0;
  byId("refreshArtifactsButton").disabled = !(
    runtime.connected && runtime.serverLive && Number.isSafeInteger(generation) && generation > 0
  );
  byId("refreshPluginsButton").disabled = !dataPlanePollingAllowed(dataPlaneRuntimeSnapshot());
}

function formatArtifactBytes(value) {
  if (!Number.isSafeInteger(value) || value < 0) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size >= 10 || unit === 0 ? size.toFixed(0) : size.toFixed(1)} ${units[unit]}`;
}

async function refreshArtifacts(ticket = null, { silent = false } = {}) {
  const generation = runtime.launchStatus?.generation ?? 0;
  if (!runtime.connected || !runtime.serverLive || !Number.isSafeInteger(generation) || generation <= 0) {
    updateArtifactAvailability();
    return;
  }
  try {
    const headers = artifactGenerationHeaders(generation);
    const payload = await jsonGet(
      "/api/v1/run/artifacts",
      [200],
      { ...ticketRequestOptions(ticket), headers },
    );
    if (!ticketCurrent(ticket) || runtime.launchStatus?.generation !== generation) return;
    const catalog = normalizeArtifactCatalog(payload, generation);
    runtime.artifactGeneration = catalog.generation;
    runtime.artifacts = [...catalog.artifacts];
    renderArtifacts(catalog.truncated);
  } catch (error) {
    if (!ticketCurrent(ticket)) return;
    runtime.artifacts = [];
    runtime.artifactGeneration = generation;
    replaceWithEmptyRow(
      byId("artifactRows"),
      5,
      error.status === 501 ? "Run artifact access is not configured." : "Run artifacts are unavailable.",
    );
    renderArtifactSummary(generation, 0, {
      message: error.status === 501
        ? "Start FastSim Server with --output-root to expose committed outputs."
        : `Artifacts are unavailable for generation ${generation}: ${error.message}`,
    });
    if (!silent && error.status !== 501) appendEvent(`Run artifacts: ${error.message}`, "error");
  } finally {
    updateArtifactAvailability();
  }
}

function renderArtifacts(truncated = false) {
  const artifacts = runtime.artifacts;
  renderArtifactSummary(runtime.artifactGeneration, artifacts.length, { truncated });
  if (!artifacts.length) {
    replaceWithEmptyRow(byId("artifactRows"), 5, "No committed outputs in this Run generation.");
    return;
  }
  byId("artifactRows").replaceChildren(...artifacts.map((artifact) => {
    const row = document.createElement("tr");
    const name = document.createElement("td");
    const code = document.createElement("code");
    code.textContent = artifact.name;
    name.append(code);
    const type = document.createElement("td");
    type.textContent = artifact.type;
    const size = document.createElement("td");
    size.textContent = formatArtifactBytes(artifact.sizeBytes);
    const status = document.createElement("td");
    status.textContent = artifact.status;
    const actions = document.createElement("td");
    actions.className = "table-actions";
    if (artifact.previewSupported) {
      const preview = document.createElement("button");
      preview.className = "compact secondary";
      preview.textContent = "Preview";
      preview.dataset.tooltip = "Load a bounded local preview of this committed artifact without changing it.";
      preview.setAttribute("aria-label", `Preview artifact ${artifact.name}`);
      preview.addEventListener("click", () => void previewArtifact(artifact));
      actions.append(preview);
    }
    const download = document.createElement("button");
    download.className = "compact";
    download.textContent = "Download";
    download.dataset.tooltip = "Download the exact committed artifact bytes with generation and Range fencing.";
    download.setAttribute("aria-label", `Download artifact ${artifact.name}`);
    download.addEventListener("click", () => void downloadArtifact(artifact));
    actions.append(download);
    row.append(name, type, size, status, actions);
    return row;
  }));
}

async function fetchArtifact(artifact) {
  const generation = runtime.artifactGeneration;
  const connectionGeneration = runtime.connectionGeneration;
  const { response, body } = await request(
    artifactApiPath(artifact.name),
    {
      headers: artifactGenerationHeaders(generation),
      deadlineMs: MAX_REQUEST_DEADLINE_MS,
      responseMode: "arrayBuffer",
    },
    [200],
  );
  if (!connectionCurrent(connectionGeneration) || runtime.artifactGeneration !== generation) {
    throw new ApiProblem(409, "stale_slot_generation", "Run artifact generation changed during transfer");
  }
  if (
    response.headers.get("x-fastsim-artifact-name") !== artifact.name ||
    Number(response.headers.get("x-fastsim-slot-generation")) !== generation ||
    Number(response.headers.get("x-fastsim-total-bytes")) !== artifact.sizeBytes
  ) {
    throw new ApiProblem(500, "artifact_identity_mismatch", "Run artifact response identity is inconsistent");
  }
  return new Blob([body], { type: artifact.mediaType });
}

async function downloadArtifact(artifact) {
  try {
    if (artifact.sizeBytes > BLOB_DOWNLOAD_BYTES) {
      await downloadLargeArtifact(artifact);
      appendEvent(`Downloaded ${artifact.name}`, "success");
      return;
    }
    const blob = await fetchArtifact(artifact);
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = artifact.name.split("/").at(-1);
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    appendEvent(`Downloaded ${artifact.name}`, "success");
  } catch (error) {
    appendEvent(`Artifact download failed: ${error.message}`, "error");
  }
}

async function downloadLargeArtifact(artifact) {
  if (typeof window.showSaveFilePicker !== "function") {
    throw new Error("files above 64 MiB require a browser with the File System Access API; use the ranged HTTP endpoint otherwise");
  }
  const generation = runtime.artifactGeneration;
  const connectionGeneration = runtime.connectionGeneration;
  const handle = await window.showSaveFilePicker({ suggestedName: artifact.name.split("/").at(-1) });
  const writable = await handle.createWritable();
  let completed = false;
  try {
    for (const { start, end } of artifactByteRanges(artifact.sizeBytes)) {
      const headers = artifactGenerationHeaders(generation, { Range: `bytes=${start}-${end}` });
      const { response, body } = await request(
        artifactApiPath(artifact.name),
        { headers, deadlineMs: MAX_REQUEST_DEADLINE_MS, responseMode: "arrayBuffer" },
        [206],
      );
      if (!connectionCurrent(connectionGeneration) || runtime.artifactGeneration !== generation) {
        throw new ApiProblem(409, "stale_slot_generation", "Run artifact generation changed during transfer");
      }
      const expectedRange = `bytes ${start}-${end}/${artifact.sizeBytes}`;
      if (
        response.headers.get("content-range") !== expectedRange ||
        response.headers.get("x-fastsim-artifact-name") !== artifact.name ||
        Number(response.headers.get("x-fastsim-slot-generation")) !== generation ||
        Number(response.headers.get("x-fastsim-total-bytes")) !== artifact.sizeBytes ||
        body.byteLength !== end - start + 1
      ) {
        throw new ApiProblem(500, "artifact_identity_mismatch", "Run artifact range identity is inconsistent");
      }
      await writable.write({ type: "write", position: start, data: body });
    }
    await writable.close();
    completed = true;
  } finally {
    if (!completed) {
      try { await writable.abort(); } catch { /* The browser may have already closed the destination. */ }
    }
  }
}

async function previewArtifact(artifact) {
  try {
    if (artifact.sizeBytes > BLOB_DOWNLOAD_BYTES) throw new Error("browser preview exceeds 64 MiB");
    const blob = await fetchArtifact(artifact);
    resetArtifactPreview();
    byId("artifactPreview").hidden = false;
    byId("artifactPreviewTitle").textContent = artifact.name;
    if (artifact.type === "image") {
      runtime.artifactPreviewUrl = URL.createObjectURL(blob);
      byId("artifactPreviewImage").src = runtime.artifactPreviewUrl;
      byId("artifactPreviewImage").hidden = false;
    } else if (artifact.type === "video") {
      runtime.artifactPreviewUrl = URL.createObjectURL(blob);
      byId("artifactPreviewVideo").src = runtime.artifactPreviewUrl;
      byId("artifactPreviewVideo").hidden = false;
    } else {
      if (artifact.sizeBytes > TEXT_PREVIEW_BYTES) throw new Error("text preview exceeds 1 MiB");
      const text = await blob.text();
      let formatted = text;
      if (artifact.mediaType.includes("json") && artifact.type === "data") {
        try { formatted = JSON.stringify(JSON.parse(text), null, 2); } catch { /* JSONL remains line-oriented text. */ }
      }
      byId("artifactPreviewText").textContent = formatted.slice(0, TEXT_PREVIEW_BYTES);
      byId("artifactPreviewText").hidden = false;
    }
  } catch (error) {
    resetArtifactPreview();
    appendEvent(`Artifact preview failed: ${error.message}`, "error");
  }
}

function resetArtifactPreview() {
  if (runtime.artifactPreviewUrl) URL.revokeObjectURL(runtime.artifactPreviewUrl);
  runtime.artifactPreviewUrl = null;
  const preview = byId("artifactPreview");
  if (!preview) return;
  preview.hidden = true;
  byId("artifactPreviewImage").hidden = true;
  byId("artifactPreviewImage").removeAttribute("src");
  byId("artifactPreviewVideo").pause();
  byId("artifactPreviewVideo").hidden = true;
  byId("artifactPreviewVideo").removeAttribute("src");
  byId("artifactPreviewText").hidden = true;
  byId("artifactPreviewText").textContent = "";
}

function cameraCountToken(count) {
  return count >= 5 ? "many" : String(Math.max(0, count));
}

function revokeCameraFrame(entityId) {
  const frame = runtime.cameraFrames.get(entityId);
  if (frame?.url) URL.revokeObjectURL(frame.url);
  runtime.cameraFrames.delete(entityId);
}

function revokeAllCameraFrames() {
  for (const entityId of runtime.cameraFrames.keys()) revokeCameraFrame(entityId);
}

function renderCameraPicker() {
  const options = byId("cameraOptions");
  const all = byId("cameraSelectAll");
  options.replaceChildren();
  const selectedCount = runtime.cameras.filter((camera) => runtime.selectedCameraIds.has(camera.entityId)).length;
  all.disabled = runtime.cameras.length === 0;
  all.checked = runtime.cameras.length > 0 && selectedCount === runtime.cameras.length;
  all.indeterminate = selectedCount > 0 && selectedCount < runtime.cameras.length;
  byId("cameraPickerLabel").textContent = runtime.cameras.length
    ? `Cameras ${selectedCount}/${runtime.cameras.length}`
    : "Cameras none";
  if (!runtime.cameras.length) {
    const empty = document.createElement("span");
    empty.className = "camera-menu-empty";
    empty.textContent = "No RGB cameras discovered.";
    options.append(empty);
    return;
  }
  for (const camera of runtime.cameras) {
    const label = document.createElement("label");
    label.className = "camera-option";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.value = camera.entityId;
    checkbox.checked = runtime.selectedCameraIds.has(camera.entityId);
    checkbox.setAttribute("aria-label", `Show ${camera.entityId}`);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) runtime.selectedCameraIds.add(camera.entityId);
      else runtime.selectedCameraIds.delete(camera.entityId);
      renderCameraPicker();
      renderCameraTiles();
      if (runtime.transportPlan?.media === "webrtc") syncMediaSelection();
      else if (checkbox.checked && byId("cameraEnabled").checked) getPollingLanes().camera.trigger();
    });
    const copy = document.createElement("span");
    copy.textContent = camera.entityId;
    copy.title = camera.label;
    label.append(checkbox, copy);
    options.append(label);
  }
}

function renderCameraTiles(message = null) {
  const grid = byId("cameraImage");
  const selected = selectedCameraRequestIds(runtime.cameras, runtime.selectedCameraIds);
  const selectedSet = new Set(selected);
  for (const entityId of runtime.cameraFrames.keys()) {
    if (!selectedSet.has(entityId)) revokeCameraFrame(entityId);
  }
  runtime.cameraTiles.clear();
  grid.replaceChildren();
  grid.dataset.count = cameraCountToken(selected.length);
  for (const entityId of selected) {
    const camera = runtime.cameras.find((candidate) => candidate.entityId === entityId);
    const tile = document.createElement("article");
    tile.className = "camera-tile";
    tile.dataset.cameraEntity = entityId;
    const header = document.createElement("div");
    header.className = "camera-tile-header";
    const name = document.createElement("span");
    name.className = "camera-tile-name";
    name.textContent = entityId;
    name.title = camera?.label ?? entityId;
    const status = document.createElement("span");
    status.className = "camera-tile-status";
    status.textContent = "Waiting";
    header.append(name, status);
    const frameBox = document.createElement("div");
    frameBox.className = "camera-tile-frame";
    const image = document.createElement("img");
    image.alt = `Real FastSim scene-camera frame from ${entityId}`;
    const video = document.createElement("video");
    video.autoplay = true;
    video.muted = true;
    video.playsInline = true;
    video.setAttribute("aria-label", `Realtime FastSim scene-camera video from ${entityId}`);
    const tileMessage = document.createElement("span");
    tileMessage.className = "camera-tile-message";
    tileMessage.textContent = message ?? (byId("cameraEnabled").checked ? "Waiting for frame…" : "Camera media is disabled.");
    frameBox.append(image, video, tileMessage);
    const meta = document.createElement("div");
    meta.className = "camera-tile-meta";
    meta.textContent = camera?.width && camera?.height ? `${camera.width}×${camera.height} · no frame` : "No frame received";
    tile.append(header, frameBox, meta);
    grid.append(tile);
    runtime.cameraTiles.set(entityId, { image, video, message: tileMessage, meta, status });
    updateCameraTile(entityId);
  }
  const placeholder = byId("cameraPlaceholder");
  placeholder.hidden = selected.length > 0;
  placeholder.textContent = runtime.cameras.length === 0
    ? (message ?? "This Run advertises no RGB scene cameras.")
    : "No camera selected. Open Cameras and choose one or select All cameras.";
  updateCameraSummary();
}

function updateCameraTile(entityId) {
  const tile = runtime.cameraTiles.get(entityId);
  if (!tile) return;
  const frame = runtime.cameraFrames.get(entityId);
  const realtimeStream = runtime.webRtcStreams.get(entityId);
  tile.status.className = `camera-tile-status ${frame?.kind ?? ""}`.trim();
  tile.status.textContent = frame?.status ?? "Waiting";
  if (frame?.transport === "webrtc" && realtimeStream) {
    tile.image.removeAttribute("src");
    tile.image.classList.remove("visible");
    if (tile.video.srcObject !== realtimeStream.stream) tile.video.srcObject = realtimeStream.stream;
    tile.video.classList.add("visible");
    tile.message.hidden = true;
    installVideoFrameMetrics(entityId, tile.video);
  } else if (frame?.url) {
    tile.video.srcObject = null;
    tile.video.classList.remove("visible");
    tile.image.src = frame.url;
    tile.image.classList.add("visible");
    tile.message.hidden = true;
  } else {
    tile.video.srcObject = null;
    tile.video.classList.remove("visible");
    tile.image.removeAttribute("src");
    tile.image.classList.remove("visible");
    tile.message.hidden = false;
    tile.message.textContent = frame?.error ?? (byId("cameraEnabled").checked ? "Waiting for frame…" : "Camera media is disabled.");
  }
  tile.meta.textContent = frame?.error ?? frame?.meta ?? "No frame received";
}

function installVideoFrameMetrics(entityId, video) {
  if (video.dataset.frameMetrics === "true") return;
  video.dataset.frameMetrics = "true";
  let count = 0;
  let startedAt = performanceNow();
  const presented = (now, metadata) => {
    if (video.srcObject === null || !runtime.cameraTiles.has(entityId)) return;
    count += 1;
    if (now - startedAt >= 1000) {
      const fps = count * 1000 / (now - startedAt);
      const frame = runtime.cameraFrames.get(entityId);
      const cameraMeta = runtime.mediaMetadata.get(entityId);
      if (frame?.transport === "webrtc") {
        frame.meta = `${video.videoWidth || cameraMeta?.width || 1280}×${video.videoHeight || cameraMeta?.height || 720} WebRTC · ${fps.toFixed(1)} FPS${Number.isSafeInteger(cameraMeta?.tick) ? ` · tick ${cameraMeta.tick}` : ""}`;
        const tile = runtime.cameraTiles.get(entityId);
        if (tile) tile.meta.textContent = frame.meta;
      }
      count = 0;
      startedAt = now;
    }
    if (typeof video.requestVideoFrameCallback === "function") video.requestVideoFrameCallback(presented);
  };
  if (typeof video.requestVideoFrameCallback === "function") video.requestVideoFrameCallback(presented);
}

function updateCameraSummary() {
  const selected = selectedCameraRequestIds(runtime.cameras, runtime.selectedCameraIds);
  const live = selected.filter((entityId) => {
    const frame = runtime.cameraFrames.get(entityId);
    return Boolean(frame?.url || (frame?.transport === "webrtc" && runtime.webRtcStreams.has(entityId)));
  }).length;
  const failed = selected.filter((entityId) => runtime.cameraFrames.get(entityId)?.error).length;
  if (!runtime.cameras.length) badge(byId("cameraState"), "No cameras", "warning");
  else if (!selected.length) badge(byId("cameraState"), "0 selected", "neutral");
  else if (!byId("cameraEnabled").checked) badge(byId("cameraState"), "Media off", "neutral");
  else if (failed) badge(byId("cameraState"), `${live}/${selected.length} live`, "warning");
  else badge(byId("cameraState"), live ? `${live}/${selected.length} live` : `${selected.length} waiting`, live ? "online" : "neutral");
  summaryValue(
    byId("cameraMeta"),
    runtime.cameras.length ? `${selected.length} of ${runtime.cameras.length} selected` : "None discovered",
    { empty: runtime.cameras.length === 0, tone: live > 0 ? "online" : failed > 0 ? "warning" : "" },
  );
}

async function pollCamera(ticket = null) {
  if (
    !snapshotCameraActive() || !dataPlanePollingAllowed(dataPlaneRuntimeSnapshot()) ||
    !byId("cameraEnabled").checked
  ) return;
  const slotGeneration = runtime.launchStatus?.generation ?? 0;
  const connectionGeneration = runtime.connectionGeneration;
  const entities = selectedCameraRequestIds(runtime.cameras, runtime.selectedCameraIds);
  const codec = selectCameraImageCodec(runtime.transportCapabilities ?? runtime.capabilities);
  if (!entities.length) {
    updateCameraSummary();
    return;
  }
  await Promise.allSettled(entities.map(async (entityId) => {
    try {
      const { response, body } = await request(
        `/api/v1/cameras/${encodeURIComponent(entityId)}/${codec.format}?${codec.query}`,
        ticketRequestOptions(ticket),
      );
      if (
        !ticketCurrent(ticket) || !connectionCurrent(connectionGeneration) ||
        runtime.launchStatus?.generation !== slotGeneration || !runtime.selectedCameraIds.has(entityId)
      ) return;
      const metadata = cameraResponseMetadata(response.headers, entityId);
      if (metadata.width !== 1280 || metadata.height !== 720) {
        throw new Error(`expected 1280×720, received ${metadata.width}×${metadata.height}`);
      }
      const contentType = response.headers.get("content-type")?.split(";", 1)[0].trim().toLowerCase();
      if (contentType !== codec.mediaType) throw new Error(`camera returned unexpected media type ${contentType ?? "unknown"}`);
      const url = URL.createObjectURL(new Blob([body], { type: codec.mediaType }));
      const probe = new Image();
      probe.src = url;
      try {
        await probe.decode();
      } catch {
        URL.revokeObjectURL(url);
        throw new Error(`camera returned an undecodable ${codec.format.toUpperCase()} frame`);
      }
      if (
        !ticketCurrent(ticket) || !connectionCurrent(connectionGeneration) ||
        runtime.launchStatus?.generation !== slotGeneration || !runtime.selectedCameraIds.has(entityId)
      ) {
        URL.revokeObjectURL(url);
        return;
      }
      revokeCameraFrame(entityId);
      runtime.cameraFrames.set(entityId, {
        transport: "snapshot",
        url,
        status: "Live",
        kind: "online",
        meta: `${metadata.width}×${metadata.height} ${codec.format.toUpperCase()} · ${metadata.runId} · generation ${metadata.generation} · tick ${metadata.tick}`,
        error: "",
      });
    } catch (error) {
      if (
        !ticketCurrent(ticket) || !connectionCurrent(connectionGeneration) ||
        runtime.launchStatus?.generation !== slotGeneration || !runtime.selectedCameraIds.has(entityId)
      ) return;
      const previous = runtime.cameraFrames.get(entityId);
      runtime.cameraFrames.set(entityId, {
        ...(previous ?? {}),
        status: error?.status === 501 ? "Unsupported" : "Unavailable",
        kind: "warning",
        error: error?.status === 501 ? "Camera PNG is unsupported by this Run." : String(error?.message ?? error).slice(0, 512),
      });
    }
    updateCameraTile(entityId);
    updateCameraSummary();
  }));
}

function resetCamera(message) {
  revokeAllCameraFrames();
  renderCameraPicker();
  renderCameraTiles(message);
}

function reportUnsupported(label, error) {
  if (error?.status === 501) appendEvent(`${label} is unsupported by this Run.`);
  else appendEvent(`${label}: ${error?.message ?? error}`, "error");
}

function delay(milliseconds) { return new Promise((resolve) => setTimeout(resolve, milliseconds)); }

function pollingIntervals() {
  const stateHz = clampRate(byId("stateRate").value, 0.2, 10, 2);
  const cameraFps = clampRate(byId("cameraRate").value, 1, 60, 30);
  byId("stateRate").value = String(stateHz);
  byId("cameraRate").value = String(cameraFps);
  // Compatibility snapshots are deliberately bounded even when the WebRTC target is higher.
  return { stateMs: 1000 / stateHz, cameraMs: 1000 / Math.min(cameraFps, 15) };
}

function refreshRealtimeRates() {
  if (!realtimeStateChannelActive()) {
    restartPolling();
    return;
  }
  for (const channel of ["state", "scene", "control_state"]) closeRealtimeSubscription(channel);
  for (const channel of ["state", "scene", "control_state"]) {
    openRealtimeSubscription(channel, runtime.realtimeGeneration);
  }
  syncMediaSelection();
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
  pollingLanes.launch.stop();
  pollingLanes.run.stop();
  pollingLanes.operations.stop();
  pollingLanes.logs.stop();
  pollingLanes.metrics.stop();
  stopDataPolling();
}

function ensureControlPlanePolling() {
  if (realtimeStateChannelActive()) return;
  if (document.hidden || !runtime.connected || !runtime.serverLive) return;
  const lanes = getPollingLanes();
  if (!lanes.launch.active) lanes.launch.start(1000);
  ensureRunPolling();
  if (!lanes.operations.active) lanes.operations.start(250);
  if (!lanes.logs.active && runtime.logsSupported !== false) lanes.logs.start(50);
}

function ensureRunPolling() {
  if (realtimeStateChannelActive()) return;
  if (
    document.hidden || !runtime.connected || !runtime.serverLive ||
    runtime.launchSlotState !== "active" || runtime.lifecycleDataGate.blocked
  ) return;
  const lanes = getPollingLanes();
  if (!lanes.run.active) lanes.run.start(1000);
}

function ensureDataPolling() {
  if (!dataPlanePollingAllowed(dataPlaneRuntimeSnapshot())) return;
  const lanes = getPollingLanes();
  const intervals = pollingIntervals();
  if (!realtimeStateChannelActive() && !lanes.simulation.active) lanes.simulation.start(intervals.stateMs);
  if (snapshotCameraActive() && byId("cameraEnabled").checked && !lanes.camera.active) {
    lanes.camera.start(intervals.cameraMs);
  }
}

function restartPolling() {
  stopAllPolling();
  if (document.hidden || !runtime.connected) {
    reconcileLiveChartData();
    return;
  }
  if (realtimeStateChannelActive()) {
    if (snapshotCameraActive()) ensureDataPolling();
    syncMediaSelection();
    reconcileLiveChartData();
    return;
  }
  const lanes = getPollingLanes();
  const intervals = pollingIntervals();
  lanes.connection.start(1000);
  if (runtime.serverLive) {
    lanes.launch.start(1000);
    if (runtime.launchSlotState === "active" && !runtime.lifecycleDataGate.blocked) lanes.run.start(1000);
    lanes.operations.start(250);
    if (runtime.logsSupported !== false) lanes.logs.start(50);
  }
  if (dataPlanePollingAllowed(dataPlaneRuntimeSnapshot())) {
    lanes.simulation.start(intervals.stateMs);
    if (snapshotCameraActive() && byId("cameraEnabled").checked) lanes.camera.start(intervals.cameraMs);
  }
  reconcileLiveChartData();
}

function renderConnectionControls() {
  byId("connectButton").disabled = runtime.connected || runtime.connecting;
  byId("disconnectButton").disabled = !runtime.connected || runtime.connecting;
  byId("backendUrl").disabled = runtime.connected || runtime.connecting;
  byId("bearerToken").disabled = runtime.connected || runtime.connecting;
  byId("forgetTokenButton").disabled = runtime.connected || runtime.connecting || !runtime.tokenVault.configured;
  byId("tokenState").textContent = runtime.tokenVault.configured
    ? "Saved in this browser"
    : "No bearer token";
  const server = serverSelectionPresentation(runtime);
  byId("processSummary").textContent = server.value;
  byId("serverSummary").dataset.state = server.state;
  updateControlAvailability();
  updateLaunchAvailability();
  updateArtifactAvailability();
}

async function connectBackend() {
  stopAllPolling();
  stopRealtimeTransport();
  runtime.client?.close();
  clearConnectionProblem();
  runtime.connecting = true;
  renderConnectionControls();
  try {
    const baseUrl = normalizeBackendBaseUrl(byId("backendUrl").value, window.location.protocol);
    captureBearerToken(byId("bearerToken"), runtime.tokenVault);
    persistTextPreference(window.localStorage, BEARER_TOKEN_STORAGE_KEY, runtime.tokenVault.value);
    runtime.backendBaseUrl = persistBackendBaseUrl(window.localStorage, baseUrl);
    runtime.client = new DirectFastSimClient(baseUrl, { tokenVault: runtime.tokenVault });
    runtime.connected = true;
    runtime.serverLive = false;
    runtime.applicationOpened = false;
    runtime.lifecycle = "cold";
    runtime.logCursor = 0;
    runtime.realtimeLogSequences.clear();
    runtime.logDisplayGeneration = 0;
    runtime.logsSupported = null;
    runtime.metricsSupported = null;
    clearPerformanceHistory();
    runtime.transportCapabilities = null;
    runtime.transportDiscovery = null;
    runtime.transportPlan = null;
    runtime.lastConnectionError = null;
    for (const item of byId("eventLog").querySelectorAll(".server-log")) item.remove();
    runtime.connectionGeneration += 1;
    const connectionGeneration = runtime.connectionGeneration;
    runtime.lifecycleDataGate.reset(connectionGeneration);
    resetLaunchView();
    badge(byId("connectionBadge"), "Connecting…", "warning");
    badge(byId("liveState"), "Checking", "neutral");
    badge(byId("readyState"), "Checking", "neutral");
    renderConnectionControls();
    appendEvent(`Connecting directly to ${baseUrl}.`);
    const connected = await pollConnection();
    if (!connected || !connectionCurrent(connectionGeneration)) return;
    reconcileLiveChartData();
    const realtimeStarted = await discoverTransport();
    if (!connectionCurrent(connectionGeneration)) return;
    if (!realtimeStarted) await pollLaunchStatus(null, connectionGeneration);
    if (connectionCurrent(connectionGeneration) && !runtime.transportPlan?.fatal) restartPolling();
  } catch (error) {
    stopRealtimeTransport();
    runtime.client?.close();
    maskBearerTokenInput(byId("bearerToken"), runtime.tokenVault);
    runtime.client = null;
    runtime.connected = false;
    runtime.connecting = false;
    runtime.serverLive = false;
    resetLaunchView();
    badge(byId("connectionBadge"), "Disconnected", "offline");
    showConnectionProblem(connectionProblemPresentation(error, runtime.backendBaseUrl ?? byId("backendUrl").value));
    appendEvent(`Connection rejected: ${error.message}`, "error");
    renderConnectionControls();
  }
}

function disconnectBackend() {
  const previous = runtime.backendBaseUrl;
  disconnectDirectTransport(byId("bearerToken"), runtime.tokenVault, () => {
    stopAllPolling();
    stopRealtimeTransport();
    runtime.connectionGeneration += 1;
    runtime.lifecycleDataGate.reset(runtime.connectionGeneration);
    runtime.connected = false;
    runtime.connecting = false;
    runtime.client?.close();
  });
  runtime.serverLive = false;
  runtime.lastConnectionError = null;
  runtime.applicationOpened = false;
  runtime.client = null;
  runtime.transportCapabilities = null;
  runtime.transportDiscovery = null;
  runtime.transportPlan = null;
  resetLaunchView();
  badge(byId("connectionBadge"), "Disconnected", "offline");
  badge(byId("liveState"), "Not connected", "neutral");
  badge(byId("readyState"), "Not connected", "neutral");
  renderTransportState("Offline", "neutral", "Connect to discover realtime and media capabilities.");
  renderTransportWarning();
  clearConnectionProblem();
  clearSimulationView("Client disconnected. The FastSim Run was not stopped or closed.");
  renderConnectionControls();
  reconcileLiveChartData();
  appendEvent(`Disconnected from ${previous ?? "FastSim Server"}. The simulation was left unchanged.`, "success");
}

function installWorkbenchTabs() {
  const groups = new Map();
  for (const tab of document.querySelectorAll("[data-workbench-tab]")) {
    const group = tab.dataset.workbenchTab;
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(tab);
  }

  const activate = (tab, focus = false) => {
    const group = tab.dataset.workbenchTab;
    for (const candidate of groups.get(group) ?? []) {
      const selected = candidate === tab;
      candidate.setAttribute("aria-selected", selected ? "true" : "false");
      candidate.tabIndex = selected ? 0 : -1;
      const panel = byId(candidate.dataset.tabTarget);
      panel.hidden = !selected;
    }
    if (group === "console") {
      runtime.activeConsolePanel = tab.dataset.tabTarget;
      reconcileLiveChartData();
      if (runtime.activeConsolePanel === "consolePaneJoints") requestAnimationFrame(() => renderJointChart());
      if (runtime.activeConsolePanel === "consolePanePerformance") requestAnimationFrame(() => renderPerformanceCharts());
    }
    if (group === "left" && tab.dataset.tabTarget === "leftPaneControl") refreshObservedStartValues();
    if (focus) tab.focus();
  };

  for (const tabs of groups.values()) {
    for (const tab of tabs) {
      tab.addEventListener("click", () => activate(tab));
      tab.addEventListener("keydown", (event) => {
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        const current = tabs.indexOf(tab);
        let index = current;
        if (event.key === "Home") index = 0;
        else if (event.key === "End") index = tabs.length - 1;
        else index = (current + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
        activate(tabs[index], true);
      });
    }
    activate(tabs.find((tab) => tab.getAttribute("aria-selected") === "true") ?? tabs[0]);
  }
}

function installWorkbenchSplitter({ id, cssVariable, axis, min, max, initial, reverse = false }) {
  const splitter = byId(id);
  let value = initial;
  let dragging = false;
  const apply = (next) => {
    value = Math.max(min, Math.min(max, Math.round(next)));
    document.documentElement.style.setProperty(cssVariable, `${value}px`);
    splitter.setAttribute("aria-valuenow", String(value));
  };
  const pointerValue = (event) => {
    if (axis === "x") return reverse ? window.innerWidth - event.clientX : event.clientX;
    return window.innerHeight - event.clientY;
  };
  splitter.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    dragging = true;
    splitter.setPointerCapture(event.pointerId);
    apply(pointerValue(event));
  });
  splitter.addEventListener("pointermove", (event) => {
    if (dragging) apply(pointerValue(event));
  });
  const stop = (event) => {
    dragging = false;
    if (splitter.hasPointerCapture(event.pointerId)) splitter.releasePointerCapture(event.pointerId);
  };
  splitter.addEventListener("pointerup", stop);
  splitter.addEventListener("pointercancel", stop);
  splitter.addEventListener("dblclick", () => apply(initial));
  splitter.addEventListener("keydown", (event) => {
    const decreasing = axis === "x" ? (reverse ? "ArrowRight" : "ArrowLeft") : "ArrowDown";
    const increasing = axis === "x" ? (reverse ? "ArrowLeft" : "ArrowRight") : "ArrowUp";
    if (![decreasing, increasing, "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    if (event.key === "Home") apply(min);
    else if (event.key === "End") apply(max);
    else {
      const direction = event.key === increasing ? 1 : -1;
      apply(value + direction * (event.shiftKey ? 32 : 8));
    }
  });
  apply(initial);
}

function installWorkbenchLayout() {
  installButtonTooltips();
  installWorkbenchTabs();
  installWorkbenchSplitter({
    id: "controlRailSplitter",
    cssVariable: "--left-width",
    axis: "x",
    min: 260,
    max: 460,
    initial: 460,
  });
  installWorkbenchSplitter({
    id: "monitorRailSplitter",
    cssVariable: "--right-width",
    axis: "x",
    min: 320,
    max: 560,
    initial: Math.max(320, Math.min(398, Math.round(window.innerWidth * .28))),
    reverse: true,
  });
  installWorkbenchSplitter({
    id: "consoleSplitter",
    cssVariable: "--console-height",
    axis: "y",
    min: 180,
    max: 640,
    initial: Math.max(300, Math.min(360, Math.round(window.innerHeight * .36))),
  });
  byId("consoleCollapse").addEventListener("click", () => {
    const collapsed = document.body.classList.toggle("console-collapsed");
    const button = byId("consoleCollapse");
    button.textContent = collapsed ? "Expand" : "Collapse";
    button.setAttribute("aria-expanded", collapsed ? "false" : "true");
    reconcileLiveChartData();
  });
}

let workbenchDialogResolver = null;
let workbenchDialogPreviousFocus = null;

function settleWorkbenchDialog(accepted) {
  const layer = byId("workbenchDialogLayer");
  if (layer.hidden) return;
  layer.hidden = true;
  document.body.classList.remove("modal-open");
  const resolver = workbenchDialogResolver;
  workbenchDialogResolver = null;
  const previous = workbenchDialogPreviousFocus;
  workbenchDialogPreviousFocus = null;
  previous?.focus?.();
  resolver?.(Boolean(accepted));
}

function confirmWorkbenchAction({ title, message, confirmLabel = "Confirm", dangerous = false }) {
  if (workbenchDialogResolver !== null) settleWorkbenchDialog(false);
  workbenchDialogPreviousFocus = document.activeElement;
  byId("workbenchDialogTitle").textContent = title;
  byId("workbenchDialogMessage").textContent = message;
  const confirmButton = byId("workbenchDialogConfirm");
  confirmButton.textContent = confirmLabel;
  confirmButton.className = dangerous ? "danger" : "primary";
  const layer = byId("workbenchDialogLayer");
  layer.hidden = false;
  document.body.classList.add("modal-open");
  return new Promise((resolve) => {
    workbenchDialogResolver = resolve;
    requestAnimationFrame(() => byId("workbenchDialogCancel").focus());
  });
}

function installWorkbenchDialog() {
  const layer = byId("workbenchDialogLayer");
  byId("workbenchDialogClose").addEventListener("click", () => settleWorkbenchDialog(false));
  byId("workbenchDialogCancel").addEventListener("click", () => settleWorkbenchDialog(false));
  byId("workbenchDialogConfirm").addEventListener("click", () => settleWorkbenchDialog(true));
  layer.addEventListener("pointerdown", (event) => {
    if (event.target === layer) settleWorkbenchDialog(false);
  });
  document.addEventListener("keydown", (event) => {
    if (layer.hidden) return;
    if (event.key === "Escape") {
      event.preventDefault();
      settleWorkbenchDialog(false);
      return;
    }
    if (event.key !== "Tab") return;
    const controls = [
      byId("workbenchDialogClose"),
      byId("workbenchDialogCancel"),
      byId("workbenchDialogConfirm"),
    ];
    const current = controls.indexOf(document.activeElement);
    if (current < 0) return;
    const next = (current + (event.shiftKey ? -1 : 1) + controls.length) % controls.length;
    event.preventDefault();
    controls[next].focus();
  });
}

function installButtonTooltips() {
  const tooltip = byId("buttonTooltip");
  let activeButton = null;
  let hoveredButton = null;
  let focusedButton = null;
  let anchor = null;
  let tooltipSize = null;
  const setDescribedBy = (button, enabled) => {
    if (!button) return;
    const tokens = new Set((button.getAttribute("aria-describedby") ?? "").split(/\s+/).filter(Boolean));
    if (enabled) tokens.add(tooltip.id);
    else tokens.delete(tooltip.id);
    if (tokens.size) button.setAttribute("aria-describedby", [...tokens].join(" "));
    else button.removeAttribute("aria-describedby");
  };
  const place = (nextAnchor) => {
    if (!nextAnchor || tooltip.hidden) return;
    anchor = nextAnchor;
    if (tooltipSize === null) {
      const bounds = tooltip.getBoundingClientRect();
      tooltipSize = { width: bounds.width, height: bounds.height };
    }
    const position = tooltipViewportPosition({
      anchorX: anchor.x,
      anchorY: anchor.y,
      tooltipWidth: tooltipSize.width,
      tooltipHeight: tooltipSize.height,
      viewportWidth: window.innerWidth,
      viewportHeight: window.innerHeight,
    });
    tooltip.style.transform = `translate3d(${position.left}px, ${position.top}px, 0)`;
  };
  const focusAnchor = (button) => {
    const bounds = button.getBoundingClientRect();
    return { x: bounds.right, y: bounds.bottom };
  };
  const show = (button, nextAnchor) => {
    const copy = button?.dataset?.tooltip;
    if (!copy) return;
    if (activeButton !== button) setDescribedBy(activeButton, false);
    activeButton = button;
    setDescribedBy(button, true);
    tooltip.textContent = copy;
    tooltip.hidden = false;
    tooltipSize = null;
    place(nextAnchor);
  };
  const hide = () => {
    setDescribedBy(activeButton, false);
    activeButton = null;
    anchor = null;
    tooltipSize = null;
    tooltip.hidden = true;
    tooltip.textContent = "";
  };
  const focusIsVisible = () => {
    try {
      return focusedButton?.matches(":focus-visible") === true;
    } catch {
      return focusedButton === document.activeElement;
    }
  };
  document.addEventListener("pointerover", (event) => {
    const button = event.target.closest?.("button[data-tooltip]");
    if (!button) return;
    hoveredButton = button;
    show(button, { x: event.clientX, y: event.clientY });
  });
  document.addEventListener("pointermove", (event) => {
    if (hoveredButton) place({ x: event.clientX, y: event.clientY });
  });
  document.addEventListener("pointerout", (event) => {
    const button = event.target.closest?.("button[data-tooltip]");
    if (!button || button.contains(event.relatedTarget)) return;
    hoveredButton = null;
    if (focusedButton && focusIsVisible()) show(focusedButton, focusAnchor(focusedButton));
    else hide();
  });
  document.addEventListener("focusin", (event) => {
    focusedButton = event.target.closest?.("button[data-tooltip]") ?? null;
    if (focusedButton && !hoveredButton) show(focusedButton, focusAnchor(focusedButton));
  });
  document.addEventListener("focusout", (event) => {
    const button = event.target.closest?.("button[data-tooltip]");
    if (button === focusedButton) focusedButton = null;
    if (hoveredButton) return;
    hide();
  });
  window.addEventListener("resize", () => {
    tooltipSize = null;
    if (activeButton && anchor) place(anchor);
  });
  window.addEventListener("blur", hide);
}

function bootstrap() {
  installWorkbenchLayout();
  installWorkbenchDialog();
  clearSimulationView();
  resetLaunchView();
  byId("backendUrl").value = loadPersistedBackendBaseUrl(window.localStorage);
  const persistedToken = loadTextPreference(window.localStorage, BEARER_TOKEN_STORAGE_KEY);
  try {
    runtime.tokenVault.set(persistedToken);
  } catch {
    runtime.tokenVault.clear();
    persistTextPreference(window.localStorage, BEARER_TOKEN_STORAGE_KEY, "");
  }
  maskBearerTokenInput(byId("bearerToken"), runtime.tokenVault);
  byId("launchConfigPath").value = loadTextPreference(window.localStorage, CONFIG_PATH_STORAGE_KEY);
  renderConnectionControls();
  byId("connectButton").addEventListener("click", () => void connectBackend());
  byId("disconnectButton").addEventListener("click", disconnectBackend);
  byId("bearerToken").addEventListener("focus", () => revealBearerTokenInput(byId("bearerToken"), runtime.tokenVault));
  byId("bearerToken").addEventListener("blur", () => {
    try {
      captureBearerToken(byId("bearerToken"), runtime.tokenVault);
      persistTextPreference(window.localStorage, BEARER_TOKEN_STORAGE_KEY, runtime.tokenVault.value);
      clearConnectionProblem();
    } catch (error) {
      showConnectionProblem({ title: "Invalid bearer token", detail: error.message });
    }
    renderConnectionControls();
  });
  byId("forgetTokenButton").addEventListener("click", () => {
    clearBearerToken(byId("bearerToken"), runtime.tokenVault);
    persistTextPreference(window.localStorage, BEARER_TOKEN_STORAGE_KEY, "");
    renderConnectionControls();
  });
  byId("launchSourceServer").addEventListener("change", syncLaunchSourceFields);
  byId("launchSourceUpload").addEventListener("change", syncLaunchSourceFields);
  byId("launchRoot").addEventListener("change", () => {
    runtime.launchSubmitError = "";
    renderLaunchPresentation();
    updateLaunchAvailability();
  });
  byId("launchConfigPath").addEventListener("input", () => {
    persistTextPreference(window.localStorage, CONFIG_PATH_STORAGE_KEY, byId("launchConfigPath").value);
    runtime.launchSubmitError = "";
    renderLaunchPresentation();
    updateLaunchAvailability();
  });
  byId("launchConfigFile").addEventListener("change", () => {
    runtime.launchSubmitError = "";
    renderLaunchPresentation();
    updateLaunchAvailability();
  });
  byId("launchTargetState").addEventListener("change", () => {
    runtime.launchSubmitError = "";
    renderLaunchPresentation();
    updateLaunchAvailability();
  });
  byId("launchButton").addEventListener("click", () => void launchRun());
  for (const button of document.querySelectorAll("[data-action]")) {
    button.addEventListener("click", () => void lifecycleAction(button.dataset.action));
  }
  byId("targetSelect").addEventListener("change", renderSpaces);
  byId("spaceSelect").addEventListener("change", updateTargetEditor);
  byId("jointSeriesSelect").addEventListener("change", () => {
    clearJointChartHistory();
    sampleSelectedJointState();
  });
  byId("copyStartValuesButton").addEventListener("click", () => void copyObservedControlValues());
  byId("submitTrackButton").addEventListener("click", () => void submitTrack());
  byId("refreshOperationsButton").addEventListener("click", () => void pollOperations());
  byId("refreshPluginsButton").addEventListener("click", () => void pollPlugins(null, { force: true }));
  byId("refreshArtifactsButton").addEventListener("click", () => void refreshArtifacts());
  byId("closeArtifactPreviewButton").addEventListener("click", resetArtifactPreview);
  byId("clearEventsButton").addEventListener("click", () => { byId("eventLog").replaceChildren(); });
  byId("stateRate").addEventListener("change", refreshRealtimeRates);
  byId("cameraRate").addEventListener("change", () => {
    if (runtime.transportPlan?.media === "webrtc") syncMediaSelection();
    else restartPolling();
  });
  byId("cameraSelectAll").addEventListener("change", () => {
    runtime.selectedCameraIds = byId("cameraSelectAll").checked
      ? new Set(runtime.cameras.map((camera) => camera.entityId))
      : new Set();
    renderCameraPicker();
    renderCameraTiles();
    if (runtime.transportPlan?.media === "webrtc") syncMediaSelection();
    else if (runtime.selectedCameraIds.size && byId("cameraEnabled").checked) getPollingLanes().camera.trigger();
  });
  byId("cameraEnabled").addEventListener("change", () => {
    if (!byId("cameraEnabled").checked) {
      getPollingLanes().camera.stop();
      if (runtime.transportPlan?.media === "webrtc") syncMediaSelection();
      else resetCamera("Camera snapshots are disabled.");
    } else {
      ensureDataPolling();
      if (runtime.transportPlan?.media === "webrtc") syncMediaSelection();
      else getPollingLanes().camera.trigger();
    }
  });
  byId("retryMediaButton").addEventListener("click", () => {
    if (runtime.transportPlan?.media === "webrtc" && realtimeActive()) {
      runtime.mediaClient.close();
      syncMediaSelection();
    } else if (snapshotCameraActive()) getPollingLanes().camera.trigger();
  });
  document.addEventListener("visibilitychange", () => {
    if (realtimeStateChannelActive()) {
      if (runtime.transportPlan?.media === "webrtc") syncMediaSelection();
      else restartPolling();
    } else restartPolling();
    reconcileLiveChartData();
  });
  window.addEventListener("resize", () => {
    if (jointPanelActive()) renderJointChart();
    if (performancePanelActive()) renderPerformanceCharts();
  });
  window.addEventListener("beforeunload", () => {
    stopAllPolling();
    stopRealtimeTransport();
    runtime.client?.close();
    clearLaunchInputs();
    revokeAllCameraFrames();
    resetArtifactPreview();
  });
}

function renderEmbeddingBlocked() {
  const panel = byId("embeddingBlocked");
  document.querySelector("main").replaceChildren(panel);
  panel.classList.add("toolbar");
  panel.hidden = false;
  badge(byId("connectionBadge"), "Embedded page blocked", "offline");
  byId("processSummary").textContent = "Open this control plane in a top-level tab";
  byId("serverSummary").dataset.state = "blocked";
}

if (typeof document !== "undefined") {
  if (isTopLevelBrowsingContext(window)) bootstrap();
  else renderEmbeddingBlocked();
}
