import assert from "node:assert/strict";
import test from "node:test";

import {
  SingleFlightPollLane,
  buildTrackRequest,
  computePerformance,
  extractClock,
  normalizeScene,
  observedStartValues,
  pngDimensions,
} from "../static/app.mjs";

async function waitUntil(predicate, message) {
  for (let attempt = 0; attempt < 100; attempt += 1) {
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(message);
}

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
