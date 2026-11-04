from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
from tests.unit.application.test_service_broker import _plan, _plugin
from tests.unit.control.test_executor_faults import ControlHarness, _chunk, _resource

from fastsim.api.physics_pause import (
    PHYSICS_PAUSE_SERVICE_ID,
    PhysicsPauseError,
    PhysicsPauseLease,
    PhysicsPauseService,
)
from fastsim.application.services import ServiceBroker
from fastsim.config.plugin_contract import PLUGIN_PUBLIC_SERVICE_KEYS as CONFIG_KEYS
from fastsim.control import ChunkExecutionPolicy, ChunkStatus, ControlFrame, ControlService, IdlePolicy, IdlePolicyKind
from fastsim.control.errors import ControlTicketTimeoutError
from fastsim.plugins import PluginBinding, PluginServiceAccessError, PluginServiceRevokedError
from fastsim.plugins.spi import PLUGIN_PUBLIC_SERVICE_KEYS as SPI_KEYS
from fastsim.runtime import InvalidRuntimeStateError, RuntimeKernel, RuntimeService, RuntimeState


def _setup(*, extra=None, backend=None, observe=()):
    harness = ControlHarness(backend=backend)
    plugins = {
        "driver": _plugin(
            "plugin://example/native-pause",
            role="control_producer",
            bindings={"robot": "robots.franka"},
            control={"robot": ["arm"]},
            observe=list(observe),
            services=["control", "physics.pause"],
        ),
    }
    if extra:
        plugins.update(extra)
    plan = _plan(plugins, precedence=list(plugins))
    broker = ServiceBroker(plan, RuntimeService(harness.runtime), ControlService(harness.executor))
    try:
        grants = broker.grant(PluginBinding.from_plan(plan, "driver"))
    except BaseException:
        harness.close()
        raise
    return harness, broker, grants.require("physics.pause"), grants.require("control")


async def _admit(session, *, chunk_id="chunk-1", idle=True, frames=3):
    context = await session.observe()
    chunk = _chunk(
        session=session, context=context, resource=_resource("robots.franka"), chunk_id=chunk_id,
        frames=tuple(ControlFrame(index * 0.01, ("joint1",), (0.1,), ("rad",)) for index in range(frames)),
    )
    if idle:
        chunk = replace(chunk, execution=ChunkExecutionPolicy(idle=IdlePolicy(IdlePolicyKind.PAUSE_AT_BOUNDARY)))
    submission = await session.submit(chunk)
    await submission.wait_admitted_async(1.0)
    return submission


def test_native_pause_public_authoring_and_service_protocol():
    assert "physics.pause" in CONFIG_KEYS & SPI_KEYS
    h, broker, pause, _ = _setup()
    try:
        assert pause.service_id == PHYSICS_PAUSE_SERVICE_ID
        assert isinstance(pause, PhysicsPauseService)
    finally:
        asyncio.run(broker.close())
        h.close()


