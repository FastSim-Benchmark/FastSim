from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from tests.unit.application.test_service_broker import _plan

import fastsim
from fastsim.api import (
    ApplicationAuthority,
    ApplicationFrameClient,
    ApplicationGeometryResource,
    ApplicationState,
    ControlAxisDescriptor,
    ControlCommandSpaceDescriptor,
    ControlControllerExecutionDescriptor,
    ControlTargetDescriptor,
    FrameQueryError,
    SceneGeometryError,
    SceneQueryError,
    SimulationQueryError,
    SimulationQueryErrorCode,
)
from fastsim.api.application import (
    ApplicationControlClient,
    ApplicationControlError,
    ApplicationControlOperation,
    FastSimApplication,
    _ApplicationControlManager,
    application_plan,
)
from fastsim.api.application import application as application_path
from fastsim.api.snapshots import ApplicationSnapshot
from fastsim.application.event_loop import ApplicationEventLoop
from fastsim.application.services import ApplicationServiceGrant
from fastsim.control import (
    ActuatorResource,
    ChunkProgress,
    ChunkResult,
    ChunkStatus,
    ControlContext,
    ControlFrame,
    ControlTrack,
    ResourceGroupId,
    TrackResult,
    WorldDependencyStamp,
)
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import ExecutionPlan
from fastsim.runtime import EntityId, ObservationSnapshot, RuntimeSnapshot, RuntimeState, WorldStateSnapshot


def _descriptor(
    *,
    required_semantics: dict[str, tuple[str, ...]] | None = None,
) -> ControlTargetDescriptor:
    controller = "joint.passthrough@1"
    space = ControlCommandSpaceDescriptor(
        command_space_id="joint.position@1",
        controller_ids=(controller,),
        axes=(ControlAxisDescriptor("joint1", ("rad",)), ControlAxisDescriptor("joint2", ("rad",))),
        frame_requirement="forbidden",
        allowed_frames=None,
        default_frame=None,
        required_semantics={} if required_semantics is None else required_semantics,
    )
    return ControlTargetDescriptor(
        binding_role="robot",
        entity_id="robots.droid",
        resource_group="arm",
        controller_ids=(controller,),
        controller_executions=(
            ControlControllerExecutionDescriptor(
                controller_id=controller,
                terminal_policies=("controller_default", "hold", "zero"),
                supports_convergence=False,
            ),
        ),
        command_space_ids=(space.command_space_id,),
        command_spaces=(space,),
        max_command_rate_hz=240.0,
    )


def _context() -> ControlContext:
    envelope = {
        "run_id": "run-1",
        "generation": 1,
        "sim_tick": 0,
        "sim_time_s": 0.0,
        "sequence": 1,
        "captured_monotonic_ns": 1,
        "values": {},
    }
    world = WorldStateSnapshot(schema_version="fastsim.world-state/1", **envelope)
    observation = ObservationSnapshot(schema_version="fastsim-observation/1", **envelope)
    return ControlContext(
        run_id="run-1",
        generation=1,
        world_state=world,
        observation=observation,
        dependency=WorldDependencyStamp(1, "scene-1", "collision-1"),
    )


class _BoolTicket:
    def __init__(self, value) -> None:
        self.value = value

    async def async_result(self, timeout=None):
        del timeout
        return self.value


class _Execution:
    def __init__(self, chunk) -> None:
        self.chunk = chunk
        self.done = False
        self._result = None
        self._event = asyncio.Event()

    @property
    def progress(self) -> ChunkProgress:
        return ChunkProgress(
            chunk_id=self.chunk.chunk_id,
            session_id=self.chunk.session_id,
            status=(self._result.status if self.done else ChunkStatus.PENDING),
            accepted_sequence=(1 if self.done else None),
            accepted_tick=(0 if self.done else None),
            scheduled_tick=None,
            started_tick=None,
            latest_applied_tick=None,
            planned_frames=self.chunk.planned_frame_count,
            applied_frames=(
                self.chunk.planned_frame_count if self._result and self._result.status is ChunkStatus.SUCCEEDED else 0
            ),
            applied_batches=(1 if self._result and self._result.status is ChunkStatus.SUCCEEDED else 0),
        )

    def finish(self, status: ChunkStatus) -> None:
        applied = self.chunk.planned_frame_count if status is ChunkStatus.SUCCEEDED else 0
        self._result = ChunkResult(
            chunk_id=self.chunk.chunk_id,
            session_id=self.chunk.session_id,
            status=status,
            accepted_sequence=1,
            accepted_tick=0,
            started_tick=None,
            finished_tick=0,
            planned_frames=self.chunk.planned_frame_count,
            applied_batches=(1 if applied else 0),
            applied_frames=applied,
            track_results=tuple(
                TrackResult(
                    track.track_id,
                    len(track.frames),
                    (len(track.frames) if applied else 0),
                    (1 if applied else 0),
                    (len(track.frames) - 1 if applied else None),
                )
                for track in self.chunk.tracks
            ),
            final_observation=None,
            reason_code=(None if status is ChunkStatus.SUCCEEDED else "cancelled"),
        )
        self.done = True
        self._event.set()

    async def result(self):
        await self._event.wait()
        return self._result


