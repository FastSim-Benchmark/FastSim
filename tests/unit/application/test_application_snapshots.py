from __future__ import annotations

import dataclasses
import gc
import weakref

import pytest

from fastsim.api.snapshots import (
    ApplicationFailureRecord,
    ApplicationSnapshot,
    ApplicationSnapshotError,
    ApplicationState,
)
from fastsim.plugins.events import PluginHostSnapshot, PluginHostState
from fastsim.runtime.contracts import RuntimeSnapshot, RuntimeState

_DIGEST = "a" * 64


def _runtime(run_id: str = "run-1") -> RuntimeSnapshot:
    return RuntimeSnapshot(
        run_id=run_id,
        state=RuntimeState.RUNNING,
        tick=12,
        sim_time_seconds=0.2,
        wall_time_seconds=0.3,
        generation=2,
    )


def _plugins(run_id: str = "run-1", plan_digest: str = _DIGEST) -> PluginHostSnapshot:
    return PluginHostSnapshot(
        run_id=run_id,
        plan_digest=plan_digest,
        state=PluginHostState.STARTED,
        event_sequence=4,
        instances=(),
        failures=(),
        active_task_count=0,
    )


def _snapshot(**changes: object) -> ApplicationSnapshot:
    values: dict[str, object] = {
        "run_id": "run-1",
        "plan_digest": _DIGEST,
        "state": ApplicationState.RUNNING,
        "runtime": _runtime(),
        "plugins": _plugins(),
        "failures": (),
        "application_thread_id": 1234,
    }
    values.update(changes)
    return ApplicationSnapshot(**values)  # type: ignore[arg-type]


def test_application_state_has_the_complete_stable_vocabulary() -> None:
    assert tuple(ApplicationState) == (
        ApplicationState.NEW,
        ApplicationState.READY,
        ApplicationState.RUNNING,
        ApplicationState.PAUSED,
        ApplicationState.DEGRADED,
        ApplicationState.STOPPED,
        ApplicationState.FAILED,
        ApplicationState.CLOSED,
    )
    assert tuple(state.value for state in ApplicationState) == (
        "new",
        "ready",
        "running",
        "paused",
        "degraded",
        "stopped",
        "failed",
        "closed",
    )


def test_snapshot_is_frozen_slotted_and_cross_correlated() -> None:
    failure = ApplicationFailureRecord(
        operation="plugin.start",
        error_type="RuntimeError",
        message="failed safely",
        fatal=False,
    )
    snapshot = _snapshot(failures=(failure,))

    assert snapshot.runtime.run_id == snapshot.run_id
    assert snapshot.plugins is not None
    assert snapshot.plugins.plan_digest == snapshot.plan_digest
    assert not hasattr(snapshot, "__dict__")
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.state = ApplicationState.PAUSED  # type: ignore[misc]
    with pytest.raises((AttributeError, TypeError)):
        snapshot.backend = object()  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"run_id": ""}, "run_id"),
        ({"run_id": "x" * 257}, "run_id"),
        ({"plan_digest": "A" * 64}, "plan_digest"),
        ({"plan_digest": "a" * 63}, "plan_digest"),
        ({"state": "running"}, "state"),
        ({"runtime": _runtime("another-run")}, "runtime snapshot run_id"),
        ({"plugins": _plugins("another-run")}, "plugin snapshot run_id"),
        ({"plugins": _plugins(plan_digest="b" * 64)}, "plan_digest"),
        ({"failures": []}, "failures"),
        ({"application_thread_id": True}, "thread id"),
        ({"application_thread_id": 0}, "thread id"),
    ],
)
def test_snapshot_rejects_nonportable_or_inconsistent_fields(changes: dict[str, object], message: str) -> None:
    with pytest.raises(ApplicationSnapshotError, match=message):
        _snapshot(**changes)


class _StringSubclass(str):
    pass


class _RuntimeSnapshotSubclass(RuntimeSnapshot):
    pass


class _PluginHostSnapshotSubclass(PluginHostSnapshot):
    pass


