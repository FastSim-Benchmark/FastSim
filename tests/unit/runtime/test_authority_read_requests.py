from __future__ import annotations

import gc
import inspect
import threading
import time
import weakref
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

import fastsim.runtime as runtime_api
from fastsim.api.frames import FrameQueryError, FrameQueryErrorCode
from fastsim.api.geometry import SceneGeometryError, SceneGeometryErrorCode
from fastsim.api.scene import SceneQueryError, SceneQueryErrorCode
from fastsim.runtime import (
    BackendTick,
    MailboxFullError,
    MailboxOverflowPolicy,
    MailboxSubmitTimeoutError,
    RuntimeFailedError,
    RuntimeGenerationChangedError,
    RuntimeInvariantError,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeService,
    RuntimeSnapshot,
    RuntimeState,
    TicketCancelledError,
    TicketExpiredError,
    TicketState,
)
from fastsim.runtime._authority_reads import (
    _AUTHORITY_READ_EXCEPTION_TEXT_FALLBACK,
    _AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES,
    _AUTHORITY_READ_OPERATION_UTF8_BYTES,
    _AuthorityReadFailure,
    _AuthorityReadFailureKind,
    _AuthorityReadOutcome,
    _AuthorityReadSuccess,
    _ExpectedAuthorityReadFailure,
)


def _plan() -> SimpleNamespace:
    return SimpleNamespace(runtime={"seed": 41, "physics_hz": 100.0})


class _Backend:
    def __init__(self, trace: list[str] | None = None) -> None:
        self.tick = 0
        self.sim_time = 0.0
        self.trace = trace
        self.close_count = 0
        self.read_count = 0
        self.authority_thread_ids: list[int] = []

    def _record_thread(self) -> None:
        self.authority_thread_ids.append(threading.get_ident())

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        self._record_thread()
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        self._record_thread()
        self.tick = 0
        self.sim_time = 0.0
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        self._record_thread()
        self.tick += 1
        self.sim_time = self.tick * 0.01
        if self.trace is not None:
            self.trace.append(f"physics:{self.tick}")
        return BackendTick(self.tick, self.sim_time)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        raise AssertionError("authority-read tests register no observation providers")

    def close(self) -> None:
        self._record_thread()
        self.close_count += 1


def _kernel(
    backend: _Backend,
    *,
    mailbox_capacity: int = 64,
    mailbox_batch_limit: int = 64,
    overflow: MailboxOverflowPolicy = MailboxOverflowPolicy.REJECT_NEW,
    submit_timeout: float = 0.1,
    step_pacing_seconds: float | None = None,
) -> RuntimeKernel:
    return RuntimeKernel(
        _plan(),
        backend,
        options=RuntimeOptions(
            mailbox_capacity=mailbox_capacity,
            mailbox_batch_limit=mailbox_batch_limit,
            mailbox_overflow_policy=overflow,
            mailbox_submit_timeout_seconds=submit_timeout,
            step_pacing_seconds=step_pacing_seconds,
        ),
    )


@dataclass
class _Read:
    value: object
    name: str = "tests.authority_read"
    entered: threading.Event | None = None
    release: threading.Event | None = None
    trace: list[str] | None = None
    contexts: list[RuntimeSnapshot] | None = None
    thread_ids: list[int] | None = None

    @property
    def operation(self) -> str:
        return self.name

    def execute(self, backend: _Backend, context: RuntimeSnapshot) -> object:
        backend.read_count += 1
        backend._record_thread()
        if self.contexts is not None:
            self.contexts.append(context)
        if self.thread_ids is not None:
            self.thread_ids.append(threading.get_ident())
        if self.trace is not None:
            self.trace.append("read")
        if self.entered is not None:
            self.entered.set()
        if self.release is not None and not self.release.wait(2.0):
            raise TimeoutError("test authority read gate timed out")
        return self.value


@dataclass
class _Mutation:
    trace: list[str]

    @property
    def operation(self) -> str:
        return "tests.mutation"

    def execute(self, backend: _Backend, context: object) -> str:
        self.trace.append("mutation")
        return "mutation"


def _resolved_value(runtime: RuntimeKernel, outcome: _AuthorityReadOutcome[object]) -> object:
    resolved = outcome.resolve(runtime.snapshot)
    assert isinstance(resolved, _AuthorityReadSuccess)
    return resolved.value