class _Submission:
    def __init__(self, chunk, *, complete: bool) -> None:
        self.execution = _Execution(chunk)
        if complete:
            self.execution.finish(ChunkStatus.SUCCEEDED)

    async def wait_admitted_async(self, timeout=None):
        del timeout
        return None

    async def wait_result_async(self, timeout=None):
        if timeout is None:
            return await self.execution.result()
        return await asyncio.wait_for(self.execution.result(), timeout)


class _Session:
    session_id = "session-1"

    def __init__(self) -> None:
        self.closed = False
        self.complete = True
        self.submissions = []
        self.cancelled = []

    async def observe(self, timeout=None):
        del timeout
        return _context()

    async def submit(self, chunk):
        submission = _Submission(chunk, complete=self.complete)
        self.submissions.append(submission)
        return submission

    async def cancel(self, chunk_id, timeout=None):
        del timeout
        self.cancelled.append(chunk_id)
        for submission in self.submissions:
            if submission.execution.chunk.chunk_id == chunk_id and not submission.execution.done:
                submission.execution.finish(ChunkStatus.CANCELLED)
        return _BoolTicket(True)

    async def heartbeat(self, timeout=None):
        del timeout
        return _BoolTicket(None)

    async def close(self, timeout=None):
        del timeout
        self.closed = True


class _ControlGrant:
    def __init__(self, session) -> None:
        self.session = session

    async def open_session(self, timeout=None):
        del timeout
        return self.session


def _grant(
    session,
    *,
    descriptor: ControlTargetDescriptor | None = None,
) -> ApplicationServiceGrant:
    return ApplicationServiceGrant(
        authority=ApplicationAuthority.EXCLUSIVE,
        control=_ControlGrant(session),
        targets=None,
        descriptors=(_descriptor() if descriptor is None else descriptor,),
        scene=object(),
        frames=object(),
        geometry=object(),
    )


