from __future__ import annotations

import asyncio
import gc
import tempfile
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from tests.unit.control.test_executor_faults import (
    ControlHarness,
    DeterministicBackend,
    GatedFailingBackend,
    RecordingActuation,
    _chunk,
    _policy,
    _resource,
    _wait_until,
)

from fastsim.control import (
    ChunkStartMode,
    ChunkStatus,
    ChunkTiming,
    ControlEventKind,
    ControlFrame,
    ControlService,
    ResourceSet,
)
from fastsim.control.controllers import ControllerDescriptor, ControllerRegistry, PassthroughController
from fastsim.control.errors import ControlServiceError, ControlSessionError, ControlTicketTimeoutError
from fastsim.control.executor import ControlChunkExecutorOptions
from fastsim.control.spaces import CommandSpaceRegistry
from fastsim.control.tickets import ControlOperationTicket
from fastsim.runtime import AuthorityParticipantExecutionError, MailboxFullError, RuntimeFailedError, RuntimeOptions

pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")


def _close(session, asynchronous):
    if asynchronous:
        asyncio.run(session.close_async(1.0))
    else:
        session.close(1.0)


def _close_after_proved_cleanup_failure(harness):
    with pytest.raises(RuntimeFailedError, match="cleanup is incomplete") as captured:
        harness.close()
    assert isinstance(captured.value.__cause__, AuthorityParticipantExecutionError)
    assert captured.value.__cause__.participant_id == "fastsim.control"


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("mode", ["runtime_close", "backend_failure", "heartbeat_expired", "active_explicit"])
def test_public_session_close_joins_successful_authority_cleanup(mode, asynchronous):
    class Backend(DeterministicBackend):
        fail_step = False

        def step(self):
            if self.fail_step:
                raise RuntimeError("real backend work failed, not controller cleanup")
            return super().step()

    backend = Backend()
    harness = ControlHarness(backend=backend)
    try:
        policy = _policy("owner", _resource("robots.franka"))
        if mode == "heartbeat_expired":
            policy = replace(policy, heartbeat_timeout_wall_s=0.02)
        session = ControlService(harness.executor).bind_session_factory(policy).open_session()
        if mode == "runtime_close":
            harness.runtime.close(timeout=1.0)
        elif mode == "backend_failure":
            backend.fail_step = True
            harness.runtime.start(timeout=1.0)
            harness.runtime.wait_until_terminated(timeout=1.0)
            assert harness.runtime.failure is not None
        elif mode == "heartbeat_expired":
            # Observe the actual public expiry event. A guessed sleep neither
            # proves the wall-clock lease expired nor that cleanup ran.
            _wait_until(
                lambda: any(
                    event.kind is ControlEventKind.SESSION_CLOSED and event.session_id == session.session_id
                    for event in harness.executor.events
                )
            )
        _close(session, asynchronous)
        assert session.closed
        assert session.state.value == "closed"
        _close(session, asynchronous)
        if mode == "backend_failure":
            assert harness.runtime.failure is not None
    finally:
        harness.close()