def _assert_portable_utf8(text: object, *, byte_limit: int) -> None:
    assert type(text) is str
    assert text
    assert "\x00" not in text
    assert not any(0xD800 <= ord(character) <= 0xDFFF for character in text)
    assert len(text.encode("utf-8")) <= byte_limit


def test_authority_read_uses_bounded_shared_mailbox_and_rejects_overflow() -> None:
    backend = _Backend()
    runtime = _kernel(backend, mailbox_capacity=1)
    runtime.prepare(1)
    entered = threading.Event()
    release = threading.Event()
    blocker = runtime.submit_authority_read(_Read("first", entered=entered, release=release))
    assert entered.wait(1)
    queued = runtime.submit_authority_read(_Read("second"))
    with pytest.raises(MailboxFullError, match=r"1 requests"):
        runtime.submit_authority_read(_Read("rejected"))
    assert runtime.mailbox_size == 1
    release.set()
    assert _resolved_value(runtime, blocker.result(1)) == "first"
    assert _resolved_value(runtime, queued.result(1)) == "second"
    assert backend.read_count == 2
    runtime.close(1)


def test_authority_read_blocking_overflow_honors_submit_timeout() -> None:
    backend = _Backend()
    runtime = _kernel(
        backend,
        mailbox_capacity=1,
        overflow=MailboxOverflowPolicy.BLOCK_WITH_TIMEOUT,
        submit_timeout=0.02,
    )
    runtime.prepare(1)
    entered = threading.Event()
    release = threading.Event()
    blocker = runtime.submit_authority_read(_Read("first", entered=entered, release=release))
    assert entered.wait(1)
    queued = runtime.submit_authority_read(_Read("second"))
    started = time.monotonic()
    with pytest.raises(MailboxSubmitTimeoutError):
        runtime.submit_authority_read(_Read("rejected"))
    assert 0.015 <= time.monotonic() - started < 0.2
    release.set()
    assert _resolved_value(runtime, blocker.result(1)) == "first"
    assert _resolved_value(runtime, queued.result(1)) == "second"
    runtime.close(1)


def test_running_read_executes_before_next_mutation_barrier_on_authority_thread() -> None:
    trace: list[str] = []
    backend = _Backend(trace)
    runtime = _kernel(backend, step_pacing_seconds=0.002)
    submitted = threading.Event()
    read_tickets = []
    mutation_tickets = []
    read_contexts: list[RuntimeSnapshot] = []
    read_thread_ids: list[int] = []

    def before_step(event) -> None:
        trace.append(f"before-step:{event.tick + 1}")

    def after_step(event) -> None:
        if event.tick != 1 or submitted.is_set():
            return
        trace.append("after-step:1")
        read_tickets.append(
            runtime.submit_authority_read(
                _Read("value", trace=trace, contexts=read_contexts, thread_ids=read_thread_ids)
            )
        )
        mutation_tickets.append(runtime.submit_authority(_Mutation(trace)))
        submitted.set()

    runtime.add_callback(runtime_api.RuntimeEventKind.BEFORE_STEP, before_step)
    runtime.add_callback(runtime_api.RuntimeEventKind.AFTER_STEP, after_step)
    runtime.prepare(1)
    runtime.start(1)
    assert submitted.wait(1)
    assert _resolved_value(runtime, read_tickets[0].result(1)) == "value"
    assert mutation_tickets[0].result(1) == "mutation"
    runtime.pause(1)
    positions = {
        value: trace.index(value) for value in ("after-step:1", "read", "before-step:2", "mutation", "physics:2")
    }
    assert positions["after-step:1"] < positions["read"] < positions["before-step:2"]
    assert positions["before-step:2"] < positions["mutation"] < positions["physics:2"]
    assert read_contexts[0].state is RuntimeState.RUNNING
    assert read_thread_ids == [runtime.authority_thread_id]
    assert not runtime._pending_mutations
    runtime.close(1)


