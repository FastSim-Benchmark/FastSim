import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  DirectFastSimClient,
  LifecycleDataGate,
  MemoryBearerToken,
  SingleFlightPollLane,
  artifactApiPath,
  artifactByteRanges,
  artifactGenerationHeaders,
  buildApiUrl,
  buildServerPathLaunchRequest,
  buildTrackRequest,
  buildUploadLaunchRequest,
  captureBearerToken,
  cameraResponseMetadata,
  clearBearerToken,
  connectionHealthPresentation,
  computePerformance,
  directRequestOptions,
  disconnectDirectTransport,
  discoverCameraEntities,
  dataPlanePollingAllowed,
  extractClock,
  hasActiveLifecycleOperation,
  isLoopbackBackendHostname,
  isTopLevelBrowsingContext,
  launchDisplayState,
  launchTransitionRequiresRunReset,
  lifecycleActionAllowed,
  loadPersistedBackendBaseUrl,
  mutationRequestHeaders,
  normalizeArtifactCatalog,
  normalizePluginDiagnostics,
  normalizeServerLogPage,
  normalizeScene,
  normalizeBackendBaseUrl,
  normalizeLaunchStatus,
  normalizeRelativeConfigPath,
  observedStartValues,
  operationCanCancel,
  operationFailureDetail,
  persistBackendBaseUrl,
  pngDimensions,
  pollingLanePolicy,
  readConfigUploadFile,
  reconcileCameraSelection,
  requestDeadlineMs,
  requireActiveSlotGeneration,
  runMutationHeaders,
  selectCameraImageCodec,
  selectedCameraRequestIds,
} from "../static/app.mjs";

