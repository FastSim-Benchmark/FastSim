# Embedded base-joint capabilities

Status: accepted  
Scope: component manifest, control target discovery, plugin capture and physical-track admission

## Decision

A robot whose planar base is represented by three physical articulation joints must
declare that fact in the component manifest. FastSim does not infer the declaration
from joint names and does not trust a capability provider created by a plugin.

```yaml
semantics:
  joints: [base_x, base_y, base_yaw, arm_joint]
  joint_units:
    base_x: m
    base_y: m
    base_yaw: rad
    arm_joint: rad
  groups:
    base: [base_x, base_y, base_yaw]
    arm: [arm_joint]
  embedded_base_joints:
    declaration_id: mobile-base-physical-v1
    group: base
    supported_models: [holonomic]
```

The declaration has an exact locked shape. `group` must contain exactly three
distinct physical joints in x/y/yaw order. Their units must be exactly
`(m, m, rad)`. `supported_models` is a sorted, unique, non-empty subset of
`ackermann`, `differential_drive` and `holonomic`.

## Runtime chain

The UniRoboSim projection copies the declaration into a typed
`EmbeddedBaseJointCapability`. Control target discovery binds it to the exact
resource, ordered axes, units and controller. A planning capture then freezes the
public descriptor into its target-catalog digest and exposes a read-only
`capture.projection_capabilities` provider.

`VirtualJointProjection` may use that provider to convert planning-only SE(2) axes
into physical joint tracks. `PluginControlClient.physical_tracks()` independently
checks the submitted track against the descriptor frozen in the same capture. This
second gate is intentional: a structurally compatible provider authored by a plugin
cannot authorize a physical command.

Ordinary hand-authored physical joint tracks remain legal when they match the target
descriptor. A track claiming embedded projection semantics must additionally match
the manifest declaration ID, model, controller, axes and units. A non-embedded
`base.path_point@1` track is rejected unless the backend advertises that command
space explicitly.

## Scheduling

`physical_tracks()` is intended for sequential rule-based plans. Concurrent calls
use a FIFO admission gate, and the generated chunks deny overlap preemption. They can
therefore be admitted before physics advances and execute without interleaving.
`joints()` and `joints_many()` keep their preemptive behavior for model/teleoperation
servo loops.
