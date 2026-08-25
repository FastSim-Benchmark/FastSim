# FastSim components

English | [简体中文](README.zh-CN.md) | [All demos](../README.md)

This path is for simulation users who want to add their own scene, object, articulated
asset, robot, sensor, light, deformable, fluid, or reusable Scenario without changing
FastSim Core. It starts with one `use` URI and then opens every file involved in
component discovery, validation, backend selection, and resource loading.

Every numbered case can be run independently after checking out the complete `demo/`
tree. The cases share this directory's explicit `.fastsim/project.yaml` and
`catalog/`, while a few resource-backed examples deliberately reuse the neighboring
`demo/_shared/assets/` fixtures. They do not depend on running an earlier case.

## The loading pipeline

```text
Run `use` URI
  -> nearest `.fastsim/project.yaml`
  -> ordered Registry index
  -> stable or exact release
  -> digest-checked component manifest
  -> exact backend variant, otherwise `*`
  -> trusted and content-addressed resources
  -> defaults merged with this Run's instance values
  -> immutable ResolvedComponent and entity in the ExecutionPlan
  -> UniRoboSim runtime projection when that kind is supported
```

`use` is an identity, not a path. The Project decides which catalogs are visible;
the Registry index decides which release is stable; the manifest describes portable
meaning and backend variants; the Run describes this particular instance.

## Component kinds

| URI scheme | Manifest `kind` | Used for | Current FastSim boundary |
| --- | --- | --- | --- |
| `scene://` | `environment` | A room or composite environment | Runtime projection implemented |
| `object://` | `object` | A rigid object | Runtime projection implemented |
| `articulation://` | `articulation` | Any articulated mechanism, not only robots | Runtime projection implemented |
| `robot://` | `robot` | A controllable robot with declared groups and frames | Runtime projection implemented |
| `sensor://` | `sensor` | A typed sensor and its output channels | Runtime projection implemented for supported sensor types |
| `fluid://` | `fluid` | A particle-fluid source and material | Runtime projection implemented; backend capability is still required |
| `deformable://` | `deformable` | Cloth or another deformable body | Authoring and compilation only in the current FastSim lowering |
| `light://` | `light` | Scene illumination | Authoring and compilation only in the current FastSim lowering |
| `scenario://` | `scenario` | Reusable scene plus optional behavior/evaluation data | Compiled and materialized; not a physical entity |
| `plugin://` | `plugin` | Installed runtime code | Uses `fastsim-component/2`; learn it under `official_plugins/` and the Plugin guides |

Runtime projection does not guarantee that every backend implements the capability.
Compilation-only examples say so explicitly and never claim a native pass.

Component `capabilities` and `requires` are mapped FastSim contracts, not descriptive
tags and not raw Provider capability names. In particular, a procedural Fluid should
not declare `capabilities: [fluid]`: its `kind`, exact semantics, and parameters drive
Lowering, and FastSim adds `state.fluid.particles@1` to the UniRoboSim World
requirements automatically.

## Learning path

| Case | Primary concept | Verification level |
| --- | --- | --- |
| [01 — Follow the loading pipeline](01_loading_pipeline/README.md) | Trace one `use` URI from Project to immutable plan | Configuration only |
| [02 — Write an object component](02_object_component/README.md) | Add a resource-backed rigid object | Configuration only |
| [03 — Write an articulation component](03_articulation_component/README.md) | Declare joints, links, units, and groups for a non-robot door | Configuration only |
| [04 — Write a robot component](04_robot_component/README.md) | Declare robot joints, groups, links, and frames | Configuration only |
| [05 — Write an environment component](05_environment_component/README.md) | Map `scene://` to `kind: environment` and a USD scene | Configuration only |
| [06 — Write sensor and light components](06_sensor_and_light_components/README.md) | Describe camera channels and scene lighting | Configuration only |
| [07 — Write deformable and fluid components](07_deformable_and_fluid_components/README.md) | Keep a compile-only cloth disabled while running native Particle Fluid | Configuration + visible Isaac Fluid |
| [08 — Write a Scenario component](08_scenario_component/README.md) | Reuse concrete scene layout with optional opaque payloads | Configuration only |
| [09 — Defaults and typed parameters](09_defaults_and_parameters/README.md) | Merge instance overrides and validate `params` | Configuration only |
| [10 — Versions and stable releases](10_versions_and_stable/README.md) | Compare an unversioned selection with an exact `@` release | Configuration only |
| [11 — Backend variants](11_backend_variants/README.md) | Select URDF or USD from one component identity | Configuration only |
| [12 — Resource bundle and integrity](12_resource_bundle_and_integrity/README.md) | Declare dependencies and verify resource digests with a lock | Configuration only |

