# Visualizer: mission-development diagnostics

[简体中文](README.zh-CN.md)

This example uses only public FastSim APIs to visualize the information a Mission
plugin needs while developing a long-horizon task: grasp candidates, a selected
grasp and place pose, planning geometry, planned and executed paths, contacts and
normals, control tracking, task events, and runtime metrics.

## Install and run

Install the Core checkout and the Visualizer workstation in the active backend
environment:

```bash
python -m pip install -e ../../..
python -m pip install -e '../../../../fastsim-plugins/packages/fastsim-plugin-visualizer[workstation]'
```

From this directory, run:

```bash
python main.py
```

Open `http://127.0.0.1:8030`. The native simulator window contains the portable
debug overlays. The browser contains scene/link/joint inspection, two scene-camera
views, visualization-layer controls, joint command/state charts, custom metrics,
task events, and host/runtime performance history.

`run.yaml` enables both native overlays and the Web workstation. Set
`plugins.visualizer.config.enabled: false` to remove all Visualizer work. Set only
`native.planning_geometry: false` when overlays are needed but collision geometry is
not.

## Acceptance programs

The programs below are maintained as reproducible acceptance tools, not as mocked UI
fixtures:

| Program | Coverage |
| --- | --- |
| `acceptance.py` | Native primitives, Mission overlays, layer hide/restore, control, contacts, lifetimes, clear, and reset |
| `orbit_acceptance.py` | Mounted-camera/frame behavior and planning geometry from changing viewpoints |
| `interactive_debug_acceptance.py` | Watches, conditional breakpoints, pause, step, resume, screenshot, and histories |
| `budget_acceptance.py` | Bounded geometry and explicit omitted-item reporting |
| `performance_acceptance.py` | Baseline, disabled, and fully enabled sequential throughput profiles |

Example:

```bash
python acceptance.py --output-dir ./output/visualizer-acceptance
python acceptance.py --launch-profile headless --output-dir ./output/visualizer-headless
python orbit_acceptance.py --output-dir ./output/visualizer-orbit
python interactive_debug_acceptance.py --output-dir ./output/interactive-debug
```

The formal 39-item report, manual-inspection record, still images, and videos are
stored by the JDY integration work item rather than committed to the source package.

`headless` opens no desktop window but keeps RTX scene-camera rendering, so native
overlays appear in the saved PNG and MP4 evidence. `headless-physics` intentionally
has no renderer and is not a screenshot mode.
