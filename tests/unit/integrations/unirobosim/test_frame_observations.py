from dataclasses import replace
from types import SimpleNamespace as NS

import numpy as np
import pytest
from tests.unit.integrations.unirobosim.test_planning_frame_projection import _seal, _with_planning_frames
from unirobosim import api

from fastsim.config.plugin_contract import _scene_observation_channel_descriptors
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.projection import (
    ProjectedFrameObservation,
    observation_providers,
    project_execution_plan,
)
from fastsim.plan import freeze
from fastsim.runtime import RuntimeInvariantError

ENTRIES = {"tcp": {"kind": "ee", "owner_link": "wrist", "source": {"kind": "native_named", "name": "tcp"}}}
PREFIX = "robots.franka.frames.tcp"


def test_native_ee_channels_compile_and_project_only_when_demanded(plan_factory):
    plan = _with_planning_frames(plan_factory(backend="isaaclab"), ENTRIES)
    catalog = _scene_observation_channel_descriptors(
        {"robots": {"franka": {"semantics": {"planning_frames": {"entries": ENTRIES}}}}}, default_robot=None
    )
    channels = sorted(catalog)
    assert channels == [f"{PREFIX}.position", f"{PREFIX}.quaternion_xyzw"]
    assert project_execution_plan(plan).frame_observations == ()
    plan = _seal(
        replace(
            plan,
            plugins=freeze(
                {
                    "observer": {
                        "access": {"observe": channels},
                        "requirements": {"observation_demand": channels},
                        "role": "extension",
                    }
                }
            ),
        )
    )
    projection = project_execution_plan(plan)
    providers = observation_providers(projection)
    assert len(providers) == 2
    assert {p.descriptor.shape for p in providers} == {(3,), (4,)}
    assert all(p.descriptor.frame == "world" for p in providers)
    assert projection.planning_reads_demanded
    assert not projection.planning_services_demanded


def _adapter():
    adapter = object.__new__(_UniRoboSimAdapter)
    adapter._generation = 1
    adapter._frame_observation_generation = None
    adapter._frame_observation_offsets = {}
    adapter._frame_observation_cache = {}
    path = api.EntityPath("/robots/franka")
    adapter._live = {"robots.franka": NS(projected=NS(path=path))}
    adapter._projection = NS(
        backend=NS(alias="fake"),
        frame_observations=(ProjectedFrameObservation("robots.franka", "tcp", "wrist", "tcp"),),
    )
    counts = {"planning": 0, "selected": 0}
    tick = [api.Tick(0, 0.0)]

    def capture():
        counts["planning"] += 1
        return NS(
            catalog=NS(
                entities=[NS(entity_id="r", path=path.value)],
                links=[NS(entity_id="r", link_id="l", authored_name="wrist")],
                frames=[NS(owner_entity_id="r", owner_link_id="l", name="tcp", frame_id="f")],
            ),
            state=NS(
                links=[NS(link_id="l", pose=NS(position_m=(1, 2, 3), orientation_xyzw=(0, 0, 0, 1)))],
                frames=[
                    NS(frame_id="f", world_pose=NS(position_m=(1, 2, 3.15), orientation_xyzw=(0.5, -0.5, -0.5, 0.5)))
                ],
            ),
        )

    def selected(targets, env):
        counts["selected"] += 1
        return tuple(
            api.KinematicState(
                t.target_id,
                t.entity_path,
                t.link_name,
                tick[0],
                api.Pose((4, 5, 6), (0, np.sqrt(0.5), 0, np.sqrt(0.5))),
                (0, 0, 0),
                (0, 0, 0),
            )
            for t in targets
        )

    adapter._planning_capture = capture
    adapter._required_world = lambda: NS(read_selected_kinematics=selected)
    adapter._native_tick = lambda label: tick[0]
    return adapter, counts, tick


def test_fixed_tcp_offset_rotates_with_owner_and_reads_once_per_sample():
    adapter, counts, tick = _adapter()
    xyz = adapter._read_frame_observation(f"{PREFIX}.position")
    np.testing.assert_allclose(xyz, [4.15, 5, 6])
    quat = adapter._read_frame_observation(f"{PREFIX}.quaternion_xyzw")
    assert np.linalg.norm(quat) == pytest.approx(1)
    xyz[:] = 0
    np.testing.assert_allclose(adapter._read_frame_observation(f"{PREFIX}.position"), [4.15, 5, 6])
    assert counts == {"planning": 1, "selected": 1}
    adapter._frame_observation_cache.clear()
    tick[0] = api.Tick(2, 2 / 60)
    adapter._read_frame_observation(f"{PREFIX}.position")
    assert counts == {"planning": 1, "selected": 2}
    adapter._generation = 2
    adapter._read_frame_observation(f"{PREFIX}.position")
    assert counts == {"planning": 2, "selected": 3}


def test_stale_selected_state_fails_closed():
    adapter, _, _ = _adapter()
    adapter._native_tick = lambda label: api.Tick(7, 7 / 60)
    with pytest.raises(RuntimeInvariantError, match="stale"):
        adapter._read_frame_observation(f"{PREFIX}.position")