def test_acquire_before_runtime_start_yields_until_start_then_freezes():
    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            task = asyncio.create_task(pause.acquire((), generation=1, timeout_s=1))
            await asyncio.sleep(0.01)
            assert not task.done()
            assert h.runtime.state is RuntimeState.READY
            assert broker._physics_pause._record is None
            h.runtime.start(1)
            lease = await task
            assert (await pause.snapshot(lease)).generation == 1
            assert h.runtime.state is RuntimeState.PAUSED
            await pause.release(lease)
            assert h.runtime.state is RuntimeState.RUNNING
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_acquire_waiting_for_start_has_a_total_deadline_and_no_late_pause():
    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            with pytest.raises(PhysicsPauseError, match=r"start.*deadline"):
                await pause.acquire((), generation=1, timeout_s=0.01)
            assert broker._physics_pause._record is None
            assert h.runtime.state is RuntimeState.READY
            h.runtime.start(1)
            await asyncio.sleep(0.01)
            assert h.runtime.state is RuntimeState.RUNNING
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_acquire_waiting_for_start_exits_when_runtime_stops():
    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            task = asyncio.create_task(pause.acquire((), generation=1, timeout_s=1))
            await asyncio.sleep(0.01)
            h.runtime.stop(1)
            with pytest.raises(PhysicsPauseError, match="inactive"):
                await asyncio.wait_for(task, 0.1)
            assert broker._physics_pause._record is None
            assert h.runtime.state is RuntimeState.STOPPED
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_acquire_waiting_for_start_cancels_without_acquiring_a_pause():
    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            task = asyncio.create_task(pause.acquire((), generation=1, timeout_s=1))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert broker._physics_pause._record is None
            h.runtime.start(1)
            await asyncio.sleep(0.01)
            assert h.runtime.state is RuntimeState.RUNNING
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_acquire_waiting_for_start_does_not_cross_a_reset_generation():
    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            task = asyncio.create_task(pause.acquire((), generation=1, timeout_s=1))
            await asyncio.sleep(0.01)
            h.runtime.reset(1)
            with pytest.raises(PhysicsPauseError, match="generation"):
                await asyncio.wait_for(task, 0.1)
            assert broker._physics_pause._record is None
            assert h.runtime.state is RuntimeState.READY
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_acquire_waiting_for_start_exits_when_runtime_fails():
    class FailAuthority:
        operation = "tests.fail_before_runtime_start"

        def execute(self, backend, context):
            raise RuntimeError("startup authority failed")

    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            task = asyncio.create_task(pause.acquire((), generation=1, timeout_s=1))
            await asyncio.sleep(0.01)
            failure = h.runtime.submit_authority(FailAuthority())
            with pytest.raises(Exception, match="startup authority failed"):
                await asyncio.to_thread(failure.result, 1)
            with pytest.raises(PhysicsPauseError, match="inactive"):
                await asyncio.wait_for(task, 0.1)
            assert broker._physics_pause._record is None
            assert h.runtime.state is RuntimeState.FAILED
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_real_runtime_freezes_inference_and_stops_exactly_at_each_chunk_commit():
    async def scenario():
        h, broker, pause, control = _setup()
        try:
            session = await control.open_session()
            h.runtime.start(1.0)
            lease = await pause.acquire((), generation=1)
            start = await pause.snapshot(lease)
            await asyncio.sleep(0.025)
            assert await pause.snapshot(lease) == start
            for index in range(2):
                submission = await _admit(session, chunk_id=f"chunk-{index}")
                boundary = await pause.execute(lease, session.session_id, f"chunk-{index}", timeout_s=1.0)
                result = await submission.wait_result_async(1.0)
                assert result.status is ChunkStatus.SUCCEEDED
                assert boundary.tick == result.finished_tick
                await asyncio.sleep(0.015)
                assert await pause.snapshot(lease) == boundary
            await pause.release(lease)
            await pause.release(lease)
            assert h.runtime.state is RuntimeState.RUNNING
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("complete_pause", [True, False])
def test_chunk_execution_waits_for_transient_pausing_state(complete_pause):
    """Ticket completion precedes the authority's final PAUSED publication."""
    from fastsim.application.physics_pause import NativePhysicsPauseRoot, _LeaseRecord

    async def scenario():
        snapshot = SimpleNamespace(run_id="pause-race", generation=1, state=RuntimeState.PAUSED,
                                   tick=7, sim_time_seconds=0.07)
        runtime = SimpleNamespace(snapshot=snapshot, _inference_pause_revision=2)
        finished, cancelled = [], []

        def resume(*args):
            snapshot.state = RuntimeState.RUNNING

        async def result(timeout):
            snapshot.state = RuntimeState.PAUSING
            snapshot.tick = 10
            snapshot.sim_time_seconds = 0.10
            if complete_pause:
                asyncio.get_running_loop().call_soon(setattr, snapshot, "state", RuntimeState.PAUSED)
            return SimpleNamespace(finished_tick=10)

        async def cancel(*args):
            cancelled.append(args)

        runtime._resume_after_inference = resume
        control = SimpleNamespace(
            _native_pause_execution_ticket=lambda *args: SimpleNamespace(generation=1, async_result=result),
            _native_pause_cancel=cancel,
            _native_pause_execution_finish=lambda *args: finished.append(args),
        )
        root = NativePhysicsPauseRoot(runtime, control)
        owner = SimpleNamespace()
        lease = PhysicsPauseLease("pause-race", 1, 7, 0.07, (), "owned")
        record = _LeaseRecord(owner, lease, revision=2, owns_pause=True)
        root._record = record
        if complete_pause:
            boundary = await root.execute(owner, lease, "session", "chunk", 1.0)
            assert boundary.tick == 10 and snapshot.state is RuntimeState.PAUSED
        else:
            with pytest.raises(PhysicsPauseError, match="did not reach its native pause boundary"):
                await root.execute(owner, lease, "session", "chunk", 0.01)
        assert record.executing is None
        assert finished == [("session", "chunk")]
        assert cancelled == ([] if complete_pause else [("session", "chunk", 5.0)])
    asyncio.run(scenario())