def test_queued_read_and_completed_outcome_both_fail_closed_across_reset() -> None:
    backend = _Backend()
    runtime = _kernel(backend)
    runtime.prepare(1)
    entered = threading.Event()
    release = threading.Event()
    first = runtime.submit_authority_read(_Read("generation-one", entered=entered, release=release))
    assert entered.wait(1)
    reset = runtime.request_reset()
    stale_request = runtime.submit_authority_read(_Read("must-not-run"))
    release.set()
    first_outcome = first.result(1)
    assert first_outcome.generation == 1
    assert reset.result(1).generation == 2
    with pytest.raises(RuntimeGenerationChangedError, match="authority read"):
        stale_request.result(1)
    assert stale_request.state is TicketState.FAILED
    assert backend.read_count == 1
    stale_result = first_outcome.resolve(runtime.snapshot)
    assert isinstance(stale_result, _AuthorityReadFailure)
    assert stale_result.kind is _AuthorityReadFailureKind.STALE_GENERATION
    runtime.close(1)


def test_generation_pin_does_not_change_existing_mutation_stale_error_semantics() -> None:
    backend = _Backend()
    runtime = _kernel(backend)
    entered = threading.Event()
    release = threading.Event()
    try:
        runtime.prepare(1)
        blocker = runtime.submit_authority_read(_Read("blocker", entered=entered, release=release))
        assert entered.wait(1)
        reset = runtime.request_reset()
        stale_mutation = runtime.submit_authority(_Mutation([]))
        release.set()
        assert blocker.result(1).generation == 1
        assert reset.result(1).generation == 2
        with pytest.raises(RuntimeGenerationChangedError) as captured:
            stale_mutation.result(1)
        assert str(captured.value) == (
            "mutation 'tests.mutation' was accepted in generation 1 but current generation is 2"
        )
    finally:
        release.set()
        runtime.close(2)


def test_deadline_and_cancellation_settle_without_executing_read() -> None:
    backend = _Backend()
    runtime = _kernel(backend)
    runtime.prepare(1)
    entered = threading.Event()
    release = threading.Event()
    blocker = runtime.submit_authority_read(_Read("blocker", entered=entered, release=release))
    assert entered.wait(1)
    expiring = runtime.submit_authority_read(_Read("expired"), execute_deadline_seconds=0.01)
    cancelled = runtime.submit_authority_read(_Read("cancelled"))
    assert cancelled.cancel() is True
    time.sleep(0.02)
    release.set()
    assert _resolved_value(runtime, blocker.result(1)) == "blocker"
    with pytest.raises(TicketExpiredError):
        expiring.result(1)
    with pytest.raises(TicketCancelledError):
        cancelled.result(1)
    assert backend.read_count == 1
    assert runtime.state is RuntimeState.READY
    runtime.close(1)


def test_running_synchronous_read_is_not_falsely_advertised_as_preemptible() -> None:
    backend = _Backend()
    runtime = _kernel(backend)
    runtime.prepare(1)
    entered = threading.Event()
    release = threading.Event()
    running = runtime.submit_authority_read(_Read("value", entered=entered, release=release))
    assert entered.wait(1)
    assert running.state is TicketState.RUNNING
    assert running.cancel() is False
    release.set()
    assert _resolved_value(runtime, running.result(1)) == "value"
    runtime.close(1)


class _HostileExpectedError(Exception):
    def __str__(self) -> str:
        return "x" * 100_000


class _UnprintableExpectedError(Exception):
    def __str__(self) -> str:
        raise AssertionError("hostile expected failure string")


class _PortableTextExpectedError(Exception):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

    def __str__(self) -> str:
        return self.text


_raising_mro_descriptor_reads: list[str] = []


class _RaisingMroMeta(type):
    @property
    def __mro__(cls):
        _raising_mro_descriptor_reads.append(cls.__name__)
        raise AssertionError("metaclass __mro__ descriptor must not execute")


class _RaisingMroExpectedError(Exception, metaclass=_RaisingMroMeta):
    pass


_forged_mro_descriptor_reads: list[str] = []


class _ForgedMroMeta(type):
    @property
    def __mro__(cls):
        _forged_mro_descriptor_reads.append(cls.__name__)
        return [cls, BaseException, object]


class _ForgedMroObject(metaclass=_ForgedMroMeta):
    pass


class _ExpectedFailureRead:
    operation = "tests.expected_failure"

    def __init__(
        self,
        source_ref: list[weakref.ReferenceType[BaseException]],
        signal_ref: list[weakref.ReferenceType[BaseException]],
    ) -> None:
        self._source_ref = source_ref
        self._signal_ref = signal_ref

    def execute(self, backend: _Backend, context: object) -> object:
        try:
            source = _HostileExpectedError()
            self._source_ref.append(weakref.ref(source))
            raise source
        except _HostileExpectedError as error:
            failure = _AuthorityReadFailure.from_exception(_AuthorityReadFailureKind.LOOKUP, error)
            signal = _ExpectedAuthorityReadFailure(failure)
            self._signal_ref.append(weakref.ref(signal))
            raise signal from error