def test_offset_capture_handles_rotated_owner_and_distinct_native_name():
    adapter, counts, _ = _adapter()
    adapter._projection.frame_observations = (
        ProjectedFrameObservation("robots.franka", "tcp", "wrist", "authored_native_tcp"),
    )
    original = adapter._planning_capture

    def capture():
        value = original()
        rotation = (0, np.sqrt(0.5), 0, np.sqrt(0.5))
        value.state.links[0].pose = NS(position_m=(1, 2, 3), orientation_xyzw=rotation)
        # Native frame's authored name differs, catalog resolves the declared alias.
        value.state.frames[0].world_pose = NS(position_m=(1.15, 2, 3), orientation_xyzw=rotation)
        return value

    adapter._planning_capture = capture
    np.testing.assert_allclose(adapter._read_frame_observation(f"{PREFIX}.position"), [4.15, 5, 6])
    np.testing.assert_allclose(
        adapter._read_frame_observation(f"{PREFIX}.quaternion_xyzw"), [0, np.sqrt(0.5), 0, np.sqrt(0.5)]
    )
    adapter._invalidate_planning_static_view()
    assert not adapter._frame_observation_offsets
    assert not adapter._frame_observation_cache
    adapter._read_frame_observation(f"{PREFIX}.position")
    assert counts == {"planning": 2, "selected": 2}


def test_tick_invalidation_retains_offsets_but_discards_values():
    adapter, counts, _ = _adapter()
    adapter._read_frame_observation(f"{PREFIX}.position")
    adapter._state_cache = {}
    adapter._camera_rgb_cache = {}
    adapter._camera_pose_cache = {}
    adapter._encoded_media_cache = {}
    adapter._invalidate_caches()
    assert adapter._frame_observation_offsets
    assert not adapter._frame_observation_cache
    adapter._read_frame_observation(f"{PREFIX}.position")
    assert counts == {"planning": 1, "selected": 2}


def test_link_reference_and_ee_relative_channels_project_dependencies(plan_factory):
    entries = {
        **ENTRIES,
        'base': {'kind': 'reference', 'owner_link': 'base', 'source': {'kind': 'link', 'name': 'base'}},
        'fixed_tip': {'kind': 'tool', 'owner_link': 'wrist', 'source': {'kind': 'native_named', 'name': 'fixed_tip'}},
    }
    catalog = _scene_observation_channel_descriptors(
        {'robots': {'franka': {'semantics': {'planning_frames': {'entries': entries}}}}}, default_robot=None)
    relative = f'{PREFIX}.relative_to.base'
    assert len(catalog) == 8  # Three world poses and one EE/reference pose, not all frame pairs.
    assert catalog[f'{relative}.position']['frame'] == 'robots.franka.frames.base'
    assert catalog['robots.franka.frames.fixed_tip.position']['shape'] == [3]
    channels = [f'{relative}.position', f'{relative}.quaternion_xyzw']
    plan = _with_planning_frames(plan_factory(backend='isaaclab'), entries)
    plan = _seal(replace(plan, plugins=freeze({'observer': {
        'access': {'observe': channels}, 'requirements': {'observation_demand': channels}, 'role': 'extension'}})))
    projection = project_execution_plan(plan)
    assert {f.name for f in projection.frame_observations if f.reference_name is None} == {'base', 'tcp'}
    providers = observation_providers(projection)
    assert len(providers) == 2
    assert all(p.descriptor.frame == 'robots.franka.frames.base' for p in providers)


def test_relative_pose_uses_full_rotated_root_transform_and_shared_batch():
    adapter, counts, _ = _adapter()
    frames = (
        ProjectedFrameObservation('robots.franka', 'tcp', 'wrist', 'tcp'),
        ProjectedFrameObservation('robots.franka', 'base', 'base', 'base', source_kind='link'),
        ProjectedFrameObservation('robots.franka', 'fixed_tip', 'wrist', 'fixed_tip'),
        ProjectedFrameObservation('robots.franka', 'tcp', 'wrist', 'tcp', 'base'),
    )
    adapter._projection.frame_observations = frames
    original = adapter._planning_capture

    def capture():
        value = original()
        value.catalog.links.append(NS(entity_id='r', link_id='b', authored_name='base'))
        value.catalog.frames.extend([
            NS(owner_entity_id='r', owner_link_id='b', name='base', frame_id='fb'),
            NS(owner_entity_id='r', owner_link_id='l', name='fixed_tip', frame_id='ft')])
        value.state.links.append(NS(link_id='b', pose=NS(position_m=(0, 0, 0), orientation_xyzw=(0, 0, 0, 1))))
        value.state.frames.extend([
            NS(frame_id='fb', world_pose=NS(position_m=(0, 0, 0), orientation_xyzw=(0, 0, 0, 1))),
            NS(frame_id='ft', world_pose=NS(position_m=(1, 2, 3.2), orientation_xyzw=(0, 0, 0, 1)))])
        return value

    adapter._planning_capture = capture
    relative = f'{PREFIX}.relative_to.base'
    # Fake backend gives both body frames same position/orientation. TCP is 0.15m along local z.
    np.testing.assert_allclose(adapter._read_frame_observation(f'{relative}.position'), [0, 0, .15], atol=1e-12)
    np.testing.assert_allclose(adapter._read_frame_observation(f'{relative}.quaternion_xyzw'), [.5, -.5, -.5, .5], atol=1e-12)
    np.testing.assert_allclose(adapter._read_frame_observation('robots.franka.frames.fixed_tip.position'), [4.2, 5, 6], atol=1e-12)
    assert counts == {'planning': 1, 'selected': 1}
