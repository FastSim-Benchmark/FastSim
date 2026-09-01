from __future__ import annotations

import pytest

from fastsim.api.visualization import (
    VISUALIZATION_SERVICE_ID,
    VisualizationLifetime,
    VisualizationMeshStyle,
    VisualizationPrimitiveKind,
    VisualizationService,
    boxes,
    labels,
    lines,
    mesh_instances,
    mesh_resource,
    points,
    poses,
    trajectory,
)


def test_convenience_builders_cover_every_spatial_primitive() -> None:
    values = (
        points("contacts", ((0.0, 0.0, 0.0),), frame_id="robot.tool", size=4.0),
        lines("normals", (((0.0, 0.0, 0.0), (0.0, 0.0, 1.0)),)),
        poses("grasps", (((0.1, 0.2, 0.3), (0.0, 0.0, 0.0, 1.0)),)),
        labels("names", ((0.1, 0.2, 0.3),), ("candidate 1",)),
        boxes("collision", (((0.0, 0.0, 0.5), (1.0, 0.5, 0.2), (0.0, 0.0, 0.0, 1.0)),)),
        trajectory(
            "plan",
            ((0.0, 0.0, 0.0), (0.1, 0.2, 0.3), (0.2, 0.4, 0.6)),
            sample_times_s=(0.0, 0.5, 1.0),
            lifetime=VisualizationLifetime.steps(10),
        ),
        mesh_instances(
            "world",
            "mesh.world",
            (((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), (1.0, 2.0, 3.0)),),
            style=VisualizationMeshStyle.SOLID_WITH_EDGES,
        ),
    )
    assert tuple(item.kind for item in values) == tuple(VisualizationPrimitiveKind)
    assert values[0].metadata["fastsim.frame_id"] == "robot.tool"
    assert values[-2].sample_times_s is not None


def test_mesh_resource_and_instance_publish_use_the_additive_cold_path() -> None:
    resource = mesh_resource(
        "mesh.triangle",
        ((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)),
        ((0, 1, 2),),
    )
    primitive = mesh_instances(
        "triangle",
        resource.resource_id,
        (((1.0, 2.0, 3.0), (0.0, 0.0, 0.0, 1.0), (0.5, 0.75, 1.25)),),
    )
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def publish(*args, **kwargs):
        calls.append((args, kwargs))
        return "published"

    service = VisualizationService(publish, lambda *args: None)
    assert service.publish((primitive,), mesh_resources=(resource,)) == "published"
    assert calls[0][1]["mesh_resources"] == (resource,)


def test_service_batches_and_validates_without_backend_types() -> None:
    calls: list[tuple[object, ...]] = []

    def publish(*args):
        calls.append(args)
        return "published"

    def clear(*args):
        calls.append(args)
        return "cleared"

    service = VisualizationService(publish, clear)
    primitive = points("one", ((0.0, 0.0, 0.0),))
    assert service.service_id == VISUALIZATION_SERVICE_ID
    assert service.publish((primitive,), event_id="pick.plan") == "published"
    assert service.clear(layer="debug", group="points") == "cleared"
    assert len(calls) == 2
    with pytest.raises(ValueError, match="duplicate"):
        service.publish((primitive, primitive))
    with pytest.raises(TypeError, match="non-empty"):
        service.publish(())
    with pytest.raises(Exception, match="metrics are unavailable"):
        service.metric("fps", 60.0, unit="Hz")


@pytest.mark.parametrize(
    ("factory", "args"),
    (
        (points, ("bad", ())),
        (lines, ("bad", ())),
        (poses, ("bad", ())),
        (trajectory, ("bad", ((0.0, 0.0, 0.0),))),
    ),
)
def test_empty_or_short_geometry_is_rejected(factory, args) -> None:
    with pytest.raises(ValueError):
        factory(*args)
