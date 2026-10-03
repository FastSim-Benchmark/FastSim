from __future__ import annotations

import asyncio
import importlib
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

import fastsim
from fastsim.api.run import FastSimRun, _open_plan, open_plan
from fastsim.api.snapshots import ApplicationSnapshot, ApplicationState
from fastsim.application.event_loop import (
    ApplicationLoopThreadAffinityError,
    ApplicationLoopTimeoutError,
    ApplicationOperationError,
)
from fastsim.control import ControlService
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import ExecutionPlan, FrozenDict, ScenarioPlan, content_digest
from fastsim.plugins import PluginServices
from fastsim.runtime import (
    RuntimeEvent,
    RuntimeEventKind,
    RuntimeEventSubscription,
    RuntimeService,
    RuntimeSnapshot,
    RuntimeState,
)


class _Runtime(RuntimeService):
    __slots__ = (
        "_event_sequence",
        "_generation",
        "_run_id",
        "_state",
        "_subscription",
        "_thread_ids",
        "_trace",
    )

    def __init__(self, run_id: str, trace: list[str]) -> None:
        self._run_id = run_id
        self._trace = trace
        self._state = RuntimeState.NEW
        self._generation = 0
        self._event_sequence = 0
        self._subscription: RuntimeEventSubscription | None = None
        self._thread_ids: list[int] = []

    @property
    def state(self) -> RuntimeState:
        return self._state

    @property
    def failure(self) -> None:
        return None

    @property
    def snapshot(self) -> RuntimeSnapshot:
        return RuntimeSnapshot(
            run_id=self._run_id,
            state=self._state,
            tick=0,
            sim_time_seconds=0.0,
            wall_time_seconds=0.0,
            generation=self._generation,
        )

    def subscribe_events(self, capacity: int = 64) -> RuntimeEventSubscription:
        assert self._subscription is None
        self._subscription = RuntimeEventSubscription(capacity)
        return self._subscription

    def emit_participant_pause(self) -> None:
        self._state = RuntimeState.PAUSED
        self._event_sequence += 1
        assert self._subscription is not None
        self._subscription._publish(
            RuntimeEvent(
                sequence=self._event_sequence,
                run_id=self._run_id,
                kind=RuntimeEventKind.PAUSED,
                state=RuntimeState.PAUSED,
                tick=0,
                sim_time_seconds=0.0,
                wall_time_seconds=0.0,
                generation=self._generation,
                details={"reason": "authority_participant", "participant_ids": ("control",)},
            )
        )

    def _record(self, operation: str, state: RuntimeState) -> RuntimeSnapshot:
        self._trace.append(f"runtime.{operation}")
        self._thread_ids.append(threading.get_ident())
        self._state = state
        return self.snapshot

    def prepare(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        self._generation = 1
        return self._record("prepare", RuntimeState.READY)

    def start(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        return self._record("start", RuntimeState.RUNNING)

    def pause(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        return self._record("pause", RuntimeState.PAUSED)

    def resume(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        return self._record("resume", RuntimeState.RUNNING)

    def single_step(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        return self._record("single_step", RuntimeState.PAUSED)

    def reset(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        self._generation += 1
        return self._record("reset", self._state)

    def close(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        return self._record("close", RuntimeState.CLOSED)


class _Control(ControlService):
    __slots__ = ("_run_id", "_thread_ids", "_trace")

    def __init__(self, run_id: str, trace: list[str]) -> None:
        self._run_id = run_id
        self._trace = trace
        self._thread_ids: list[int] = []

    @property
    def run_id(self) -> str:
        return self._run_id

    def start(self, timeout: float | None = None) -> None:
        del timeout
        self._trace.append("control.start")
        self._thread_ids.append(threading.get_ident())

    def close(self, timeout: float | None = None) -> None:
        del timeout
        self._trace.append("control.close")
        self._thread_ids.append(threading.get_ident())


class _Bundle:
    def __init__(self, run_id: str, trace: list[str]) -> None:
        self.runtime = _Runtime(run_id, trace)
        self.control = _Control(run_id, trace)

    @property
    def diagnostics(self):
        return MappingProxyType({"kind": "run-test"})

    def close(self, timeout: float | None = None) -> None:
        self.runtime.close(timeout)
        self.control.close(timeout)


class _Broker:
    def __init__(
        self,
        trace: list[str],
        release: threading.Event | None = None,
        *,
        fail_close: bool = False,
    ) -> None:
        self.trace = trace
        self.release = release
        self.fail_close = fail_close

    def grant(self, binding):
        del binding
        return PluginServices()

    async def revoke(self, instance: str, reason: str = "plugin stopped") -> None:
        del instance, reason

    async def revoke_all(self, reason: str = "plugin host stopped") -> None:
        del reason
        self.trace.append("broker.revoke_all")

    async def close(self, reason: str = "service broker closed") -> None:
        del reason
        self.trace.append("broker.close")
        if self.release is not None:
            await asyncio.to_thread(self.release.wait)
        if self.fail_close:
            raise RuntimeError("broker cleanup failed")


class _Registry:
    def load_selected(self, plan: ExecutionPlan) -> None:
        assert not plan.plugins

    def resolve(self, binding):
        raise AssertionError(f"empty plan cannot resolve {binding}")


def _plan() -> ExecutionPlan:
    scenario = ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=FrozenDict({"authoring_path": "scenario", "kind": "inline"}),
        scene=FrozenDict(),
        behavior=None,
        evaluation=None,
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": {},
                "schema": "fastsim-scenario-plan/1",
            }
        ),
    )
    provisional = ExecutionPlan(
        schema="fastsim-execution-plan/2",
        name="run-test",
        backend="pybullet",
        runtime=FrozenDict(),
        scenario=scenario,
        entities=FrozenDict(),
        control=FrozenDict(),
        plugins=FrozenDict(),
        components=(),
        provenance=FrozenDict(),
        authoring_sha256="a" * 64,
        effective_sha256="b" * 64,
        digest="0" * 64,
    )
    return replace(
        provisional,
        digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
    )


def _run(
    *,
    trace: list[str] | None = None,
    release: threading.Event | None = None,
    fail_broker_close: bool = False,
) -> tuple[FastSimRun, dict[str, object], list[str]]:
    selected_trace = [] if trace is None else trace
    captured: dict[str, object] = {}

    def bundle_factory(plan: ExecutionPlan, *, run_id: str):
        del plan
        bundle = _Bundle(run_id, selected_trace)
        captured["bundle"] = bundle
        return bundle

    def broker_factory(plan, runtime, control, *, planning_reads):
        del plan, runtime, control
        assert planning_reads is None
        broker = _Broker(selected_trace, release, fail_close=fail_broker_close)
        captured["broker"] = broker
        return broker

    run = _open_plan(
        _plan(),
        runtime_bundle_factory=bundle_factory,
        broker_factory=broker_factory,
        registry_factory=_Registry,
    )
    return run, captured, selected_trace


def test_direct_open_plan_uses_dedicated_loop_and_start_auto_prepares() -> None:
    caller_thread = threading.get_ident()
    run, captured, trace = _run()
    try:
        assert isinstance(run, FastSimRun)
        assert run.plan_digest == _plan().digest
        assert run.snapshot().state is ApplicationState.NEW

        started = run.start(timeout=1.0)
        assert started.state is ApplicationState.RUNNING
        assert trace[:3] == ["control.start", "runtime.prepare", "runtime.start"]
        bundle = captured["bundle"]
        assert isinstance(bundle, _Bundle)
        application_thread = started.application_thread_id
        assert application_thread != caller_thread
        assert set(bundle.runtime._thread_ids) == {application_thread}
        assert set(bundle.control._thread_ids) == {application_thread}

        assert run.pause(timeout=1.0).state is ApplicationState.PAUSED
        assert run.resume(timeout=1.0).state is ApplicationState.RUNNING
        assert run.stop(timeout=1.0).state is ApplicationState.STOPPED
        assert run.close(timeout=1.0).state is ApplicationState.CLOSED
        assert run.close(timeout=1.0).state is ApplicationState.CLOSED
        assert trace.count("runtime.close") == 1
        assert trace.count("control.close") == 1
        assert trace.count("broker.close") == 1
    finally:
        run.close(timeout=1.0)


def test_public_run_snapshot_observes_participant_pause_and_can_resume() -> None:
    run, captured, _ = _run()
    try:
        run.start(timeout=1.0)
        bundle = captured["bundle"]
        assert isinstance(bundle, _Bundle)
        bundle.runtime.emit_participant_pause()

        paused = run.snapshot()
        assert paused.state is ApplicationState.PAUSED
        assert paused.runtime.state is RuntimeState.PAUSED

        resumed = run.resume(timeout=1.0)
        assert resumed.state is ApplicationState.RUNNING
        assert resumed.runtime.state is RuntimeState.RUNNING
    finally:
        run.close(timeout=1.0)


def test_public_open_plan_and_top_level_exports_are_the_same_facade(monkeypatch) -> None:
    module = importlib.import_module("fastsim.api.run")
    sentinel = object()
    calls: list[tuple[ExecutionPlan, float | None]] = []

    def fake_private(plan: ExecutionPlan, *, timeout: float | None = None):
        calls.append((plan, timeout))
        return sentinel

    monkeypatch.setattr(module, "_open_plan", fake_private)
    plan = _plan()
    assert open_plan(plan, timeout=2.0) is sentinel
    assert fastsim.open_plan(plan, timeout=3.0) is sentinel
    assert calls == [(plan, 2.0), (plan, 3.0)]
    with pytest.raises(TypeError, match="unexpected keyword argument 'launch_profile'"):
        open_plan(plan, launch_profile="visible")  # type: ignore[call-arg]


def test_owner_loop_rejects_synchronous_run_call_without_deadlock() -> None:
    run, _, _ = _run()
    application_loop = object.__getattribute__(run, "_FastSimRun__application_loop")

    async def misuse() -> str:
        with pytest.raises(ApplicationLoopThreadAffinityError):
            run.snapshot()
        with pytest.raises(ApplicationLoopThreadAffinityError):
            run.close()
        return "rejected"

    try:
        assert application_loop.submit(misuse()).result(timeout=1.0) == "rejected"
    finally:
        run.close(timeout=1.0)


def test_open_plan_start_timeout_rolls_back_late_owner_thread(monkeypatch) -> None:
    module = importlib.import_module("fastsim.api.run")
    event_loop_module = importlib.import_module("fastsim.application.event_loop")
    original_thread_main = event_loop_module.ApplicationEventLoop._thread_main
    entered = threading.Event()
    release = threading.Event()
    baseline = {
        thread.ident
        for thread in threading.enumerate()
        if thread.name.startswith("fastsim-application-") and thread.ident is not None
    }

    def delayed_thread_main(application_loop) -> None:
        entered.set()
        release.wait(timeout=1.0)
        original_thread_main(application_loop)

    monkeypatch.setattr(event_loop_module.ApplicationEventLoop, "_thread_main", delayed_thread_main)
    timer = threading.Timer(0.05, release.set)
    timer.start()
    try:
        with pytest.raises(ApplicationLoopTimeoutError):
            module._open_plan(_plan(), timeout=0.001)
    finally:
        release.set()
        timer.join(timeout=1.0)

    assert entered.is_set()
    remaining = {
        thread.ident
        for thread in threading.enumerate()
        if thread.name.startswith("fastsim-application-") and thread.ident is not None
    }
    assert remaining <= baseline


def test_open_plan_preflight_timeout_releases_late_composition_and_owner_thread() -> None:
    trace: list[str] = []
    captured: dict[str, object] = {}
    entered = threading.Event()
    release = threading.Event()
    baseline = {
        thread.ident
        for thread in threading.enumerate()
        if thread.name.startswith("fastsim-application-") and thread.ident is not None
    }

    def bundle_factory(plan: ExecutionPlan, *, run_id: str):
        del plan
        bundle = _Bundle(run_id, trace)
        captured["bundle"] = bundle
        return bundle

    class BlockingRegistry(_Registry):
        def load_selected(self, plan: ExecutionPlan) -> None:
            super().load_selected(plan)
            entered.set()
            release.wait(timeout=1.0)

    timer = threading.Timer(0.05, release.set)
    timer.start()
    try:
        with pytest.raises(ApplicationLoopTimeoutError):
            _open_plan(
                _plan(),
                timeout=0.01,
                runtime_bundle_factory=bundle_factory,
                broker_factory=lambda plan, runtime, control, *, planning_reads: _Broker(trace),
                registry_factory=BlockingRegistry,
            )
    finally:
        release.set()
        timer.join(timeout=1.0)

    assert entered.is_set()
    assert trace.count("runtime.close") == 1
    assert trace.count("control.close") == 1
    assert trace.count("broker.close") == 0
    remaining = {
        thread.ident
        for thread in threading.enumerate()
        if thread.name.startswith("fastsim-application-") and thread.ident is not None
    }
    assert remaining <= baseline


def test_close_timeout_never_cancels_owned_cleanup_and_retry_joins_loop() -> None:
    release = threading.Event()
    run, _, trace = _run(release=release)
    run.start(timeout=1.0)

    with pytest.raises(ApplicationLoopTimeoutError):
        run.close(timeout=0.02)
    assert not release.is_set()
    assert trace.count("runtime.close") == 1
    assert trace.count("control.close") == 1
    assert trace.count("broker.close") == 1

    release.set()
    closed = run.close(timeout=1.0)
    assert closed.state is ApplicationState.CLOSED
    assert trace.count("runtime.close") == 1
    assert trace.count("control.close") == 1
    assert trace.count("broker.close") == 1


def test_context_manager_preserves_body_exception_and_only_notes_cleanup_failure() -> None:
    class BodyFailure(RuntimeError):
        pass

    run, _, _ = _run(fail_broker_close=True)
    with pytest.raises(BodyFailure, match="body remains primary") as caught, run:
        run.start(timeout=1.0)
        raise BodyFailure("body remains primary")

    notes = tuple(getattr(caught.value, "__notes__", ()))
    assert len(notes) == 1
    assert "additional application-loop cleanup failure" in notes[0]
    assert "ApplicationOperationError" in notes[0]
    assert caught.value.__cause__ is None


def test_context_manager_raises_cleanup_failure_when_body_succeeds() -> None:
    run, _, _ = _run(fail_broker_close=True)
    with pytest.raises(ApplicationOperationError, match="application close failed"), run:
        run.start(timeout=1.0)


def test_concurrent_close_and_snapshot_are_serialized_without_double_cleanup() -> None:
    run, _, trace = _run()
    run.start(timeout=1.0)
    barrier = threading.Barrier(3)

    def close_run() -> ApplicationSnapshot:
        barrier.wait()
        return run.close(timeout=1.0)

    def read_snapshot() -> ApplicationSnapshot:
        barrier.wait()
        return run.snapshot()

    with ThreadPoolExecutor(max_workers=2) as pool:
        closing = pool.submit(close_run)
        reading = pool.submit(read_snapshot)
        barrier.wait()
        assert closing.result(timeout=2.0).state is ApplicationState.CLOSED
        assert reading.result(timeout=2.0).state in {
            ApplicationState.RUNNING,
            ApplicationState.CLOSED,
        }
    assert run.close().state is ApplicationState.CLOSED
    assert trace.count("runtime.close") == 1
    assert trace.count("control.close") == 1
    assert trace.count("broker.close") == 1


def test_run_public_surface_and_snapshots_do_not_expose_privileged_objects() -> None:
    run, _, _ = _run()
    try:
        public_names = {name for name in dir(run) if not name.startswith("_")}
        assert public_names == {
            "close",
            "pause",
            "plan_digest",
            "plugin_status",
            "prepare",
            "reset",
            "resume",
            "run_id",
            "single_step",
            "snapshot",
            "start",
            "stop",
        }
        forbidden = ("backend", "bundle", "control_service", "kernel", "native", "root", "world")
        assert not any(marker in name.lower() for name in public_names for marker in forbidden)
        snapshot = run.snapshot()
        assert isinstance(snapshot, ApplicationSnapshot)
        assert not hasattr(snapshot, "config")
        assert not hasattr(snapshot, "backend_handle")
        assert "Bundle" not in repr(run)
        assert "ControlService" not in repr(run)
    finally:
        run.close(timeout=1.0)


@pytest.mark.parametrize(
    ("lock", "launch_profile"),
    (
        (None, None),
        (None, "visible"),
        (Path("run.lock.yaml"), None),
    ),
)
def test_path_open_reuses_project_compiler_and_then_open_plan(
    monkeypatch,
    lock: Path | None,
    launch_profile: str | None,
) -> None:
    module = importlib.import_module("fastsim.api.run")
    path = Path("run.yaml")
    plan = _plan()
    compiled = SimpleNamespace(execution_plan=plan)
    calls: list[tuple[object, ...]] = []

    class Compiler:
        def compile_file(self, run_path, *, launch_profile_override=None):
            calls.append(("compile_file", run_path, launch_profile_override))
            return compiled

        def compile_locked(self, run_path, lock_path):
            calls.append(("compile_locked", run_path, lock_path))
            return compiled

    context = SimpleNamespace(compiler=lambda: Compiler())
    monkeypatch.setattr(module, "load_project", lambda run_path: calls.append(("load_project", run_path)) or context)
    sentinel = object()
    monkeypatch.setattr(
        module,
        "open_plan",
        lambda selected, *, timeout=None: calls.append(("open_plan", selected, timeout)) or sentinel,
    )

    assert module.open(path, lock, launch_profile=launch_profile, timeout=4.0) is sentinel
    expected_compile = ("compile_file", path, launch_profile) if lock is None else ("compile_locked", path, lock)
    assert calls == [
        ("load_project", path),
        expected_compile,
        ("open_plan", plan, 4.0),
    ]


def test_path_open_rejects_launch_profile_override_for_lock_before_project_loading(monkeypatch) -> None:
    module = importlib.import_module("fastsim.api.run")
    monkeypatch.setattr(
        module,
        "load_project",
        lambda _path: pytest.fail("locked override must fail before project loading"),
    )

    with pytest.raises(ConfigCompileError) as caught:
        module.open("run.yaml", "run.lock.yaml", launch_profile="visible")

    diagnostics = caught.value.to_dict()["diagnostics"]
    assert diagnostics == [
        {
            "code": "LOCK_LAUNCH_PROFILE_OVERRIDE_FORBIDDEN",
            "message": "launch_profile cannot override a locked Run",
            "path": "runtime.launch_profile",
            "severity": "error",
        }
    ]