def test_control_manager_builds_owned_chunks_and_supports_operation_lifecycle() -> None:
    async def scenario() -> None:
        session = _Session()
        manager = _ApplicationControlManager(
            _grant(session),
            run_id="run-1",
            aliases={"droid": "robots.droid"},
        )
        first_id = await manager.submit_joints(
            actor="droid",
            group="arm",
            path=((0.0, 0.1), (0.2, 0.3)),
            dt=1.0 / 60.0,
            preempt=False,
            timeout=1.0,
        )
        assert first_id == "application-operation-00000001"
        chunk = session.submissions[-1].execution.chunk
        assert chunk.chunk_id == "application-chunk-00000001"
        assert chunk.generation == 1
        assert chunk.tracks[0].resource == ActuatorResource(EntityId("robots.droid"), ResourceGroupId("arm"))
        assert dict(chunk.tracks[0].semantics) == {}
        assert (await manager.result(first_id, 1.0)).status is ChunkStatus.SUCCEEDED
        assert manager.status(first_id).done
        assert manager.release(first_id)

        session.complete = False
        template = ControlTrack(
            track_id="caller-id-is-replaced",
            resource=ActuatorResource(EntityId("robots.droid"), ResourceGroupId("arm")),
            controller="joint.passthrough@1",
            command_space="joint.position@1",
            frames=(ControlFrame(0.0, ("joint1", "joint2"), (0.4, 0.5), ("rad", "rad")),),
        )
        second_id = await manager.submit_tracks((template,), preempt=True, timeout=1.0)
        assert second_id == "application-operation-00000002"
        assert session.submissions[-1].execution.chunk.tracks[0].track_id != template.track_id
        assert await manager.cancel(second_id, 1.0)
        assert (await manager.result(second_id, 1.0)).status is ChunkStatus.CANCELLED
        await manager.close(1.0)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("semantics", "expected_choices"),
    (
        ({"mode": "absolute"}, ("mode", "profile")),
        (
            {"mode": "absolute", "profile": "physical_si", "schema_version": "caller-owned/1"},
            ("mode", "profile"),
        ),
        ({"mode": "unsupported", "profile": "physical_si"}, ("absolute", "delta")),
    ),
    ids=("missing-key", "extra-key", "value-mismatch"),
)
def test_application_track_admission_rejects_non_exact_required_semantics(
    semantics: dict[str, str],
    expected_choices: tuple[str, ...],
) -> None:
    async def scenario() -> None:
        session = _Session()
        descriptor = _descriptor(
            required_semantics={
                "mode": ("absolute", "delta"),
                "profile": ("physical_si",),
            }
        )
        manager = _ApplicationControlManager(
            _grant(session, descriptor=descriptor),
            run_id="run-1",
            aliases={},
        )
        track = ControlTrack(
            track_id="caller-track",
            resource=ActuatorResource(EntityId("robots.droid"), ResourceGroupId("arm")),
            controller="joint.passthrough@1",
            command_space="joint.position@1",
            frames=(ControlFrame(0.0, ("joint1", "joint2"), (0.4, 0.5), ("rad", "rad")),),
            semantics=semantics,
        )

        with pytest.raises(ApplicationControlError) as captured:
            await manager.submit_tracks((track,), preempt=False, timeout=1.0)
        assert captured.value.code == "SEMANTICS_MISMATCH"
        assert captured.value.choices == expected_choices
        assert session.submissions == []
        await manager.close(1.0)

    asyncio.run(scenario())


def test_application_track_admission_accepts_exact_required_semantics() -> None:
    async def scenario() -> None:
        session = _Session()
        descriptor = _descriptor(
            required_semantics={
                "mode": ("absolute", "delta"),
                "profile": ("physical_si",),
            }
        )
        manager = _ApplicationControlManager(
            _grant(session, descriptor=descriptor),
            run_id="run-1",
            aliases={},
        )
        track = ControlTrack(
            track_id="caller-track",
            resource=ActuatorResource(EntityId("robots.droid"), ResourceGroupId("arm")),
            controller="joint.passthrough@1",
            command_space="joint.position@1",
            frames=(ControlFrame(0.0, ("joint1", "joint2"), (0.4, 0.5), ("rad", "rad")),),
            semantics={"mode": "delta", "profile": "physical_si"},
        )

        operation_id = await manager.submit_tracks((track,), preempt=False, timeout=1.0)
        assert (await manager.result(operation_id, 1.0)).status is ChunkStatus.SUCCEEDED
        admitted = session.submissions[-1].execution.chunk.tracks[0]
        assert dict(admitted.semantics) == {"mode": "delta", "profile": "physical_si"}
        await manager.close(1.0)

    asyncio.run(scenario())


class _SubmitHarness(FastSimApplication):
    def __init__(self, loop, manager) -> None:
        self._loop = loop
        self._manager_value = manager

    async def _control_cancel(self, operation_id: str, timeout: float | None) -> bool:
        return await self._invoke(self._manager_value.cancel(operation_id, timeout))


class _CancelManager:
    def __init__(self) -> None:
        self.cancelled = []

    async def cancel(self, operation_id, timeout):
        self.cancelled.append((operation_id, timeout, threading.get_ident()))
        return True


