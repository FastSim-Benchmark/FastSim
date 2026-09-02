import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  BoundedTimeSeries,
  chartDomain,
  jointCurveOptions,
  normalizeProcessMetrics,
} from "../static/live_charts.mjs";

import {
  DirectFastSimClient,
  LifecycleDataGate,
  MemoryBearerToken,
  RealtimeStreamStore,
  SingleFlightPollLane,
  artifactApiPath,
  artifactByteRanges,
  artifactGenerationHeaders,
  activeRunResponseCurrent,
  appliedControlBatchItems,
  appliedJointCommandSamples,
  axisEditorValidation,
  buildApiUrl,
  buildServerPathLaunchRequest,
  buildTrackRequest,
  buildUploadLaunchRequest,
  captureBearerToken,
  cameraResponseMetadata,
  clearBearerToken,
  connectionHealthPresentation,
  connectionProblemPresentation,
  computePerformance,
  controlSupportPresentation,
  directRequestOptions,
  disconnectDirectTransport,
  discoverCameraEntities,
  dataPlanePollingAllowed,
  extractClock,
  groupSceneRows,
  hasActiveLifecycleOperation,
  isLoopbackBackendHostname,
  isTopLevelBrowsingContext,
  launchDisplayState,
  launchTransitionRequiresRunReset,
  lifecycleActionAllowed,
  loadPersistedBackendBaseUrl,
  loadTextPreference,
  maskBearerTokenInput,
  maskedBearerToken,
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
  persistTextPreference,
  pngDimensions,
  pollingLanePolicy,
  parseAxisValues,
  readConfigUploadFile,
  reconcileCameraSelection,
  realtimeGenerationChange,
  realtimeRunScopeGeneration,
  resetRunScopedRealtimeStreams,
  runDiscoveryRequiresInvalidation,
  requestDeadlineMs,
  requireActiveSlotGeneration,
  runMutationHeaders,
  safeBrowserOrigin,
  sanitizeServerProblemMessage,
  selectCameraImageCodec,
  selectedCameraRequestIds,
  serverSelectionPresentation,
  tooltipViewportPosition,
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
    "serverSummary",
    "embeddingBlocked",
    "backendUrl",
    "connectionProblem",
    "connectionProblemTitle",
    "connectionProblemDetail",
    "bearerToken",
    "forgetTokenButton",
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
    "pluginExactCount",
    "lifecycleButtons",
    "controlSupport",
    "controlTargetCount",
    "controlTick",
    "targetSelect",
    "spaceSelect",
    "startValues",
    "startValuesState",
    "copyStartValuesButton",
    "targetValues",
    "targetValuesState",
    "targetValuesHelp",
    "trackSubmitState",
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
    "sceneGroups",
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
    "artifactGenerationValue",
    "artifactCountValue",
    "clearEventsButton",
    "eventLog",
    "rawState",
    "consoleTabJoints",
    "consolePaneJoints",
    "jointChartState",
    "jointSeriesSelect",
    "jointChartCanvas",
    "jointChartEmpty",
    "consoleTabPerformance",
    "consolePanePerformance",
    "performanceChartState",
    "performanceFpsChart",
    "performanceCpuChart",
    "performanceGpuChart",
    "performanceRamChart",
    "workbenchDialogLayer",
    "workbenchDialogTitle",
    "workbenchDialogMessage",
    "workbenchDialogClose",
    "workbenchDialogCancel",
    "workbenchDialogConfirm",
    "buttonTooltip",
  ]) {
    const matches = html.match(new RegExp(`id=["']${identifier}["']`, "g")) ?? [];
    assert.equal(matches.length, 1, `${identifier} must exist exactly once`);
  }
  const lifecycleActions = [...html.matchAll(/data-action=["']([^"']+)["']/g)].map((match) => match[1]).sort();
  assert.deepEqual(lifecycleActions, ["close", "pause", "prepare", "reset", "resume", "start", "step", "stop"]);
  assert.match(html, /<main(?:\s|>)/i);
  for (const identifier of ["operationRows", "pluginRows", "artifactRows"])
    assert.match(html, new RegExp(`<tbody[^>]*id=["']${identifier}["']`, "i"));
  assert.match(html, /<div[^>]*id=["']sceneGroups["'][^>]*class=["'][^"']*scene-groups/i);
  assert.match(html, /<div[^>]*id=["']cameraImage["'][^>]*class=["'][^"']*camera-grid/i);
  assert.doesNotMatch(html, /<script(?![^>]+src=)[^>]*>/i);
  assert.match(html, /media-src 'self' blob:/);
});

test("workbench keeps the live camera central with monitor rails and a bottom console", () => {
  const html = readFileSync(new URL("../static/index.html", import.meta.url), "utf8");
  const css = readFileSync(new URL("../static/styles.css", import.meta.url), "utf8");
  const source = readFileSync(new URL("../static/app.mjs", import.meta.url), "utf8");
  assert.match(html, /class=["'][^"']*app-shell[^"']*["']/);
  assert.match(html, /id=["']controlRail["']/);
  assert.match(html, /id=["']cameraWorkspace["'][^>]*class=["'][^"']*camera-workspace/);
  assert.match(html, /id=["']monitorRail["']/);
  assert.match(html, /id=["']consoleDock["'][^>]*class=["'][^"']*console-dock/);
  assert.equal((html.match(/role=["']separator["']/g) ?? []).length, 3);
  assert.equal((html.match(/data-workbench-tab=/g) ?? []).length, 11);
  assert.match(css, /\.camera-tile-frame img,\s*\.camera-tile-frame video\s*\{[^}]*object-fit:\s*contain/s);
  assert.match(css, /grid-template-columns:\s*var\(--left-width\) 6px minmax\(480px, 1fr\) 6px var\(--right-width\)/);
  assert.match(css, /grid-template-rows:\s*52px minmax\(340px, 1fr\) 6px var\(--console-height\)/);
  assert.doesNotMatch(css, /radial-gradient/);
  assert.match(html, /<dl[^>]*class=["'][^"']*status-strip[^"']*["'][^>]*aria-label=["']Run metrics["']/);
  assert.match(html, /id=["']serverSummary["'][^>]*data-state=["']idle["'][^>]*role=["']status["']/);
  assert.match(html, /class=["']server-summary-label["']>Server<\/span>/);
  assert.match(html, /id=["']processSummary["'][^>]*>Not selected<\/strong>/);
  assert.equal((html.match(/class=["'][^"']*run-metric(?:\s|["'])/g) ?? []).length, 6);
  assert.match(css, /\.server-summary-value\s*\{[^}]*text-overflow:\s*ellipsis/s);
  assert.match(css, /\.run-metric dd\s*\{[^}]*font-variant-numeric:\s*tabular-nums/s);
  assert.doesNotMatch(html, /<dd[^>]*class=["'][^"']*(?:^|\s)empty(?:\s|$)[^"']*["']/);
  assert.match(css, /\.run-metric dd\.metric-empty\s*\{/);
  assert.match(css, /#cameraPlaceholder\s*\{[^}]*position:\s*absolute[^}]*inset:\s*0[^}]*display:\s*grid[^}]*place-items:\s*center/s);
  assert.match(css, /#cameraPlaceholder\s*\{[^}]*background:\s*var\(--canvas\)/s);
  assert.match(css, /--left-width:\s*460px/);
  assert.match(html, /id=["']controlRailSplitter["'][^>]*aria-valuenow=["']460["']/);
  assert.match(source, /id:\s*["']controlRailSplitter["'][\s\S]*?initial:\s*460/);
});

test("lifecycle actions retain WebRTC tracks and use the workbench confirmation UI", () => {
  const html = readFileSync(new URL("../static/index.html", import.meta.url), "utf8");
  const source = readFileSync(new URL("../static/app.mjs", import.meta.url), "utf8");
  const gate = source.slice(source.indexOf("runtime.lifecycleDataGate ="), source.indexOf("runtime.lifecycleDataGate.reset"));
  const mediaSync = source.slice(source.indexOf("function syncMediaSelection"), source.indexOf("function installMediaStream"));
  assert.doesNotMatch(gate.match(/pauseData:[\s\S]*?resumeData:/)?.[0] ?? "", /syncMediaSelection/);
  assert.match(mediaSync, /if \(runtime\.lifecycleDataGate\.blocked\) return;/);
  assert.doesNotMatch(source, /window\.(?:alert|confirm|prompt)\s*\(/);
  assert.match(html, /class=["']workbench-dialog["'][^>]*role=["']dialog["'][^>]*aria-modal=["']true["']/);
});

test("camera metadata is sampled without repainting the footer at camera cadence", () => {
  const source = readFileSync(new URL("../static/app.mjs", import.meta.url), "utf8");
  const metadataHandler = source.slice(
    source.indexOf("function applyCameraMetadata"),
    source.indexOf("function handleMediaState"),
  );
  assert.match(metadataHandler, /runtime\.mediaMetadata\.set\(entityId, metadata\)/);
  assert.doesNotMatch(metadataHandler, /frame\.meta\s*=|updateCameraTile\(/);
  assert.match(source, /now - startedAt >= 1000/);
});

test("button help follows the pointer, flips inside the viewport, and remains focus-accessible", () => {
  const html = readFileSync(new URL("../static/index.html", import.meta.url), "utf8");
  const source = readFileSync(new URL("../static/app.mjs", import.meta.url), "utf8");
  const css = readFileSync(new URL("../static/styles.css", import.meta.url), "utf8");
  const buttons = html.match(/<button\b[^>]*>/g) ?? [];
  assert.ok(buttons.length > 20);
  for (const button of buttons) assert.match(button, /data-tooltip=["'][^"']{12,}["']/);
  assert.match(html, /id=["']buttonTooltip["'][^>]*role=["']tooltip["']/);
  assert.match(source, /document\.addEventListener\("pointerover"/);
  assert.match(source, /document\.addEventListener\("pointermove"/);
  assert.match(source, /translate3d\(/);
  assert.match(source, /document\.addEventListener\("focusin"/);
  assert.match(source, /aria-describedby/);
  assert.match(source, /:focus-visible/);
  assert.equal((source.match(/\.dataset\.tooltip\s*=/g) ?? []).length, 3);
  assert.doesNotMatch(source, /\.title\s*=\s*[^;]*dataset\.tooltip/);
  assert.match(css, /\.button-tooltip\s*\{[^}]*position:\s*fixed[^}]*left:\s*0/s);
  assert.doesNotMatch(css, /\.button-tooltip\s*\{[^}]*right:\s*16px/s);
  assert.match(html, />Prepare Run<\/button>/);
  assert.match(html, />Step 1 Tick<\/button>/);
  assert.match(html, />Terminal Close<\/button>/);
  const lifecycleButtons = html.match(/<button\s+data-action=["'][^"']+["'][^>]*>/g) ?? [];
  assert.equal(lifecycleButtons.length, 8);
  for (const button of lifecycleButtons) {
    assert.doesNotMatch(button, /\s·\s/);
    assert.doesNotMatch(button, /\b(?:Open|Prepared|Running|Paused) only\b/i);
  }

  assert.deepEqual(tooltipViewportPosition({
    anchorX: 100,
    anchorY: 120,
    tooltipWidth: 240,
    tooltipHeight: 80,
    viewportWidth: 1000,
    viewportHeight: 700,
  }), { left: 114, top: 134 });
  assert.deepEqual(tooltipViewportPosition({
    anchorX: 990,
    anchorY: 690,
    tooltipWidth: 240,
    tooltipHeight: 80,
    viewportWidth: 1000,
    viewportHeight: 700,
  }), { left: 736, top: 596 });
  assert.deepEqual(tooltipViewportPosition({
    anchorX: 2,
    anchorY: 2,
    tooltipWidth: 1200,
    tooltipHeight: 900,
    viewportWidth: 1000,
    viewportHeight: 700,
  }), { left: 8, top: 8 });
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

test("connection and launch preferences use browser-local persistence", () => {
  const source = readFileSync(new URL("../static/app.mjs", import.meta.url), "utf8");
  assert.match(source, /fastsim\.web\.backend_url\.v1/);
  assert.match(source, /fastsim\.web\.bearer_token\.v1/);
  assert.match(source, /fastsim\.web\.config_path\.v1/);
  assert.match(source, /window\.localStorage/);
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
    connectionLabel: "Connected",
    connectionKind: "online",
  });
  assert.deepEqual(connectionHealthPresentation(200, {
    application_opened: false,
    accepting_work: true,
  }), {
    readyLabel: "Run cold",
    readyKind: "warning",
    connectionLabel: "Connected",
    connectionKind: "warning",
  });
  assert.deepEqual(connectionHealthPresentation(503, { application_opened: false }), {
    readyLabel: "Run not ready",
    readyKind: "warning",
    connectionLabel: "Connected",
    connectionKind: "warning",
  });
});

test("a configured URL is presented as connected only after the Server health check succeeds", () => {
  assert.deepEqual(serverSelectionPresentation({
    connected: false,
    serverLive: false,
    backendBaseUrl: "http://127.0.0.1:8010",
  }), { value: "Not selected", state: "idle" });
  assert.deepEqual(serverSelectionPresentation({
    connected: true,
    serverLive: false,
    backendBaseUrl: "http://127.0.0.1:8010",
  }), { value: "Checking connection", state: "checking" });
  assert.deepEqual(serverSelectionPresentation({
    connected: true,
    serverLive: true,
    backendBaseUrl: "http://127.0.0.1:8010",
  }), { value: "http://127.0.0.1:8010", state: "connected" });

  const source = readFileSync(new URL("../static/app.mjs", import.meta.url), "utf8");
  assert.match(source, /async function pollConnection[\s\S]*?catch \(error\)[\s\S]*?stopAllPolling\(\)/);
  assert.match(source, /async function pollConnection[\s\S]*?catch \(error\)[\s\S]*?runtime\.connected = false/);
  assert.match(source, /async function pollConnection[\s\S]*?catch \(error\)[\s\S]*?runtime\.connecting = false/);
  assert.match(source, /disconnectButton["']\)\.disabled = !runtime\.connected \|\| runtime\.connecting/);
  assert.match(source, /update\.state === "reconnecting"[\s\S]*?runtime\.serverLive = false[\s\S]*?connection\.start\(1000\)/);
  assert.match(source, /async function pollConnection[\s\S]*?catch \(error\)[\s\S]*?appendEvent\(detail, "error"\)/);
  assert.deepEqual(connectionProblemPresentation(
    { code: "network_error", message: "Failed to fetch" },
    "http://127.0.0.1:8010",
  ), {
    title: "Server unavailable",
    detail: "No FastSim Server responded at http://127.0.0.1:8010. Check the address and start the Server, then connect again.",
  });
});

test("browser request rejection surfaces the sanitized Server reason and current safe origin", () => {
  assert.deepEqual(connectionProblemPresentation({
    code: "browser_origin_forbidden",
    serverMessage: "the browser request Host does not match\n the configured listener",
    message: "browser_origin_forbidden: generic wrapper",
  }, "https://127.0.0.1:8443", "http://127.0.0.1:8090"), {
    title: "Browser request rejected",
    detail: "FastSim Server at https://127.0.0.1:8443 rejected this browser request. " +
      "Server detail: the browser request Host does not match the configured listener. " +
      "Current Web Client origin: http://127.0.0.1:8090.",
  });

  assert.equal(
    sanitizeServerProblemMessage("host rejected\u0000\n\u202ereason"),
    "host rejected reason",
  );
  assert.equal(safeBrowserOrigin("https://console.example.test"), "https://console.example.test");
  assert.equal(safeBrowserOrigin("file://console/index.html"), null);
  assert.equal(safeBrowserOrigin("https://user:secret@console.example.test"), null);

  const unsafeOrigin = connectionProblemPresentation({
    code: "browser_origin_forbidden",
    message: "origin metadata is missing",
  }, "https://sim.example.test", "null");
  assert.equal(unsafeOrigin.detail.includes("Current Web Client origin"), false);
  assert.match(unsafeOrigin.detail, /Server detail: origin metadata is missing\./);
});

test("generation changes read the new Run generation from the realtime payload", () => {
  assert.equal(realtimeGenerationChange({
    type: "generation.changed",
    generation: 0,
    payload: { generation: 7, run_id: "run-7" },
  }), 7);
  assert.equal(realtimeGenerationChange({ type: "generation.changed", generation: 3 }), 3);
  assert.throws(
    () => realtimeGenerationChange({ type: "generation.changed", generation: -1, payload: {} }),
    /valid slot generation/,
  );
});

test("generation changes discard every cached Run-scoped realtime stream", () => {
  const store = new RealtimeStreamStore();
  store.acceptSession("epoch-a");
  for (const [index, stream] of [
    "state",
    "scene/scenario",
    "scene/catalog",
    "scene/state",
    "control_state",
    "control_applied",
    "plugin/status",
    "plugin/event",
  ].entries()) {
    assert.equal(store.apply({
      type: "stream.snapshot",
      stream,
      server_epoch: "epoch-a",
      sequence: index + 1,
      generation: 4,
      payload: { revision: 1, value: { stream, generation: 4 } },
    }, 4).status, "applied");
  }
  assert.equal(store.apply({
    type: "stream.snapshot",
    stream: "run",
    server_epoch: "epoch-a",
    sequence: 20,
    generation: 0,
    payload: { revision: 1, value: { slot: "active" } },
  }, 0).status, "applied");

  resetRunScopedRealtimeStreams(store);

  assert.deepEqual(store.resume().cursors, { run: 20 });
  assert.equal(store.apply({
    type: "stream.snapshot",
    stream: "scene/catalog",
    server_epoch: "epoch-a",
    sequence: 21,
    generation: 5,
    payload: { revision: 2, value: { entities: ["sensors.overview"] } },
  }, 5).status, "applied");
});

test("Run scope remains warm while launching and closes on same-generation idle transitions", () => {
  assert.equal(realtimeRunScopeGeneration({ slotState: "launching", generation: 8 }, 8), 8);
  assert.equal(realtimeRunScopeGeneration({ slotState: "active", generation: 8 }, 0), 8);
  assert.equal(realtimeRunScopeGeneration({ slotState: "closing", generation: 8 }, 8), 0);
  assert.equal(realtimeRunScopeGeneration({ slotState: "idle", generation: 8 }, 8), 0);
  assert.equal(realtimeRunScopeGeneration({ slotState: "quarantined", generation: 8 }, 8), 0);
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

test("persists bounded token and configuration preferences", () => {
  const entries = new Map();
  const storage = {
    getItem: (key) => entries.get(key) ?? null,
    setItem: (key, value) => entries.set(key, value),
    removeItem: (key) => entries.delete(key),
  };
  assert.equal(persistTextPreference(storage, "token", "A".repeat(32)), "A".repeat(32));
  assert.equal(persistTextPreference(storage, "config", "demo/run.yaml"), "demo/run.yaml");
  assert.equal(loadTextPreference(storage, "token"), "A".repeat(32));
  assert.equal(loadTextPreference(storage, "config"), "demo/run.yaml");
  persistTextPreference(storage, "config", "");
  assert.equal(loadTextPreference(storage, "config", "fallback"), "fallback");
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

test("dynamic Run discovery is generation-fenced and control support has one stable authority", () => {
  const idle = { slotState: "idle", generation: 0 };
  const launching = { slotState: "launching", generation: 1 };
  const activeOne = { slotState: "active", generation: 1 };
  const activeTwo = { slotState: "active", generation: 2 };
  assert.equal(runDiscoveryRequiresInvalidation(null, idle), true);
  assert.equal(runDiscoveryRequiresInvalidation(idle, launching), true);
  assert.equal(runDiscoveryRequiresInvalidation(launching, activeOne), false);
  assert.equal(runDiscoveryRequiresInvalidation(activeOne, activeTwo), true);

  assert.equal(activeRunResponseCurrent(activeOne, 1), true);
  assert.equal(activeRunResponseCurrent(activeOne, 0), false);
  assert.equal(activeRunResponseCurrent(activeOne, 2), false);
  assert.equal(activeRunResponseCurrent({ slotState: "closing", generation: 1 }, 1), false);

  assert.deepEqual(controlSupportPresentation(null, 0, 1), {
    label: "Discovering", kind: "neutral", supported: false, resolved: false,
  });
  assert.deepEqual(controlSupportPresentation({ writes: { control: true } }, 1, 1), {
    label: "Supported", kind: "online", supported: true, resolved: true,
  });
  assert.deepEqual(controlSupportPresentation({ writes: { control: false } }, 1, 1), {
    label: "Unsupported", kind: "warning", supported: false, resolved: true,
  });
  assert.deepEqual(controlSupportPresentation({ writes: { control: true } }, 1, 2), {
    label: "Discovering", kind: "neutral", supported: false, resolved: false,
  });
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

test("captures and masks the bearer while sending the exact token only as Authorization", async () => {
  const token = "session-secret-0123456789-abcdef";
  const input = { value: token, dataset: {} };
  const vault = new MemoryBearerToken();
  assert.equal(captureBearerToken(input, vault), true);
  assert.equal(input.value, "sessio************cdef");
  assert.equal(input.dataset.masked, "true");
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

test("disconnect invalidates polling but retains the masked saved credential", () => {
  const input = { value: "session-secret-0123456789-abcdef", dataset: {} };
  const vault = new MemoryBearerToken();
  captureBearerToken(input, vault);
  const requests = [];
  let generations = 0;
  disconnectDirectTransport(input, vault, () => { generations += 1; });
  assert.equal(generations, 1);
  assert.equal(vault.configured, true);
  assert.equal(input.value, "sessio************cdef");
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

test("a rejected bearer remains editable for correction", () => {
  const input = { value: "short", dataset: {} };
  assert.throws(() => captureBearerToken(input, new MemoryBearerToken()), /RFC6750 b64token/);
  assert.equal(input.value, "short");
});

test("classic token presentation keeps only a prefix and suffix visible", () => {
  const token = "session-secret-0123456789-abcdef";
  const vault = new MemoryBearerToken();
  vault.set(token);
  const input = { value: "", dataset: {} };
  maskBearerTokenInput(input, vault);
  assert.equal(input.value, maskedBearerToken(token));
  assert.equal(input.value, "sessio************cdef");
  assert.equal(input.value.includes("secret"), false);
});

test("direct client preserves typed FastSim HTTP failures", async () => {
  const client = new DirectFastSimClient("https://sim.example", {
    fetchImpl: async () => new Response(JSON.stringify({
      error: { code: "run_not_ready", message: "prepare first", retryable: true },
    }), { status: 503, headers: { "Content-Type": "application/json" } }),
  });
  await assert.rejects(
    client.request("/health/ready"),
    (error) => error.status === 503 && error.code === "run_not_ready" &&
      error.serverMessage === "prepare first" && error.retryable === true,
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
    {
      entities: [
        { entity_id: "objects.red_cube", authored_name: "red_cube", kind: "rigid_body" },
        { entity_id: "robots.arm", authored_name: "arm", kind: "robot" },
      ],
      articulations: [{
        entity_id: "robots.arm",
        joints: [{ joint_id: "joint.778d0b", authored_name: "shoulder_pan" }],
      }],
    },
    { state: {
      entity_states: [
        { entity_id: "objects.red_cube", pose: { xyz_m: [1, 2, 3] } },
        { entity_id: "robots.arm", pose: { xyz_m: [0, 0, 0] } },
      ],
      articulation_states: [{
        entity_id: "robots.arm",
        joint_ids: ["joint.778d0b"],
        positions: [0.25],
        velocities: [0],
        position_units: ["rad"],
        velocity_units: ["rad/s"],
      }],
    } },
  );
  assert.equal(rows[0].entityId, "objects.red_cube");
  assert.equal(rows[0].displayName, "red_cube");
  assert.deepEqual(rows[0].pose.xyz_m, [1, 2, 3]);
  assert.equal(rows[1].displayName, "arm");
  assert.deepEqual(rows[1].joints, [{ jointId: "joint.778d0b", displayName: "shoulder_pan" }]);
  assert.equal(rows[1].articulation.positions[0], 0.25);
});

test("scene display names fall back to concise leaves while retaining canonical identities", () => {
  const rows = normalizeScene({}, { state: {
    entity_states: [{ entity_id: "objects.red_cube", pose: null }],
    articulation_states: [{
      entity_id: "robots.arm",
      joint_ids: ["joint.internal.shoulder_7c91"],
      positions: [0],
    }],
  } });
  assert.equal(rows[0].displayName, "red_cube");
  assert.equal(rows[0].entityId, "objects.red_cube");
  assert.equal(rows[1].displayName, "arm");
  assert.deepEqual(rows[1].joints, [{
    jointId: "joint.internal.shoulder_7c91",
    displayName: "shoulder_7c91",
  }]);

  const source = readFileSync(new URL("../static/app.mjs", import.meta.url), "utf8");
  assert.match(source, /Canonical entity ID:/);
  assert.match(source, /Canonical joint ID:/);
  assert.doesNotMatch(source, /kind\.textContent\s*=\s*row\.kind/);
});

test("scene groups place populated entity types first and keep empty groups compact at the end", () => {
  const rows = [
    { entityId: "sensors.overview", kind: "camera_sensor", pose: null, articulation: null },
    { entityId: "objects.cube", kind: "rigid_body", pose: null, articulation: null },
    { entityId: "articulations.door", kind: "articulation", pose: null, articulation: {} },
  ];
  const groups = groupSceneRows(rows);
  assert.deepEqual(groups.slice(0, 3).map((group) => group.id), ["objects", "articulations", "sensors"]);
  assert.deepEqual(groups.slice(0, 3).map((group) => group.rows.length), [1, 1, 1]);
  assert.equal(groups.findIndex((group) => group.id === "robots"), 3);
  assert.ok(groups.slice(3).every((group) => group.rows.length === 0));

  const html = readFileSync(new URL("../static/index.html", import.meta.url), "utf8");
  const css = readFileSync(new URL("../static/styles.css", import.meta.url), "utf8");
  assert.doesNotMatch(html, /id=["']entityRows["']/);
  assert.match(css, /\.scene-groups\s*\{[^}]*overflow:\s*auto/s);
  assert.match(css, /\.scene-group\[data-empty=["']true["']\][^{]*\{[^}]*background:\s*transparent/s);
  assert.match(css, /\.scene-group\[data-empty=["']true["']\] \.scene-group-header\s*\{[^}]*min-height:\s*29px/s);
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

test("builds an immediate held setpoint when trajectory duration is omitted", () => {
  const target = { entity_id: "robots.arm", resource_group: "arm" };
  const space = {
    command_space_id: "joint.position@1",
    controller_ids: ["position@1"],
    axes: [
      { name: "joint_1", units: ["rad"] },
      { name: "joint_2", units: ["rad"] },
    ],
    required_semantics: {},
    supports_linear: true,
  };
  const request = buildTrackRequest(target, space, [], ["0.25", "-0.5"], "", false);
  assert.equal(request.tracks[0].frames.length, 1);
  assert.equal(request.tracks[0].frames[0].time_from_start_s, 0);
  assert.deepEqual(request.tracks[0].frames[0].values, [0.25, -0.5]);
  assert.equal(request.tracks[0].interpolation, "zero_order_hold");
  assert.equal(request.timeout_s, 30);
});

test("control editor separates read-only observed state from validated per-axis targets", () => {
  const html = readFileSync(new URL("../static/index.html", import.meta.url), "utf8");
  const source = readFileSync(new URL("../static/app.mjs", import.meta.url), "utf8");
  const css = readFileSync(new URL("../static/styles.css", import.meta.url), "utf8");
  assert.match(html, /<output[^>]*id=["']startValues["'][^>]*aria-live=["']polite["']/);
  assert.doesNotMatch(html, /<(?:input|textarea)[^>]*id=["']startValues["']/);
  assert.match(html, /id=["']targetValues["'][^>]*role=["']group["']/);
  assert.doesNotMatch(html, /<(?:input|textarea)[^>]*id=["']targetValues["']/);
  assert.match(source, /input\.type\s*=\s*["']number["']/);
  assert.match(source, /input\.dataset\.axisIndex/);
  assert.match(source, /name\.title\s*=\s*axis\.name/);
  assert.match(source, /input\.setAttribute\(["']aria-invalid["']/);
  assert.match(source, /navigator\.clipboard\?\.writeText/);
  assert.match(source, /setTrackSubmitState\(["']Submitting["']/);
  assert.match(source, /setTrackSubmitState\(["']Accepted["']/);
  assert.match(source, /setTrackSubmitState\(["']Rejected["']/);
  assert.match(css, /\.axis-current-list\s*\{[^}]*user-select:\s*text/s);
  assert.match(css, /\.axis-target-list\s*\{[^}]*overflow-y:\s*auto/s);

  assert.deepEqual(axisEditorValidation(["0.1", "-0.2"], 2), {
    valid: true,
    validCount: 2,
    expectedCount: 2,
    values: [0.1, -0.2],
    message: "Ready.",
  });
  assert.deepEqual(axisEditorValidation(["0.1", ""], 2), {
    valid: false,
    validCount: 1,
    expectedCount: 2,
    values: [0.1, Number.NaN],
    message: "Enter 2 finite target values (1/2 valid).",
  });
  assert.deepEqual(parseAxisValues(["0.1", "-0.2"], 2, "Target values"), [0.1, -0.2]);
  assert.throws(() => parseAxisValues([""], 1, "Target values"), /exactly 1 finite/);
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

test("reads mixed-unit scalar joint state samples encoded as shape-one vectors", () => {
  const target = { binding_role: "robot", entity_id: "robots.droid", resource_group: "arm" };
  const space = {
    command_space_id: "joint.position@1",
    axes: [{ name: "joint_a", units: ["rad"] }, { name: "joint_b", units: ["m"] }],
  };
  const control = { state: { world: { values: {
    "robots.droid.joint_position.joint_a": { value: [0.25], shape: [1] },
    "robots.droid.joint_position.joint_b": { value: [0.04], shape: [1] },
  } } } };
  assert.deepEqual(observedStartValues(control, target, space), [0.25, 0.04]);
});

test("live joint charts discover portable joint axes and decode backend-applied command frames", () => {
  const targets = [{
    entity_id: "robots.droid",
    resource_group: "arm",
    command_spaces: [{
      command_space_id: "joint.position@1",
      axes: [{ name: "joint_1", units: ["rad"] }, { name: "joint_2", units: ["rad"] }],
    }, {
      command_space_id: "base.twist@1",
      axes: [{ name: "vx", units: ["m/s"] }],
    }],
  }];
  const options = jointCurveOptions(targets);
  assert.deepEqual(options.map((option) => option.label), [
    "robots.droid / arm / joint_1",
    "robots.droid / arm / joint_2",
  ]);
  const samples = appliedJointCommandSamples({
    apply_sim_time_s: 1.25,
    commands: [{
      resource: { entity_id: { value: "robots.droid" }, group: { value: "arm" } },
      command_space: { value: "joint.position@1" },
      axes: ["joint_1", "joint_2"],
      values: [0.3, -0.4],
      units: ["rad", "rad"],
    }],
  });
  assert.deepEqual(samples.map(({ time, entityId, resourceGroup, axis, value, unit }) => (
    { time, entityId, resourceGroup, axis, value, unit }
  )), [
    { time: 1.25, entityId: "robots.droid", resourceGroup: "arm", axis: "joint_1", value: 0.3, unit: "rad" },
    { time: 1.25, entityId: "robots.droid", resourceGroup: "arm", axis: "joint_2", value: -0.4, unit: "rad" },
  ]);
  assert.equal(appliedJointCommandSamples({
    kind: "applied_frame",
    payload: {
      apply_sim_time_s: 1.5,
      commands: [{
        resource: { entity_id: "robots.droid", group: "arm" },
        command_space: "joint.position@1",
        axes: ["joint_1"],
        values: [0.8],
        units: ["rad"],
      }],
    },
  })[0].value, 0.8);
  assert.deepEqual(appliedJointCommandSamples({ kind: "gap", payload: { dropped: 2 } }), []);
  assert.deepEqual(appliedJointCommandSamples({
    apply_sim_time_s: "1.5",
    commands: [],
  }), []);
  assert.deepEqual(appliedJointCommandSamples({
    apply_sim_time_s: 1.5,
    commands: [{
      resource: { entity_id: "robots.droid", group: "arm" },
      command_space: "joint.position@1",
      axes: ["joint_1"],
      values: ["0.8"],
      units: ["rad"],
    }],
  }), []);
  const batch = {
    schema: "fastsim-control-applied-batch/1",
    items: [{ kind: "gap", item_count: 2, first_tick: 18, last_tick: 19 }],
  };
  assert.deepEqual(appliedControlBatchItems(batch), batch.items);
  assert.throws(() => appliedControlBatchItems({ schema: "unknown", items: [] }), /fastsim-control-applied-batch\/1/);
});

test("live chart buffers are bounded and process metrics use the frozen portable schema", () => {
  const series = new BoundedTimeSeries(3);
  assert.equal(series.append({ time: 0, value: 1 }), true);
  assert.equal(series.append({ time: 1, value: 2 }), true);
  assert.equal(series.append({ time: 2, value: 3 }), true);
  assert.equal(series.append({ time: 3, value: 4 }), true);
  assert.deepEqual(series.values(), [
    { time: 1, value: 2, breakBefore: false },
    { time: 2, value: 3, breakBefore: false },
    { time: 3, value: 4, breakBefore: false },
  ]);
  assert.equal(series.append({ time: 2.5, value: 9 }), false);
  assert.equal(series.append({ time: 4, value: 5, breakBefore: true }), true);
  assert.equal(series.values().at(-1).breakBefore, true);
  assert.deepEqual(chartDomain([{ samples: series.values() }]), {
    xMin: 2,
    xMax: 4,
    yMin: 2.84,
    yMax: 5.16,
  });
  assert.deepEqual(normalizeProcessMetrics({
    schema: "fastsim-process-metrics/1",
    sampled_at: 10.5,
    pid: 42,
    cpu_percent: 81.25,
    rss_bytes: 1024,
    gpu_memory_bytes: null,
    gpu_memory_available: false,
    gpu_memory_unavailable_reason: "NVML unavailable",
  }), {
    sampledAt: 10.5,
    pid: 42,
    cpuPercent: 81.25,
    rssBytes: 1024,
    gpuMemoryBytes: null,
    gpuMemoryAvailable: false,
    gpuMemoryUnavailableReason: "NVML unavailable",
  });
  assert.equal(normalizeProcessMetrics({
    schema: "fastsim-process-metrics/1",
    sampled_at: "2026-08-27T00:00:10Z",
    pid: 42,
    cpu_percent: 0,
    rss_bytes: 1024,
    gpu_memory_bytes: 0,
    gpu_memory_available: true,
    gpu_memory_unavailable_reason: null,
  }).sampledAt, Date.parse("2026-08-27T00:00:10Z") / 1000);
  assert.throws(() => normalizeProcessMetrics({ schema: "unknown" }), /fastsim-process-metrics\/1/);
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
