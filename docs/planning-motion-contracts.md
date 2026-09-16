# Planning capture and motion contracts

A coherent capture authorizes submission from a consistent scene state. It does
not imply that the submitted trajectory came from a tree-model planner.

The public `PlanningMotionContract` is `Literal["tree-planned", "physical-joints"]`.
`PlanningCaptureLease.revalidate`, `PluginClient.control.joints`, `joints_many`,
and `physical_tracks` accept keyword `motion_contract`, defaulting to
`"tree-planned"`. Existing callers therefore retain the strict closure guard.

| Contract | Meaning | Closure behavior |
| --- | --- | --- |
| `tree-planned` | Path relies on a tree model with frozen closure coordinates | Every commanded closure-coupled position must exactly equal its original capture |
| `physical-joints` | Caller commands authorized physical joints without a tree-model planning claim | Closure coordinates may move under ordinary target, permission, and control checks |

The contract covers the whole submitted chunk, including multiple resources.
Callers must split operations with different motion contracts into separate
capture/control transactions. FastSim does not infer a contract from joint names,
revolute/prismatic types, robot models, action names, path contents, method names,
or geometry availability. `static` and `collision-aware` describe capture content;
neither contract alone certifies collision checking or a collision-free path.

## Consumer migration

For direct physical targets that were not produced by a tree-model solver:

```python
source = await client.capture(actor, group, geometry=False, timeout=timeout)
result = await client.control.joints(
    (source.view.single.positions, target_positions),
    source=source,
    dt=dt,
    motion_contract="physical-joints",
    timeout=timeout,
)
```

For an actual tree-model solver result, use `motion_contract="tree-planned"`
explicitly or retain the default. The same keyword applies to `joints_many` and
`physical_tracks`; changing only the method name does not select a contract.
For direct service callers, select it when calling
`await capture_lease.revalidate(motion_contract="physical-joints", ...)`, then
submit its exact `submission` handle with matching revalidation provenance.

The first revalidation attempt seals the capture lease's contract before any
credential is issued, including when the attempt later fails or times out. A
later revalidation cannot change it. Capture again when selecting a different
contract. After a physical move, acquire a fresh capture and rebuild the solver's
frozen closure state before the next tree-model plan.

Core stores the selected contract in its one-shot authority record; a caller
cannot change it through copied or mutated public handles, public revalidation
results, or provenance. Run/session/generation/plan identity, original expiry,
revocation, and one-shot consumption remain enforced. The ordinary execution
path does not acquire permission to drive unadvertised or passive coordinates.
For `physical-joints`, Core also checks explicit `joint.position@1` and
`joint.trajectory_point@1` tracks against advertised axes/units/controllers and
captured physical joint limits, including direct service submissions. Only the
complete first frame exactly equal to the captured positions may exceed a limit
by the existing physics settling allowance: 0.00001 rad or 0.00001 m. Later or partly
authored frames remain strictly bounded. Other command spaces retain their
existing control validation; this extension adds no position-limit guarantee for
semantic or non-position commands. No passive drives are synthesized.

The shared Easy transaction retains revalidation, admission, waiting, final-state
checks, cancellation reconciliation, and resource cleanup.

The selected contract appears in `PlanningRevalidation.motion_contract`,
`PlanningSubmissionHandle.motion_contract`, and revalidation provenance. For
admitted control it is recorded independently from caller metadata in the
`CHUNK_ACCEPTED` event details and terminal
`result.raw.terminal.diagnostics["motion_contract"]`. A pre-admission rejection
may have no authority-verified contract result; its original rejection diagnostic
remains available. These labels never mean collision verification passed.

## Compatibility and delivery

This is an additive in-process service extension. Existing omitted/default calls
retain the old `revalidate` keyword shape so older strict service implementations
and stubs can still handle them. Explicit `physical-joints` requires this updated
Core and Easy implementation; an older implementation rejects the unsupported
keyword and the client cleans up, with no fallback to a weaker/raw transaction.
Do not infer support from the existing `planning.capture@1` service ID alone.

The explicit contract is available starting in FastSim **0.1.0a42**. Consumers
using `motion_contract` must require `fastsim>=0.1.0a42` and run against an updated
Core. This release preserves the frozen ExecutionPlan schema and existing
UniRoboSim/backend dependencies. Mission integration belongs to its developer.
Synthetic Core acceptance does not verify native physics, gripping quality, or
the complete 1e scenario.
