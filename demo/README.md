# FastSim demos

English | [简体中文](README.zh-CN.md)

These demos teach FastSim from the smallest useful example upward. Start with the
[Fundamentals learning path](fundamentals/README.md), then use the
[Components learning path](components/README.md) when adding reusable simulation
assets and Scenarios. Continue with the [Server learning path](server/README.md) when
another process or machine must inspect and control a Run. Every numbered case is
independent and contains its own Python program, Run configuration, English README,
and Chinese README.

## Before you start

Fundamentals cases 01, 11, and 16 and the default `main.py` path in Components cases
do not start a native simulator. Components case 07 additionally offers an explicit
visible Isaac Particle Fluid run. Native Isaac cases use this current stack:

- FastSim `0.1.0a18`;
- UniRoboSim Core `0.10.0`;
- UniRoboSim Isaac Lab Adapter `0.10.6`;
- Isaac Lab 3.0 / Isaac Sim 6.0 in their compatible Python 3.12 environment;
- an NVIDIA GPU and a working display.

From the repository root, confirm the installation:

```bash
fastsim --version
fastsim doctor --json
```

Fundamentals share small assets and Registry manifests from `_shared/`; the project
file at `fundamentals/.fastsim/project.yaml` makes them available. Components use the
separate, explicit `components/catalog/` and `components/.fastsim/project.yaml` so a
reader can inspect the complete authoring chain. Open an individual README before
running its commands; it states the required verification level and expected result.

`PASS` means the stated gate was executed. `Native validation pending` and
`REQUIRED_NATIVE_VALIDATION` are explicit non-pass states; read the case README before
depending on those behaviors.

## Fundamentals

| Example | What it teaches | Execution | Verification |
| --- | --- | --- | --- |
| [01 — Configuration validation and compilation](fundamentals/01_config_validation_and_compilation/README.md) | Compile a human-authored Run | No simulator | Configuration-only pass |
| [02 — Start an application and read state](fundamentals/02_start_and_read_state/README.md) | Read portable live state | Visible Isaac | Visible native pass |
| [03 — Lifecycle controls](fundamentals/03_lifecycle_controls/README.md) | Pause, step, resume, and reset | Visible Isaac | Visible native pass |
| [04 — Blocking joint path](fundamentals/04_blocking_joint_path/README.md) | Execute four ordered joint targets | Visible Isaac | Visible native pass |
| [05 — Servo preemption](fundamentals/05_servo_preemption/README.md) | Replace a chunk after 20 of 40 frames | Visible Isaac | Visible native pass |
| [06 — RGB scene-camera screenshot](fundamentals/06_camera_rgb_screenshot/README.md) | Save a 1280×720 scene-camera PNG | Visible Isaac camera | Visible native camera pass |
| [07 — Inspect scene entities and live state](fundamentals/07_scene_entities_and_state/README.md) | Query rigid, articulation, and robot state | Visible Isaac | Real visible Isaac pass |
| [08 — Control a generic articulation](fundamentals/08_control_generic_articulation/README.md) | Control a non-robot door | Visible Isaac | Real visible Isaac pass |
| [09 — Query frame transforms](fundamentals/09_frame_transforms/README.md) | Resolve portable frame transforms | Visible Isaac | Real visible Isaac pass |
| [10 — Read planning geometry](fundamentals/10_planning_geometry/README.md) | Read catalog, transforms, and mesh bytes | Visible Isaac | Real visible Isaac pass |
| [11 · Lock and reproduce a Run](fundamentals/11_lock_and_reproduce/README.md) | Create and verify a content lock | No simulator | Automated pass |
| [12 · Synchronous lifecycle API](fundamentals/12_synchronous_lifecycle/README.md) | Use the blocking `FastSimRun` facade | Visible Isaac | Visible native pass |
| [13 · Scenario and Run information](fundamentals/13_scenario_and_run_info/README.md) | Read Scenario projection and Run identity | Visible Isaac | Visible native pass |
| [14 · Cancel a control operation](fundamentals/14_cancel_control_operation/README.md) | Cancel a partly consumed chunk | Visible Isaac | Real visible Isaac pass |
| [15 · Multi-resource tracks](fundamentals/15_multi_resource_tracks/README.md) | Submit arm and door tracks in one operation | Visible Isaac | Real visible Isaac pass |
| [16 · Backend selection](fundamentals/16_backend_selection/README.md) | Compile one Run for three backends | No simulator | Compile-only pass |
| [17 · Liquid](fundamentals/17_liquid/README.md) | Particle pools, continuous streams, link-bound spray, reservoirs, and triggers | Visible Isaac | Real visible Isaac pass |

## Components

[`components/`](components/README.md) explains how a Run `use` URI is resolved through
the Project, Registry index, component manifest, backend variant, trusted resources,
instance overrides, and immutable ExecutionPlan. The configuration-first cases cover
environment, object, articulation, robot, sensor, light, deformable, fluid, and
Scenario authoring. Case 07 runs separate visible Isaac surface-deformable and
Particle Fluid variants and reads the cloth through the public Application API.

## Server

[`server/`](server/README.md) teaches remote simulation through the versioned HTTP
API. Ten dependency-free clients cover discovery, asynchronous lifecycle, coherent
state, control targets, joint paths, generic multi-resource Tracks, operation
cancellation, planning geometry, 1280×720 scene-camera images, particle fluid,
terminal cleanup, and secured non-loopback deployment. Each server process owns one
Run slot and at most one immutable active Run; the numbered examples connect to a
preselected Run but never start or kill the process. The
optional, unnumbered [browser control plane](server/web_client/README.md) is a
standalone static Web Client. It connects directly to a separately started
`fastsim-server`, can request a Run from an uploaded configuration or an authorized
server path, and then provides lifecycle, state, generic control, operations, plugins,
scene inspection, and 1280×720 scene-camera images. It never spawns or owns the Server
process.

## Official plugin applications

[`official_plugins/`](official_plugins/README.md) contains configuration-first
applications built from separately installed official packages. The first released
case is the declarative Liquid plugin; other packages keep their package-specific
runnable guides until a cross-plugin application adds distinct end-to-end evidence.