def test_expected_typed_failure_is_bounded_detached_and_does_not_fail_runtime() -> None:
    backend = _Backend()
    runtime = _kernel(backend)
    runtime.prepare(1)
    source_ref: list[weakref.ReferenceType[BaseException]] = []
    signal_ref: list[weakref.ReferenceType[BaseException]] = []
    outcome = runtime.submit_authority_read(_ExpectedFailureRead(source_ref, signal_ref)).result(1)
    assert outcome.succeeded is False
    assert outcome.failure is not None
    assert outcome.failure.kind is _AuthorityReadFailureKind.LOOKUP
    assert outcome.failure.message == f"{'x' * 4093}…"
    _assert_portable_utf8(
        outcome.failure.message,
        byte_limit=_AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES,
    )
    resolved = outcome.resolve(runtime.snapshot)
    assert resolved is outcome.failure
    gc.collect()
    assert source_ref[0]() is None
    assert signal_ref[0]() is None
    assert runtime.state is RuntimeState.READY
    assert runtime.failure is None
    assert backend.close_count == 0
    runtime.close(1)


def test_expected_failure_text_is_bounded_even_when_direct_or_unprintable() -> None:
    direct = _AuthorityReadFailure(_AuthorityReadFailureKind.REPRESENTATION, "y" * 100_000)
    unprintable = _AuthorityReadFailure.from_exception(
        _AuthorityReadFailureKind.UNAVAILABLE,
        _UnprintableExpectedError(),
    )
    assert direct.message == f"{'y' * 4093}…"
    _assert_portable_utf8(direct.message, byte_limit=_AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES)
    assert unprintable.message == "<unprintable exception>"


def _assert_maps_to_all_public_read_errors(message: str) -> None:
    mapped = (
        SceneQueryError(SceneQueryErrorCode.ENTITY_NOT_FOUND, message),
        FrameQueryError(FrameQueryErrorCode.FRAME_NOT_FOUND, message),
        SceneGeometryError(SceneGeometryErrorCode.GEOMETRY_NOT_FOUND, message),
    )
    for error in mapped:
        _assert_portable_utf8(error.message, byte_limit=_AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES)


@pytest.mark.parametrize(
    "message",
    [
        pytest.param("a" * 4096, id="ascii-exact-byte-boundary"),
        pytest.param("é" * 2048, id="two-byte-exact-boundary"),
        pytest.param("😀" * 1024, id="four-byte-exact-boundary"),
    ],
)
def test_failure_preserves_exact_portable_text_at_utf8_byte_boundary(message: str) -> None:
    failure = _AuthorityReadFailure(_AuthorityReadFailureKind.LOOKUP, message)
    assert failure.message == message
    _assert_portable_utf8(failure.message, byte_limit=_AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES)
    assert len(failure.message.encode("utf-8")) == _AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES
    _assert_maps_to_all_public_read_errors(failure.message)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        pytest.param("a" * 4097, f"{'a' * 4093}…", id="ascii-over-boundary"),
        pytest.param(
            f"{'😀' * 1023}étail",
            f"{'😀' * 1023}…",
            id="multibyte-codepoint-boundary",
        ),
        pytest.param(
            f"{'😀' * 1023}a😀",
            f"{'😀' * 1023}a…",
            id="multibyte-exact-result-budget",
        ),
    ],
)
def test_failure_truncates_deterministically_at_codepoint_boundary(message: str, expected: str) -> None:
    failure = _AuthorityReadFailure(_AuthorityReadFailureKind.REPRESENTATION, message)
    assert failure.message == expected
    _assert_portable_utf8(failure.message, byte_limit=_AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES)
    _assert_maps_to_all_public_read_errors(failure.message)


def test_failure_truncates_huge_text_without_oversized_result() -> None:
    failure = _AuthorityReadFailure(_AuthorityReadFailureKind.INTEGRITY, "z" * 1_000_000)
    assert failure.message == f"{'z' * 4093}…"
    _assert_portable_utf8(failure.message, byte_limit=_AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES)


