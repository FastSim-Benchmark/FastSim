# Coherent recorded geometry

Available in FastSim 0.1.0a43.

The optional `render.state.capture@1` subscription arguments `geometry_ids` and
`geometry_rate_hz` select actual dynamic geometry in the same authority commit as
the render state. Supply both together; IDs must be a sorted, unique tuple and the
geometry rate must not exceed the subscription's `rate_hz`. Existing subscriptions
without these arguments keep their previous behavior and incur no geometry reads.

`RecordedRenderStateEnvelope.geometry_states` is `None` when geometry is not due,
otherwise a tuple of immutable `GeometryRenderState` values. The enclosing frame's
generation, simulation tick and time apply to every geometry value. Multiple
subscribers share a union of due selections; consumers retain only their own IDs.
The first source callback of each generation includes the requested geometry;
subsequent deadlines stay on the physics clock grid. Missing due data fails the
required capture instead of querying a later world state.

The UniRoboSim adapter uses its admitted immutable geometry catalog for ownership
and local poses. It reuses rigid poses from the current render frame and reads each
distinct articulation body through the existing `state.kinematics.selected@1`
extension. Geometry composition uses these measured body poses, including passive
links; joint positions or ideal forward kinematics are not substitutes. The
capture checks target identity and the native tick, and does not advance physics.

This path requires geometries attached to physical links represented
by the active render scope and the selected-kinematics capability for articulated
bodies. Unsupported ownership or capabilities fail explicitly. Static geometry
continues to come from the recording's initial immutable geometry assets.

The authority freezes the subscriber set, geometry deadlines and capture epoch
before its first native state read. Publication validates exactly that selection:
new subscribers start with a subsequent frame, and closing a subscriber only
suppresses its delivery. A reset, terminal cut or hub close invalidates pending
captures; stale selections cannot publish in another generation. Queue overflow
still fails required capture and does not advance the committed sampling clock.
Catalog layout changes invalidate cached geometry bindings; same-tick body writes
are always reread. Capture does not refresh a full planning publication.

Consumers using shared geometry must require FastSim >=0.1.0a43. Synthetic contract tests do not establish a complete FSR or
native physics performance result.