def test_manual_pause_is_never_acquired_or_resumed_by_the_model():
    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            h.runtime.start(1.0)
            h.runtime.pause(1.0)
            tick = h.runtime.snapshot.tick
            with pytest.raises(PhysicsPauseError, match="already paused"):
                await pause.acquire(())
            await asyncio.sleep(0.01)
            assert h.runtime.state is RuntimeState.PAUSED and h.runtime.snapshot.tick == tick
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_explicit_pause_during_inference_supersedes_lease_and_release_preserves_it():
    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            h.runtime.start(1.0)
            lease = await pause.acquire(())
            with pytest.raises(InvalidRuntimeStateError):
                h.runtime.pause(1.0)  # already paused, but explicit operator intent is retained
            with pytest.raises(PhysicsPauseError, match="explicit pause"):
                await pause.snapshot(lease)
            await pause.release(lease)
            assert h.runtime.state is RuntimeState.PAUSED
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("invalid", ["channels", "generation", "foreign_lease", "foreign_session", "idle"])
def test_scope_and_execution_boundaries_fail_closed(invalid):
    async def scenario():
        h, broker, pause, control = _setup()
        try:
            session = await control.open_session()
            h.runtime.start(1.0)
            if invalid == "channels":
                with pytest.raises(PhysicsPauseError, match="scope"):
                    await pause.acquire(("private.camera",))
                return
            if invalid == "generation":
                with pytest.raises(PhysicsPauseError, match="generation"):
                    await pause.acquire((), generation=2)
                return
            lease = await pause.acquire(())
            before = h.runtime.snapshot.tick
            if invalid == "foreign_lease":
                with pytest.raises(PhysicsPauseError, match="owned"):
                    await pause.snapshot(replace(lease))
            elif invalid == "foreign_session":
                with pytest.raises(PhysicsPauseError, match="session"):
                    await pause.execute(lease, "other-session", "chunk-1")
            else:
                await _admit(session, idle=False)
                with pytest.raises(Exception, match="pause_at_boundary"):
                    await pause.execute(lease, session.session_id, "chunk-1")
                await session.cancel("chunk-1")
            assert h.runtime.snapshot.tick == before
            await pause.release(lease)
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_revoke_cleans_up_lease_and_disallows_new_uses():
    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            h.runtime.start(1.0)
            lease = await pause.acquire(())
            await broker.revoke("driver", "test stop")
            assert h.runtime.state is RuntimeState.RUNNING
            with pytest.raises(PluginServiceRevokedError):
                await pause.snapshot(lease)
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_generation_reset_does_not_resume_or_reuse_old_lease():
    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            h.runtime.start(1.0)
            lease = await pause.acquire(())
            h.runtime.reset(1.0)
            with pytest.raises(PhysicsPauseError, match="generation"):
                await pause.snapshot(lease)
            await pause.release(lease)
            assert h.runtime.state is RuntimeState.PAUSED
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_native_pause_rejects_multiple_control_producers():
    h = None
    try:
        with pytest.raises(PluginServiceAccessError, match="exactly one control producer"):
            h, *_ = _setup(extra={"second": _plugin("plugin://example/second", role="control_producer")})
    finally:
        if h:
            h.close()