@pytest.mark.parametrize(
    "message",
    [
        pytest.param("", id="empty"),
        pytest.param("before\x00after", id="nul"),
        pytest.param("before\ud800after", id="lone-surrogate"),
        pytest.param(f"{'x' * 100_000}\x00", id="nul-after-truncation-boundary"),
        pytest.param(f"{'x' * 100_000}\udfff", id="surrogate-after-truncation-boundary"),
    ],
)
def test_direct_failure_rejects_empty_or_nonportable_text(message: str) -> None:
    with pytest.raises(ValueError):
        _AuthorityReadFailure(_AuthorityReadFailureKind.LOOKUP, message)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("", id="empty"),
        pytest.param("before\x00after", id="nul"),
        pytest.param("before\ud800after", id="lone-surrogate"),
    ],
)
def test_exception_derived_nonportable_text_uses_detached_safe_fallback(text: str) -> None:
    source = _PortableTextExpectedError(text)
    source_ref = weakref.ref(source)
    failure = _AuthorityReadFailure.from_exception(_AuthorityReadFailureKind.UNAVAILABLE, source)
    source = None
    gc.collect()
    assert failure.message == _AUTHORITY_READ_EXCEPTION_TEXT_FALLBACK
    _assert_portable_utf8(failure.message, byte_limit=_AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES)
    _assert_maps_to_all_public_read_errors(failure.message)
    assert source_ref() is None


class _ConstructorGraphProbe:
    def __str__(self) -> str:
        raise AssertionError("failure validation must not render rejected constructor input")


def _capture_failure_constructor_error(kind: object, message: object) -> BaseException:
    try:
        _AuthorityReadFailure(kind, message)  # type: ignore[arg-type]
    except (TypeError, ValueError) as error:
        kind = None
        message = None
        return error
    raise AssertionError("invalid failure constructor input was accepted")


def _capture_from_exception_kind_error(kind: object, source: BaseException) -> BaseException:
    try:
        _AuthorityReadFailure.from_exception(kind, source)  # type: ignore[arg-type]
    except TypeError as error:
        kind = None
        source = None  # type: ignore[assignment]
        return error
    raise AssertionError("invalid failure kind was accepted")


def test_failure_constructor_rejections_do_not_retain_hostile_input_graphs() -> None:
    invalid_kind = _ConstructorGraphProbe()
    invalid_kind_ref = weakref.ref(invalid_kind)
    kind_error = _capture_failure_constructor_error(invalid_kind, "portable")
    invalid_kind = None

    invalid_message = _ConstructorGraphProbe()
    invalid_message_ref = weakref.ref(invalid_message)
    message_error = _capture_failure_constructor_error(_AuthorityReadFailureKind.LOOKUP, invalid_message)
    invalid_message = None

    source = _PortableTextExpectedError("must not render")
    source_sidecar = _ConstructorGraphProbe()
    source.sidecar = source_sidecar
    source_ref = weakref.ref(source)
    sidecar_ref = weakref.ref(source_sidecar)
    from_exception_kind = _ConstructorGraphProbe()
    from_exception_kind_ref = weakref.ref(from_exception_kind)
    from_exception_error = _capture_from_exception_kind_error(from_exception_kind, source)
    source = None
    source_sidecar = None
    from_exception_kind = None

    gc.collect()
    for error in (kind_error, message_error, from_exception_error):
        assert error.__cause__ is None
        assert error.__context__ is None
    assert invalid_kind_ref() is None
    assert invalid_message_ref() is None
    assert source_ref() is None
    assert sidecar_ref() is None
    assert from_exception_kind_ref() is None


def test_expected_failure_uses_unbound_mro_without_executing_raising_descriptor() -> None:
    _raising_mro_descriptor_reads.clear()
    source = _RaisingMroExpectedError("detached")
    source_ref = weakref.ref(source)
    failure = _AuthorityReadFailure.from_exception(_AuthorityReadFailureKind.LOOKUP, source)
    source = None
    gc.collect()
    assert failure.message == "detached"
    assert _raising_mro_descriptor_reads == []
    assert source_ref() is None


def test_forged_success_mro_is_rejected_without_retaining_input_graph() -> None:
    _forged_mro_descriptor_reads.clear()
    source = _ForgedMroObject()
    source_ref = weakref.ref(source)
    with pytest.raises(TypeError, match="requires an exception") as captured:
        _AuthorityReadFailure.from_exception(_AuthorityReadFailureKind.LOOKUP, source)  # type: ignore[arg-type]
    source = None
    gc.collect()
    assert _forged_mro_descriptor_reads == []
    assert captured.value.__cause__ is None
    assert captured.value.__context__ is None
    assert source_ref() is None