@pytest.mark.parametrize("failure_stage", ["release", "reset", "close"])
def test_true_controller_cleanup_failure_before_close_waiter_is_not_success(failure_stage):
    class Controller(PassthroughController):
        fail = False

        def __init__(self):
            super().__init__(
                ControllerDescriptor(
                    "joint.passthrough@1",
                    frozenset({"joint.position@1"}),
                    frozenset({"hold"}),
                )
            )
            self.failures = []

        def check(self, stage):
            if self.fail and stage == failure_stage:
                self.failures.append(stage)
                raise RuntimeError(f"real controller {stage} cleanup failure")

        def release(self, context):
            self.check("release")
            super().release(context)

        def reset(self, context):
            self.check("reset")
            super().reset(context)

        def close(self):
            self.check("close")
            super().close()

    controller = Controller()
    registry = ControllerRegistry(CommandSpaceRegistry.with_builtins(), (controller,))
    harness = ControlHarness(controller_registry=registry)
    try:
        resource = _resource("robots.franka")
        session = ControlService(harness.executor).bind_session_factory(_policy("owner", resource)).open_session()
        if failure_stage == "release":
            submission = session.submit(
                _chunk(
                    session=session,
                    context=session.observe(1.0),
                    resource=resource,
                    chunk_id="cleanup-owned",
                    frames=(
                        ControlFrame(0.0, ("joint1",), (0.0,), ("rad",)),
                        ControlFrame(10.0, ("joint1",), (1.0,), ("rad",)),
                    ),
                )
            )
            submission.wait_admitted(1.0)
            harness.runtime.start(timeout=1.0)
            _wait_until(lambda: harness.executor.active_chunk_count == 1)
            harness.runtime.pause(timeout=1.0)
        controller.fail = True
        with pytest.raises(AuthorityParticipantExecutionError):
            harness.runtime.close(timeout=1.0)
        assert controller.failures
        assert harness.runtime.failure is not None
        records = []
        for _ in range(2):
            with pytest.raises(ControlServiceError) as captured:
                session.close(1.0)
            assert not session.closed
            records.append(captured.value.failure)
            expected = (
                "real controller release cleanup failure"
                if failure_stage == "release"
                else f"controller lifecycle {failure_stage} failed"
            )
            assert expected in str(captured.value)
        assert records[0] == records[1]
    finally:
        # Runtime deliberately retains terminal cleanup failure; only the
        # already-proved controller failure is expected again during cleanup.
        _close_after_proved_cleanup_failure(harness)


def _submit_work(harness, session, work, *, keep_running=False):
    if work == "empty":
        return None
    context = session.observe(1.0)
    timing = None
    if work == "queued":
        timing = ChunkTiming(
            start_mode=ChunkStartMode.ABSOLUTE_SIM_TIME,
            start_sim_time_s=context.observation_ref.sim_time_s + 100.0,
        )
    submission = session.submit(
        _chunk(
            session=session,
            context=context,
            resource=_resource("robots.franka"),
            chunk_id=f"{work}-cleanup",
            frames=(
                ControlFrame(0.0, ("joint1",), (0.0,), ("rad",)),
                ControlFrame(10.0, ("joint1",), (1.0,), ("rad",)),
            ),
            timing=timing,
        )
    )
    submission.wait_admitted(1.0)
    if work == "active":
        if harness.runtime.state.value == "ready":
            harness.runtime.start(timeout=1.0)
        elif harness.runtime.state.value == "paused":
            harness.runtime.resume(timeout=1.0)
        _wait_until(lambda: harness.executor.active_chunk_count == 1)
        if not keep_running:
            harness.runtime.pause(timeout=1.0)
    return submission


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "state,work",
    [
        ("ready", "empty"),
        ("ready", "queued"),
        ("paused", "empty"),
        ("paused", "queued"),
        ("paused", "active"),
        ("running", "empty"),
        ("running", "queued"),
        ("running", "active"),
    ],
)
def test_real_heartbeat_expiry_cleanup_across_legal_states_and_work(state, work, asynchronous):
    harness = ControlHarness()
    try:
        if state == "paused":
            harness.runtime.start(timeout=1.0)
            harness.runtime.pause(timeout=1.0)
        policy = replace(_policy("owner", _resource("robots.franka")), heartbeat_timeout_wall_s=0.05)
        session = ControlService(harness.executor).bind_session_factory(policy).open_session()
        submission = _submit_work(harness, session, work, keep_running=state == "running")
        if state == "running" and harness.runtime.state.value == "ready":
            harness.runtime.start(timeout=1.0)
        session.heartbeat(1.0).result(1.0)
        assert harness.runtime.state.value == state
        _wait_until(
            lambda: any(
                event.kind is ControlEventKind.SESSION_CLOSED and event.session_id == session.session_id
                for event in harness.executor.events
            )
        )
        _close(session, asynchronous)
        assert session.closed
        if submission is not None:
            assert submission.wait_result(1.0).status is ChunkStatus.CANCELLED
        assert harness.executor.active_chunk_count == 0
        assert harness.executor.lease_count == 0
    finally:
        harness.close()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("work", ["queued", "active"])
