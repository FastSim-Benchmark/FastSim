"""Synchronous FastSim Run facade backed by one owned application loop."""

from __future__ import annotations

import threading
import uuid
from pathlib import Path

from fastsim.api.output import RunOutputPolicy
from fastsim.api.snapshots import ApplicationSnapshot
from fastsim.application.composition import (
    CompositionRoot,
    RuntimeBundleFactory,
)
from fastsim.application.event_loop import (
    ApplicationEventLoop,
    ApplicationLoopThreadAffinityError,
    ApplicationLoopTimeoutError,
)
from fastsim.config import load_project
from fastsim.plan import ExecutionPlan
from fastsim.plugins.events import PluginHostSnapshot

from ._path_compilation import reject_locked_launch_profile_override


class FastSimRun:
    """Blocking application facade for exactly one immutable ExecutionPlan.

    Runtime, root control, bundle, backend and simulator-native objects remain
    behind the private composition root.  Plugins use their injected async
    scoped services instead of calling this synchronous facade.
    """

    __slots__ = (
        "__application_loop",
        "__closed",
        "__lock",
        "__plan_digest",
        "__root",
        "__run_id",
        "__snapshot_cache",
    )

    def __init__(self, application_loop: ApplicationEventLoop, root: CompositionRoot) -> None:
        if type(application_loop) is not ApplicationEventLoop:
            raise TypeError("FastSimRun requires its dedicated ApplicationEventLoop")
        if type(root) is not CompositionRoot:
            raise TypeError("FastSimRun requires the private CompositionRoot")
        if application_loop.run_id != root.run_id:
            raise ValueError("FastSimRun loop and composition root must share one run_id")
        self.__application_loop = application_loop
        self.__root = root
        self.__run_id = root.run_id
        self.__plan_digest = root.plan_digest
        self.__snapshot_cache = root.snapshot
        self.__closed = False
        self.__lock = threading.RLock()

    @property
    def run_id(self) -> str:
        return self.__run_id

    @property
    def plan_digest(self) -> str:
        return self.__plan_digest

    def prepare(self, timeout: float | None = None) -> ApplicationSnapshot:
        return self.__invoke("prepare", timeout)

    def start(self, timeout: float | None = None) -> ApplicationSnapshot:
        """Prepare when necessary, then start plugins before Runtime physics."""

        return self.__invoke("start", timeout)

    def pause(self, timeout: float | None = None) -> ApplicationSnapshot:
        return self.__invoke("pause", timeout)

    def resume(self, timeout: float | None = None) -> ApplicationSnapshot:
        return self.__invoke("resume", timeout)

    def single_step(self, timeout: float | None = None) -> ApplicationSnapshot:
        return self.__invoke("single_step", timeout)

    def reset(self, timeout: float | None = None) -> ApplicationSnapshot:
        return self.__invoke("reset", timeout)

    def stop(self, timeout: float | None = None) -> ApplicationSnapshot:
        """Fully tear down the Run; use :meth:`pause` to preserve its world."""

        return self.__invoke("stop", timeout)

    def snapshot(self) -> ApplicationSnapshot:
        with self.__lock:
            if self.__closed:
                return self.__snapshot_cache
            result = self.__application_loop.run(self.__root.snapshot_async())
            self.__snapshot_cache = result
            return result

    def plugin_status(self) -> PluginHostSnapshot | None:
        with self.__lock:
            if self.__closed:
                return self.__snapshot_cache.plugins
            return self.__application_loop.run(self.__root.plugin_status_async())

    def close(self, timeout: float | None = None) -> ApplicationSnapshot:
        """Close composition and its loop exactly once, attempting both layers."""

        with self.__lock:
            if self.__closed:
                return self.__snapshot_cache

            primary: BaseException | None = None
            try:
                # ``timeout`` bounds this synchronous caller's wait.  The root
                # keeps owning terminal cleanup under its RunTerminalPolicy
                # deadline if the caller returns early and a later close joins.
                self.__snapshot_cache = self.__application_loop.run(
                    self.__root.close(None),
                    timeout,
                )
            except ApplicationLoopThreadAffinityError:
                raise
            except ApplicationLoopTimeoutError:
                # ``ApplicationEventLoop.run`` deliberately abandons only this
                # caller's wait.  The root still owns a live terminal cleanup,
                # so stopping the loop here would cancel the ownership ledger.
                self.__snapshot_cache = self.__root.snapshot
                raise
            except BaseException as error:
                primary = error
                self.__snapshot_cache = self.__root.snapshot

            loop_failure: BaseException | None = None
            try:
                self.__application_loop.close(timeout)
            except BaseException as error:
                loop_failure = error
            self.__closed = self.__application_loop.closed

            if primary is not None:
                if loop_failure is not None:
                    _add_cleanup_note(primary, loop_failure)
                raise primary
            if loop_failure is not None:
                raise loop_failure
            return self.__snapshot_cache

    def __enter__(self) -> FastSimRun:
        return self

    def __exit__(
        self,
        _exception_type: type[BaseException] | None,
        exception: BaseException | None,
        _traceback: object,
    ) -> None:
        if exception is None:
            self.close()
            return
        try:
            self.close()
        except BaseException as cleanup_error:
            _add_cleanup_note(exception, cleanup_error)

    def __invoke(self, operation: str, timeout: float | None) -> ApplicationSnapshot:
        with self.__lock:
            if self.__closed:
                if operation in {"stop", "close"}:
                    return self.__snapshot_cache
                raise RuntimeError("FastSimRun is closed")
            coroutine = getattr(self.__root, operation)(timeout)
            try:
                result = self.__application_loop.run(coroutine, timeout)
            finally:
                # Composition publishes immutable snapshots atomically.  This
                # read neither invokes Runtime nor exposes the private root.
                self.__snapshot_cache = self.__root.snapshot
            return result


