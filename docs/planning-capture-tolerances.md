# Planning capture tolerances

[简体中文](planning-capture-tolerances.zh-CN.md)

## Object orientation

An object component can opt in to an orientation-only policy. Declare
`planning_capture_tolerances` in its `config_schema` and set its default or the
individual run instance:

```yaml
scenario:
  scene:
    objects:
      task_plate:
        use: object://example/plate
        params:
          planning_capture_tolerances:
            angular_rad: 0.008726646259971648
```

The approximately 0.5-degree bound applies only to this object's entity pose,
owned links, frames and collision geometry. Object policies reject `linear_m`,
`joints` and unknown fields: all world translations retain the existing 1 mm
bound. Unconfigured objects and robot roots retain their existing checks.
Omitting the policy preserves previous behavior and serialization; an explicit
empty object policy canonicalizes to `angular_rad: 0.001`. Zero means exact
orientation comparison. Invalid/nonfinite values fail compilation and locked
plan validation. Recompile and restart to adopt a change. Collision checking,
joint limits, control arrival, physics, attachment identity, TTL, catalog and
generation checks do not change. This freshness deadband does not certify
collision clearance or a successful physical grasp.

`PlanningCaptureView.object_angular_tolerances` exposes only explicit object
policies as an immutable, canonical tuple of `(entity_id, angular_rad)` pairs.
Entries must name enabled objects in that captured catalog; robot policies are
not projected into this field. Omitted policies produce an empty tuple. The
values belong to the same run, plan digest and capture authority as the view,
and remain unchanged through revalidation. Consumers must reject policy drift.

Mission uses this same explicit object angle for logical payload handoff, with
no second Mission setting. Undeclared objects keep the 0.001-rad handoff limit;
all handoff translations retain their 1-mm Euclidean limit. Zero requests exact
relative orientation, accepting equivalent quaternion signs. Other capture,
selection, epoch, collision, control and ownership checks remain active. Using
this integration requires a matching FastSim/Mission build exposing this field;
Mission rejects unsupported capture APIs instead of silently ignoring policy.

## Robot joints

A robot component can opt in to `params.planning_capture_tolerances`. These values control when an immutable planning capture becomes `CAPTURE_STALE`; they do not change physics, contact margins or control gains.

Declare the parameter in the robot component:

```yaml
config_schema:
  type: object
  properties:
    planning_capture_tolerances:
      type: object
      additionalProperties: false
      properties:
        angular_rad: {type: number, minimum: 0}
        linear_m: {type: number, minimum: 0}
        joints:
          type: object
          additionalProperties:
            type: object
            additionalProperties: false
            properties:
              angular_rad: {type: number, minimum: 0}
              linear_m: {type: number, minimum: 0}
defaults:
  params:
    planning_capture_tolerances:
      angular_rad: 0.005236
      linear_m: 0.001
```

The component also declares its authored physical joints in `semantics.joints` and their SI position units in `semantics.joint_units` (`rad` or `m`). Merge this declaration into the component's existing schema and defaults.

A run can override the robot default or individual joints:

```yaml
scenario:
  scene:
    robots:
      g2:
        use: robot://demo/g2-omnipicker3@1.0.1
        params:
          planning_capture_tolerances:
            angular_rad: 0.005236
            linear_m: 0.001
            joints:
              op3_e_joint12:
                angular_rad: 0.004
```

The G2 example refers to the separately managed local asset library, not an asset shipped in the FastSim wheel. Use an authored joint name from your robot component. Each joint override requires exactly one unit field matching that joint. Values must be finite, nonnegative numbers; zero requests exact comparison. Unknown names, incorrect units and undeclared parameters fail validation.

Precedence is joint override, then robot default. Within an enabled profile omitted angular/linear fields default to 0.001 rad/m. Omitting the entire profile retains previous behavior and plan serialization. Compilation resolves defaults and stores the canonical policy in the immutable plan and lock. Recompile existing runs and restart applications to adopt a new component/profile; old locks retain their original policy.

Angular comparisons for owned descendant links, frames and collision geometry use the maximum rotational-joint bound along the ancestral chain, never the sum. Joint coordinates are also checked independently. Robot-root orientation and all pose translations retain their original 0.001 rad/m bounds. `linear_m` controls prismatic joint coordinates, not world-pose translation. Unrelated objects, attachments and unknown ownership retain their existing checks. Catalog/generation identity, TTL and other staleness causes remain active. Successful revalidation never advances the original capture reference.

The G2 profile of 0.005236 rad is approximately 0.3 degrees. Synthetic regressions using the supplied 0.146 and 0.181 degree jitter pass the angular checks while the old 0.001 rad default rejects them. Exceeding the configured angular bound or the unchanged translation bound still rejects a changed capture. This does not establish that every stationary G2 capture passes: longer link lever arms can still produce more than 1 mm of translation, and independent staleness checks may still reject it. No new physical G2 jitter measurement is implied.

This is a configurable deadband for planning freshness. A motion inside the configured bound is treated as equivalent for this check. Catalog ownership is cached once per immutable catalog identity rather than recomputed each physics frame.
