# Frozen Run clock metadata

Core 0.1.0a44 adds `physics_hz: float | None` and `rate_policy: Literal["exact", "accumulate"] | None` to the immutable `RunInfoSnapshot`. Both the capability-scoped plugin service and `await app.run_info()` copy these fields directly from `ExecutionPlan.runtime`. They expose no mutable runtime object, full Plan or private plugin configuration. Existing run.info grant revocation still applies.

```python
info = context.services.require("run.info").get()
physics_hz = info.physics_hz
rate_policy = info.rate_policy
if physics_hz is None or rate_policy is None:
    raise RuntimeError("The producer requires Core clock metadata")
```

Use the plugin context variable supplied by your own entry point. `snapshot` is an equivalent read-only property. Plugin manifests continue requesting `run.info`, service identity `fastsim.run.info@1`; no Plan schema or scheduling behavior changes. Physical frequency is measured in simulation ticks per simulated second. It is not control frequency, a target's `max_command_rate_hz`, wall-clock throughput or sensor cadence.

Under `exact`, submitted authored times must be on the physical tick grid. Producers that stretch a motion to satisfy velocity limits must align times upward while preserving authored-duration and velocity lower bounds, strictly increasing ticks, and their timeout budget. For example, at 60 Hz, 1.6004020387862334 seconds needs 97 ticks (97/60 seconds). Align again after any revalidation that changes the start state or duration. Under `accumulate`, Core already maps authored times upward; read and respect that declared policy. This metadata does not promise automatic Easy-client retiming or change control admission checks.

Compatibility: old four-argument `RunInfoSnapshot` construction remains valid and defaults the added fields to `None`; incomplete manually authored Plan objects also preserve missing values as `None`. A valid compiler-produced Plan contains both fields. Old Core versions do not have the attributes; consumers needing them must declare Core >=0.1.0a44 or feature-detect with `getattr(..., None)` and report unavailable metadata. Never substitute guessed rates or policy. New readers must tolerate additive dataclass serialization fields. Invalid supplied frequencies (including bool, nonfinite or nonpositive values) and unknown policies fail validation.

Mission remains separately owned. Its two physical submission paths must share timing quantization, updated timeout checks and diagnostics using these public values. Publishing this Core API does not itself fix Mission's timing or certify full-task execution.
