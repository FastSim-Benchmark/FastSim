# Explicit expected-motion object scope

`plugins.<instance>.access.planning.expected_motion_entities` grants permission to include specific scene objects in a planning capture's expected-motion set. It grants no control target or control group. Existing robot/articulation bindings retain their prior behavior.

Use canonical enabled scene object IDs, for example:

```yaml
access:
  services: [control, control.targets, planning.capture]
  control:
    g2: [right_arm]
  observe: []
  planning:
    expected_motion_entities: [objects.banana]
```

The existing access mapping remains an explicit restriction: copy the task's required services, control groups and observation channels rather than assuming omitted fields mean `all`. The example is illustrative, not a complete Mission access declaration.

The scope defaults to empty, including when access is omitted or `all`. Wildcards, aliases, duplicate IDs, missing/disabled entities, and entities outside public scene kind `object` are rejected. Scene kind is the public classification, not a claim about a particular physics solver or collision shape. Robot, articulation, deformable, fluid and environment categories cannot be added through this object scope.

Nonempty scope requires `planning.capture` and its existing control prerequisites. If deployment access ceilings are configured, the matching exact plugin ceiling must explicitly contain `planning.expected_motion_entities`; omission denies every additional object. A Run can request only a subset of that ceiling.

The immutable compiled access and plan digest bind the scope. Capture authorization also includes the nonempty scope, and capture/revalidation verify its objects remain enabled in the actual scene catalog. Run/generation, lease ownership/revocation, scene change checks, motion contracts and sealed submission validation remain unchanged. Permission for an expected object to move does not guarantee collision freedom, attachment validity or successful planning. A logically attached object is not implicitly authorized merely because a plugin sees it in a capture.

No Mission-private task fields are inspected to infer authorization. A Run author must explicitly enumerate the objects their task can carry. This feature requires FastSim 0.1.0a54; no Core, Mission, cuRobo or Isaac adapter update is required.
