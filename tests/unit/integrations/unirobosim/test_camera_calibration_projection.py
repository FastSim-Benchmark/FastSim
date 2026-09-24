from types import SimpleNamespace

import numpy as np
import pytest
from tests.unit.integrations.unirobosim.test_procedural_projection import (
    _camera_params,
    _replace_entity_data,
    _with_camera_observation_demand,
)

from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.projection import observation_providers, project_execution_plan
from fastsim.runtime import RuntimeInvariantError

K = [500.0, 0.0, 301.0, 0.0, 510.0, 227.0, 0.0, 0.0, 1.0]
D = [0.1, 0.2, 0.003, 0.004, 0.5, 0.6, 0.7, 0.8]


def plan_with(plan_factory, extra):
    plan = _with_camera_observation_demand(plan_factory(), ("sensors.scene_camera.camera.intrinsics",))
    params = _camera_params()
    params.pop("horizontal_fov_degrees")
    params["calibration"] = {"projection_model": "opencv_pinhole", "intrinsics": K, "distortion_coefficients": D}
    params.update(extra)
    return _replace_entity_data(plan, "sensors.scene_camera", params=params)


def test_full_optics_projected_to_native_and_recorded_exactly(plan_factory):
    projection = project_execution_plan(plan_with(plan_factory, {}))
    camera = projection.camera("sensors.scene_camera")
    native = next(e.camera for e in projection.world_spec.entities if e.path.value == "/sensors/scene_camera")
    assert native.calibration.intrinsics == tuple(K) and native.calibration.distortion_coefficients == tuple(
        float(x) for x in np.asarray(D, dtype=np.float32)
    )
    desc = next(
        p.descriptor for p in observation_providers(projection) if p.descriptor.key.value.endswith("camera.intrinsics")
    )
    assert tuple(desc.provenance["intrinsics"]) == tuple(K)
    assert desc.provenance["projection_model"] == "opencv_pinhole"
    assert desc.provenance["distortion_model"] == "rational8"
    assert tuple(desc.provenance["distortion_parameters"]) == tuple(float(x) for x in np.asarray(D, dtype=np.float32))
    actual = _UniRoboSimAdapter._read_camera_observation(
        None, SimpleNamespace(projected=camera), "sensors.scene_camera.camera.intrinsics"
    )
    np.testing.assert_array_equal(actual, np.asarray(K).reshape(3, 3))


@pytest.mark.parametrize(
    "extra",
    [
        {"calibration": None},
        {"calibration": {"projection_model": "pinhole", "intrinsics": K, "distortion_coefficients": D}},
        {"render_exclude_meshes": [{"entity": "robots.absent", "relative_prim_path": "visual/mesh"}]},
        {"render_exclude_meshes": [{"entity": "robots.robot", "relative_prim_path": "../mesh"}]},
    ],
)
def test_new_camera_fields_fail_closed(plan_factory, extra):
    with pytest.raises(RuntimeInvariantError):
        project_execution_plan(plan_with(plan_factory, extra))


def test_exact_render_exclusion_maps_semantic_entity_and_requires_capability(plan_factory):
    baseline = project_execution_plan(plan_with(plan_factory, {}))
    robot = baseline.articulations[0]
    projection = project_execution_plan(
        plan_with(
            plan_factory,
            {"render_exclude_meshes": [{"entity": robot.entity_id, "relative_prim_path": "wrist/visual/mesh"}]},
        )
    )
    camera = next(e.camera for e in projection.world_spec.entities if e.path.value == "/sensors/scene_camera")
    assert camera.render_exclusions[0].entity_path == robot.path
    assert camera.render_exclusions[0].relative_prim_path == "wrist/visual/mesh"
    caps = str(projection.world_spec.to_dict())
    assert "sensor.camera.calibrated@1" in caps and "sensor.camera.render-exclusions@1" in caps


def test_native_optics_pass_through_without_changing_explicit_intrinsics(plan_factory):
    calibration = {
        "projection_model": "opencv_pinhole",
        "intrinsics": K,
        "distortion_coefficients": D,
        "focal_length": 2.4,
        "focus_distance": 1.0,
        "horizontal_aperture": 4.0,
    }
    projection = project_execution_plan(plan_with(plan_factory, {"calibration": calibration}))
    value = projection.camera("sensors.scene_camera").calibration
    assert value.focal_length == 2.4 and value.horizontal_aperture == 4.0
    assert value.intrinsics == tuple(K)