@pytest.mark.parametrize("mode", ["runtime_close", "backend_failure"])
def test_authority_cleanup_retains_failed_or_cancelled_work_result(mode, work, asynchronous):
    class Backend(DeterministicBackend):
        fail_step = False

        def step(self):
            if self.fail_step:
                raise RuntimeError("real work failure")
            return super().step()

    backend = Backend()
    harness = ControlHarness(backend=backend)
    try:
        session = (
            ControlService(harness.executor)
            .bind_session_factory(_policy("owner", _resource("robots.franka")))
            .open_session()
        )
        submission = _submit_work(harness, session, work)
        if mode == "runtime_close":
            harness.runtime.close(timeout=1.0)
        else:
            backend.fail_step = True
            if harness.runtime.state.value == "paused":
                harness.runtime.resume(timeout=1.0)
            else:
                harness.runtime.start(timeout=1.0)
            harness.runtime.wait_until_terminated(timeout=1.0)
        assert submission is not None
        terminal = submission.wait_result(1.0)
        expected = ChunkStatus.FAILED if mode == "backend_failure" else ChunkStatus.CANCELLED
        assert terminal.status is expected
        _close(session, asynchronous)
        assert session.closed
        assert submission.wait_result(0.0) is terminal
        assert harness.executor.active_chunk_count == 0
        assert harness.executor.lease_count == 0
    finally:
        harness.close()


def test_close_deadline_does_not_block_on_authority_controller_cleanup_lock():
    entered, release = threading.Event(), threading.Event()

    class Controller(PassthroughController):
        def close(self):
            entered.set()
            assert release.wait(3.0)

    controller = Controller(
        ControllerDescriptor(
            "joint.passthrough@1",
            frozenset({"joint.position@1"}),
            frozenset({"hold"}),
        )
    )
    harness = ControlHarness(
        controller_registry=ControllerRegistry(CommandSpaceRegistry.with_builtins(), (controller,))
    )
    try:
        session = (
            ControlService(harness.executor)
            .bind_session_factory(_policy("owner", _resource("robots.franka")))
            .open_session()
        )
        with ThreadPoolExecutor(max_workers=2) as workers:
            shutdown = workers.submit(harness.runtime.close, timeout=2.0)
            assert entered.wait(1.0)
            waiter = workers.submit(session.close, 0.01)
            try:
                with pytest.raises(ControlTicketTimeoutError):
                    waiter.result(0.25)
                assert not session.closed
            finally:
                release.set()
            shutdown.result(2.0)
        session.close(1.0)
        assert session.closed
    finally:
        release.set()
        harness.close()


def test_cancelled_async_close_can_join_same_real_authority_cleanup():
    entered, release = threading.Event(), threading.Event()

    class Controller(PassthroughController):
        close_calls = 0

        def close(self):
            self.close_calls += 1
            entered.set()
            assert release.wait(3.0)

    controller = Controller(
        ControllerDescriptor(
            "joint.passthrough@1",
            frozenset({"joint.position@1"}),
            frozenset({"hold"}),
        )
    )
    harness = ControlHarness(
        controller_registry=ControllerRegistry(CommandSpaceRegistry.with_builtins(), (controller,))
    )
    try:
        session = (
            ControlService(harness.executor)
            .bind_session_factory(_policy("owner", _resource("robots.franka")))
            .open_session()
        )
        with ThreadPoolExecutor(max_workers=1) as workers:
            shutdown = workers.submit(harness.runtime.close, timeout=2.0)
            assert entered.wait(1.0)

            async def scenario():
                pending = asyncio.create_task(session.close_async(1.0))
                await asyncio.sleep(0)
                assert session.state.value == "closing"
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                assert not session.closed
                assert controller.close_calls == 1
                release.set()
                await session.close_async(1.0)
                await session.close_async(1.0)

            try:
                asyncio.run(scenario())
            finally:
                release.set()
            shutdown.result(2.0)
        assert session.closed
        assert controller.close_calls == 1
    finally:
        release.set()
        harness.close()