def open_plan(
    plan: ExecutionPlan,
    *,
    timeout: float | None = None,
    output_policy: RunOutputPolicy | None = None,
    checkpoint: str | Path | None = None,
) -> FastSimRun:
    """Open one already compiled plan on a dedicated application-loop thread."""

    options: dict[str, object] = {"timeout": timeout}
    if output_policy is not None:
        options["output_policy"] = output_policy
    if checkpoint is not None:
        options["checkpoint"] = checkpoint
    return _open_plan(plan, **options)


def _open_plan(
    plan: ExecutionPlan,
    *,
    timeout: float | None = None,
    output_policy: RunOutputPolicy | None = None,
    checkpoint: str | Path | None = None,
    runtime_bundle_factory: RuntimeBundleFactory | None = None,
    registry_factory=None,
    broker_factory=None,
    host_factory=None,
    host_options=None,
) -> FastSimRun:
    """Private factory-injection seam used by isolated composition tests."""

    run_id = uuid.uuid4().hex
    application_loop = ApplicationEventLoop(run_id)
    options: dict[str, object] = {"run_id": run_id}
    if output_policy is not None:
        if type(output_policy) is not RunOutputPolicy:
            raise TypeError("output_policy must be an exact RunOutputPolicy or None")
        options["output_policy"] = output_policy
    if checkpoint is not None:
        checkpoint_path = Path(checkpoint)
        if checkpoint_path.suffix.casefold() != ".fsc":
            raise ValueError("checkpoint path must end in .fsc")
        options["startup_checkpoint"] = checkpoint_path
    if runtime_bundle_factory is not None:
        options["runtime_bundle_factory"] = runtime_bundle_factory
    if registry_factory is not None:
        options["registry_factory"] = registry_factory
    if broker_factory is not None:
        options["broker_factory"] = broker_factory
    if host_factory is not None:
        options["host_factory"] = host_factory
    if host_options is not None:
        options["host_options"] = host_options
    try:
        application_loop.start(timeout)
        root = application_loop.run(CompositionRoot.open_plan(plan, **options), timeout)
        return FastSimRun(application_loop, root)
    except BaseException as error:
        try:
            # Rollback has its own finite lifecycle budget.  A tiny caller wait
            # must not strand a loop thread that is still completing startup.
            application_loop.close()
        except BaseException as cleanup_error:
            _add_cleanup_note(error, cleanup_error)
        raise


def open(
    path: str | Path,
    lock: str | Path | None = None,
    *,
    launch_profile: str | None = None,
    timeout: float | None = None,
    output_policy: RunOutputPolicy | None = None,
) -> FastSimRun:
    """Compile a project Run, optionally override its launch profile, then open it.

    ``launch_profile`` is only a compilation input.  It cannot modify an
    existing lock; regenerate the lock with the desired profile instead.
    """

    reject_locked_launch_profile_override(lock, launch_profile)
    context = load_project(path)
    compiler = context.compiler()
    compiled = (
        compiler.compile_file(path, launch_profile_override=launch_profile)
        if lock is None
        else compiler.compile_locked(path, lock)
    )
    if output_policy is None:
        return open_plan(compiled.execution_plan, timeout=timeout)
    return open_plan(compiled.execution_plan, timeout=timeout, output_policy=output_policy)


def _add_cleanup_note(primary: BaseException, cleanup: BaseException) -> None:
    try:
        cleanup_type = type.__getattribute__(type(cleanup), "__name__")
    except BaseException:
        cleanup_type = "Exception"
    try:
        message = str.__str__(str(cleanup))
    except BaseException:
        message = "<unprintable exception>"
    try:
        note = f"additional application-loop cleanup failure: {cleanup_type}: {message}"
        primary.add_note(note[:1024])
    except BaseException:
        return


__all__ = ("FastSimRun", "open", "open_plan")
