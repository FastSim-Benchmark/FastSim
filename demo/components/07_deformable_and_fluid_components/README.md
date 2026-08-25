# 07 — Deformable and fluid components

English | [简体中文](README.zh-CN.md) | [Components](../README.md)

## Audience

This example is for beginners adding cloth-like or liquid entities without writing
simulator-specific setup code. It shows both component kinds, their procedural source
parameters, how a Run places them, and the boundary between valid configuration and
native Runtime support.

## Verification level

**COMPILE-ONLY PASS.** `main.py` validates both manifests, resolves both stable
releases, and checks their immutable entity records. It does not start Isaac Lab or
claim a native simulation result. In this FastSim release, deformable entities have a
compile contract but no complete Runtime lowering. Fluid Runtime capability exists,
but native fluid behavior is intentionally outside this configuration example.

## Files

- `run.yaml` creates one cloth instance and one water instance.
- `main.py` compiles the Run through the public configuration API and checks the
  resolved kinds, capabilities, and procedural source types.
- `../catalog/deformable_cloth.yaml` defines the reusable deformable component.
- `../catalog/fluid_water.yaml` defines the reusable fluid component.
- `../catalog/index.yaml` publishes both releases as stable.

## Read the manifests

The cloth manifest uses the `deformable://` identity scheme and `kind: deformable`.
Its `defaults.params.source` describes a surface grid; material density is component
data shared by every instance unless a Run overrides it.

The water manifest uses `fluid://` and `kind: fluid`. Its box-grid source fixes the
particle region and spacing, while `material` holds density, viscosity, and surface
tension. The `capabilities` values declare features supplied by the component to
downstream layers; they do not by themselves prove that a selected backend can run
the entity. A `requires` entry, when present, declares a requirement instead.

## Read the Run

```yaml
scenario:
  scene:
    deformables:
      cloth:
        use: deformable://fastsim/component-demo-cloth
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

`cloth` and `water` are Scenario-local aliases. `use` asks the project Registry for
the stable release; `pose` remains instance-specific physical placement.

## Run it

From this directory:

```bash
fastsim config validate run.yaml --json
fastsim config expand run.yaml
python main.py
```

Expected output names backend `isaaclab`, source types `surface_grid` and `box_grid`,
and one 64-character plan digest. No simulator window opens.

## Common errors

- Treating `capabilities: [soft_body]` as a native-pass certificate: native support
  also requires FastSim Runtime lowering and a compatible provider implementation.
- Putting water under `objects`: the entity group must match the manifest kind.
- Omitting a physical pose because behavior text describes a relation: component
  semantics do not replace concrete scene placement.
- Expecting this example to validate dynamics: it validates configuration only.

[Previous: 06 — Sensors and lights](../06_sensor_and_light_components/README.md) ·
[Next: 08 — Scenario component](../08_scenario_component/README.md)
