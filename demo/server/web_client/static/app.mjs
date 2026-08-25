const TERMINAL_OPERATION_STATES = new Set(["succeeded", "failed", "cancelled"]);
const ACTIVE_OPERATION_STATES = new Set(["queued", "running", "cancellation_requested"]);
const TERMINAL_RUN_STATES = new Set(["stopped", "closed", "failed"]);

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
    this.setTimer = timerApi.setTimer ?? setTimeout;
    this.clearTimer = timerApi.clearTimer ?? clearTimeout;
    this.intervalMs = 1000;
    this.generation = 0;
    this.active = false;
    this.inFlight = false;
    this.timer = null;
    this.triggerPending = false;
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
    if (!this.inFlight) this.#schedule(immediate ? 0 : intervalMs);
  }

  stop() {
    this.generation += 1;
    this.active = false;
    this.triggerPending = false;
    this.#clearScheduled();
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
    const ticket = Object.freeze({
      generation,
      isCurrent: () => this.active && generation === this.generation,
    });
    try {
      await this.task(ticket);
    } finally {
      this.inFlight = false;
      if (this.active) this.#schedule(this.triggerPending ? 0 : this.intervalMs);
    }
  }
}

class ApiProblem extends Error {
  constructor(status, code, message, retryable = false) {
    super(`${code}: ${message}`);
    this.status = status;
    this.code = code;
    this.retryable = retryable;
  }
}

async function request(path, options = {}, accepted = [200]) {
  const response = await fetch(path, { cache: "no-store", ...options });
  const contentType = response.headers.get("content-type") ?? "";
  const body = contentType.includes("json") ? await response.json() : await response.arrayBuffer();
  if (!accepted.includes(response.status)) {
    const error = body?.error ?? {};
    throw new ApiProblem(response.status, error.code ?? "http_error", error.message ?? `HTTP ${response.status}`, error.retryable);
  }
  return { response, body };
}

async function jsonGet(path, accepted = [200]) {
  return (await request(`/sim${path}`, {}, accepted)).body;
}

async function jsonPost(path, body = null, idempotencyKey = null) {
  const headers = {};
  const options = { method: "POST", headers };
  if (body !== null) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;
  return (await request(`/sim${path}`, options, [202])).body;
}

function byId(id) { return document.getElementById(id); }

const runtime = {
  processRunning: false,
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
};

let pollingLanes = null;

function ticketCurrent(ticket) { return ticket === null || ticket === undefined || ticket.isCurrent(); }

