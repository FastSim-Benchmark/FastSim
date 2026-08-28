# FastSim fundamentals

English | [简体中文](README.zh-CN.md) | [All demos](../README.md)

This learning path introduces one FastSim concept at a time. Run the cases in order.
Every Python program uses public FastSim APIs and finds its own `run.yaml`, so it does
not depend on your current Python working directory.

## Environment

Cases 01, 11, and 16 do not start a simulator. Native examples require FastSim
`0.1.0a18`, UniRoboSim Core `0.10.0`, UniRoboSim Isaac Lab Adapter `0.10.6`,
Isaac Lab 3.0 / Isaac Sim 6.0, Python 3.12, an NVIDIA GPU, and a working display.

Check the environment before starting:

```bash
fastsim --version
fastsim doctor --json
```

## Learning path

| Case | Primary concept | Verification level |
| --- | --- | --- |
| [01 — Configuration validation and compilation](01_config_validation_and_compilation/README.md) | Turn a human-authored Run into an immutable ExecutionPlan | Configuration only |
| [02 — Start and read state](02_start_and_read_state/README.md) | Start a live application and read backend-neutral state | Visible native Isaac |
| [03 — Lifecycle controls](03_lifecycle_controls/README.md) | Pause, step, resume, and reset | Visible native Isaac |
| [04 — Blocking joint path](04_blocking_joint_path/README.md) | Execute a complete ordered joint path | Visible native Isaac |
| [05 — Servo preemption](05_servo_preemption/README.md) | Replace a partly consumed control chunk | Visible native Isaac |
| [06 — RGB scene-camera screenshot](06_camera_rgb_screenshot/README.md) | Save a real 1280×720 scene-camera frame | Visible native Isaac camera |
| [07 — Inspect scene entities and live state](07_scene_entities_and_state/README.md) | Query rigid, articulation, and robot state | Real visible Isaac pass |
| [08 — Control a generic articulation](08_control_generic_articulation/README.md) | Control a non-robot door through the joint API | Real visible Isaac pass |
| [09 — Query frame transforms](09_frame_transforms/README.md) | Resolve explicit source/target transforms | Real visible Isaac pass |
| [10 — Read planning geometry](10_planning_geometry/README.md) | Read geometry catalog, transforms, and mesh bytes | Real visible Isaac pass |
| [11 · Lock and reproduce a Run](11_lock_and_reproduce/README.md) | Write, verify, and compile a content lock | Automated; no native simulator |
| [12 · Synchronous lifecycle API](12_synchronous_lifecycle/README.md) | Use the blocking `FastSimRun` facade | Visible native Isaac pass |
| [13 · Scenario and Run information](13_scenario_and_run_info/README.md) | Read immutable Scenario and Run identity | Visible native Isaac pass |
| [14 · Cancel a control operation](14_cancel_control_operation/README.md) | Cancel a chunk after 24 of 240 frames | Real visible Isaac pass |
| [15 · Multi-resource tracks](15_multi_resource_tracks/README.md) | Submit arm and door tracks as one operation | Real visible Isaac pass |
| [16 · Backend selection](16_backend_selection/README.md) | Compile one Run for PyBullet, MuJoCo, and Isaac Lab | Compile-only pass |
| [17 · Liquid](17_liquid/README.md) | Particle pools, continuous streams, link-bound spray, reservoirs, and triggers | Real visible Isaac pass |

## How to run a case

Enter the case directory, validate its Run, and execute `main.py`. For example:

```bash
cd demo/fundamentals/02_start_and_read_state
fastsim config validate run.yaml --json
python main.py
```

When a case requests native Isaac, its window must remain visible. A label containing
`pending` or `REQUIRED_NATIVE_VALIDATION` means the native behavior has not passed;
the case README records the exact gate. Generated images belong under the case's
ignored `output/` directory.

Next: [01 — Configuration validation and compilation](01_config_validation_and_compilation/README.md).