def test_expired_public_wrapper_closes_after_its_metadata_was_pruned():
    harness = ControlHarness(options=ControlChunkExecutorOptions(session_capacity=2))
    try:
        service = ControlService(harness.executor)
        root = service.bind_session_factory(_policy("root", _resource("robots.root"))).open_session()
        policy = replace(_policy("expired", _resource("robots.franka")), heartbeat_timeout_wall_s=0.02)
        expired = service.bind_session_factory(policy).open_session()
        _wait_until(
            lambda: any(
                event.kind is ControlEventKind.SESSION_CLOSED and event.session_id == expired.session_id
                for event in harness.executor.events
            )
        )
        current = service.bind_session_factory(_policy("current", _resource("robots.current"))).open_session()
        with harness.executor._state_lock:
            assert expired.session_id not in harness.executor._sessions
            assert len(harness.executor._sessions) == 2
        expired.close(1.0)
        assert expired.closed
        root.heartbeat(1.0).result(1.0)
        current.close(1.0)
        root.close(1.0)
    finally:
        harness.close()


def test_retained_handles_and_1000_session_churn_do_not_create_executor_tombstones():
    harness = ControlHarness(options=ControlChunkExecutorOptions(session_capacity=2))
    try:
        executor = harness.executor
        service = ControlService(executor)
        root = service.bind_session_factory(_policy("root", _resource("robots.root"))).open_session()

        def churn():
            retained, weak_outcomes = [], []
            for index in range(1000):
                handle = (
                    executor.request_open_session(_policy(f"churn-{index}", _resource("robots.franka")))
                    .result(1.0)
                    .result(1.0)
                )
                outcome = executor.request_close_session(handle).result(1.0)
                outcome.result(1.0)
                retained.append(handle)
                weak_outcomes.append(weakref.ref(outcome))
            return retained, weak_outcomes

        retained, weak_outcomes = churn()
        current = service.bind_session_factory(_policy("current", _resource("robots.current"))).open_session()
        with executor._state_lock:
            assert set(executor._sessions) == {root.session_id, current.session_id}
        for handle in retained:
            executor.request_close_session(handle).result(1.0).result(1.0)
            with pytest.raises(ControlSessionError):
                executor.request_heartbeat(handle).result(1.0).result(1.0)
        del handle, retained
        # Move ordinary request-loop temporaries past the last old capability.
        root.heartbeat(1.0).result(1.0)
        gc.collect()
        _wait_until(lambda: all(reference() is None for reference in weak_outcomes))
        current.close(1.0)
        root.close(1.0)
    finally:
        harness.close()