class _UnexpectedFailureRead:
    operation = "tests.unexpected_failure"

    def execute(self, backend: _Backend, context: object) -> object:
        raise RuntimeInvariantError("broken authority-read invariant")


def test_unexpected_read_failure_remains_runtime_fatal() -> None:
    backend = _Backend()
    runtime = _kernel(backend)
    runtime.prepare(1)
    ticket = runtime.submit_authority_read(_UnexpectedFailureRead())
    with pytest.raises(RuntimeInvariantError, match="broken authority-read invariant"):
        ticket.result(1)
    runtime.wait_until_terminated(1)
    assert runtime.state is RuntimeState.FAILED
    assert runtime.failure_operation == "tests.unexpected_failure"
    assert backend.close_count == 1
    runtime.close(1)
    assert runtime.state is RuntimeState.CLOSED


def test_terminal_cleanup_fails_queued_read_without_backend_execution() -> None:
    backend = _Backend()
    runtime = _kernel(backend, mailbox_batch_limit=1)
    runtime.prepare(1)
    entered = threading.Event()
    release = threading.Event()
    blocker = runtime.submit_authority_read(_Read("blocker", entered=entered, release=release))
    assert entered.wait(1)
    queued = runtime.submit_authority_read(_Read("queued"))
    close_results: list[object] = []
    close_errors: list[BaseException] = []

    def close_runtime() -> None:
        try:
            close_results.append(runtime.close(2))
        except BaseException as error:
            close_errors.append(error)

    closer = threading.Thread(target=close_runtime)
    closer.start()
    deadline = time.monotonic() + 1
    while runtime.terminal_operation != "close" and time.monotonic() < deadline:
        time.sleep(0.001)
    assert runtime.terminal_operation == "close"
    release.set()
    assert _resolved_value(runtime, blocker.result(1)) == "blocker"
    with pytest.raises(RuntimeFailedError, match="runtime terminated"):
        queued.result(1)
    closer.join(1)
    assert not closer.is_alive()
    assert not close_errors
    assert close_results[0].state is RuntimeState.CLOSED
    assert backend.read_count == 1
    assert backend.close_count == 1


class _ReentrantRequest:
    def __init__(self) -> None:
        self.operation_reads = 0
        self.execute_reads = 0

    @property
    def operation(self) -> str:
        self.operation_reads += 1
        if self.operation_reads > 1:
            raise AssertionError("operation descriptor was read more than once")
        return "tests.reentrant_shape"

    @property
    def execute(self):
        self.execute_reads += 1
        if self.execute_reads > 1:
            raise AssertionError("execute descriptor was read more than once")

        def read(backend: _Backend, context: object) -> str:
            return "captured"

        return read


def test_request_shape_and_operation_are_captured_exactly_once() -> None:
    backend = _Backend()
    runtime = _kernel(backend)
    runtime.prepare(1)
    request = _ReentrantRequest()
    outcome = runtime.submit_authority_read(request).result(1)
    assert _resolved_value(runtime, outcome) == "captured"
    assert (request.operation_reads, request.execute_reads) == (1, 1)
    runtime.close(1)


_hostile_operation_meta_reads: list[str] = []


class _HostileOperationMeta(type):
    @property
    def __mro__(cls):
        _hostile_operation_meta_reads.append("__mro__")
        raise AssertionError("authority-read validation inspected hostile string metaclass")


class _HostileOperation(str, metaclass=_HostileOperationMeta):
    @property
    def __class__(self):
        raise AssertionError("authority-read validation inspected forged __class__")


class _HostileOperationRequest:
    operation = _HostileOperation("tests.hostile")

    def __init__(self) -> None:
        self.execute_reads = 0

    @property
    def execute(self):
        self.execute_reads += 1
        raise AssertionError("invalid operation must be rejected before reading execute")


def test_operation_requires_exact_string_without_inspecting_forged_class() -> None:
    backend = _Backend()
    runtime = _kernel(backend)
    runtime.prepare(1)
    _hostile_operation_meta_reads.clear()
    request = _HostileOperationRequest()
    with pytest.raises(TypeError, match="exact string"):
        runtime.submit_authority_read(request)
    assert request.execute_reads == 0
    assert _hostile_operation_meta_reads == []
    assert runtime.mailbox_size == 0
    assert backend.read_count == 0
    runtime.close(1)


