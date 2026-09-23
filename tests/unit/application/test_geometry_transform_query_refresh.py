"""Geometry recording's filter-only query must not cause a second scene refresh."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from tests.unit.application.test_scoped_planning_services import _FakePlanningReadRoot

from fastsim.api.geometry import (
    GeometryMotionClass,
    GeometryPurpose,
    GeometryQuery,
    SceneGeometryError,
    SceneGeometryErrorCode,
)
from fastsim.application._planning_services import _SceneGeometryGrant


class _CountingProvider(_FakePlanningReadRoot):
    def __init__(self):
        super().__init__(run_id="run-1", plan_digest="d" * 64)
        self.catalog_reads = 0
        self.transform_queries = []

    def scene_catalog(self, query=None):
        self.catalog_reads += 1
        return super().scene_catalog(query)

    def geometry_transforms(self, query=None):
        self.transform_queries.append(query)
        return super().geometry_transforms(query)


def _grant(provider):
    return _SceneGeometryGrant(provider, SimpleNamespace(require_active=lambda _: None), ("objects.box",))


def test_filter_only_recording_query_retains_filters_without_catalog_refresh():
    provider = _CountingProvider()
    geometry = _grant(provider)
    query = GeometryQuery(
        motion_classes=(GeometryMotionClass.DYNAMIC, GeometryMotionClass.KINEMATIC), purposes=(GeometryPurpose.VISUAL,)
    )
    for _ in range(30):
        assert geometry.transforms(query) is provider._geometry_transforms
    assert provider.catalog_reads == 0
    assert provider.transform_queries == [replace(query, entity_ids=("objects.box",))] * 30
    assert query.entity_ids == ()


@pytest.mark.parametrize(
    "entity_id, expected_error",
    [
        ("objects.box", None),
        ("robots.franka", SceneGeometryErrorCode.ENTITY_OUT_OF_SCOPE),
        ("objects.unknown", SceneGeometryErrorCode.ENTITY_NOT_FOUND),
    ],
)
def test_explicit_entity_query_keeps_existence_and_scope_validation(entity_id, expected_error):
    provider = _CountingProvider()
    geometry = _grant(provider)
    query = GeometryQuery(entity_ids=(entity_id,))
    if expected_error is None:
        assert geometry.transforms(query) is provider._geometry_transforms
        assert provider.transform_queries == [query]
    else:
        with pytest.raises(SceneGeometryError) as caught:
            geometry.transforms(query)
        assert caught.value.code == expected_error.value
        assert provider.transform_queries == []
    assert provider.catalog_reads == 1