@pytest.mark.parametrize(
    "field,value",
    [
        ("session_id", "session-forged"),
        ("run_id", "other-run"),
        ("opened_generation", 999),
        ("source_id", "forged-source"),
        ("_capability", object()),
    ],
)
def test_completed_receipt_requires_matching_identity_and_issuer(field, value):
    harness = ControlHarness()
    other = ControlHarness()  # same run/session strings, different actual issuer
    try:
        policy = _policy("owner", _resource("robots.franka"))
        handle = harness.executor.request_open_session(policy).result(1.0).result(1.0)
        foreign = other.executor.request_open_session(policy).result(1.0).result(1.0)
        harness.executor.request_close_session(handle).result(1.0).result(1.0)
        harness.runtime.close(timeout=1.0)
        for invalid in (replace(handle, **{field: value}), foreign):
            with pytest.raises(ControlSessionError):
                harness.executor.request_close_session(invalid).result(1.0).result(1.0)
        # An equivalent copy carrying the same authentic bearer is not new authority.
        harness.executor.request_close_session(replace(handle)).result(1.0).result(1.0)
    finally:
        harness.close()
        other.close()


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_real_failed_transport_joins_pending_cleanup_without_hiding_its_failure(cleanup_fails):
    entered, release, callback_done = threading.Event(), threading.Event(), threading.Event()
    callback_reads = []

    class Controller(PassthroughController):
        gated = False

        def reset(self, context):
            if self.gated:
                entered.set()
                assert release.wait(3.0)
            super().reset(context)

        def close(self):
            if cleanup_fails:
                raise RuntimeError("real transport-race controller close failure")
            super().close()

    backend = GatedFailingBackend()
    controller = Controller(
        ControllerDescriptor("joint.passthrough@1", frozenset({"joint.position@1"}), frozenset({"hold"}))
    )
    harness = ControlHarness(
        backend=backend,
        controller_registry=ControllerRegistry(CommandSpaceRegistry.with_builtins(), (controller,)),
    )
    try:
        executor = harness.executor
        handle = executor.request_open_session(_policy("owner", _resource("robots.franka"))).result(1.0).result(1.0)
        backend.fail_next_step = True
        harness.runtime.start(timeout=1.0)
        assert backend.step_entered.wait(1.0)
        outcome = executor.request_close_session(handle).result(1.0)
        assert not outcome.done
        # Read-only transport evidence: a real Runtime ticket is queued behind
        # the physical step, not a fabricated failed ticket/private state.
        watch = next(watch for watch in executor._authority_watches if watch.outcome is outcome)
        with ThreadPoolExecutor(max_workers=1) as worker:

            def callback(_):
                # Diagnostic for the internal forwarding boundary. The actual
                # public close flow above is the independent behavior proof.
                read = worker.submit(lambda: executor.events)
                try:
                    callback_reads.append(bool(read.result(0.5)))
                except TimeoutError:
                    callback_reads.append(False)
                finally:
                    callback_done.set()

            outcome._add_done_callback(callback)
            controller.gated = True
            backend.step_release.set()
            assert entered.wait(1.0)
            try:
                assert watch.runtime_ticket.done
                with pytest.raises(RuntimeFailedError):
                    watch.runtime_ticket.result(0.0)
                assert not outcome.done, "transport failure must not preempt authority cleanup"
            finally:
                release.set()
            harness.runtime.wait_until_terminated(timeout=1.0)
            if cleanup_fails:
                with pytest.raises(ControlServiceError, match="controller lifecycle close failed"):
                    outcome.result(1.0)
                with pytest.raises(ControlServiceError, match="controller lifecycle close failed"):
                    executor.request_close_session(handle).result(1.0).result(1.0)
            else:
                outcome.result(1.0)
                executor.request_close_session(handle).result(1.0).result(1.0)
            assert callback_done.wait(1.0)
            assert callback_reads == [True], "receipt callback ran while executor state was locked"
        assert harness.runtime.failure is not None
        assert "race hostile step" in str(harness.runtime.failure)
    finally:
        backend.step_release.set()
        release.set()
        if cleanup_fails:
            _close_after_proved_cleanup_failure(harness)
        else:
            harness.close()


def test_nested_receipt_publication_waits_for_outer_executor_lock_release():
    # Narrow internal lock-order diagnostic supplements the real public
    # transport/cleanup race. No fabricated Runtime or session state is used.
    harness = ControlHarness()
    callback_reads = []
    try:
        executor = harness.executor
        handle = executor.request_open_session(_policy("owner", _resource("robots.franka"))).result(1.0).result(1.0)
        executor.request_close_session(handle).result(1.0).result(1.0)
        forwarded = ControlOperationTicket("control.close_session")
        with ThreadPoolExecutor(max_workers=1) as worker:

            def callback(_):
                read = worker.submit(lambda: executor.events)
                try:
                    callback_reads.append(bool(read.result(0.5)))
                except TimeoutError:
                    callback_reads.append(False)

            forwarded._add_done_callback(callback)
            with executor._session_cleanup_boundary(), executor._state_lock:
                assert executor._join_session_cleanup(handle, forwarded)
                assert not forwarded.done
                assert callback_reads == []
            forwarded.result(1.0)
            assert callback_reads == [True]
    finally:
        harness.close()


