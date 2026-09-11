from __future__ import annotations

import asyncio
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest
from tests.unit.control.test_executor_faults import (
    DependencyProvider,
    DeterministicBackend,
    LivenessClock,
    RecordingActuation,
    _chunk,
    _policy,
    _resource,
)

from fastsim.control import ControlService
from fastsim.control.authority import ControlAuthorityDriver
from fastsim.control.controllers import default_passthrough_registry
from fastsim.control.errors import ControlGenerationError, ControlRuntimeClosedError, ControlServiceError
from fastsim.control.executor import ControlChunkExecutor
from fastsim.runtime import (
    InvalidRuntimeStateError,
    MailboxFullError,
    RuntimeKernel,
    RuntimeOptions,
)


def _vertical(
    *, backend=None, observer=None, runtime_options=None, plan=None, run_id="prepare-tests", capabilities=None,
    monotonic_ns=time.monotonic_ns, start_observer=None,
):
    holder = {}

    def submit(command):
        try:
            ticket = holder["runtime"].submit_authority(command)
        except BaseException as error:
            if observer is not None:
                observer(command.operation, error)
            raise
        if observer is not None:
            observer(command.operation, ticket)
        return ticket

    executor = ControlChunkExecutor(
        run_id,
        controller_registry=default_passthrough_registry(),
        dependency_provider=DependencyProvider(),
        authority_submitter=submit,
        capability_provider=capabilities,
        monotonic_ns=monotonic_ns,
    )
    actuation = RecordingActuation()
    runtime = RuntimeKernel(
        plan or SimpleNamespace(runtime={"seed": 0, "physics_hz": 100.0}),
        backend or DeterministicBackend(),
        run_id=run_id,
        options=runtime_options,
        authority_participants=(ControlAuthorityDriver(executor, actuation).participant_spec(),),
    )
    holder["runtime"] = runtime
    class ObservedControlService(ControlService):
        def start(self, timeout=None):
            result = super().start(timeout)
            if start_observer is not None:
                start_observer()
            return result

    return runtime, ObservedControlService(executor), executor, actuation


def _open_and_execute(runtime, service, actuation):
    resource = _resource("robots.franka")
    session = service.bind_session_factory(_policy("owner", resource)).open_session()
    context = session.observe(1.0)
    session.heartbeat(1.0).result(1.0)
    submission = session.submit(_chunk(session=session, context=context, resource=resource, chunk_id="prepared"))
    submission.wait_admitted(1.0)
    runtime.start(timeout=1.0)
    assert submission.wait_result(1.0).status.value == "succeeded"
    assert actuation.frames
    session.close(1.0)


def _assert_coordination_stopped(executor):
    # Runtime shutdown and coordination termination are separate public
    # lifecycle completions. Do not mistake a queued no-op start for an
    # authority command, or require both threads to finish simultaneously.
    deadline = time.monotonic() + 1.0
    while not executor.closed and time.monotonic() < deadline:
        threading.Event().wait(0.001)
    assert executor.closed
    with pytest.raises(ControlRuntimeClosedError):
        executor.request_start().result(1.0)


@pytest.mark.parametrize("poll_count", [1, 3])
def test_new_rejection_keeps_coordination_until_prepare_and_real_execution(poll_count):
    reached = threading.Event()
    failures = []

    def observe(operation, result):
        if (
            operation == "control.open_session"
            and isinstance(result, InvalidRuntimeStateError)
            and result.current_state == "new"
        ):
            failures.append(time.monotonic())
            if len(failures) >= poll_count:
                reached.set()

    runtime, service, executor, actuation = _vertical(observer=observe)
    try:
        service.start(1.0)
        # Idle liveness polls are now silent. Explicit session requests still
        # exercise Runtime's real NEW rejection and leave coordination usable.
        for _ in range(poll_count):
            admission = executor.request_open_session(_policy("early", _resource("robots.franka"))).result(1.0)
            with pytest.raises(ControlServiceError):
                admission.result(1.0)
        assert reached.is_set(), "coordination stopped after its first NEW rejection"
        assert not any(event.details.get("operation") == "control.expire_liveness" for event in runtime.event_history)
        runtime.prepare(timeout=1.0)
        _open_and_execute(runtime, service, actuation)
    finally:
        runtime.close(timeout=1.0)
        service.close(1.0)


@pytest.mark.parametrize("fail_prepare", [False, True])
def test_slow_preparing_and_prepare_failure_preserve_runtime_admission_rules(fail_prepare):
    entered, release, accepted = (threading.Event() for _ in range(3))

    class Backend(DeterministicBackend):
        def prepare(self, plan, *, seed):
            entered.set()
            assert release.wait(3.0)
            if fail_prepare:
                raise RuntimeError("real backend prepare failure")
            return super().prepare(plan, seed=seed)

    def observe(operation, result):
        if operation == "control.open_session" and not isinstance(result, BaseException):
            accepted.set()

    runtime, service, executor, actuation = _vertical(backend=Backend(), observer=observe)
    try:
        with ThreadPoolExecutor(max_workers=1) as workers:
            prepare = workers.submit(runtime.prepare, timeout=2.0)
            assert entered.wait(1.0)
            service.start(1.0)
            admission = executor.request_open_session(_policy("preparing", _resource("robots.franka"))).result(1.0)
            try:
                assert accepted.is_set(), "PREPARING must still use Runtime's normal queue admission"
                assert not admission.done
            finally:
                release.set()
            if fail_prepare:
                with pytest.raises(RuntimeError, match="real backend prepare failure"):
                    prepare.result(2.0)
                with pytest.raises(ControlServiceError):
                    admission.result(1.0)
                # A failed prepare never attached the control participant;
                # composition must close the service it started independently.
                service.close(1.0)
                _assert_coordination_stopped(executor)
            else:
                prepare.result(2.0)
                # This mutation entered in generation 0. Preparing advances to
                # generation 1; the normal generation fence must still reject it.
                with pytest.raises(ControlGenerationError, match="generation 0"):
                    admission.result(1.0)
                _open_and_execute(runtime, service, actuation)
    finally:
        release.set()
        runtime.close(timeout=1.0)
        service.close(1.0)


