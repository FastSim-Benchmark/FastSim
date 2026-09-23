from types import SimpleNamespace as NS

import numpy as np
import pytest
from tests.unit.integrations.unirobosim.test_procedural_projection import (
    _with_camera_mount,
    _with_camera_observation_demand,
)
from unirobosim import api

from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.projection import observation_providers, project_execution_plan
from fastsim.runtime import ArticulationRenderState, RecordedRenderStateEnvelope, RuntimeSnapshot, RuntimeState


class World:
    tick = api.Tick(0, 0.0)
    revision = 0
    reads = 0
    stale = False
    pose = api.Pose((1.0, 2.0, 3.0), (0.0, 0.0, 0.0, 1.0))

    def read_selected_kinematics(self, targets, environment_index=0):
        self.reads += 1
        tick = api.Tick(1, 0.01) if self.stale else self.tick
        return tuple(
            api.KinematicState(
                t.target_id, t.entity_path, t.link_name, tick, self.pose, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
            )
            for t in targets
        )

    def apply_render_state(self, frame):
        self.revision += 1
        self.pose = api.Pose((float(self.revision), 4.0, 5.0), (0.0, 0.0, 2**-0.5, 2**-0.5))
        return api.RenderStateResult(1, self.tick, self.revision, 1, 0, 0)


class Probe(_UniRoboSimAdapter):
    def _require_prepared(self, stage):
        pass

    def _record(self, event):
        pass

    def _camera_rgb_array(self, live):
        # A camera read exposes the same backend state revision as the parent query.
        return np.full((1, 1, 3), self._world.revision, dtype=np.uint8)


def probe():
    adapter = object.__new__(Probe)
    adapter._world = World()
    adapter._generation = 1
    adapter._local_tick = 0
    adapter._projection = NS(backend=NS(alias="isaaclab"))
    adapter._declared_capabilities = {"state.kinematics.selected@1", "render.state.apply@1"}
    adapter._camera_pose_cache = {}
    adapter._frame_observation_cache = {}
    adapter._camera_rgb_cache = {}
    adapter._encoded_media_cache = {}
    adapter._state_cache = {}
    adapter._state_cache_key = None
    adapter._render_state_revision = 0
    adapter._native_commands = 0
    path = api.EntityPath("/robot")
    handle = api.EntityHandle("p", "s", "w", 1, path, api.EntityKind.ARTICULATION, "t")
    adapter._live = {
        "robots.robot": NS(
            handle=handle, projected=NS(path=path, joint_names=("joint",), joint_position_units=("rad",))
        )
    }
    adapter._live_rigids = {}
    adapter._live_particle_fluids = {}
    camera = NS(
        projected=NS(
            entity_id="sensors.camera",
            parent_entity_id="robots.robot",
            parent_link_name="wrist",
            pose=api.Pose((0.5, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)),
            channels=tuple(
                NS(key=k) for k in ("camera.extrinsics.translation", "camera.extrinsics.quaternion_xyzw", "camera.rgb")
            ),
        )
    )
    adapter._live_cameras = {"sensors.camera": camera}
    return adapter, camera


def test_mounted_pose_updates_after_each_render_apply_without_native_tick():
    adapter, camera = probe()
    def read(key):
        return adapter._read_camera_observation(camera, "sensors.camera.camera." + key)
    np.testing.assert_allclose(read("extrinsics.translation"), [1.5, 2, 3])
    np.testing.assert_allclose(read("extrinsics.quaternion_xyzw"), [1, 0, 0, 0])
    assert adapter._world.reads == 1
    context = RuntimeSnapshot("target", RuntimeState.READY, 0, 0.0, 0.0, 1)
    art = ArticulationRenderState("robots.robot", ("joint",), (0.0,), (0.0,), ("rad",), ("rad/s",))
    for index in (1, 2):
        frame = RecordedRenderStateEnvelope(index, None, "source", 1, index, float(index), (art,), (), (), 100)
        outcome = adapter._apply_recorded_render_state(frame, context, 1)
        assert outcome.status.value == "applied"
        assert adapter._world.tick == api.Tick(0, 0.0)
        assert np.all(read("rgb") == index)
        np.testing.assert_allclose(read("extrinsics.translation"), [index, 4.5, 5])
        np.testing.assert_allclose(read("extrinsics.quaternion_xyzw"), [2**-0.5, 2**-0.5, 0, 0], atol=1e-12)
        assert adapter._world.reads == index + 1
    # Reset lifecycle uses the same cache invalidator and advances generation.
    adapter._generation = 2
    adapter._invalidate_caches()
    adapter._world.pose = api.Pose((8.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))
    np.testing.assert_allclose(read("extrinsics.translation"), [8.5, 0, 0])
    assert adapter._world.reads == 4


def test_mounted_pose_rejects_stale_parent_tick():
    adapter, camera = probe()
    adapter._world.stale = True
    with pytest.raises(Exception, match="invalid or stale"):
        adapter._mounted_camera_world_pose(camera)
    assert not adapter._camera_pose_cache


def test_mounted_projection_admits_dynamic_extrinsics_and_declares_local_calibration(plan_factory):
    keys = (
        "sensors.scene_camera.camera.extrinsics.translation",
        "sensors.scene_camera.camera.extrinsics.quaternion_xyzw",
        "sensors.scene_camera.camera.rgb",
    )
    plan = _with_camera_mount(
        _with_camera_observation_demand(plan_factory(), tuple(sorted(keys))),
        "robots.franka.links.wrist",
        links=("wrist",),
    )
    descriptors = [
        p.descriptor for p in observation_providers(project_execution_plan(plan)) if p.descriptor.key.value in keys
    ]
    assert len(descriptors) == 3
    assert len({d.provenance["calibration_digest"] for d in descriptors}) == 1
    assert all(
        d.provenance["pose_reference"] == "parent_link" and d.provenance["extrinsics_mode"] == "dynamic"
        for d in descriptors
    )
