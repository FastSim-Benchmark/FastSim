# Fresh scene pose reads

Available in FastSim 0.1.0a43.

`ScenePoseQueryService` is an optional extension of a scoped `scene.query` grant.
Its `pose_state(query=None)` returns a `ScenePoseSnapshot` with the actual entity
asset-root poses and physical-link poses at one committed authority tick. Entity
and link values retain their world-frame twists. Joint coordinates, attachments,
geometry transforms and full-planning publication sequences are intentionally not
part of this value; use `state()` or captured planning for those facts.

A pose read includes every entity and link selected by the existing query and
capability scope, including passive links and independently moving objects in a
composite scene. It uses the same parent/closed-loop selection closure as `state()`.
The catalog revision and content digest identify the selected topology. Unknown
identities, revoked grants, reset generations and incomplete coverage fail
explicitly. A changed catalog must be admitted by the normal planning path first.

Every call executes through simulation authority. It never assumes that equal
ticks imply equal poses: scene writes at a paused tick are observable. Reading
poses does not advance physics, update planning history or satisfy a planning
capture/revalidation requirement. This extension does not depend on Record.

The UniRoboSim integration requires the optional public
`PlanningScenePoseWorld.planning_scene_pose_state()` extension. It rejects an
unsupported backend instead of substituting old observations or reconstructing
physical-link poses from joint targets. The Isaac Lab provider shares its actual
body-read implementation with full planning while omitting joint/frame/geometry
construction on this path.

Explicit scoped entity/link queries authorize against immutable admitted topology,
without refreshing dynamic full-planning state. Core checks native provider/world/
environment/catalog identity, complete coverage and inner/envelope clocks before
mapping; it rechecks revocation and generation after the authority read. This is
fresh sample evidence, not a motion-free interval certificate: consumers must not
infer continuous rest from repeated sparse poses alone.
