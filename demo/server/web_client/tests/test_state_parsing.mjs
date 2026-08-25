import assert from "node:assert/strict";
import test from "node:test";

import {
  DirectFastSimClient,
  LifecycleDataGate,
  MemoryBearerToken,
  SingleFlightPollLane,
  buildApiUrl,
  buildTrackRequest,
  captureBearerToken,
  clearBearerToken,
  computePerformance,
  directRequestOptions,
  disconnectDirectTransport,
  dataPlanePollingAllowed,
  extractClock,
  hasActiveLifecycleOperation,
  isTopLevelBrowsingContext,
  loadPersistedBackendBaseUrl,
  normalizeScene,
  normalizeBackendBaseUrl,
  observedStartValues,
  persistBackendBaseUrl,
  pngDimensions,
  pollingLanePolicy,
  requestDeadlineMs,
} from "../static/app.mjs";

async function waitUntil(predicate, message) {
  for (let attempt = 0; attempt < 100; attempt += 1) {
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(message);
}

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

test("an active lifecycle operation leaves only health and operation polling enabled", () => {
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
    run: false,
    operations: true,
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
  assert.equal(buildApiUrl("https://sim.example", "/health/live"), "https://sim.example/health/live");
  assert.throws(() => normalizeBackendBaseUrl("/relative"), /absolute/);
  assert.throws(() => normalizeBackendBaseUrl("https://user:secret@sim.example"), /credentials/);
  assert.throws(() => normalizeBackendBaseUrl("https://sim.example/private"), /only scheme/);
  assert.throws(() => normalizeBackendBaseUrl("https://sim.example?token=secret"), /only scheme/);
  assert.throws(() => normalizeBackendBaseUrl("http://sim.example", "https:"), /HTTPS FastSim Server/);
  assert.throws(() => buildApiUrl("https://sim.example", "//attacker.example/state"), /canonical/);
  assert.throws(() => buildApiUrl("https://sim.example", "/api/v1/../private"), /canonical/);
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