def test_cancelled_execution_cancels_owned_chunk_and_can_release():
    async def scenario():
        h, broker, pause, control = _setup()
        try:
            session = await control.open_session()
            h.runtime.start(1.0)
            lease = await pause.acquire(())
            submission = await _admit(session, frames=200)
            execution = asyncio.create_task(pause.execute(lease, session.session_id, "chunk-1", timeout_s=2))
            await asyncio.sleep(0.01)
            execution.cancel()
            with pytest.raises(asyncio.CancelledError):
                await execution
            assert (await submission.wait_result_async(1)).status is ChunkStatus.CANCELLED
            assert h.runtime.state is RuntimeState.PAUSED
            await pause.release(lease)
            assert h.runtime.state is RuntimeState.RUNNING
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_timed_out_execution_cleans_up_instead_of_leaving_running_control():
    async def scenario():
        h, broker, pause, control = _setup()
        try:
            session = await control.open_session()
            h.runtime.start(1.0)
            lease = await pause.acquire(())
            submission = await _admit(session, frames=200)
            with pytest.raises(ControlTicketTimeoutError, match=r"timeout|deadline"):
                await pause.execute(lease, session.session_id, "chunk-1", timeout_s=0.01)
            assert (await submission.wait_result_async(1)).status is ChunkStatus.CANCELLED
            await pause.release(lease)
            assert h.runtime.state is RuntimeState.RUNNING
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_explicit_alignment_supports_lower_camera_rate_without_advancing_during_inference(monkeypatch):
    from tests.unit.runtime.test_runtime_kernel import FunctionProvider, descriptor

    original_init = RuntimeKernel.__init__

    def initialize(self, plan, backend, **kwargs):
        plan.runtime["sensor_hz"] = {"camera.rgb": 50.0}
        original_init(self, plan, backend, **kwargs)
        self.observations.register(FunctionProvider(
            descriptor("camera.rgb", dtype="int64"),
            lambda context: np.asarray([context.sim_tick], dtype=np.int64),
        ))

    monkeypatch.setattr(RuntimeKernel, "__init__", initialize)

    async def scenario():
        h, broker, pause, control = _setup(observe=("camera.rgb",))
        try:
            session = await control.open_session()
            h.runtime.start(1.0)
            lease = await pause.acquire(("camera.rgb",))
            before = await pause.snapshot(lease)
            assert before.tick % 2 == 0
            await asyncio.sleep(0.01)
            assert await pause.snapshot(lease) == before
            await _admit(session, frames=1)
            end = await pause.execute(lease, session.session_id, "chunk-1", timeout_s=1)
            assert end.tick == before.tick + 1  # odd tick has no fresh camera
            assert "camera.rgb" not in h.runtime.observations.latest_snapshot().values
            assert await pause.snapshot(lease) == end  # snapshot remains a pure read
            aligned = await pause.align(lease, ("camera.rgb",), timeout_s=1)
            assert aligned.tick == end.tick + 1
            assert h.runtime.observations.latest_snapshot().values["camera.rgb"].value[0] == aligned.tick
            await asyncio.sleep(0.01)
            assert await pause.snapshot(lease) == aligned
            with pytest.raises(PhysicsPauseError, match="scope"):
                await pause.align(lease, ("private.camera",))
            await pause.release(lease)
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_release_during_run_completion_does_not_resume_physics():
    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            h.runtime.start(1.0)
            lease = await pause.acquire(())
            operation = await broker._control.request_completion_boundary().async_result(1)
            await operation.async_result(1)
            before = h.runtime.snapshot.tick
            await pause.release(lease)
            await asyncio.sleep(0.02)
            assert h.runtime.state is RuntimeState.PAUSED and h.runtime.snapshot.tick == before
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_cancelled_acquisition_drains_and_removes_its_late_pause(monkeypatch):
    acquired = threading.Event()
    release = threading.Event()
    original = RuntimeService._pause_for_inference

    def delayed(self, timeout=None):
        result = original(self, timeout)
        acquired.set()
        assert release.wait(1.0)
        return result

    monkeypatch.setattr(RuntimeService, "_pause_for_inference", delayed)

    async def scenario():
        h, broker, pause, _ = _setup()
        try:
            h.runtime.start(1.0)
            task = asyncio.create_task(pause.acquire(()))
            assert await asyncio.to_thread(acquired.wait, 1.0)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert h.runtime.state is RuntimeState.RUNNING
            assert broker._physics_pause._record is None
        finally:
            release.set()
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_acquisition_timeout_cancels_pending_native_pause_without_late_effect():
    from tests.unit.runtime.test_runtime_kernel import FakeBackend

    async def scenario():
        # A blocked in-progress physics step leaves a native pause pending.
        gate = threading.Event()
        backend = FakeBackend(step_gate=gate)
        h, broker, pause, _ = _setup(backend=backend)
        try:
            h.runtime.start(1.0)
            assert await asyncio.to_thread(backend.step_entered.wait, 1.0)
            with pytest.raises(Exception, match="deadline"):
                await pause.acquire((), timeout_s=0.01)
            gate.set()
            await asyncio.sleep(0.02)
            assert h.runtime.state is RuntimeState.RUNNING
        finally:
            gate.set()
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_release_after_admission_cancels_action_instead_of_accidentally_executing_it():
    async def scenario():
        h, broker, pause, control = _setup()
        try:
            session = await control.open_session()
            h.runtime.start(1)
            lease = await pause.acquire(())
            submission = await _admit(session)
            with pytest.raises(PhysicsPauseError, match="no admitted"):
                await pause.align(lease)
            await asyncio.gather(pause.release(lease), pause.release(lease))
            assert (await submission.wait_result_async(1)).status is ChunkStatus.CANCELLED
            assert h.actuation.frames == []
            assert h.runtime.state is RuntimeState.RUNNING
        finally:
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_timeout_does_not_cancel_an_operator_pause_that_shared_the_native_barrier():
    from tests.unit.runtime.test_runtime_kernel import FakeBackend

    async def scenario():
        gate = threading.Event()
        backend = FakeBackend(step_gate=gate)
        h, broker, pause, _ = _setup(backend=backend)
        try:
            h.runtime.start(1)
            assert await asyncio.to_thread(backend.step_entered.wait, 1)
            task = asyncio.create_task(pause.acquire((), timeout_s=0.1))
            for _ in range(100):
                if h.runtime._pause_barrier is not None:
                    break
                await asyncio.sleep(0.001)
            operator_pause = h.runtime.request_pause()
            with pytest.raises(Exception, match="deadline"):
                await task
            gate.set()
            await asyncio.to_thread(operator_pause.result, 1)
            assert h.runtime.state is RuntimeState.PAUSED
        finally:
            gate.set()
            await broker.close()
            h.close()
    asyncio.run(scenario())


def test_native_resume_timeout_cancels_its_pending_request_without_late_resume():
    from tests.unit.control.test_executor_faults import BlockingAuthorityCommand

    async def scenario():
        h, broker, pause, _ = _setup()
        entered, release = threading.Event(), threading.Event()
        try:
            h.runtime.start(1)
            lease = await pause.acquire(())
            blocked = h.runtime.submit_authority(BlockingAuthorityCommand(entered, release))
            assert await asyncio.to_thread(entered.wait, 1)
            record = broker._physics_pause._record
            with pytest.raises(Exception, match="deadline"):
                await asyncio.to_thread(broker._runtime._resume_after_inference, record.revision, 1, 0.01)
            release.set()
            await asyncio.to_thread(blocked.result, 1)
            await asyncio.sleep(0.01)
            assert h.runtime.state is RuntimeState.PAUSED
            await pause.release(lease)
            assert h.runtime.state is RuntimeState.RUNNING
        finally:
            release.set()
            await broker.close()
            h.close()
    asyncio.run(scenario())