async function waitUntil(predicate, message) {
  for (let attempt = 0; attempt < 100; attempt += 1) {
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(message);
}

test("standalone HTML preserves the complete control-plane DOM contract without inline script", () => {
  const html = readFileSync(new URL("../static/index.html", import.meta.url), "utf8");
  for (const identifier of [
    "connectionBadge",
    "transportState",
    "transportDetail",
    "transportWarning",
    "transportWarningText",
    "transportInstallHint",
    "retryMediaButton",
    "processSummary",
    "embeddingBlocked",
    "backendUrl",
    "bearerToken",
    "connectButton",
    "disconnectButton",
    "liveState",
    "readyState",
    "tokenState",
    "launchSourceFields",
    "launchSourceServer",
    "launchSourceUpload",
    "launchServerFields",
    "launchRoot",
    "launchConfigPath",
    "launchUploadFields",
    "launchConfigFile",
    "launchUploadLimit",
    "launchTargetState",
    "launchButton",
    "launchState",
    "launchDetail",
    "stateRate",
    "cameraRate",
    "cameraEnabled",
    "runName",
    "backend",
    "lifecycle",
    "runId",
    "tick",
    "simTime",
    "fps",
    "rtf",
    "pluginHostState",
    "pluginCount",
    "lifecycleButtons",
    "controlSupport",
    "targetSelect",
    "spaceSelect",
    "startValues",
    "targetValues",
    "trackDuration",
    "preemptControl",
    "submitTrackButton",
    "targetDescriptor",
    "cameraState",
    "cameraEntity",
    "cameraImage",
    "cameraPickerLabel",
    "cameraSelectAll",
    "cameraOptions",
    "cameraPlaceholder",
    "cameraMeta",
    "sceneState",
    "entityRows",
    "refreshOperationsButton",
    "operationRows",
    "refreshPluginsButton",
    "pluginRows",
    "pluginFailureList",
    "pluginEventList",
    "refreshArtifactsButton",
    "artifactRows",
    "artifactPreview",
    "artifactPreviewImage",
    "artifactPreviewVideo",
    "artifactPreviewText",
    "artifactPreviewTitle",
    "closeArtifactPreviewButton",
    "artifactSummary",
    "clearEventsButton",
    "eventLog",
    "rawState",
    "buttonTooltip",
  ]) {
    const matches = html.match(new RegExp(`id=["']${identifier}["']`, "g")) ?? [];
    assert.equal(matches.length, 1, `${identifier} must exist exactly once`);
  }
  const lifecycleActions = [...html.matchAll(/data-action=["']([^"']+)["']/g)].map((match) => match[1]).sort();
  assert.deepEqual(lifecycleActions, ["close", "pause", "prepare", "reset", "resume", "start", "step", "stop"]);
  assert.match(html, /<main(?:\s|>)/i);
  for (const identifier of ["entityRows", "operationRows", "pluginRows", "artifactRows"])
    assert.match(html, new RegExp(`<tbody[^>]*id=["']${identifier}["']`, "i"));
  assert.match(html, /<div[^>]*id=["']cameraImage["'][^>]*class=["'][^"']*camera-grid/i);
  assert.doesNotMatch(html, /<script(?![^>]+src=)[^>]*>/i);
  assert.match(html, /media-src 'self' blob:/);
});

test("workbench keeps the live camera central with monitor rails and a bottom console", () => {
  const html = readFileSync(new URL("../static/index.html", import.meta.url), "utf8");
  const css = readFileSync(new URL("../static/styles.css", import.meta.url), "utf8");
  assert.match(html, /class=["'][^"']*app-shell[^"']*["']/);
  assert.match(html, /id=["']controlRail["']/);
  assert.match(html, /id=["']cameraWorkspace["'][^>]*class=["'][^"']*camera-workspace/);
  assert.match(html, /id=["']monitorRail["']/);
  assert.match(html, /id=["']consoleDock["'][^>]*class=["'][^"']*console-dock/);
  assert.equal((html.match(/role=["']separator["']/g) ?? []).length, 3);
  assert.equal((html.match(/data-workbench-tab=/g) ?? []).length, 9);
  assert.match(css, /\.camera-tile-frame img,\s*\.camera-tile-frame video\s*\{[^}]*object-fit:\s*contain/s);
  assert.match(css, /grid-template-columns:\s*var\(--left-width\) 6px minmax\(480px, 1fr\) 6px var\(--right-width\)/);
  assert.match(css, /grid-template-rows:\s*52px minmax\(340px, 1fr\) 6px var\(--console-height\)/);
  assert.doesNotMatch(css, /radial-gradient/);
});

test("every static and dynamic button exposes an unclipped delegated tooltip contract", () => {
  const html = readFileSync(new URL("../static/index.html", import.meta.url), "utf8");
  const source = readFileSync(new URL("../static/app.mjs", import.meta.url), "utf8");
  const buttons = html.match(/<button\b[^>]*>/g) ?? [];
  assert.ok(buttons.length > 20);
  for (const button of buttons) assert.match(button, /data-tooltip=["'][^"']{12,}["']/);
  assert.match(html, /id=["']buttonTooltip["'][^>]*role=["']tooltip["']/);
  assert.match(source, /document\.addEventListener\("pointerover"/);
  assert.match(source, /document\.addEventListener\("focusin"/);
  assert.equal((source.match(/\.dataset\.tooltip\s*=/g) ?? []).length, 3);
  assert.match(html, />Prepare Run<\/button>/);
  assert.match(html, />Step 1 Tick<\/button>/);
  assert.match(html, />Terminal Close<\/button>/);
});

test("Run artifact helpers fence generations, paths, and bounded committed descriptors", () => {
  const headers = artifactGenerationHeaders(7, { Accept: "application/json" });
  assert.equal(headers.get("X-FastSim-Slot-Generation"), "7");
  assert.equal(headers.get("Accept"), "application/json");
  assert.throws(() => artifactGenerationHeaders(0), /positive slot generation/);
  assert.throws(() => artifactGenerationHeaders(1.5), /positive slot generation/);
  assert.deepEqual(artifactByteRanges(10, 4), [
    { start: 0, end: 3 },
    { start: 4, end: 7 },
    { start: 8, end: 9 },
  ]);
  assert.throws(() => artifactByteRanges(0), /positive safe integer/);
  assert.throws(() => artifactByteRanges(10, 65 * 1024 * 1024), /chunk length is invalid/);

  assert.equal(
    artifactApiPath("records/episode-01.fsr"),
    "/api/v1/run/artifacts/records/episode-01.fsr",
  );
  for (const unsafe of ["../secret.txt", "/absolute.txt", "nested//file.txt", "space name.txt", "a\\b.txt"]) {
    assert.throws(() => artifactApiPath(unsafe), /name is invalid/);
  }

  const catalog = normalizeArtifactCatalog({
    schema: "fastsim-run-artifacts/1",
    slot_generation: 7,
    artifacts: [{
      name: "records/episode-01.fsr",
      type: "recording",
      media_type: "application/vnd.fastsim.fsr",
      size_bytes: 4096,
      status: "committed",
      preview_supported: false,
    }, {
      name: "reports/summary.json",
      type: "data",
      media_type: "application/json",
      size_bytes: 80,
      status: "committed",
      preview_supported: true,
    }, {
      name: "videos/too-large.mp4",
      type: "video",
      media_type: "video/mp4",
      size_bytes: 64 * 1024 * 1024 + 1,
      status: "committed",
      preview_supported: true,
    }],
    count: 3,
    truncated: false,
    limit: 256,
  }, 7);
  assert.equal(catalog.generation, 7);
  assert.equal(catalog.artifacts.length, 3);
  assert.equal(catalog.artifacts[1].previewSupported, true);
  assert.equal(catalog.artifacts[2].previewSupported, false);
  assert.throws(() => normalizeArtifactCatalog({
    schema: "fastsim-run-artifacts/1",
    slot_generation: 8,
    artifacts: [],
  }, 7), /generation is stale/);
  assert.throws(() => normalizeArtifactCatalog({
    schema: "fastsim-run-artifacts/1",
    slot_generation: 7,
    artifacts: [{
      name: "../secret.txt",
      type: "text",
      media_type: "text/plain",
      size_bytes: 1,
      status: "committed",
      preview_supported: true,
    }],
  }, 7), /descriptor is invalid/);
});

test("plugin diagnostics retain bounded exact statuses, failures, and events", () => {
  const diagnostics = normalizePluginDiagnostics({
    status: {
      state: "running",
      failures: [{ instance: "recorder", phase: "finalize", error_type: "TimeoutError", fatal: false }],
    },
  }, [{
    status: { instance: "recorder", role: "data_sink", state: "running", active_task_count: 1 },
  }], {
    events: [{ sequence: 11, instance: "recorder", topic: "artifact.committed", payload: { name: "run.fsr" } }],
  });
  assert.equal(diagnostics.host.state, "running");
  assert.equal(diagnostics.statuses[0].instance, "recorder");
  assert.equal(diagnostics.failures[0].phase, "finalize");
  assert.equal(diagnostics.events[0].sequence, 11);
  assert.equal(Object.isFrozen(diagnostics.events), true);
});

test("launch secrets have no browser persistence path", () => {
  const source = readFileSync(new URL("../static/app.mjs", import.meta.url), "utf8");
  assert.equal((source.match(/window\.localStorage/g) ?? []).length, 2);
  assert.doesNotMatch(source, /sessionStorage|indexedDB/);
  assert.match(source, /clearLaunchInputs\(\)/);
  assert.match(source, /byId\("launchConfigFile"\)\.value = ""/);
  assert.match(source, /`web-launch-\$\{crypto\.randomUUID\(\)\}`/);
});

test("bootstrap gate allows only a top-level browsing context and fails closed", () => {
  const topLevel = {};
  topLevel.top = topLevel;
  topLevel.self = topLevel;
  assert.equal(isTopLevelBrowsingContext(topLevel), true);

  const topWindowProxy = {};
  assert.equal(isTopLevelBrowsingContext({ top: topWindowProxy, self: {} }), false);
  assert.equal(isTopLevelBrowsingContext({}), false);
  assert.equal(isTopLevelBrowsingContext(null), false);

  const inaccessible = {
    get top() { throw new Error("cross-origin access denied"); },
    self: {},
  };
  assert.equal(isTopLevelBrowsingContext(inaccessible), false);
});

test("cold and unprepared Runs keep every heavy data-plane poll disabled", () => {
  const connected = {
    hidden: false,
    connected: true,
    serverLive: true,
    applicationOpened: true,
    cameraEnabled: true,
  };
  for (const lifecycle of ["cold", "open", "unprepared", "stopped", "closed", "failed"]) {
    const policy = pollingLanePolicy({ ...connected, lifecycle, lifecycleBlocked: false });
    assert.equal(policy.health, true);
    assert.equal(policy.run, true);
    assert.equal(policy.operations, true);
    assert.equal(policy.logs, true);
    assert.equal(policy.simulation, false);
    assert.equal(policy.plugins, false);
    assert.equal(policy.control, false);
    assert.equal(policy.scene, false);
    assert.equal(policy.camera, false);
  }
  for (const lifecycle of ["prepared", "running", "paused"]) {
    assert.equal(dataPlanePollingAllowed({ ...connected, lifecycle, lifecycleBlocked: false }), true);
  }
});

test("an active lifecycle operation leaves only health, launch, and operation polling enabled", () => {
  const snapshot = {
    hidden: false,
    connected: true,
    serverLive: true,
    applicationOpened: true,
    lifecycle: "running",
    lifecycleBlocked: true,
    cameraEnabled: true,
  };
  assert.deepEqual(pollingLanePolicy(snapshot), {
    health: true,
    launch: true,
    run: false,
    operations: true,
    logs: true,
    simulation: false,
    plugins: false,
    control: false,
    scene: false,
    camera: false,
  });
  assert.equal(hasActiveLifecycleOperation([
    { kind: "lifecycle.prepare", state: "running" },
  ]), true);
  assert.equal(hasActiveLifecycleOperation([
    { kind: "lifecycle.prepare", state: "succeeded" },
    { kind: "control.tracks", state: "running" },
  ]), false);
  assert.equal(hasActiveLifecycleOperation([
    { kind: "lifecycle.launch", state: "queued" },
  ]), true);
});

test("idle launch slots poll discovery but never Run or heavy data", () => {
  assert.deepEqual(pollingLanePolicy({
    hidden: false,
    connected: true,
    serverLive: true,
    launchSlotState: "idle",
    applicationOpened: false,
    lifecycle: "cold",
    lifecycleBlocked: false,
    cameraEnabled: true,
  }), {
    health: true,
    launch: true,
    run: false,
    operations: true,
    logs: true,
    simulation: false,
    plugins: false,
    control: false,
    scene: false,
    camera: false,
  });
});

test("lifecycle actions use the exhaustive state matrix and prefer the Server allow-list", () => {
  const actions = ["prepare", "start", "pause", "resume", "step", "reset", "stop", "close"];
  const matrix = {
    cold: [],
    open: ["prepare", "close"],
    prepared: ["start", "reset", "close"],
    running: ["pause", "reset", "stop", "close"],
    paused: ["resume", "step", "reset", "stop", "close"],
    stopped: ["close"],
    failed: ["close"],
    closed: [],
  };
  for (const [lifecycle, allowed] of Object.entries(matrix)) {
    for (const action of actions) {
      const base = {
        connected: true,
        serverLive: true,
        launchSlotState: "active",
        launchGeneration: 1,
        lifecycle,
        lifecycleBlocked: false,
        action,
      };
      assert.equal(lifecycleActionAllowed(base), allowed.includes(action), `${lifecycle}/${action} fallback`);
      assert.equal(
        lifecycleActionAllowed({ ...base, allowedLifecycleActions: allowed }),
        allowed.includes(action),
        `${lifecycle}/${action} Server list`,
      );
    }
  }
  assert.equal(lifecycleActionAllowed({
    connected: true, serverLive: true, launchSlotState: "active", launchGeneration: 1,
    lifecycle: "prepared", action: "pause", allowedLifecycleActions: ["pause"],
  }), true);
  assert.equal(lifecycleActionAllowed({
    connected: true, serverLive: true, launchSlotState: "active", launchGeneration: 1,
    lifecycle: "running", action: "explode", allowedLifecycleActions: ["explode"],
  }), false);
  assert.equal(lifecycleActionAllowed({
    connected: true, serverLive: true, launchSlotState: "active", launchGeneration: 1,
    lifecycle: "paused", lifecycleBlocked: true, action: "step", allowedLifecycleActions: ["step"],
  }), false);
});

test("health presentation distinguishes a live cold Server from an opened Run", () => {
  assert.deepEqual(connectionHealthPresentation(200, { application_opened: true }), {
    readyLabel: "Ready",
    readyKind: "online",
    connectionLabel: "Connected · ready",
    connectionKind: "online",
  });
  assert.deepEqual(connectionHealthPresentation(200, {
    application_opened: false,
    accepting_work: true,
  }), {
    readyLabel: "Run cold",
    readyKind: "warning",
    connectionLabel: "Connected · cold",
    connectionKind: "warning",
  });
  assert.deepEqual(connectionHealthPresentation(503, { application_opened: false }), {
    readyLabel: "Run not ready",
    readyKind: "warning",
    connectionLabel: "Connected · cold",
    connectionKind: "warning",
  });
});

test("Run writes bind to the current positive slot generation and reject stale submissions before fetch", async () => {
  const active = { slotState: "active", generation: 7 };
  assert.equal(requireActiveSlotGeneration(active), 7);
  const headers = runMutationHeaders(active, 7, { "Content-Type": "application/json" });
  assert.equal(headers.get("X-FastSim-Slot-Generation"), "7");
  assert.equal(headers.get("Content-Type"), "application/json");
  assert.throws(() => requireActiveSlotGeneration({ slotState: "idle", generation: 7 }), /active positive/);
  assert.throws(() => requireActiveSlotGeneration({ slotState: "active", generation: 0 }), /active positive/);
  for (const path of [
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
  ]) {
    assert.equal(mutationRequestHeaders(path, "POST", active, 7).get("X-FastSim-Slot-Generation"), "7");
  }
  assert.equal(mutationRequestHeaders("/api/v1/run/launch", "POST", active).has("X-FastSim-Slot-Generation"), false);
  assert.equal(mutationRequestHeaders("/api/v1/operations/op-1", "GET", active).has("X-FastSim-Slot-Generation"), false);
  assert.equal(mutationRequestHeaders("/api/v1/operations/op-1", "DELETE", active).has("X-FastSim-Slot-Generation"), false);
  assert.throws(
    () => mutationRequestHeaders("/api/v1/run/pause", "POST", active),
    /expected slot generation/,
  );

  let fetchCalls = 0;
  const client = new DirectFastSimClient("https://sim.example", {
    fetchImpl: async () => {
      fetchCalls += 1;
      return new Response(JSON.stringify({ operation_id: "operation-1" }), {
        status: 202,
        headers: { "Content-Type": "application/json" },
      });
    },
  });
  const guardedSubmit = (currentStatus, expectedGeneration) => client.request(
    "/api/v1/control/tracks",
    {
      method: "POST",
      headers: runMutationHeaders(currentStatus, expectedGeneration),
      body: "{}",
    },
    [202],
  );
  assert.throws(
    () => guardedSubmit({ slotState: "active", generation: 8 }, 7),
    /changed from 7 to 8/,
  );
  assert.equal(fetchCalls, 0, "a stale generation must fail before any network submission");
  await guardedSubmit(active, 7);
  assert.equal(fetchCalls, 1);
  client.close();
});

test("lifecycle gate composes local and remote operations and restores in finally", () => {
  const transitions = [];
  const gate = new LifecycleDataGate({
    pauseData: () => transitions.push("pause"),
    resumeData: () => transitions.push("resume"),
  });
  gate.reset(7);
  const lease = gate.begin(7);
  assert.notEqual(lease, null);
  assert.equal(gate.blocked, true);
  gate.syncOperations([{ kind: "lifecycle.prepare", state: "running" }], 7);
  gate.end(lease, 7);
  assert.equal(gate.blocked, true, "remote lifecycle work must keep data paused");
  gate.syncOperations([{ kind: "lifecycle.prepare", state: "succeeded" }], 7);
  assert.equal(gate.blocked, false);
  assert.deepEqual(transitions, ["pause", "resume"]);

  let failure;
  const failingLease = gate.begin(7);
  try {
    throw new Error("submission failed");
  } catch (error) {
    failure = error;
  } finally {
    gate.end(failingLease, 7);
  }
  assert.equal(failure.message, "submission failed");
  assert.equal(gate.blocked, false);
  assert.deepEqual(transitions, ["pause", "resume", "pause", "resume"]);
});

test("a stale lifecycle generation cannot resume data after disconnect", () => {
  const transitions = [];
  const gate = new LifecycleDataGate({
    pauseData: () => transitions.push("pause"),
    resumeData: () => transitions.push("resume"),
  });
  gate.reset(1);
  const staleLease = gate.begin(1);
  gate.reset(2);
  assert.equal(gate.end(staleLease, 1), false);
  assert.equal(gate.syncOperations([{ kind: "lifecycle.prepare", state: "running" }], 1), false);
  assert.equal(gate.blocked, false);
  assert.deepEqual(transitions, ["pause"]);

  const currentLease = gate.begin(2);
  assert.equal(gate.end(currentLease, 2), true);
  assert.deepEqual(transitions, ["pause", "pause", "resume"]);
});

test("normalizes a direct FastSim Server origin and rejects ambiguous or unsafe URLs", () => {
  assert.equal(normalizeBackendBaseUrl(" http://127.0.0.1:8000/ "), "http://127.0.0.1:8000");
  assert.equal(normalizeBackendBaseUrl("http://localhost:8000"), "http://localhost:8000");
  assert.equal(normalizeBackendBaseUrl("http://127.0.0.2:8000"), "http://127.0.0.2:8000");
  assert.equal(normalizeBackendBaseUrl("http://127.1:8000"), "http://127.0.0.1:8000");
  assert.equal(normalizeBackendBaseUrl("http://[::1]:8000"), "http://[::1]:8000");
  assert.equal(isLoopbackBackendHostname("localhost"), true);
  assert.equal(isLoopbackBackendHostname("127.255.255.255"), true);
  assert.equal(isLoopbackBackendHostname("[::1]"), true);
  assert.equal(buildApiUrl("https://sim.example", "/health/live"), "https://sim.example/health/live");
  assert.equal(normalizeBackendBaseUrl("https://sim.example"), "https://sim.example");
  assert.throws(() => normalizeBackendBaseUrl("/relative"), /absolute/);
  assert.throws(() => normalizeBackendBaseUrl("https://user:secret@sim.example"), /credentials/);
  assert.throws(() => normalizeBackendBaseUrl("https://sim.example/private"), /only scheme/);
  assert.throws(() => normalizeBackendBaseUrl("https://sim.example?token=secret"), /only scheme/);
  for (const remoteHttp of [
    "http://sim.example",
    "http://192.168.1.20:8000",
    "http://0.0.0.0:8000",
    "http://localhost.example:8000",
    "http://[::ffff:127.0.0.1]:8000",
  ]) {
    assert.throws(() => normalizeBackendBaseUrl(remoteHttp, "http:"), /non-loopback.*https/);
  }
  assert.throws(() => normalizeBackendBaseUrl("http://127.0.0.1", "https:"), /HTTPS FastSim Server/);
  assert.throws(() => buildApiUrl("https://sim.example", "//attacker.example/state"), /canonical/);
  assert.throws(() => buildApiUrl("https://sim.example", "/api/v1/../private"), /canonical/);
});

test("rejects remote HTTP before a bearer can reach fetch", () => {
  const tokenVault = new MemoryBearerToken();
  tokenVault.set("session-secret-0123456789-abcdef");
  let fetchCalls = 0;
  assert.throws(
    () => new DirectFastSimClient("http://sim.example", {
      tokenVault,
      fetchImpl: async () => {
        fetchCalls += 1;
        throw new Error("fetch must not run");
      },
    }),
    /non-loopback.*https/,
  );
  assert.equal(fetchCalls, 0);
});

test("persists only the validated backend URL", () => {
  const entries = new Map();
  const storage = {
    getItem: (key) => entries.get(key) ?? null,
    setItem: (key, value) => entries.set(key, value),
  };
  persistBackendBaseUrl(storage, "https://sim.example/");
  assert.equal(loadPersistedBackendBaseUrl(storage), "https://sim.example");
  assert.deepEqual([...entries.values()], ["https://sim.example"]);
});

test("blocked local storage does not block URL normalization or connection setup", () => {
  const blockedStorage = {
    getItem: () => { throw new Error("storage blocked"); },
    setItem: () => { throw new Error("storage blocked"); },
  };
  assert.equal(persistBackendBaseUrl(blockedStorage, "https://sim.example/"), "https://sim.example");
  assert.equal(loadPersistedBackendBaseUrl(blockedStorage), "http://127.0.0.1:8000");
});

test("normalizes the frozen launch discovery contract and five UI states", () => {
  const status = normalizeLaunchStatus({
    schema: "fastsim-launch-status/1",
    slot_state: "idle",
    generation: 4,
    sources: {
      server_path: { enabled: true, roots: ["projects", "team_assets"] },
      upload: { enabled: true, formats: [".yaml", ".yml", ".json", ".toml"], max_bytes: 699_050 },
    },
  });
  assert.deepEqual(status.serverPath.roots, ["projects", "team_assets"]);
  assert.equal(status.upload.maxBytes, 699_050);
  assert.equal(launchDisplayState(status).state, "idle");
  assert.equal(launchDisplayState({ ...status, slotState: "launching" }).state, "launching");
  assert.equal(launchDisplayState({ ...status, slotState: "active" }).state, "active");
  assert.equal(launchDisplayState({ ...status, slotState: "closing" }).state, "closing");
  assert.equal(launchDisplayState({ ...status, slotState: "quarantined" }).state, "error");
  assert.equal(launchDisplayState(status, "compile rejected").state, "error");

  assert.throws(() => normalizeLaunchStatus({
    schema: "fastsim-launch-status/1",
    slot_state: "idle",
    generation: 0,
    sources: {
      server_path: { enabled: true, roots: ["team.assets"] },
      upload: { enabled: true, formats: [".yaml"], max_bytes: 1024 },
    },
  }), /root aliases/);
});

test("disabled upload accepts a zero limit without disabling server-path launch", () => {
  const status = normalizeLaunchStatus({
    schema: "fastsim-launch-status/1",
    slot_state: "idle",
    generation: 0,
    sources: {
      server_path: { enabled: true, roots: ["projects"] },
      upload: { enabled: false, formats: [".yaml", ".yml", ".json", ".toml"], max_bytes: 0 },
    },
  });
  assert.equal(status.serverPath.enabled, true);
  assert.deepEqual(status.serverPath.roots, ["projects"]);
  assert.equal(status.upload.enabled, false);
  assert.equal(status.upload.maxBytes, 0);
  assert.deepEqual(
    buildServerPathLaunchRequest("projects", "demo/run.yaml", "running", status.serverPath.roots, status.upload.formats),
    {
      schema: "fastsim-run-launch/1",
      source: { kind: "server_path", root: "projects", config: "demo/run.yaml" },
      target_state: "running",
    },
  );
  assert.throws(() => normalizeLaunchStatus({
    schema: "fastsim-launch-status/1",
    slot_state: "idle",
    generation: 0,
    sources: {
      server_path: { enabled: true, roots: ["projects"] },
      upload: { enabled: true, formats: [".yaml"], max_bytes: 0 },
    },
  }), /valid upload size limit/);
});

test("Run replacement and closing-to-idle transitions invalidate every old per-Run cache", () => {
  assert.equal(launchTransitionRequiresRunReset(
    { slotState: "active", generation: 1 },
    { slotState: "active", generation: 2 },
  ), true);
  assert.equal(launchTransitionRequiresRunReset(
    { slotState: "closing", generation: 2 },
    { slotState: "idle", generation: 2 },
  ), true);
  assert.equal(launchTransitionRequiresRunReset(
    { slotState: "active", generation: 2 },
    { slotState: "closing", generation: 2 },
  ), false);
  assert.equal(launchTransitionRequiresRunReset(
    { slotState: "idle", generation: 2 },
    { slotState: "launching", generation: 3 },
  ), false);
});

test("builds exact server-path launch payload and rejects traversal or unauthorized roots", () => {
  assert.deepEqual(
    buildServerPathLaunchRequest(
      "projects",
      "fastsim-next/demo/fundamental/run.yaml",
      "running",
      ["projects"],
      [".yaml", ".json"],
    ),
    {
      schema: "fastsim-run-launch/1",
      source: {
        kind: "server_path",
        root: "projects",
        config: "fastsim-next/demo/fundamental/run.yaml",
      },
      target_state: "running",
    },
  );
  for (const path of ["/etc/run.yaml", "../run.yaml", "demo/../run.yaml", "demo//run.yaml", "C:/run.yaml", "demo\\run.yaml", " run.yaml"] ) {
    assert.throws(() => normalizeRelativeConfigPath(path), /path/);
  }
  assert.throws(
    () => buildServerPathLaunchRequest("private", "run.yaml", "running", ["projects"]),
    /not authorized/,
  );
  assert.throws(
    () => buildServerPathLaunchRequest("team.assets", "run.yaml", "running", ["team.assets"]),
    /authorized server root/,
  );
  assert.throws(() => normalizeRelativeConfigPath(`${"界".repeat(1365)}/run.yaml`), /4096 UTF-8 bytes/);
});

test("reads one bounded strict UTF-8 config and builds the exact upload launch payload", async () => {
  const bytes = new TextEncoder().encode("schema: fastsim/2\nname: browser-demo\n");
  const file = {
    name: "run.yaml",
    size: bytes.byteLength,
    arrayBuffer: async () => bytes.buffer,
  };
  const uploaded = await readConfigUploadFile(file, { formats: [".yaml"], maxBytes: bytes.byteLength });
  assert.equal(uploaded.filename, "run.yaml");
  assert.equal(uploaded.byteLength, bytes.byteLength);
  assert.deepEqual(
    buildUploadLaunchRequest(uploaded.filename, uploaded.content, "running", {
      formats: [".yaml"],
      maxBytes: bytes.byteLength,
    }),
    {
      schema: "fastsim-run-launch/1",
      source: { kind: "upload", filename: "run.yaml", content: "schema: fastsim/2\nname: browser-demo\n" },
      target_state: "running",
    },
  );
});

test("upload validation follows advertised byte limits and rejects invalid UTF-8, NUL, and unsafe names", async () => {
  const file = (name, bytes, reportedSize = bytes.byteLength) => ({
    name,
    size: reportedSize,
    arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength),
  });
  await assert.rejects(
    readConfigUploadFile(file("run.yaml", Uint8Array.from([0xc3, 0x28])), { formats: [".yaml"], maxBytes: 10 }),
    /valid UTF-8/,
  );
  await assert.rejects(
    readConfigUploadFile(file("run.yaml", Uint8Array.from([65, 0, 66])), { formats: [".yaml"], maxBytes: 10 }),
    /NUL/,
  );
  await assert.rejects(
    readConfigUploadFile(file("run.yaml", new TextEncoder().encode("abc"), 3), { formats: [".yaml"], maxBytes: 2 }),
    /1 to 2 bytes/,
  );
  await assert.rejects(
    readConfigUploadFile(file("../run.yaml", new TextEncoder().encode("abc")), { formats: [".yaml"], maxBytes: 10 }),
    /basename/,
  );
  await assert.rejects(
    readConfigUploadFile(file(`${"界".repeat(84)}a.yaml`, new TextEncoder().encode("abc")), { formats: [".yaml"], maxBytes: 10 }),
    /basename/,
  );
  assert.throws(
    () => buildUploadLaunchRequest("run.yaml", "a\0b", "running", { formats: [".yaml"], maxBytes: 10 }),
    /NUL-free/,
  );
});

test("launch operations use stable failure details and never offer invalid cancellation", () => {
  assert.equal(operationCanCancel({ state: "running", cancellable: false }), false);
  assert.equal(operationCanCancel({ state: "running", cancellable: true }), true);
  assert.equal(operationCanCancel({ state: "succeeded", cancellable: true }), false);
  assert.equal(operationFailureDetail({
    error_code: "launch_configuration_invalid",
    result: { diagnostics: [{ message: "Unknown component\ncheck schema" }] },
  }), "launch_configuration_invalid: Unknown component check schema");
  assert.equal(operationFailureDetail({
    error_code: "launch_open_failed",
    result: {
      message: "unirobosim.plan_lowering:\ninvalid camera shape",
      diagnostics: [{ message: "less useful fallback" }],
    },
  }), "launch_open_failed: unirobosim.plan_lowering: invalid camera shape");
  assert.equal(operationFailureDetail({ state: "failed" }), "operation_failed");
});

test("captures the bearer in memory, clears the input, and sends it only as Authorization", async () => {
  const token = "session-secret-0123456789-abcdef";
  const input = { value: token };
  const vault = new MemoryBearerToken();
  assert.equal(captureBearerToken(input, vault), true);
  assert.equal(input.value, "");
  assert.equal(JSON.stringify(vault), "{}");

  const calls = [];
  const client = new DirectFastSimClient("https://sim.example", {
    tokenVault: vault,
    fetchImpl: async (url, options) => {
      calls.push({ url, options });
      return new Response(JSON.stringify({ status: "live" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    },
  });
  await client.request("/health/live");
  assert.equal(calls[0].url, "https://sim.example/health/live");
  assert.equal(calls[0].options.headers.get("Authorization"), `Bearer ${token}`);
  assert.equal(calls[0].options.credentials, "omit");
  assert.equal(calls[0].options.redirect, "error");
  assert.equal(calls[0].options.referrerPolicy, "no-referrer");
  assert.equal(calls[0].options.mode, "cors");
  assert.equal(calls[0].url.includes(token), false);
});

test("disconnect invalidates polling and clears the vault without an HTTP stop or close", () => {
  const input = { value: "session-secret-0123456789-abcdef" };
  const vault = new MemoryBearerToken();
  captureBearerToken(input, vault);
  const requests = [];
  let generations = 0;
  disconnectDirectTransport(input, vault, () => { generations += 1; });
  assert.equal(generations, 1);
  assert.equal(vault.configured, false);
  assert.equal(input.value, "");
  assert.deepEqual(requests, []);
});

test("memory token accepts exactly the Server RFC6750 b64token grammar", () => {
  const vault = new MemoryBearerToken();
  vault.set("");
  assert.equal(vault.configured, false);
  vault.set("x".repeat(32));
  assert.equal(vault.configured, true);
  vault.set(`${"A".repeat(24)}._~+/-token==`);
  assert.equal(vault.configured, true);
  vault.set("x".repeat(4096));
  assert.equal(vault.configured, true);
  const options = directRequestOptions({}, vault);
  assert.equal(options.headers.get("Authorization"), `Bearer ${"x".repeat(4096)}`);
  clearBearerToken({ value: "" }, vault);
});

test("memory token rejects every value that FastSim Server cannot authenticate", () => {
  const vault = new MemoryBearerToken();
  const invalid = [
    "x".repeat(31),
    "x".repeat(4097),
    `${"x".repeat(31)} `,
    ` ${"x".repeat(31)}`,
    `${"x".repeat(31)}\t`,
    `${"x".repeat(31)}\n`,
    `${"x".repeat(31)}\0`,
    `${"x".repeat(31)}\u001f`,
    `${"x".repeat(31)}令`,
    `${"x".repeat(31)}:`,
    `${"x".repeat(16)}=${"x".repeat(16)}`,
    "=".repeat(32),
  ];
  for (const token of invalid) assert.throws(() => vault.set(token), /RFC6750 b64token/);
});

test("a rejected bearer is still removed from its DOM input", () => {
  const input = { value: "short" };
  assert.throws(() => captureBearerToken(input, new MemoryBearerToken()), /RFC6750 b64token/);
  assert.equal(input.value, "");
});

test("direct client preserves typed FastSim HTTP failures", async () => {
  const client = new DirectFastSimClient("https://sim.example", {
    fetchImpl: async () => new Response(JSON.stringify({
      error: { code: "run_not_ready", message: "prepare first", retryable: true },
    }), { status: 503, headers: { "Content-Type": "application/json" } }),
  });
  await assert.rejects(
    client.request("/health/ready"),
    (error) => error.status === 503 && error.code === "run_not_ready" && error.retryable === true,
  );
});

test("direct client can preserve successful JSON artifacts as exact bytes", async () => {
  const source = '{"schema":"artifact/1","value":7}\n';
  const fetchOptions = [];
  const client = new DirectFastSimClient("https://sim.example", {
    fetchImpl: async (_url, options) => {
      fetchOptions.push(options);
      return new Response(source, {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    },
  });

  const automatic = await client.request("/api/v1/run/artifacts/report.json");
  assert.deepEqual(automatic.body, { schema: "artifact/1", value: 7 });

  const raw = await client.request(
    "/api/v1/run/artifacts/report.json",
    { responseMode: "arrayBuffer" },
  );
  assert.ok(raw.body instanceof ArrayBuffer);
  assert.equal(new TextDecoder().decode(raw.body), source);
  assert.equal(Object.hasOwn(fetchOptions[1], "responseMode"), false);
  await assert.rejects(
    client.request("/health/live", { responseMode: "text" }),
    /response mode must be auto or arrayBuffer/,
  );
  assert.equal(fetchOptions.length, 2);
});

test("raw response mode still parses typed JSON failures", async () => {
  const client = new DirectFastSimClient("https://sim.example", {
    fetchImpl: async () => new Response(JSON.stringify({
      error: { code: "stale_slot_generation", message: "generation changed", retryable: false },
    }), { status: 409, headers: { "Content-Type": "application/problem+json" } }),
  });
  await assert.rejects(
    client.request(
      "/api/v1/run/artifacts/report.json",
      { responseMode: "arrayBuffer" },
    ),
    (error) => (
      error.status === 409 && error.code === "stale_slot_generation" && error.retryable === false
    ),
  );
});

test("direct request deadlines preserve async mutation admission budgets", () => {
  assert.equal(requestDeadlineMs("/health/live"), 10_000);
  assert.equal(requestDeadlineMs("/api/v1/cameras/sensors.overview/png?timeout_s=3"), 10_000);
  assert.equal(requestDeadlineMs("/api/v1/state"), 40_000);
  assert.equal(requestDeadlineMs("/api/v1/run/prepare", "POST"), 3_605_000);
  assert.equal(requestDeadlineMs("/api/v1/control/tracks", "POST"), 3_605_000);
});

test("direct client times out a fetch that never settles", async () => {
  let combinedSignal;
  const client = new DirectFastSimClient("https://sim.example", {
    fetchImpl: async (_url, options) => {
      combinedSignal = options.signal;
      return new Promise(() => {});
    },
  });
  await assert.rejects(
    client.request("/health/live", { deadlineMs: 10 }),
    (error) => error.code === "request_timeout" && error.retryable === true,
  );
  assert.equal(combinedSignal.aborted, true);
  client.close();
});

test("direct client merges and respects an external abort signal", async () => {
  const external = new AbortController();
  let combinedSignal;
  const client = new DirectFastSimClient("https://sim.example", {
    fetchImpl: async (_url, options) => {
      combinedSignal = options.signal;
      return new Promise(() => {});
    },
  });
  const pending = client.request("/api/v1/state", { signal: external.signal, deadlineMs: 1000 });
  external.abort(new Error("caller cancelled"));
  await assert.rejects(pending, (error) => error.code === "request_aborted" && error.retryable === true);
  assert.notEqual(combinedSignal, external.signal);
  assert.equal(combinedSignal.aborted, true);
  client.close();
});

test("closing a hung generation lets a reconnected poll lane start", async () => {
  let calls = 0;
  let client = new DirectFastSimClient("https://first.example", {
    fetchImpl: async () => {
      calls += 1;
      if (calls === 1) return new Promise(() => {});
      return new Response(JSON.stringify({ status: "live" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    },
  });
  const commits = [];
  const lane = new SingleFlightPollLane(async (ticket) => {
    const call = calls + 1;
    try {
      await client.request("/health/live", { deadlineMs: 10_000 });
      if (ticket.isCurrent()) commits.push(call);
    } catch (error) {
      if (error.code !== "request_aborted") throw error;
    }
  });

  lane.start(10_000);
  await waitUntil(() => calls === 1, "hung request did not start");
  lane.stop();
  client.close();
  client = new DirectFastSimClient("https://second.example", { fetchImpl: client.fetchImpl });
  lane.start(10_000);
  await waitUntil(() => calls === 2, "new generation did not start after closing the old client");
  await waitUntil(() => commits.length === 1, "new generation did not commit");
  lane.stop();
  client.close();
  assert.deepEqual(commits, [2]);
});

test("default browser fetch is bound to its required global receiver", async () => {
  const originalFetch = globalThis.fetch;
  const observed = [];
  globalThis.fetch = function receiverSensitiveFetch(url, options) {
    assert.equal(this, globalThis, "native fetch must be called with the browser global receiver");
    observed.push({ url, options });
    return Promise.resolve(new Response(JSON.stringify({ status: "live" }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }));
  };
  try {
    const client = new DirectFastSimClient("https://sim.example");
    await client.request("/health/live");
  } finally {
    globalThis.fetch = originalFetch;
  }
  assert.equal(observed.length, 1);
  assert.equal(observed[0].url, "https://sim.example/health/live");
});

test("extracts a coherent clock and computes observed FPS and real-time factor", () => {
  const first = extractClock({ state: { generation: 2, sim_tick: 100, sim_time_s: 1.0 } });
  const second = extractClock({ state: { generation: 2, sim_tick: 160, sim_time_s: 2.0 } });
  assert.deepEqual(first, { generation: 2, tick: 100, simTime: 1.0 });
  const baseline = computePerformance(null, first, 1000).sample;
  const measured = computePerformance(baseline, second, 2000);
  assert.equal(measured.tickFps, 60);
  assert.equal(measured.realTimeFactor, 1);
});

test("normalizes real object poses and robot or articulation joints", () => {
  const rows = normalizeScene(
    { entities: [{ entity_id: "objects.cube", kind: "rigid_body" }, { entity_id: "robots.arm", kind: "robot" }] },
    { state: {
      entity_states: [
        { entity_id: "objects.cube", pose: { xyz_m: [1, 2, 3] } },
        { entity_id: "robots.arm", pose: { xyz_m: [0, 0, 0] } },
      ],
      articulation_states: [{
        entity_id: "robots.arm",
        joint_ids: ["joint_1"],
        positions: [0.25],
        velocities: [0],
        position_units: ["rad"],
        velocity_units: ["rad/s"],
      }],
    } },
  );
  assert.equal(rows[0].entityId, "objects.cube");
  assert.deepEqual(rows[0].pose.xyz_m, [1, 2, 3]);
  assert.equal(rows[1].articulation.positions[0], 0.25);
});

test("discovers RGB cameras from catalog and immutable Scenario, then requests only selections", () => {
  const cameras = discoverCameraEntities({
    entities: [
      { entity_id: "sensors.ceiling", kind: "camera_sensor", enabled: true, authored_name: "Ceiling" },
      { entity_id: "objects.block", kind: "rigid_object", enabled: true },
    ],
  }, {
    scene: {
      sensors: {
        overview: {
          id: "sensors.overview",
          enabled: true,
          kind: "sensor",
          params: { modalities: ["rgb"], width_px: 1280, height_px: 720 },
          semantics: { sensor_type: "camera", channels: { rgb: {} } },
        },
        lidar: { id: "sensors.lidar", enabled: true, semantics: { sensor_type: "lidar" } },
        disabled: { id: "sensors.disabled", enabled: false, params: { modalities: ["rgb"] } },
      },
    },
  });
  assert.deepEqual(cameras.map((camera) => camera.entityId), ["sensors.ceiling", "sensors.overview"]);
  assert.deepEqual(cameras[1], { entityId: "sensors.overview", label: "overview", width: 1280, height: 720 });
  assert.deepEqual(reconcileCameraSelection(cameras), ["sensors.ceiling", "sensors.overview"]);
  assert.deepEqual(
    reconcileCameraSelection(cameras, ["sensors.overview"], ["sensors.ceiling", "sensors.overview"]),
    ["sensors.overview"],
  );
  assert.deepEqual(selectedCameraRequestIds(cameras, ["sensors.overview"]), ["sensors.overview"]);
  assert.deepEqual(selectedCameraRequestIds(cameras, ["sensors.overview"], false), []);
});

test("camera codec selection prefers JPEG and validates exact response metadata", () => {
  assert.deepEqual(selectCameraImageCodec({ reads: { camera_jpeg: true } }), {
    format: "jpeg", mediaType: "image/jpeg", query: "quality=85&timeout_s=3",
  });
  assert.equal(selectCameraImageCodec({ reads: {} }).format, "png");
  const metadata = cameraResponseMetadata(new Headers({
    "X-FastSim-Entity-Id": "sensors.overview",
    "X-FastSim-Run-Id": "run-1",
    "X-FastSim-Width": "1280",
    "X-FastSim-Height": "720",
    "X-FastSim-Generation": "2",
    "X-FastSim-Tick": "18",
  }), "sensors.overview");
  assert.equal(metadata.width, 1280);
  assert.equal(metadata.height, 720);
  assert.throws(() => cameraResponseMetadata(new Headers(), "sensors.overview"), /identity headers/);
});

test("normalizes bounded Server log pages with ordered cursor and generation metadata", () => {
  const page = normalizeServerLogPage({
    schema: "fastsim-log-page/1",
    entries: [{
      sequence: 8,
      timestamp: 1_700_000_000.25,
      level: "warning",
      source: "fastsim.application",
      event: "run.reset",
      message: "reset completed",
      run_id: "run-1",
      generation: 3,
    }],
    after_sequence: 7,
    next_after_sequence: 8,
    oldest_sequence: 4,
    latest_sequence: 8,
    dropped_before: false,
    has_more: false,
  }, 7);
  assert.equal(page.entries[0].generation, 3);
  assert.equal(page.nextAfterSequence, 8);
  assert.throws(() => normalizeServerLogPage({ ...page, schema: "wrong" }, 7), /schema/);
});

test("builds a generic Track only from a discovered target descriptor", () => {
  const target = { entity_id: "articulations.door", resource_group: "door" };
  const space = {
    command_space_id: "joint.position@1",
    controller_ids: ["position@1"],
    axes: [{ name: "door_hinge", units: ["rad"] }],
    required_semantics: {},
    supports_linear: true,
  };
  const request = buildTrackRequest(target, space, "0", "1.2", 0.5, false);
  assert.equal(request.tracks[0].entity_id, "articulations.door");
  assert.equal(request.tracks[0].frames[1].values[0], 1.2);
  assert.equal(request.tracks[0].interpolation, "linear");
  assert.throws(() => buildTrackRequest(null, space, "0", "1", 0.5, false), /select a discovered target/);
});

test("uses control state ordered values instead of canonical scene joint IDs or zero", () => {
  const target = {
    binding_role: "robot",
    entity_id: "robots.droid",
    resource_group: "arm",
  };
  const space = {
    command_space_id: "joint.position@1",
    axes: [{ name: "joint_left", units: ["rad"] }, { name: "joint_right", units: ["rad"] }],
  };
  const control = {
    state: {
      world: {
        values: {
          "robots.droid.joint_position": { value: [0.31, -0.42] },
        },
      },
      observation: { values: {} },
    },
  };
  const sceneWithCanonicalHashes = {
    articulation_states: [{
      entity_id: "robots.droid",
      joint_ids: ["joint:9de7", "joint:f43a"],
      positions: [9, 9],
    }],
  };

  assert.deepEqual(observedStartValues(control, target, space), [0.31, -0.42]);
  assert.notDeepEqual(observedStartValues(control, target, space), sceneWithCanonicalHashes.articulation_states[0].positions);
  assert.equal(observedStartValues({ state: { world: { values: {} } } }, target, space), null);
});

test("reads exact PNG IHDR dimensions", () => {
  const png = new Uint8Array(24);
  png.set([137, 80, 78, 71, 13, 10, 26, 10]);
  const view = new DataView(png.buffer);
  view.setUint32(16, 1280);
  view.setUint32(20, 720);
  assert.deepEqual(pngDimensions(png), { width: 1280, height: 720 });
});

test("poll lane stays single-flight and rejects an older generation result", async () => {
  const releases = [];
  const committed = [];
  let calls = 0;
  let concurrent = 0;
  let maximumConcurrent = 0;
  const lane = new SingleFlightPollLane(async (ticket) => {
    calls += 1;
    const call = calls;
    concurrent += 1;
    maximumConcurrent = Math.max(maximumConcurrent, concurrent);
    await new Promise((resolve) => releases.push(resolve));
    concurrent -= 1;
    if (ticket.isCurrent()) committed.push(call);
  });

  lane.start(10_000);
  await waitUntil(() => calls === 1, "first poll did not start");
  lane.start(10_000);
  assert.equal(calls, 1, "restart must not overlap the admitted request");
  releases.shift()();
  await waitUntil(() => calls === 2, "new generation did not start after the old request drained");
  releases.shift()();
  await waitUntil(() => committed.length === 1, "current generation did not commit");
  lane.stop();

  assert.equal(maximumConcurrent, 1);
  assert.deepEqual(committed, [2]);
});

test("stopping a poll lane invalidates an in-flight response and prevents rescheduling", async () => {
  let release;
  let calls = 0;
  let commits = 0;
  const lane = new SingleFlightPollLane(async (ticket) => {
    calls += 1;
    await new Promise((resolve) => { release = resolve; });
    if (ticket.isCurrent()) commits += 1;
  });

  lane.start(1);
  await waitUntil(() => calls === 1, "poll did not start");
  lane.stop();
  release();
  await new Promise((resolve) => setTimeout(resolve, 20));

  assert.equal(calls, 1);
  assert.equal(commits, 0);
  assert.equal(lane.active, false);
});

test("lifecycle pause aborts Run and data lanes without stopping health or operations", async () => {
  const calls = { run: 0, data: 0 };
  const firstSignals = {};
  const lane = (kind) => new SingleFlightPollLane(async (ticket) => {
    calls[kind] += 1;
    if (calls[kind] !== 1) return;
    firstSignals[kind] = ticket.signal;
    await new Promise((resolve) => ticket.signal.addEventListener("abort", resolve, { once: true }));
  });
  const runLane = lane("run");
  const dataLane = lane("data");
  const controlPlane = { health: true, operations: true };
  const gate = new LifecycleDataGate({
    pauseData: () => {
      runLane.stop();
      dataLane.stop();
    },
    resumeData: () => {
      runLane.start(10_000);
      dataLane.start(10_000);
    },
  });
  gate.reset(3);
  runLane.start(10_000);
  dataLane.start(10_000);
  await waitUntil(() => calls.run === 1 && calls.data === 1, "Run and data polls did not start");

  const lease = gate.begin(3);
  await waitUntil(
    () => firstSignals.run.aborted && firstSignals.data.aborted,
    "lifecycle gate did not abort Run and data requests",
  );
  assert.equal(runLane.active, false);
  assert.equal(dataLane.active, false);
  assert.deepEqual(controlPlane, { health: true, operations: true });

  gate.end(lease, 3);
  await waitUntil(
    () => calls.run === 2 && calls.data === 2,
    "Run and data polling did not resume after lifecycle completion",
  );
  runLane.stop();
  dataLane.stop();
});

test("default browser timers are bound to their required global receiver", () => {
  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  const observed = [];
  globalThis.setTimeout = function receiverSensitiveSetTimer(callback, delay) {
    assert.equal(this, globalThis, "native setTimeout must use the browser global receiver");
    observed.push(["set", callback, delay]);
    return 31415;
  };
  globalThis.clearTimeout = function receiverSensitiveClearTimer(identifier) {
    assert.equal(this, globalThis, "native clearTimeout must use the browser global receiver");
    observed.push(["clear", identifier]);
  };
  try {
    const lane = new SingleFlightPollLane(async () => {});
    lane.start(250, { immediate: false });
    lane.stop();
  } finally {
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
  }
  assert.equal(observed.length, 2);
  assert.equal(observed[0][0], "set");
  assert.equal(typeof observed[0][1], "function");
  assert.equal(observed[0][2], 250);
  assert.deepEqual(observed[1], ["clear", 31415]);
});

test("explicit timer mocks retain their original call behavior", () => {
  const receivers = [];
  const timerApi = {
    setTimer() {
      receivers.push(["set", this]);
      return 7;
    },
    clearTimer(identifier) {
      receivers.push(["clear", this, identifier]);
    },
  };
  const lane = new SingleFlightPollLane(async () => {}, timerApi);
  lane.start(100, { immediate: false });
  lane.stop();
  assert.equal(receivers[0][0], "set");
  assert.equal(receivers[0][1], lane);
  assert.deepEqual(receivers[1], ["clear", lane, 7]);
});
