# Planning capture tolerances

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