function getPollingLanes() {
  if (pollingLanes === null) {
    pollingLanes = {
      process: new SingleFlightPollLane(pollProcess),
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
    if (!runtime.processRunning) button.disabled = true;
    else if (runtime.lifecycle === "closed") button.disabled = true;
    else if (runtime.lifecycle === "stopped" || runtime.lifecycle === "failed") {
      button.disabled = button.dataset.action !== "close";
    } else button.disabled = false;
  }
  byId("submitTrackButton").disabled = !(
    runtime.processRunning && runtime.applicationOpened &&
    !TERMINAL_RUN_STATES.has(runtime.lifecycle) && runtime.targets.length &&
    byId("startValues").value.trim()
  );
}

function clearSimulationView() {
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
  byId("entityRows").innerHTML = '<tr><td colspan="3" class="empty">No live scene state.</td></tr>';
  byId("operationRows").innerHTML = '<tr><td colspan="4" class="empty">No operations.</td></tr>';
  updateControlAvailability();
  resetCamera("Start the Run to receive real 1280×720 scene-camera PNG frames.");
}

async function pollProcess(ticket = null) {
  try {
    const { body } = await request("/local/process/status");
    if (!ticketCurrent(ticket)) return;
    const changed = runtime.processRunning !== body.running;
    runtime.processRunning = body.running;
    byId("processSummary").textContent = body.running
      ? `${body.config_name} · PID ${body.pid} · private port ${body.server_port}`
      : `${body.config_name} selected · server process stopped${body.last_returncode === null ? "" : ` · exit ${body.last_returncode}`}`;
    byId("launchButton").disabled = body.running;
    byId("stopProcessButton").disabled = !body.running;
    if (!body.running) {
      badge(byId("connectionBadge"), "Disconnected", "offline");
      if (changed) clearSimulationView();
      return;
    }
    updateControlAvailability();
    await pollReadiness(ticket);
  } catch (error) {
    if (!ticketCurrent(ticket)) return;
    runtime.processRunning = false;
    badge(byId("connectionBadge"), "Launcher error", "offline");
    appendEvent(error.message, "error");
  }
}

async function pollReadiness(ticket = null) {
  try {
    const { body, response } = await request("/sim/health/ready", {}, [200, 503]);
    if (!ticketCurrent(ticket)) return;
    runtime.applicationOpened = body.application_opened === true;
    if (response.status === 200) {
      badge(byId("connectionBadge"), runtime.applicationOpened ? "Connected" : "Server cold", runtime.applicationOpened ? "online" : "warning");
    } else {
      badge(byId("connectionBadge"), "Run not ready", "warning");
    }
    updateControlAvailability();
    ensureDataPolling();
  } catch (error) {
    if (!ticketCurrent(ticket)) return;
    badge(byId("connectionBadge"), "Starting…", "warning");
    if (!(error instanceof ApiProblem) || !error.retryable) appendEvent(error.message, "error");
  }
}

async function pollSimulation(ticket = null) {
  if (!runtime.processRunning || !runtime.applicationOpened || document.hidden) return;
  runtime.pollCounter += 1;
  try {
    const run = await jsonGet("/api/v1/run");
    if (!ticketCurrent(ticket)) return;
    renderRun(run);
    await pollOperations(ticket);
    await pollPlugins(ticket);
    if (!ticketCurrent(ticket)) return;
    if (TERMINAL_RUN_STATES.has(runtime.lifecycle)) {
      stopDataPolling();
      return;
    }

    const [stateResult, controlResult, sceneResult] = await Promise.allSettled([
      jsonGet("/api/v1/state"),
      jsonGet("/api/v1/control/state?timeout_s=2"),
      jsonGet("/api/v1/scene/state"),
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
  if (runtime.capabilities === null) {
    const capabilities = await jsonGet("/api/v1/capabilities");
    if (!ticketCurrent(ticket)) return;
    runtime.capabilities = capabilities;
  }
  if (runtime.targets.length === 0 && runtime.capabilities?.writes?.control !== false) {
    const targetPayload = await jsonGet("/api/v1/control/targets");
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
  const catalog = await jsonGet("/api/v1/scene/catalog?offset=0&limit=500");
  if (!ticketCurrent(ticket)) return;
  runtime.sceneCatalog = catalog;
}

function renderScene() {
  const rows = normalizeScene(runtime.sceneCatalog, runtime.sceneState);
  badge(byId("sceneState"), `${rows.length} entities`, rows.length ? "online" : "neutral");
  if (!rows.length) {
    byId("entityRows").innerHTML = '<tr><td colspan="3" class="empty">No published entity state.</td></tr>';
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
    appendEvent(`Track accepted as ${submitted.operation_id}`, "success");
    void watchOperation(submitted.operation_id);
  } catch (error) {
    appendEvent(`Track rejected: ${error.message}`, "error");
  }
}

async function lifecycleAction(action) {
  if (action === "close" && !window.confirm("Terminally close this immutable Run? It cannot be reopened.")) return;
  try {
    if (["reset", "stop", "close"].includes(action)) stopDataPolling();
    const body = action === "step" ? { count: 1 } : null;
    const key = action === "close" ? `web-close-${crypto.randomUUID()}` : null;
    const submitted = await jsonPost(`/api/v1/run/${action}`, body, key);
    runtime.applicationOpened = true;
    appendEvent(`${action} accepted as ${submitted.operation_id}`, "success");
    await watchOperation(submitted.operation_id);
    restartPolling();
  } catch (error) {
    appendEvent(`${action} failed: ${error.message}`, "error");
    restartPolling();
  }
}

async function watchOperation(operationId) {
  while (runtime.processRunning) {
    if (document.hidden) {
      await delay(500);
      continue;
    }
    try {
      const operation = await jsonGet(`/api/v1/operations/${encodeURIComponent(operationId)}`);
      await pollOperations();
      if (TERMINAL_OPERATION_STATES.has(operation.state)) {
        appendEvent(`${operation.kind} ${operation.state}`, operation.state === "succeeded" ? "success" : "error");
        return operation;
      }
    } catch (error) {
      appendEvent(`Operation polling failed: ${error.message}`, "error");
      return null;
    }
    await delay(150);
  }
  return null;
}

async function pollOperations(ticket = null) {
  if (!runtime.applicationOpened) return;
  try {
    const payload = await jsonGet("/api/v1/operations?offset=0&limit=50");
    if (!ticketCurrent(ticket)) return;
    renderOperations(payload.operations ?? []);
  } catch (error) {
    if (!ticketCurrent(ticket)) return;
    appendEvent(`Operations: ${error.message}`, "error");
  }
}

function renderOperations(operations) {
  if (!operations.length) {
    byId("operationRows").innerHTML = '<tr><td colspan="4" class="empty">No operations.</td></tr>';
    return;
  }
  byId("operationRows").replaceChildren(...operations.map((operation) => {
    const tr = document.createElement("tr");
    const kind = document.createElement("td");
    kind.textContent = operation.kind;
    const state = document.createElement("td");
    state.textContent = operation.state;
    const identifier = document.createElement("td");
    identifier.innerHTML = `<code>${operation.operation_id.slice(0, 12)}…</code>`;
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
  try {
    const operation = (await request(`/sim/api/v1/operations/${encodeURIComponent(operationId)}`, { method: "DELETE" })).body;
    appendEvent(`Cancellation requested: ${operation.operation_id}`, "success");
    void watchOperation(operation.operation_id);
  } catch (error) {
    appendEvent(`Cancellation failed: ${error.message}`, "error");
  }
}

async function pollPlugins(ticket = null) {
  if (runtime.pollCounter % 4 !== 1) return;
  try {
    const hostPayload = await jsonGet("/api/v1/plugins/status");
    const host = hostPayload.status;
    const instances = host?.instances ?? [];
    const exactStatuses = await Promise.all(instances.slice(0, 32).map(async (instance) => {
      const name = encodeURIComponent(instance.instance);
      return jsonGet(`/api/v1/plugins/${name}/status`);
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
  if (
    document.hidden || !runtime.processRunning || !runtime.applicationOpened ||
    TERMINAL_RUN_STATES.has(runtime.lifecycle) || !byId("cameraEnabled").checked
  ) return;
  const entity = byId("cameraEntity").value.trim();
  if (!/^sensors\.[A-Za-z][A-Za-z0-9_-]{0,127}$/.test(entity)) {
    resetCamera("Sensor ID must look like sensors.overview.");
    badge(byId("cameraState"), "Invalid entity", "offline");
    return;
  }
  try {
    const { response, body } = await request(`/sim/api/v1/cameras/${entity}/png?timeout_s=3`);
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

function stopAllPolling() {
  if (pollingLanes === null) return;
  pollingLanes.process.stop();
  stopDataPolling();
}

function ensureDataPolling() {
  if (
    document.hidden || !runtime.processRunning || !runtime.applicationOpened ||
    TERMINAL_RUN_STATES.has(runtime.lifecycle)
  ) return;
  const lanes = getPollingLanes();
  const intervals = pollingIntervals();
  if (!lanes.simulation.active) lanes.simulation.start(intervals.stateMs);
  if (byId("cameraEnabled").checked && !lanes.camera.active) {
    lanes.camera.start(intervals.cameraMs);
  }
}

function restartPolling() {
  stopAllPolling();
  if (document.hidden) return;
  const lanes = getPollingLanes();
  const intervals = pollingIntervals();
  lanes.process.start(1000);
  if (!TERMINAL_RUN_STATES.has(runtime.lifecycle)) {
    lanes.simulation.start(intervals.stateMs);
    if (byId("cameraEnabled").checked) lanes.camera.start(intervals.cameraMs);
  }
}

async function launchProcess() {
  stopAllPolling();
  try {
    const { body } = await request("/local/process/start", { method: "POST" }, [202]);
    appendEvent(`Started FastSim Server process ${body.pid}`, "success");
    restartPolling();
  } catch (error) {
    appendEvent(`Launch failed: ${error.message}`, "error");
    restartPolling();
  }
}

async function stopProcess() {
  if (!window.confirm("Stop the local fastsim-server process? Use Terminal close first when post-processing matters.")) return;
  stopAllPolling();
  try {
    await request("/local/process/stop", { method: "POST" });
    appendEvent("FastSim Server process stopped and reaped.", "success");
    restartPolling();
  } catch (error) {
    appendEvent(`Process stop failed: ${error.message}`, "error");
    restartPolling();
  }
}

function bootstrap() {
  clearSimulationView();
  byId("launchButton").addEventListener("click", () => void launchProcess());
  byId("stopProcessButton").addEventListener("click", () => void stopProcess());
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
    if (runtime.cameraUrl) URL.revokeObjectURL(runtime.cameraUrl);
  });
  restartPolling();
}

if (typeof document !== "undefined") bootstrap();
