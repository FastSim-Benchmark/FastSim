from __future__ import annotations

from types import MappingProxyType

from fastsim.api.planning import (
    PlanningCaptureLease,
    PlanningGeometryBatchCaptureLease,
    PlanningGeometryBatchRevalidationLease,
    PlanningRevalidationLease,
)
from fastsim.plugins.easy import PluginCapture, PluginGeometryBatchCapture


class _LegacyRevalidationLease:
    result = None
    validated_at = None
    submission = None
    provenance_details = MappingProxyType({})
    expires_at_monotonic_ns = 1

    async def heartbeat(self):
        return 1

    async def resolve_resource(self, ref, *, timeout=None):
        del ref, timeout

    async def close(self):
        return None


class _BatchRevalidationLease(_LegacyRevalidationLease):
    async def resolve_many(self, refs=None, *, timeout=None):
        del refs, timeout


class _LegacyCaptureLease:
    view = None
    expires_at_monotonic_ns = 1

    async def heartbeat(self):
        return 1

    async def resolve_resource(self, ref, *, timeout=None):
        del ref, timeout

    async def revalidate(self, *, expected_motion_entities=(), timeout=None):
        del expected_motion_entities, timeout

    async def close(self):
        return None


class _BatchCaptureLease(_LegacyCaptureLease):
    async def resolve_many(self, refs=None, *, timeout=None):
        del refs, timeout


class _LegacyPluginCapture:
    view = None
    closed = False
    expires_at_monotonic_ns = 1
    projection_capabilities = None

    async def resolve(self, ref, *, timeout=None):
        del ref, timeout

    async def close(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        del exc_type, exc, traceback


class _BatchPluginCapture(_LegacyPluginCapture):
    async def resolve_many(self, refs=None, *, timeout=None):
        del refs, timeout


def test_batch_extensions_do_not_break_legacy_runtime_protocols() -> None:
    assert isinstance(_LegacyRevalidationLease(), PlanningRevalidationLease)
    assert not isinstance(_LegacyRevalidationLease(), PlanningGeometryBatchRevalidationLease)
    assert isinstance(_BatchRevalidationLease(), PlanningRevalidationLease)
    assert isinstance(_BatchRevalidationLease(), PlanningGeometryBatchRevalidationLease)

    assert isinstance(_LegacyCaptureLease(), PlanningCaptureLease)
    assert not isinstance(_LegacyCaptureLease(), PlanningGeometryBatchCaptureLease)
    assert isinstance(_BatchCaptureLease(), PlanningCaptureLease)
    assert isinstance(_BatchCaptureLease(), PlanningGeometryBatchCaptureLease)

    assert isinstance(_LegacyPluginCapture(), PluginCapture)
    assert not isinstance(_LegacyPluginCapture(), PluginGeometryBatchCapture)
    assert isinstance(_BatchPluginCapture(), PluginCapture)
    assert isinstance(_BatchPluginCapture(), PluginGeometryBatchCapture)