def test_submit_bridge_cancellation_before_handle_recovers_and_cancels_operation() -> None:
    async def scenario() -> None:
        loop = ApplicationEventLoop("submit-cancel-test")
        await asyncio.to_thread(loop.start, 1.0)
        manager = _CancelManager()
        app = _SubmitHarness(loop, manager)
        entered = threading.Event()
        release = threading.Event()

        async def delayed_submit() -> str:
            entered.set()
            await asyncio.to_thread(release.wait)
            return "operation-after-admission"

        task = asyncio.create_task(app._submit_control(delayed_submit()))
        assert await asyncio.to_thread(entered.wait, 1.0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(100):
            if manager.cancelled:
                break
            await asyncio.sleep(0.01)
        assert manager.cancelled[0][0] == "operation-after-admission"
        assert manager.cancelled[0][2] == loop.thread_id
        await asyncio.to_thread(loop.close, 1.0)

    asyncio.run(scenario())


def test_submit_bridge_preserves_only_portable_control_error_fields() -> None:
    async def scenario() -> None:
        loop = ApplicationEventLoop("submit-error-test")
        await asyncio.to_thread(loop.start, 1.0)
        app = _SubmitHarness(loop, _CancelManager())

        async def rejected() -> str:
            raise ApplicationControlError("TARGET_NOT_FOUND", "target is unavailable", choices=("robot:arm",))

        try:
            with pytest.raises(ApplicationControlError) as captured:
                await app._submit_control(rejected())
            assert captured.value.code == "TARGET_NOT_FOUND"
            assert captured.value.choices == ("robot:arm",)
            assert captured.value.__cause__ is None
        finally:
            await asyncio.to_thread(loop.close, 1.0)

    asyncio.run(scenario())


def test_query_bridge_preserves_typed_public_errors_without_owner_tracebacks() -> None:
    async def scenario() -> None:
        loop = ApplicationEventLoop("query-error-test")
        await asyncio.to_thread(loop.start, 1.0)
        app = _SubmitHarness(loop, None)

        async def scene_failure():
            raise SceneQueryError("ENTITY_NOT_FOUND", "entity is absent", run_id="run-1", generation=1)

        async def frame_failure():
            raise FrameQueryError("FRAME_NOT_FOUND", "frame is absent", run_id="run-1", generation=1)

        async def geometry_failure():
            raise SceneGeometryError(
                "GEOMETRY_NOT_FOUND",
                "geometry is absent",
                run_id="run-1",
                generation=1,
            )

        async def simulation_failure():
            raise SimulationQueryError(
                SimulationQueryErrorCode.NOT_FOUND,
                "camera is absent",
                run_id="run-1",
                generation=1,
                entity_id="sensors.front",
            )

        cases = (
            (scene_failure, SceneQueryError, "ENTITY_NOT_FOUND"),
            (frame_failure, FrameQueryError, "FRAME_NOT_FOUND"),
            (geometry_failure, SceneGeometryError, "GEOMETRY_NOT_FOUND"),
            (simulation_failure, SimulationQueryError, SimulationQueryErrorCode.NOT_FOUND),
        )
        try:
            for operation, error_type, code in cases:
                with pytest.raises(error_type) as captured:
                    await app._invoke_query(operation())
                assert captured.value.code == code
                assert captured.value.__cause__ is None
                assert captured.value.__context__ is None
        finally:
            await asyncio.to_thread(loop.close, 1.0)

    asyncio.run(scenario())


def test_operation_wait_cancellation_explicitly_cancels_after_handle() -> None:
    class _OperationHarness:
        def __init__(self) -> None:
            self.cancelled = 0

        def _effective_timeout(self, timeout):
            return timeout

        async def _control_result(self, operation_id, timeout):
            del operation_id, timeout
            await asyncio.Event().wait()

        async def _control_cancel(self, operation_id, timeout):
            del operation_id, timeout
            self.cancelled += 1
            return True

        async def _control_release(self, operation_id):
            del operation_id
            return True

    async def scenario() -> None:
        app = _OperationHarness()
        operation = ApplicationControlOperation(app, "operation-1")
        task = asyncio.create_task(operation.result())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert app.cancelled == 1

    asyncio.run(scenario())


def test_operation_timeout_cancels_unfinished_chunk_before_returning() -> None:
    class _OperationHarness:
        def __init__(self) -> None:
            self.cancelled = 0
            self.terminal = asyncio.Event()

        def _effective_timeout(self, timeout):
            return timeout

        async def _control_result(self, operation_id, timeout):
            del operation_id, timeout
            await self.terminal.wait()

        async def _control_cancel(self, operation_id, timeout):
            del operation_id, timeout
            self.cancelled += 1
            self.terminal.set()
            return True

        async def _control_release(self, operation_id):
            del operation_id
            return True

    async def scenario() -> None:
        app = _OperationHarness()
        operation = ApplicationControlOperation(app, "operation-timeout")
        with pytest.raises(TimeoutError):
            await operation.result(0.001)
        assert app.cancelled == 1
        assert app.terminal.is_set()

    asyncio.run(scenario())


def test_blocking_control_convenience_releases_terminal_operation() -> None:
    class _Operation:
        def __init__(self) -> None:
            self.released = 0

        async def result(self, timeout=None):
            del timeout
            return "terminal-result"

        async def release(self):
            self.released += 1
            return True

    class _Client(ApplicationControlClient):
        def __init__(self, operation) -> None:
            self.operation = operation

        async def submit_joints(self, **kwargs):
            del kwargs
            return self.operation

        async def submit_tracks(self, tracks, *, preempt=False, timeout=None):
            del tracks, preempt, timeout
            return self.operation

    async def scenario() -> None:
        joints_operation = _Operation()
        assert await _Client(joints_operation).joints(path=((0.0,),)) == "terminal-result"
        assert joints_operation.released == 1
        tracks_operation = _Operation()
        assert await _Client(tracks_operation).tracks(()) == "terminal-result"
        assert tracks_operation.released == 1

    asyncio.run(scenario())


class _FakeRoot:
    def __init__(self, plan: ExecutionPlan, run_id: str, authority: ApplicationAuthority) -> None:
        self.run_id = run_id
        self.plan = plan
        self.authority = authority
        self.service_calls = 0
        self.timeouts = []
        self.owner_thread_id = threading.get_ident()
        self._state = ApplicationState.NEW
        self._runtime_state = RuntimeState.NEW
        self._generation = 0
        self._lock = asyncio.Lock()

    @property
    def snapshot(self) -> ApplicationSnapshot:
        runtime = RuntimeSnapshot(
            run_id=self.run_id,
            state=self._runtime_state,
            tick=0,
            sim_time_seconds=0.0,
            wall_time_seconds=0.0,
            generation=self._generation,
        )
        return ApplicationSnapshot(
            run_id=self.run_id,
            plan_digest=self.plan.digest,
            state=self._state,
            runtime=runtime,
            plugins=None,
            failures=(),
            application_thread_id=self.owner_thread_id,
        )

    async def snapshot_async(self):
        return self.snapshot

    async def prepare(self, timeout=None):
        async with self._lock:
            self.timeouts.append(("prepare", timeout))
            self._generation = 1
            self._runtime_state = RuntimeState.READY
            self._state = ApplicationState.READY
        return self.snapshot

    async def application_services_async(self):
        self.service_calls += 1
        return ApplicationServiceGrant(
            authority=self.authority,
            control=None,
            targets=None,
            descriptors=(_descriptor(),),
            scene=object(),
            frames=object(),
            geometry=object(),
        )

    async def plugin_status_async(self):
        return None

    async def close(self, timeout=None):
        self.timeouts.append(("close", timeout))
        self._runtime_state = RuntimeState.CLOSED
        self._state = ApplicationState.CLOSED
        return self.snapshot


def test_application_factory_owner_loop_manager_singleton_timeout_and_run_info(monkeypatch) -> None:
    roots = []

    async def fake_open(
        plan,
        *,
        run_id,
        application_enabled,
        application_planning_reads,
        application_authority,
        **options,
    ):
        del options
        assert application_enabled is True
        assert application_planning_reads is False
        root = _FakeRoot(plan, run_id, application_authority)
        roots.append(root)
        return root

    monkeypatch.setattr("fastsim.api.application.CompositionRoot.open_plan", fake_open)

    async def scenario() -> None:
        plan = _plan({})
        app = application_plan(plan, authority="read_only", timeout=0.75)
        try:
            assert callable(fastsim.app)
            assert app.authority is ApplicationAuthority.READ_ONLY
            values = await asyncio.gather(*(app.control.targets() for _ in range(16)))
            assert all(value == (_descriptor(),) for value in values)
            assert roots[0].service_calls == 1
            assert roots[0].snapshot.application_thread_id != threading.get_ident()
            info = await app.run_info()
            assert (info.run_id, info.plan_digest, info.backend) == (app.run_id, plan.digest, plan.backend)
        finally:
            await app.close()
        assert ("prepare", 0.75) in roots[0].timeouts
        assert ("close", 0.75) in roots[0].timeouts

    asyncio.run(scenario())


def test_application_planning_reads_is_an_exact_bool_and_explicitly_reaches_composition(monkeypatch) -> None:
    calls = []

    async def fake_open(
        plan,
        *,
        run_id,
        application_enabled,
        application_planning_reads,
        application_authority,
        **options,
    ):
        del options
        calls.append(application_planning_reads)
        return _FakeRoot(plan, run_id, application_authority)

    monkeypatch.setattr("fastsim.api.application.CompositionRoot.open_plan", fake_open)
    plan = _plan({})

    with pytest.raises(TypeError, match="planning_reads must be boolean"):
        application_plan(plan, planning_reads=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="planning_reads must be boolean"):
        FastSimApplication(plan, planning_reads=None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="unexpected keyword argument 'launch_profile'"):
        application_plan(plan, launch_profile="visible")  # type: ignore[call-arg]

    async def scenario() -> None:
        app = application_plan(plan, planning_reads=True)
        try:
            await app.open()
        finally:
            await app.close()

    asyncio.run(scenario())
    assert calls == [True]


def test_application_path_forwards_planning_opt_in_and_validates_before_loading(monkeypatch) -> None:
    plan = _plan({})
    loaded = []
    compile_calls = []

    class _Compiler:
        def compile_file(self, path, *, launch_profile_override=None):
            assert str(path) == "run.yaml"
            compile_calls.append(launch_profile_override)
            return SimpleNamespace(execution_plan=plan)

    class _Context:
        def compiler(self):
            return _Compiler()

    def load(path):
        loaded.append(path)
        return _Context()

    monkeypatch.setattr("fastsim.api.application.load_project", load)
    with pytest.raises(TypeError, match="planning_reads must be boolean"):
        application_path("run.yaml", planning_reads="yes")  # type: ignore[arg-type]
    assert loaded == []

    app = application_path("run.yaml", planning_reads=True, launch_profile="headless-physics")
    assert app._planning_reads is True
    assert loaded == ["run.yaml"]
    assert compile_calls == ["headless-physics"]


def test_application_path_rejects_launch_profile_override_for_lock_before_project_loading(monkeypatch) -> None:
    monkeypatch.setattr(
        "fastsim.api.application.load_project",
        lambda _path: pytest.fail("locked override must fail before project loading"),
    )

    with pytest.raises(ConfigCompileError) as caught:
        application_path("run.yaml", "run.lock.yaml", launch_profile="headless")

    diagnostics = caught.value.to_dict()["diagnostics"]
    assert diagnostics == [
        {
            "code": "LOCK_LAUNCH_PROFILE_OVERRIDE_FORBIDDEN",
            "message": "launch_profile cannot override a locked Run",
            "path": "runtime.launch_profile",
            "severity": "error",
        }
    ]


def test_frame_transform_uses_explicit_source_target_order() -> None:
    calls = []

    class _Frames(ApplicationFrameClient):
        async def lookup(self, target_frame, source_frame, *, generation=None):
            calls.append((target_frame, source_frame, generation))
            return "portable-transform"

    async def scenario() -> None:
        client = _Frames(SimpleNamespace())
        assert await client.transform("tool", "world", generation=3) == "portable-transform"

    asyncio.run(scenario())
    assert calls == [("world", "tool", 3)]


def test_geometry_resource_never_runs_provider_methods_on_caller_loop() -> None:
    class _Resource:
        descriptor = "portable-descriptor"

        def __init__(self) -> None:
            self.threads = []

        def read(self, offset, length):
            self.threads.append(threading.get_ident())
            return b"geometry"[offset:length]

        def close(self):
            self.threads.append(threading.get_ident())

    async def scenario() -> None:
        loop = ApplicationEventLoop("geometry-owner-test")
        await asyncio.to_thread(loop.start, 1.0)
        app = _SubmitHarness(loop, None)
        raw = _Resource()
        resource = ApplicationGeometryResource(app, raw)
        assert await resource.descriptor() == "portable-descriptor"
        assert await resource.read(1, 5) == b"eome"
        await resource.close()
        assert raw.threads and set(raw.threads) == {loop.thread_id}
        await asyncio.to_thread(loop.close, 1.0)

    asyncio.run(scenario())