def test_usd_float_effective_calibration_is_shared_by_native_and_recording(plan_factory):
    raw = [306.6911, 0.0, 328.7815, 0.0, 306.7383, 202.4219, 0.0, 0.0, 1.0]
    projection = project_execution_plan(
        plan_with(
            plan_factory,
            {"calibration": {"projection_model": "opencv_pinhole", "intrinsics": raw, "distortion_coefficients": D}},
        )
    )
    camera = projection.camera("sensors.scene_camera")
    expected = np.asarray(raw, dtype=np.float32).astype(np.float64).reshape(3, 3)
    payload = _UniRoboSimAdapter._read_camera_observation(
        None, SimpleNamespace(projected=camera), "sensors.scene_camera.camera.intrinsics"
    )
    np.testing.assert_array_equal(payload, expected)
    descriptor = observation_providers(projection)[0].descriptor
    assert tuple(descriptor.provenance["intrinsics"]) == tuple(expected.flat)
    assert descriptor.provenance["calibration_precision"] == "usd-float32"
    assert raw[0] == 306.6911  # The authored official values remain untouched.


def test_encoded_media_descriptor_accepts_calibrated_camera_flat_attributes(plan_factory):
    from dataclasses import replace

    from fastsim.integrations.unirobosim.projection import _compiled_media_demand
    from fastsim.plan import freeze

    plan = plan_with(plan_factory, {})
    camera = project_execution_plan(plan).camera("sensors.scene_camera")
    source = "sensors.scene_camera.camera.rgb"
    request = {
        "source_channel": source,
        "alias": "scene",
        "media_type": "image/jpeg",
        "encoding": "jpeg",
        "quality": 90,
        "color_space": "srgb",
        "chroma_subsampling": "4:4:4",
        "required": True,
    }
    plan = replace(
        plan,
        plugins=freeze(
            {
                "record": {
                    "access": {"services": ["media"], "observe": [source]},
                    "requirements": {"media_demand": [request]},
                }
            }
        ),
    )
    descriptors, _ = _compiled_media_demand(plan, alias="isaaclab", cameras=(camera,), observation_demand=(source,))
    assert len(descriptors) == 1
    descriptor = descriptors[0]  # Construction executes the real strict EncodedMediaDescriptor boundary.
    assert descriptor.attributes["projection_model"] == "opencv_pinhole"
    assert descriptor.attributes["distortion_model"] == "rational8"
    assert descriptor.attributes["calibration_precision"] == "usd-float32"
    assert all(type(value) in {str, int, float, bool} for value in descriptor.attributes.values())

    # Exercise the real recording manifest boundary, not merely flat attributes.
    from fastsim.application.recording_services import build_run_manifest

    calibration_descriptor = next(
        provider.descriptor
        for provider in observation_providers(project_execution_plan(plan_with(plan_factory, {})))
        if provider.descriptor.schema == "sensor.camera.intrinsics@1"
    )
    runtime = SimpleNamespace(
        observations=SimpleNamespace(descriptors=(calibration_descriptor,)),
        snapshot=SimpleNamespace(run_id="camera-manifest-regression"),
    )
    control = SimpleNamespace(target_resources=lambda: ())
    plan = replace(plan, plugins=freeze({}))
    manifest = build_run_manifest(plan, runtime, control, media_descriptors=descriptors)
    rgb = next(item for item in manifest.observations if item["key"] == source)
    assert dict(rgb["provenance"]) == dict(calibration_descriptor.provenance)
    assert tuple(rgb["provenance"]["intrinsics"]) == tuple(K)
    assert len(rgb["provenance"]["distortion_parameters"]) == 8
    assert all(type(value) in {str, int, float, bool} for value in descriptor.attributes.values())
    runtime.observations.descriptors = ()
    with pytest.raises(ValueError, match="matching camera intrinsics"):
        build_run_manifest(plan, runtime, control, media_descriptors=descriptors)
    runtime.observations.descriptors = (
        replace(calibration_descriptor, entity_id=type(calibration_descriptor.entity_id)("sensors.other")),
    )
    with pytest.raises(ValueError, match="matching camera intrinsics"):
        build_run_manifest(plan, runtime, control, media_descriptors=descriptors)