## The four files to understand first

1. `.fastsim/project.yaml` enumerates visible Registry indexes and trusted resource
   roots. `installed_packages: false` keeps these examples isolated from catalogs
   installed on the reader's machine.
2. `catalog/index.yaml` maps an identity and release to a manifest. The manifest's
   SHA-256 prevents unnoticed substitution.
3. `catalog/*.yaml` describes one release. Normal component manifests are leaves:
   they cannot recursively `use` another component.
4. A numbered case's `run.yaml` selects the component and sets only values specific
   to that instance, such as pose, scale, initial joint state, mount, or parameters.

A Scenario component is the deliberate exception to the leaf rule: its
`defaults.scene` may select leaf entity components because Scenario is the composition
boundary. A Plugin is a separately installed code component and follows the Plugin
runtime contract rather than the asset-authoring path taught here.

## `enabled: false` versus removing an entity

All scene entity kinds default to `enabled: true`. A disabled entity remains resolved,
validated, and recorded in the Scenario, ExecutionPlan, and Lock, but it is omitted
from the Runtime physical projection. It is not spawned and has no live control,
observation, sensor, or planning-geometry presence. This is useful for optional
members of a reusable Scenario, but it is not a dynamic visibility switch and does
not avoid compile-time Manifest/resource resolution. Remove the declaration entirely
if the component should not be resolved at all. See
[case 01](01_loading_pipeline/README.md#what-enabled-means) for the full boundary.

## Manifest anatomy

| Field | Responsibility |
| --- | --- |
| `schema` | `fastsim-component/1` for non-Plugin components |
| `id` | Stable, unversioned URI whose scheme agrees with `kind` |
| `version` | Exact release version stored in the Registry index |
| `capabilities` / `requires` | Only mapped FastSim features supplied or required; never free-form labels |
| `defaults` | Instance fields such as pose, scale, initial state, or `params` |
| `semantics` | Stable names and meaning, such as joints, groups, frames, or sensor channels |
| `config_schema` | Optional type and range validation for the instance's `params` mapping |
| `variants` | Exact backend entries and an optional backend-neutral `*` fallback |

A variant may add capabilities, requirements, defaults, semantics, and named
resources. Each resource declares `uri`, `format`, `role`, optional `sha256`, and
optional dependencies on sibling resources. FastSim resolves the entire dependency
graph before any runtime is started.

## Where a Registry can come from

- `registries[].path` loads a checked-in local index, as these demos do.
- `registries[].uri` plus `sha256` loads a digest-pinned remote index through the
  project cache and offline policy.
- `installed_packages: true` also discovers indexes exported by installed Python
  distributions through the `fastsim.components` entry-point group.

Indexes are loaded in declared order, conflicts fail explicitly, and a reader's
installed packages are disabled in this course so the same files always resolve to
the same catalog.

## Validate before starting a simulator

From any numbered case directory:

```bash
fastsim config validate run.yaml --json
fastsim config expand run.yaml
python main.py
```

These commands verify project discovery, Registry resolution, manifest integrity,
backend variant selection, trusted resource access, defaults, parameters, and the
final immutable plan without paying simulator startup cost.

They are the default configuration-only path. Case 07 separately documents
`fastsim run run.yaml --duration 5` for a real visible Isaac Particle Fluid run.

## Run locks in one paragraph

`fastsim config lock run.yaml --output run.lock.yaml` records the exact compiled Plan,
component releases, backend Variants, resolved resource locations, and content
digests. `fastsim config verify-lock run.lock.yaml` detects changed Lock content,
missing resources, and changed resource bytes. `fastsim run run.yaml --lock
run.lock.yaml` additionally requires the current Run to compile to that exact Plan
before starting. A Lock is generated acceptance evidence; it does not replace the
human-written Run or environment records for the simulator, Provider, driver, and
external services. [Case 01](01_loading_pipeline/README.md#what-runlockyaml-is)
explains the lifecycle, and [case 12](12_resource_bundle_and_integrity/README.md)
demonstrates multi-resource integrity.

Next: [01 — Follow the loading pipeline](01_loading_pipeline/README.md).