def test_later_global_cleanup_failure_does_not_rewrite_independent_success():
    class Controller(PassthroughController):
        def close(self):
            raise RuntimeError("later unrelated global cleanup failure")

    controller = Controller(
        ControllerDescriptor("joint.passthrough@1", frozenset({"joint.position@1"}), frozenset({"hold"}))
    )
    harness = ControlHarness(
        controller_registry=ControllerRegistry(CommandSpaceRegistry.with_builtins(), (controller,))
    )
    try:
        executor = harness.executor
        finished = (
            executor.request_open_session(_policy("finished", _resource("robots.franka"))).result(1.0).result(1.0)
        )
        pending = executor.request_open_session(_policy("pending", _resource("robots.franka"))).result(1.0).result(1.0)
        executor.request_close_session(finished).result(1.0).result(1.0)
        # No subsequent open/prune may remove the completed peer and make the
        # no-retroactive-failure assertion accidentally vacuous.
        with executor._state_lock:
            assert finished.session_id in executor._sessions
        with pytest.raises(AuthorityParticipantExecutionError):
            harness.runtime.close(timeout=1.0)
        executor.request_close_session(finished).result(1.0).result(1.0)
        with pytest.raises(ControlServiceError, match="controller lifecycle close failed"):
            executor.request_close_session(pending).result(1.0).result(1.0)
    finally:
        _close_after_proved_cleanup_failure(harness)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_full_mailbox_close_rejection_does_not_attest_or_poison_cleanup(asynchronous):
    from tests.unit.control.test_executor_prepare_liveness import _vertical

    entered, release = threading.Event(), threading.Event()

    class Blocking:
        operation = "test.session_cleanup.block"

        def execute(self, backend, context):
            entered.set()
            assert release.wait(3.0)

    class Filler:
        operation = "test.session_cleanup.filler"

        def execute(self, backend, context):
            return None

    runtime, service, _executor, _actuation = _vertical(runtime_options=RuntimeOptions(mailbox_capacity=2))
    try:
        runtime.prepare(timeout=1.0)
        service.start(1.0)
        session = service.bind_session_factory(_policy("owner", _resource("robots.franka"))).open_session()
        blocked = runtime.submit_authority(Blocking())
        assert entered.wait(1.0)
        fillers = []
        for _ in range(3):
            try:
                fillers.append(runtime.submit_authority(Filler()))
            except MailboxFullError:
                break
        else:
            raise AssertionError("bounded real mailbox did not fill")
        with pytest.raises(ControlServiceError, match="MailboxFullError"):
            _close(session, asynchronous)
        assert session.state.value == "open"
        assert not session.closed
        release.set()
        blocked.result(1.0)
        for ticket in fillers:
            ticket.result(1.0)
        session.heartbeat(1.0).result(1.0)
        _close(session, asynchronous)
        assert session.closed
        _close(session, asynchronous)
    finally:
        release.set()
        runtime.close(timeout=1.0)
        service.close(1.0)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_close_timeout_during_actual_physical_completion_can_later_join(asynchronous):
    entered, release = threading.Event(), threading.Event()

    class Actuation(RecordingActuation):
        def apply_terminal(self, resources, policy):
            entered.set()
            assert release.wait(3.0)
            super().apply_terminal(resources, policy)

    harness = ControlHarness(actuation=Actuation())
    try:
        resource = _resource("robots.franka")
        session = ControlService(harness.executor).bind_session_factory(_policy("owner", resource)).open_session()
        submission = session.submit(
            _chunk(session=session, context=session.observe(1.0), resource=resource, chunk_id="physical-completion")
        )
        submission.wait_admitted(1.0)
        harness.runtime.start(timeout=1.0)
        assert entered.wait(1.0)
        with ThreadPoolExecutor(max_workers=1) as worker:

            def close_with_deadline():
                if asynchronous:
                    asyncio.run(session.close_async(0.01))
                else:
                    session.close(0.01)

            pending = worker.submit(close_with_deadline)
            try:
                with pytest.raises(ControlTicketTimeoutError):
                    pending.result(0.25)
                assert not session.closed
            finally:
                release.set()
        result = submission.wait_result(1.0)
        assert result.status is ChunkStatus.SUCCEEDED
        _close(session, asynchronous)
        assert session.closed
        assert submission.wait_result(0.0) == result
        assert harness.executor.lease_count == 0
    finally:
        release.set()
        harness.close()


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_concurrent_public_sync_async_callers_join_one_authority_cleanup(cleanup_fails):
    entered, release = threading.Event(), threading.Event()
    callers = threading.Barrier(4)

    class Controller(PassthroughController):
        close_calls = 0

        def close(self):
            self.close_calls += 1
            entered.set()
            assert release.wait(3.0)
            if cleanup_fails:
                raise RuntimeError("real concurrent controller close failure")

    controller = Controller(
        ControllerDescriptor("joint.passthrough@1", frozenset({"joint.position@1"}), frozenset({"hold"}))
    )
    harness = ControlHarness(
        controller_registry=ControllerRegistry(CommandSpaceRegistry.with_builtins(), (controller,))
    )
    try:
        session = (
            ControlService(harness.executor)
            .bind_session_factory(_policy("owner", _resource("robots.franka")))
            .open_session()
        )
        with ThreadPoolExecutor(max_workers=4) as worker:
            shutdown = worker.submit(harness.runtime.close, timeout=2.0)
            assert entered.wait(1.0)

            def close(asynchronous):
                callers.wait(1.0)
                try:
                    _close(session, asynchronous)
                except ControlServiceError as error:
                    return error.failure
                return None

            pending = [worker.submit(close, asynchronous) for asynchronous in (False, True, False)]
            callers.wait(1.0)
            _wait_until(lambda: session.state.value == "closing")
            assert not session.closed
            release.set()
            if cleanup_fails:
                with pytest.raises(AuthorityParticipantExecutionError):
                    shutdown.result(2.0)
            else:
                shutdown.result(2.0)
            outcomes = [waiter.result(2.0) for waiter in pending]
        assert controller.close_calls == 1
        if cleanup_fails:
            assert all(outcome == outcomes[0] for outcome in outcomes)
            assert outcomes[0] is not None
            assert "controller lifecycle close failed" in str(outcomes[0])
            assert not session.closed
        else:
            assert outcomes == [None, None, None]
            assert session.closed
    finally:
        release.set()
        if cleanup_fails:
            _close_after_proved_cleanup_failure(harness)
        else:
            harness.close()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("rollback_fails", [False, True])
