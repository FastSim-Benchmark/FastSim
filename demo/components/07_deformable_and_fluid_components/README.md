# 07 — Deformable and fluid components

English | [简体中文](README.zh-CN.md) | [Components](../README.md)

## Audience

This example is for beginners adding cloth-like or liquid entities without writing
simulator-specific setup code. It shows both component kinds, their procedural source
parameters, how a Run places them, and the boundary between valid configuration and
native Runtime support.

## Verification level

This case has two explicit levels:

- **CONFIGURATION PASS:** `main.py` validates both Manifests and checks the disabled
  cloth plus enabled water records without starting a simulator.
- **VISIBLE ISAAC FLUID RUN:** `fastsim run run.yaml --duration 5` starts only the
  enabled particle fluid. The disabled cloth never enters the native World.

FastSim currently compiles Deformable components but does not lower them to Runtime.
UniRoboSim Core and the Isaac adapter have Deformable APIs, but that does not fill the
missing FastSim layer, and the current Isaac adapter does not mix Particle Fluid and
Deformable entities in one native World.

## Files

- `run.yaml` declares one disabled cloth and one enabled water instance, and explicitly
  requests a visible window.
- `main.py` compiles the Run through the public configuration API and checks the
  resolved kinds, enabled states, capabilities, and procedural source types.
- `../catalog/deformable_cloth.yaml` defines the reusable deformable component.
- `../catalog/fluid_water.yaml` defines the reusable fluid component.
- `../catalog/index.yaml` publishes both releases as stable.

## Read the manifests

The cloth manifest uses the `deformable://` identity scheme and `kind: deformable`.
Its `defaults.params.source` describes a surface grid; material density is component
data shared by every instance unless a Run overrides it.

The water Manifest uses `fluid://` and `kind: fluid`. Its box-grid source fixes the
particle region and spacing, while `material` holds density, viscosity, and surface
tension.

It deliberately does **not** declare `capabilities: [fluid]`. Component capabilities
are mapped FastSim contracts, not free-form labels and not raw UniRoboSim Provider
capabilities. For this procedural entity, `kind: fluid`, `semantics.model:
particle_fluid`, and the typed parameters select Fluid Lowering. FastSim then adds the
versioned UniRoboSim requirement `state.fluid.particles@1` to the World automatically.

## Read the Run

```yaml
scenario:
  scene:
    deformables:
      cloth:
        use: deformable://fastsim/component-demo-cloth
        enabled: false
        pose:
          xyz_m: [0.0, 0.0, 1.2]
          quat_xyzw: [0.0, 0.0, 0.0, 1.0]
    fluids:
      water:
        use: fluid://fastsim/component-demo-water
        pose:
          xyz_m: [0.0, 0.0, 0.8]
          quat_xyzw: [0.0, 0.0, 0.0, 1.0]
```

`cloth` and `water` are Scenario-local aliases. `use` asks the Project Registry for
the stable release; `pose` remains instance-specific physical placement. The Cloth
stays in the Scenario, ExecutionPlan, and Lock for authoring inspection, but
`enabled: false` excludes it from Runtime projection. Water defaults to enabled.

## Run it

From this directory:

```bash
fastsim config validate run.yaml --json
fastsim config expand run.yaml
python main.py
fastsim run run.yaml --duration 5 --json
```

Expected output names backend `isaaclab`, source types `surface_grid` and `box_grid`,
their disabled/enabled states, and one 64-character Plan digest. The final command
opens visible Isaac, advances the enabled Particle Fluid for five wall-clock seconds,
then closes cleanly. Omit `--duration` only when you intentionally want to run until
pressing Ctrl+C.

The CLI lifecycle run proves native construction, stepping, and clean shutdown. For
a semantic Fluid test that reads 125 particles, advances exactly 60 physics ticks,
and verifies centroid motion, continue to
[`fundamentals/17_particle_fluid_state`](../../fundamentals/17_particle_fluid_state/README.md).

## Common errors

- Adding `capabilities: [fluid]` as a descriptive tag causes `FastSim capabilities
  are not mapped by the procedural projection`. Remove it; `kind` and `semantics`
  drive this Fluid projection.
- Setting Cloth to enabled causes a Deformable Lowering error. Keep it disabled until
  FastSim implements that Runtime boundary; compilation support alone is not enough.
- Putting water under `objects`: the entity group must match the manifest kind.
- Omitting a physical pose because behavior text describes a relation: component
  semantics do not replace concrete scene placement.

[Previous: 06 — Sensors and lights](../06_sensor_and_light_components/README.md) ·
[Next: 08 — Scenario component](../08_scenario_component/README.md)