class _RejectedOperationRequest:
    def __init__(self, name: str) -> None:
        self.name = name
        self.operation_reads = 0
        self.execute_reads = 0

    @property
    def operation(self) -> str:
        self.operation_reads += 1
        return self.name

    @property
    def execute(self):
        self.execute_reads += 1
        raise AssertionError("invalid operation must be rejected before reading execute")


@pytest.mark.parametrize(
    ("name", "match"),
    [
        pytest.param("", "non-empty", id="empty"),
        pytest.param(" " * 10, "non-empty", id="whitespace"),
        pytest.param("x" * 257, "256 UTF-8 bytes", id="ascii-over-byte-budget"),
        pytest.param("é" * 129, "256 UTF-8 bytes", id="two-byte-over-budget"),
        pytest.param("😀" * 65, "256 UTF-8 bytes", id="four-byte-over-budget"),
        pytest.param("tests.nul\x00operation", "portable Unicode", id="nul"),
        pytest.param("tests.surrogate.\ud800", "portable Unicode", id="lone-surrogate"),
        pytest.param("h" * 1_000_000, "256 UTF-8 bytes", id="huge"),
    ],
)
def test_invalid_operation_is_rejected_before_execute_event_or_enqueue(name: str, match: str) -> None:
    backend = _Backend()
    runtime = _kernel(backend)
    runtime.prepare(1)
    request = _RejectedOperationRequest(name)
    history_before = runtime.event_history
    try:
        with pytest.raises(ValueError, match=match):
            runtime.submit_authority_read(request)
        assert request.operation_reads == 1
        assert request.execute_reads == 0
        assert runtime.event_history == history_before
        assert runtime.mailbox_size == 0
        assert backend.read_count == 0
    finally:
        runtime.close(1)


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("a" * 256, id="ascii-exact-byte-boundary"),
        pytest.param("é" * 128, id="two-byte-exact-boundary"),
        pytest.param("😀" * 64, id="four-byte-exact-boundary"),
    ],
)
def test_bounded_operation_is_exact_in_all_three_runtime_command_events(name: str) -> None:
    assert len(name.encode("utf-8")) == _AUTHORITY_READ_OPERATION_UTF8_BYTES
    backend = _Backend()
    runtime = _kernel(backend)
    runtime.prepare(1)
    try:
        ticket = runtime.submit_authority_read(_Read("value", name=name))
        assert _resolved_value(runtime, ticket.result(1)) == "value"
        command_events = [
            event
            for event in runtime.event_history
            if event.kind
            in {
                runtime_api.RuntimeEventKind.COMMAND_ACCEPTED,
                runtime_api.RuntimeEventKind.COMMAND_STARTED,
                runtime_api.RuntimeEventKind.COMMAND_TERMINATED,
            }
            and event.details.get("ticket_id") == ticket.ticket_id
        ]
        assert [event.kind for event in command_events] == [
            runtime_api.RuntimeEventKind.COMMAND_ACCEPTED,
            runtime_api.RuntimeEventKind.COMMAND_STARTED,
            runtime_api.RuntimeEventKind.COMMAND_TERMINATED,
        ]
        assert [event.details["operation"] for event in command_events] == [name, name, name]
        for event in command_events:
            _assert_portable_utf8(
                event.details["operation"],
                byte_limit=_AUTHORITY_READ_OPERATION_UTF8_BYTES,
            )
        assert backend.read_count == 1
    finally:
        runtime.close(1)


def test_disabled_path_allocates_no_read_state_and_runtime_service_has_no_escape() -> None:
    backend = _Backend()
    runtime = _kernel(backend, step_pacing_seconds=0.0)
    assert not any("authority_read" in name for name in vars(runtime))
    assert "authority_read" not in inspect.getsource(RuntimeKernel._do_step)
    service = RuntimeService(runtime)
    assert not hasattr(service, "submit_authority_read")
    assert "submit_authority_read" not in runtime_api.__all__
    runtime.prepare(1)
    runtime.start(1)
    runtime.wait_for_tick(10, 1)
    runtime.close(1)
    assert not any("authority_read" in name for name in vars(runtime))