def test_public_acquire_rollback_preserves_cleanup_failure_but_not_ordinary_work_failure(rollback_fails, asynchronous):
    events = []

    class First(PassthroughController):
        owned = None

        def acquire(self, context):
            self.owned = tempfile.TemporaryFile()  # noqa: SIM115 - owned until controller release/close
            events.append("first.acquire")

        def release(self, context):
            events.append("first.release")
            if rollback_fails:
                raise RuntimeError("real acquire rollback release failure")
            self.owned.close()

        def close(self):
            events.append("first.close")
            if self.owned is not None:
                self.owned.close()

    class Second(PassthroughController):
        def acquire(self, context):
            events.append("second.acquire")
            raise RuntimeError("ordinary controller acquire work failure")

    first = First(ControllerDescriptor("test.first@1", frozenset({"joint.position@1"}), frozenset({"hold"})))
    second = Second(ControllerDescriptor("test.second@1", frozenset({"joint.position@1"}), frozenset({"hold"})))
    harness = ControlHarness(
        controller_registry=ControllerRegistry(CommandSpaceRegistry.with_builtins(), (first, second))
    )
    try:
        left, right = _resource("robots.left"), _resource("robots.right")
        policy = replace(_policy("owner", left), allowed_resources=ResourceSet((left, right)))
        session = ControlService(harness.executor).bind_session_factory(policy).open_session()
        basis = session.observe(1.0)
        a = _chunk(session=session, context=basis, resource=left, controller="test.first@1", chunk_id="rollback")
        b = _chunk(session=session, context=basis, resource=right, controller="test.second@1", chunk_id="rollback")
        chunk = replace(a, tracks=(replace(a.tracks[0], track_id="a"), replace(b.tracks[0], track_id="b")))
        submitted = session.submit(chunk)
        submitted.wait_admitted(1.0)
        harness.runtime.start(timeout=1.0)
        harness.runtime.wait_until_terminated(timeout=1.0)
        assert events == ["first.acquire", "second.acquire", "first.release", "first.close"]
        # Later global cleanup really closed the resource, but cannot erase a
        # previous failed required release. This is not a retained-file claim.
        assert first.owned is not None and first.owned.closed
        result = submitted.wait_result(1.0)
        assert result.status is ChunkStatus.FAILED
        assert harness.runtime.failure is not None
        for _ in range(2):
            if rollback_fails:
                with pytest.raises(ControlServiceError, match="real acquire rollback release failure"):
                    _close(session, asynchronous)
                assert not session.closed
            else:
                _close(session, asynchronous)
                assert session.closed
                assert "ordinary controller acquire work failure" in str(harness.runtime.failure)
        assert submitted.wait_result(0.0) == result
    finally:
        harness.close()