def test_snapshot_rejects_subclass_side_channels() -> None:
    with pytest.raises(ApplicationSnapshotError, match="run_id"):
        _snapshot(run_id=_StringSubclass("run-1"))
    with pytest.raises(ApplicationSnapshotError, match="plan_digest"):
        _snapshot(plan_digest=_StringSubclass(_DIGEST))
    with pytest.raises(ApplicationSnapshotError, match="exact RuntimeSnapshot"):
        _snapshot(runtime=_RuntimeSnapshotSubclass(**dataclasses.asdict(_runtime())))
    with pytest.raises(ApplicationSnapshotError, match="exact PluginHostSnapshot"):
        _snapshot(plugins=_PluginHostSnapshotSubclass(**dataclasses.asdict(_plugins())))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("operation", ""),
        ("operation", _StringSubclass("start")),
        ("error_type", ""),
        ("error_type", _StringSubclass("Failure")),
        ("message", _StringSubclass("bad")),
        ("fatal", 1),
    ],
)
def test_failure_record_requires_exact_primitives(field: str, value: object) -> None:
    values: dict[str, object] = {
        "operation": "start",
        "error_type": "Failure",
        "message": "bad",
        "fatal": True,
    }
    values[field] = value
    with pytest.raises(ApplicationSnapshotError):
        ApplicationFailureRecord(**values)  # type: ignore[arg-type]


class _NativeObject:
    pass


class _HostileFailure(RuntimeError):
    def __init__(self, native: _NativeObject) -> None:
        self.native = native
        super().__init__()

    def __str__(self) -> str:
        return "z" * 4096


class _UnprintableFailure(RuntimeError):
    def __str__(self) -> str:
        raise RuntimeError("str failed")


def _sanitize_hostile_failure() -> tuple[ApplicationFailureRecord, weakref.ReferenceType[_NativeObject]]:
    native = _NativeObject()
    native_reference = weakref.ref(native)
    record = ApplicationFailureRecord.from_exception(
        _HostileFailure(native),
        operation="plugin.start",
        fatal=True,
    )
    return record, native_reference


def test_failure_sanitization_is_bounded_and_releases_the_native_exception_graph() -> None:
    record, native_reference = _sanitize_hostile_failure()
    gc.collect()

    assert record.operation == "plugin.start"
    assert record.error_type == "_HostileFailure"
    assert len(record.message) <= 1024
    assert type(record.operation) is str
    assert type(record.error_type) is str
    assert type(record.message) is str
    assert type(record.fatal) is bool
    assert native_reference() is None

    unprintable = ApplicationFailureRecord.from_exception(
        _UnprintableFailure(),
        operation="runtime.stop",
        fatal=False,
    )
    assert unprintable.message == "<unprintable exception>"


def test_failure_record_and_failure_collection_are_bounded() -> None:
    record = ApplicationFailureRecord(
        operation="o" * 1024,
        error_type="e" * 1024,
        message="m" * 4096,
        fatal=True,
    )
    assert len(record.operation) <= 128
    assert len(record.error_type) <= 128
    assert len(record.message) <= 1024

    with pytest.raises(ApplicationSnapshotError, match="bounded"):
        _snapshot(failures=(record,) * 129)


def test_public_snapshot_graph_contains_only_declared_portable_fields() -> None:
    snapshot = _snapshot(
        failures=(
            ApplicationFailureRecord(
                operation="runtime.start",
                error_type="RuntimeError",
                message="portable",
                fatal=True,
            ),
        )
    )

    assert tuple(field.name for field in dataclasses.fields(snapshot)) == (
        "run_id",
        "plan_digest",
        "state",
        "runtime",
        "plugins",
        "failures",
        "application_thread_id",
    )
    forbidden = {"backend", "native", "world", "session", "root", "private_config", "config"}
    assert forbidden.isdisjoint(field.name for field in dataclasses.fields(snapshot))
    assert type(snapshot.runtime.run_id) is str
    assert type(snapshot.runtime.tick) is int
    assert type(snapshot.runtime.sim_time_seconds) is float
    assert type(snapshot.runtime.wall_time_seconds) is float
    assert type(snapshot.runtime.generation) is int
    assert snapshot.runtime.state is RuntimeState.RUNNING