@pytest.mark.parametrize("terminal", ["stop", "close"])
def test_terminal_runtime_still_rejects_control_after_startup(terminal):
    runtime, service, executor, _actuation = _vertical()
    try:
        runtime.prepare(timeout=1.0)
        service.start(1.0)
        getattr(runtime, terminal)(timeout=1.0)
        _assert_coordination_stopped(executor)
    finally:
        runtime.close(timeout=1.0)
        service.close(1.0)


def test_explicit_control_close_before_prepare_still_terminates():
    rejected = threading.Event()

    def observe(operation, result):
        if operation == "control.open_session" and isinstance(result, InvalidRuntimeStateError):
            rejected.set()

    runtime, service, executor, _actuation = _vertical(observer=observe)
    try:
        service.start(1.0)
        admission = executor.request_open_session(_policy("early-close", _resource("robots.franka"))).result(1.0)
        with pytest.raises(ControlServiceError):
            admission.result(1.0)
        assert rejected.is_set()
        service.close(1.0)
        with pytest.raises(ControlRuntimeClosedError):
            executor.request_start().result(1.0)
    finally:
        runtime.close(timeout=1.0)
        service.close(1.0)


@pytest.mark.parametrize("close_while_full", [False, True])
def test_full_runtime_mailbox_retains_retry_and_real_close_failure(close_while_full):
    entered, release, full, retried = (threading.Event() for _ in range(4))
    retries = []

    class BlockingCommand:
        operation = "test.block"

        def execute(self, backend, context):
            entered.set()
            assert release.wait(3.0)

    class Filler:
        operation = "test.filler"

        def execute(self, backend, context):
            return None

    def observe(operation, result):
        if operation == "control.expire_liveness":
            if isinstance(result, MailboxFullError):
                full.set()
            elif not isinstance(result, BaseException):
                retries.append(result)
                retried.set()

    clock = LivenessClock()
    runtime, service, executor, _actuation = _vertical(
        observer=observe, runtime_options=RuntimeOptions(mailbox_capacity=1), monotonic_ns=clock,
    )
    try:
        runtime.prepare(timeout=1.0)
        service.start(1.0)
        policy = replace(_policy("expiring", _resource("robots.franka")), heartbeat_timeout_wall_s=1.0)
        session = service.bind_session_factory(policy).open_session()
        blocked = runtime.submit_authority(BlockingCommand())
        assert entered.wait(1.0)
        filler = runtime.submit_authority(Filler())
        clock.now_ns += 1_000_000_000  # A real acquired session deadline is due.
        assert full.wait(1.0)
        if close_while_full:
            with pytest.raises(ControlServiceError, match="MailboxFullError"):
                service.close(1.0)
        release.set()
        blocked.result(1.0)
        filler.result(1.0)
        if not close_while_full:
            assert retried.wait(1.0)
            retries[0].result(1.0)
            assert any(
                event.kind.value == "session_closed" and event.session_id == session.session_id
                and event.details.get("reason") == "heartbeat_expired"
                for event in executor.events
            )
            session.close(1.0)
            assert not executor.closed
            service.start(1.0)
    finally:
        release.set()
        runtime.close(timeout=1.0)
        service.close(1.0)


def test_actual_application_prepare_then_public_control_state_survives_new_barrier():
    from tests.unit.application.test_application_planning_provider_live import _EasyVerticalCapabilities, _planning_plan

    from fastsim.api.application import _application_plan
    from fastsim.control import ActuatorResource
    from fastsim.runtime import RuntimeService

    started = threading.Event()

    class DelayedRuntime(RuntimeService):
        def prepare(self, timeout=None):
            assert started.is_set(), "Application did not start control before calling Runtime.prepare"
            return super().prepare(timeout)

    class Capabilities(_EasyVerticalCapabilities):
        resources = (ActuatorResource("robots.arm", "arm"),)

    class Bundle:
        planning_raw = None
        recording_capture = None

        def __init__(self, plan, run_id):
            self.diagnostics = {}

            kernel, self.control, _executor, _actuation = _vertical(
                plan=plan, run_id=run_id, capabilities=Capabilities(), start_observer=started.set,
            )
            self.runtime = DelayedRuntime(kernel)

        def close(self, timeout=None):
            self.runtime.close(timeout)
            self.control.close(timeout)

    async def scenario():
        # Only the existing backend/bundle factory seam is injected. The public
        # Application, composition, Runtime, Control and broker remain real.
        app = _application_plan(
            _planning_plan(plugins={}, precedence=[]),
            runtime_bundle_factory=lambda plan, *, run_id, **kwargs: Bundle(plan, run_id),
        )
        try:
            await app.open()
            assert (await app.prepare(timeout=2.0)).state.value == "ready"
            assert (await app.control.state(timeout=2.0)).generation == 1
        finally:
            primary = sys.exc_info()[1]
            try:
                await app.close(timeout=2.0)
            except BaseException as error:
                if primary is not None:
                    raise BaseExceptionGroup("Application operation and cleanup", [primary, error]) from None
                raise

    asyncio.run(scenario())
