"""Private planning-read provider boundary and revocable service facades."""

from __future__ import annotations

import threading
import traceback
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from contextlib import suppress
from functools import wraps
from typing import Generic, Literal, NoReturn, ParamSpec, Protocol, TypeAlias, TypeVar, cast

from fastsim.api.frames import (
    FRAME_QUERY_SERVICE_ID,
    FrameCatalogSnapshot,
    FrameDeltaSubscription,
    FrameQuery,
    FrameQueryError,
    FrameQueryErrorCode,
    TransformStamped,
)
from fastsim.api.geometry import (
    SCENE_GEOMETRY_SERVICE_ID,
    GeometryCapabilities,
    GeometryCatalogSnapshot,
    GeometryDeltaSubscription,
    GeometryQuery,
    GeometryRepresentation,
    GeometryTransformSnapshot,
    ResolvedGeometryResource,
    ResolvedGeometryResourceBatch,
    SceneGeometryError,
    SceneGeometryErrorCode,
)
from fastsim.api.planning import PLANNING_CAPTURE_SERVICE_KEY
from fastsim.api.scene import (
    SCENE_QUERY_SERVICE_ID,
    SceneCatalogSnapshot,
    SceneDeltaSubscription,
    ScenePoseSnapshot,
    SceneQuery,
    SceneQueryError,
    SceneQueryErrorCode,
    SceneStateSnapshot,
)
from fastsim.plan import ExecutionPlan, FrozenDict
from fastsim.plugins.errors import PluginServiceRevokedError
from fastsim.plugins.spi import PluginBinding

_PROVIDER_SERVICE_KEYS = frozenset({"scene.query", "frame.query", "scene.geometry", PLANNING_CAPTURE_SERVICE_KEY})

_P = ParamSpec("_P")
_R = TypeVar("_R")
_DeltaT = TypeVar("_DeltaT", covariant=True)
_PublicPlanningError: TypeAlias = SceneQueryError | FrameQueryError | SceneGeometryError
_PublicPlanningErrorKind: TypeAlias = Literal["scene", "frame", "geometry"]
_PublicPlanningFailure: TypeAlias = tuple[_PublicPlanningErrorKind, str, str, str | None, int | None]


def _contain_public_planning_errors(method: Callable[_P, _R]) -> Callable[_P, _R]:
    """Re-raise a detached planning error after implementation frames unwind."""

    @wraps(method)
    def guarded(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        failure: _PublicPlanningFailure | None = None
        try:
            return method(*args, **kwargs)
        except (SceneQueryError, FrameQueryError, SceneGeometryError) as error:
            failure = _detach_public_planning_error(error)
            _discard_exception(error)

        # A retained traceback includes this frame. Drop caller-owned arguments,
        # including a grant/provider instance, before the replacement is raised.
        del args
        kwargs.clear()
        del kwargs
        assert failure is not None
        kind, code, message, run_id, generation = failure
        failure = None
        public_error = _new_public_planning_error(kind, code, message, run_id, generation)
        try:
            raise public_error from None
        except (SceneQueryError, FrameQueryError, SceneGeometryError) as raised:
            # A caller can invoke the service while handling another exception.
            # The bare re-raise preserves this explicit severing.
            raised.__cause__ = None
            raised.__context__ = None
            raise

    return guarded


def _contain_public_planning_errors_async(
    method: Callable[_P, Awaitable[_R]],
) -> Callable[_P, Coroutine[object, object, _R]]:
    """Async form of the detached public planning-error boundary."""

    @wraps(method)
    async def guarded(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        failure: _PublicPlanningFailure | None = None
        try:
            return await method(*args, **kwargs)
        except (SceneQueryError, FrameQueryError, SceneGeometryError) as error:
            failure = _detach_public_planning_error(error)
            _discard_exception(error)

        del args
        kwargs.clear()
        del kwargs
        assert failure is not None
        kind, code, message, run_id, generation = failure
        failure = None
        public_error = _new_public_planning_error(kind, code, message, run_id, generation)
        try:
            raise public_error from None
        except (SceneQueryError, FrameQueryError, SceneGeometryError) as raised:
            raised.__cause__ = None
            raised.__context__ = None
            raise

    return guarded


def _detach_public_planning_error(error: _PublicPlanningError) -> _PublicPlanningFailure:
    """Copy only the exact portable fields of one public planning error."""

    error_type = type(error)
    kind: _PublicPlanningErrorKind
    if error_type is SceneQueryError:
        kind = "scene"
    elif error_type is FrameQueryError:
        kind = "frame"
    elif error_type is SceneGeometryError:
        kind = "geometry"
    else:
        return (
            "geometry",
            "SERVICE_ACCESS_DENIED",
            "planning service returned an invalid public error",
            None,
            None,
        )
    values = BaseException.__getattribute__(error, "__dict__")
    if type(values) is not dict:
        values = {}
    code = values.get("code")
    message = values.get("message")
    run_id = values.get("run_id")
    generation = values.get("generation")
    fallback: _PublicPlanningFailure = (
        kind,
        "SERVICE_ACCESS_DENIED",
        "planning service returned an invalid public error",
        None,
        None,
    )
    if type(code) is not str or type(message) is not str:
        return fallback
    if run_id is not None and type(run_id) is not str:
        return fallback
    if generation is not None and type(generation) is not int:
        return fallback
    failure = kind, code, message, run_id, generation
    try:
        validated = _new_public_planning_error(*failure)
    except (TypeError, ValueError) as validation_error:
        _discard_exception(validation_error)
        return fallback
    _discard_exception(validated)
    return failure


def _new_public_planning_error(
    kind: _PublicPlanningErrorKind,
    code: str,
    message: str,
    run_id: str | None,
    generation: int | None,
) -> _PublicPlanningError:
    if kind == "scene":
        return SceneQueryError(code, message, run_id=run_id, generation=generation)
    if kind == "frame":
        return FrameQueryError(code, message, run_id=run_id, generation=generation)
    return SceneGeometryError(code, message, run_id=run_id, generation=generation)


class PlanningReadProvider(Protocol):
    """Full-world private read root supplied by a prepared runtime bundle."""

    @property
    def run_id(self) -> str: ...

    @property
    def plan_digest(self) -> str: ...

    @property
    def generation(self) -> int: ...

    @property
    def closed(self) -> bool: ...

    @property
    def geometry_capabilities(self) -> GeometryCapabilities: ...

    def scene_catalog(self, query: SceneQuery | None = None) -> SceneCatalogSnapshot: ...

    def scene_state(self, query: SceneQuery | None = None) -> SceneStateSnapshot: ...

    def frame_catalog(self, query: FrameQuery | None = None) -> FrameCatalogSnapshot: ...

    def frame_lookup(
        self,
        target_frame: str,
        source_frame: str,
        *,
        generation: int | None = None,
    ) -> TransformStamped: ...

    def geometry_catalog(self, query: GeometryQuery | None = None) -> GeometryCatalogSnapshot: ...

    def geometry_transforms(self, query: GeometryQuery | None = None) -> GeometryTransformSnapshot: ...

    def subscribe_scene(
        self,
        query: SceneQuery | None = None,
        capacity: int = 16,
    ) -> SceneDeltaSubscription: ...

    def subscribe_frames(
        self,
        query: FrameQuery | None = None,
        capacity: int = 16,
    ) -> FrameDeltaSubscription: ...

    def subscribe_geometry(
        self,
        query: GeometryQuery | None = None,
        capacity: int = 16,
    ) -> GeometryDeltaSubscription: ...

    async def resolve_geometry(
        self,
        geometry_id: str,
        representation: GeometryRepresentation | str | None = None,
        query: GeometryQuery | None = None,
    ) -> ResolvedGeometryResource: ...

    async def resolve_geometry_many(
        self,
        geometry_ids: tuple[str, ...] | None = None,
        query: GeometryQuery | None = None,
    ) -> ResolvedGeometryResourceBatch: ...

    def synchronize_generation(self, generation: int, timeout: float | None = None) -> None: ...

    def close(self) -> None: ...


class _UnavailableApplicationPlanningReadProvider:
    """Typed fail-closed root used when an Application did not opt in.

    The object deliberately publishes no catalog or capability.  Keeping the
    regular scoped grant wrappers means every public call still crosses the
    same revocation and error-containment boundary as an enabled provider.
    """

    __slots__ = ("closed", "generation", "plan_digest", "run_id")

    def __init__(self, *, run_id: str, plan_digest: str, generation: int) -> None:
        self.run_id = run_id
        self.plan_digest = plan_digest
        self.generation = generation
        self.closed = False

    @property
    def geometry_capabilities(self) -> GeometryCapabilities:
        self._geometry_unavailable()

    def scene_catalog(self, query: SceneQuery | None = None) -> SceneCatalogSnapshot:
        del query
        self._scene_unavailable()

    def scene_state(self, query: SceneQuery | None = None) -> SceneStateSnapshot:
        del query
        self._scene_unavailable()

    def frame_catalog(self, query: FrameQuery | None = None) -> FrameCatalogSnapshot:
        del query
        self._frame_unavailable()

    def frame_lookup(
        self,
        target_frame: str,
        source_frame: str,
        *,
        generation: int | None = None,
    ) -> TransformStamped:
        del target_frame, source_frame, generation
        self._frame_unavailable()

    def geometry_catalog(self, query: GeometryQuery | None = None) -> GeometryCatalogSnapshot:
        del query
        self._geometry_unavailable()

    def geometry_transforms(self, query: GeometryQuery | None = None) -> GeometryTransformSnapshot:
        del query
        self._geometry_unavailable()

    def subscribe_scene(
        self,
        query: SceneQuery | None = None,
        capacity: int = 16,
    ) -> SceneDeltaSubscription:
        del query, capacity
        self._scene_unavailable()

    def subscribe_frames(
        self,
        query: FrameQuery | None = None,
        capacity: int = 16,
    ) -> FrameDeltaSubscription:
        del query, capacity
        self._frame_unavailable()

    def subscribe_geometry(
        self,
        query: GeometryQuery | None = None,
        capacity: int = 16,
    ) -> GeometryDeltaSubscription:
        del query, capacity
        self._geometry_unavailable()

    async def resolve_geometry(
        self,
        geometry_id: str,
        representation: GeometryRepresentation | str | None = None,
        query: GeometryQuery | None = None,
    ) -> ResolvedGeometryResource:
        del geometry_id, representation, query
        self._geometry_unavailable()

    async def resolve_geometry_many(
        self,
        geometry_ids: tuple[str, ...] | None = None,
        query: GeometryQuery | None = None,
    ) -> ResolvedGeometryResourceBatch:
        del geometry_ids, query
        self._geometry_unavailable()

    def synchronize_generation(self, generation: int, timeout: float | None = None) -> None:
        del timeout
        self.generation = generation

    def close(self) -> None:
        self.closed = True

    def _scene_unavailable(self) -> NoReturn:
        raise SceneQueryError(
            SceneQueryErrorCode.SERVICE_ACCESS_DENIED,
            "application planning reads are disabled; create the Application with planning_reads=True",
            run_id=self.run_id,
            generation=self.generation,
        ) from None

    def _frame_unavailable(self) -> NoReturn:
        raise FrameQueryError(
            FrameQueryErrorCode.SERVICE_ACCESS_DENIED,
            "application planning reads are disabled; create the Application with planning_reads=True",
            run_id=self.run_id,
            generation=self.generation,
        ) from None

    def _geometry_unavailable(self) -> NoReturn:
        raise SceneGeometryError(
            SceneGeometryErrorCode.SERVICE_ACCESS_DENIED,
            "application planning reads are disabled; create the Application with planning_reads=True",
            run_id=self.run_id,
            generation=self.generation,
        ) from None


class _RevocationToken(Protocol):
    def require_active(self, service_id: str) -> None: ...


class _PlanningSubscription(Protocol[_DeltaT]):
    @property
    def closed(self) -> bool: ...

    @property
    def dropped(self) -> int: ...

    async def get_async(self, timeout: float | None = None) -> _DeltaT: ...

    def close(self) -> None: ...


class _ScopedPlanningSubscription(Generic[_DeltaT]):
    """Release grant ownership after an explicit successful provider close."""

    __slots__ = ("_close_lock", "_on_close", "_subscription")

    def __init__(
        self,
        subscription: _PlanningSubscription[_DeltaT],
        on_close: Callable[[_PlanningSubscription[object]], None],
    ) -> None:
        self._subscription = subscription
        self._close_lock = threading.Lock()
        self._on_close: Callable[[_PlanningSubscription[object]], None] | None = on_close

    @property
    def closed(self) -> bool:
        return self._subscription.closed

    @property
    def dropped(self) -> int:
        return self._subscription.dropped

    @_contain_public_planning_errors_async
    async def get_async(self, timeout: float | None = None) -> _DeltaT:
        return await self._subscription.get_async(timeout)

    def close(self) -> None:
        self._subscription.close()
        with self._close_lock:
            on_close, self._on_close = self._on_close, None
        if on_close is not None:
            on_close(self)


def planning_read_demand(plan: ExecutionPlan) -> bool:
    """Return whether exact locked plugin access requires a runtime provider."""

    if type(plan) is not ExecutionPlan:
        raise TypeError("planning-read demand requires an exact ExecutionPlan")
    plugins = plan.plugins
    if type(plugins) is not FrozenDict:
        raise TypeError("compiled plugins must be immutable")
    demanded = False
    for plugin in plugins.values():
        if type(plugin) is not FrozenDict:
            raise TypeError("compiled plugin record must be immutable")
        requirements = _compiled_service_tuple(plugin, "requirements")
        access = _compiled_service_tuple(plugin, "access")
        if _PROVIDER_SERVICE_KEYS.intersection(requirements, access):
            demanded = True
    return demanded


def _compiled_service_tuple(plugin: FrozenDict[str, object], section_name: str) -> tuple[str, ...]:
    section = plugin.get(section_name)
    if type(section) is not FrozenDict:
        raise TypeError(f"compiled plugin {section_name} must be immutable")
    services = section.get("services")
    if type(services) is not tuple or any(type(item) is not str for item in services):
        raise TypeError(f"compiled plugin {section_name}.services must be an immutable string tuple")
    return cast(tuple[str, ...], services)


def validate_planning_read_provider(
    plan: ExecutionPlan,
    provider: object | None,
    *,
    run_id: str,
    generation: int,
    demanded: bool | None = None,
) -> PlanningReadProvider | None:
    """Validate the demand/provider iff and the prepared root identity."""

    effective_demand = planning_read_demand(plan) if demanded is None else demanded
    if type(effective_demand) is not bool:
        raise TypeError("planning-read demand override must be boolean or None")
    if effective_demand != (provider is not None):
        if effective_demand:
            raise ValueError("planning-read services are demanded but the prepared runtime exposed no provider")
        raise ValueError("the prepared runtime exposed a planning-read provider without locked service demand")
    if provider is None:
        return None
    candidate = cast(PlanningReadProvider, provider)
    try:
        provider_run_id = candidate.run_id
        provider_plan_digest = candidate.plan_digest
        provider_generation = candidate.generation
        provider_closed = candidate.closed
        capabilities = candidate.geometry_capabilities
    except BaseException as error:
        raise TypeError("planning-read provider does not expose the frozen structural root") from error
    if type(provider_run_id) is not str or provider_run_id != run_id:
        raise ValueError("planning-read provider run_id does not match the prepared runtime")
    if type(provider_plan_digest) is not str or provider_plan_digest != plan.digest:
        raise ValueError("planning-read provider plan_digest does not match the locked ExecutionPlan")
    if type(provider_generation) is not int or provider_generation <= 0 or provider_generation != generation:
        raise ValueError("planning-read provider generation does not match the prepared runtime")
    if type(provider_closed) is not bool or provider_closed:
        raise ValueError("planning-read provider must be open after runtime prepare")
    if type(capabilities) is not GeometryCapabilities:
        raise TypeError("planning-read provider geometry_capabilities must use the exact portable value type")
    for name in (
        "scene_catalog",
        "scene_state",
        "frame_catalog",
        "frame_lookup",
        "geometry_catalog",
        "geometry_transforms",
        "subscribe_scene",
        "subscribe_frames",
        "subscribe_geometry",
        "resolve_geometry",
        "synchronize_generation",
        "close",
    ):
        try:
            member = getattr(candidate, name)
        except BaseException as error:
            raise TypeError("planning-read provider does not expose the frozen structural root") from error
        if not callable(member):
            raise TypeError("planning-read provider does not expose the frozen structural root")
    return candidate


def application_planning_service_grants(
    provider: PlanningReadProvider | None,
    token: _RevocationToken,
    *,
    run_id: str | None = None,
    plan_digest: str | None = None,
    generation: int | None = None,
) -> Mapping[str, object]:
    """Create full-Plan portable read grants for the core application source."""

    if provider is None:
        if (
            type(run_id) is not str
            or not run_id
            or type(plan_digest) is not str
            or not plan_digest
            or type(generation) is not int
            or generation <= 0
        ):
            raise ValueError("disabled application planning reads require prepared runtime identity")
        provider = _UnavailableApplicationPlanningReadProvider(
            run_id=run_id,
            plan_digest=plan_digest,
            generation=generation,
        )
    return {
        "scene.query": _SceneQueryGrant(provider, token, None),
        "frame.query": _FrameQueryGrant(provider, token, None),
        "scene.geometry": _SceneGeometryGrant(provider, token, None),
    }


class _PlanningGrantBase:
    __slots__ = (
        "_entity_scope",
        "_generation",
        "_lock",
        "_provider",
        "_run_id",
        "_subscriptions",
        "_token",
    )

    def __init__(
        self,
        provider: PlanningReadProvider,
        token: _RevocationToken,
        entity_scope: tuple[str, ...] | None,
    ) -> None:
        self._provider = provider
        self._token = token
        self._run_id = provider.run_id
        self._generation = provider.generation
        self._entity_scope = entity_scope
        self._lock = threading.Lock()
        self._subscriptions: set[_PlanningSubscription[object]] = set()

    async def _revoke(self, deadline: float) -> None:
        del deadline
        with self._lock:
            subscriptions = tuple(self._subscriptions)
        failures: list[Exception] = []
        for subscription in subscriptions:
            try:
                subscription.close()
            except Exception as error:
                _discard_exception(error)
                failures.append(RuntimeError("planning subscription cleanup failed"))
        if failures:
            raise ExceptionGroup("planning subscription revocation failed", failures)

    def _track_subscription(self, subscription: _PlanningSubscription[_R]) -> _PlanningSubscription[_R]:
        wrapped = _ScopedPlanningSubscription(subscription, self._discard_subscription)
        with self._lock:
            self._subscriptions.add(wrapped)
        return wrapped

    def _discard_subscription(self, subscription: _PlanningSubscription[object]) -> None:
        with self._lock:
            self._subscriptions.discard(subscription)

    def _synchronize_generation(self, generation: int, deadline: float) -> None:
        del deadline
        if type(self._provider) is _UnavailableApplicationPlanningReadProvider:
            self._provider.synchronize_generation(generation)
        with self._lock:
            subscriptions = tuple(self._subscriptions)
            self._generation = generation
        failures: list[Exception] = []
        for subscription in subscriptions:
            try:
                subscription.close()
            except Exception as error:
                _discard_exception(error)
                failures.append(RuntimeError("planning subscription cleanup failed"))
        if failures:
            raise ExceptionGroup("planning generation subscription cleanup failed", failures)

    def _root_state(self, service_id: str) -> None:
        self._token.require_active(service_id)
        if self._provider.closed:
            raise PluginServiceRevokedError(
                service_id=service_id,
                instance="planning-read-provider",
                reason="planning-read provider is closed",
            ) from None


class _SceneQueryGrant(_PlanningGrantBase):
    __slots__ = ()

    @property
    def service_id(self) -> str:
        return cast(str, SCENE_QUERY_SERVICE_ID)

    def _active(self) -> None:
        revoked = False
        try:
            self._root_state(self.service_id)
        except PluginServiceRevokedError as error:
            _discard_exception(error)
            revoked = True
        if revoked:
            raise SceneQueryError(
                SceneQueryErrorCode.SERVICE_REVOKED,
                "scene query service grant is revoked",
                run_id=self._run_id,
                generation=self._generation,
            ) from None
        if self._provider.generation != self._generation:
            raise SceneQueryError(
                SceneQueryErrorCode.STALE_GENERATION,
                "scene query grant belongs to a stale runtime generation",
                run_id=self._run_id,
                generation=self._generation,
            ) from None

    @_contain_public_planning_errors
    def catalog(self, query: SceneQuery | None = None) -> SceneCatalogSnapshot:
        if query is not None and type(query) is not SceneQuery:
            raise TypeError("scene query must be an exact SceneQuery or None")
        self._active()
        scoped = _scene_query_for_scope(query, self._entity_scope, self._provider)
        result = self._provider.scene_catalog(scoped)
        if type(result) is not SceneCatalogSnapshot:
            raise SceneQueryError(
                SceneQueryErrorCode.SERVICE_ACCESS_DENIED,
                "planning-read provider returned an invalid scene catalog",
                run_id=self._run_id,
                generation=self._generation,
            ) from None
        return result

    @_contain_public_planning_errors
    def state(self, query: SceneQuery | None = None) -> SceneStateSnapshot:
        if query is not None and type(query) is not SceneQuery:
            raise TypeError("scene query must be an exact SceneQuery or None")
        self._active()
        scoped = _scene_query_for_scope(query, self._entity_scope, self._provider)
        result = self._provider.scene_state(scoped)
        if type(result) is not SceneStateSnapshot:
            raise SceneQueryError(
                SceneQueryErrorCode.SERVICE_ACCESS_DENIED,
                "planning-read provider returned an invalid scene state",
                run_id=self._run_id,
                generation=self._generation,
            ) from None
        return result

    @_contain_public_planning_errors
    def pose_state(self, query: SceneQuery | None = None) -> ScenePoseSnapshot:
        if query is not None and type(query) is not SceneQuery:
            raise TypeError("scene query must be an exact SceneQuery or None")
        with self._lock:
            expected_generation = self._generation
        self._active()
        catalog_reader = getattr(self._provider, "_pose_catalog_for_scope", self._provider.scene_catalog)
        catalog = catalog_reader()
        scoped = _scene_query_for_scope(query, self._entity_scope, self._provider, catalog=catalog)
        reader = getattr(self._provider, "scene_pose_state", None)
        if not callable(reader):
            raise SceneQueryError(SceneQueryErrorCode.SERVICE_ACCESS_DENIED, "scene pose extension is unavailable")
        result = reader(scoped)
        if type(result) is not ScenePoseSnapshot:
            raise SceneQueryError(SceneQueryErrorCode.SERVICE_ACCESS_DENIED, "invalid scene pose response")
        self._active()
        if self._entity_scope is not None:
            owners = {item.link_id: item.entity_id for item in catalog.links}
            allowed = frozenset(self._entity_scope)
            if any(item.entity_id not in allowed for item in result.entity_states) or any(
                owners.get(item.link_id) not in allowed for item in result.link_states
            ):
                raise SceneQueryError(
                    SceneQueryErrorCode.ENTITY_OUT_OF_SCOPE, "scene pose response exceeds grant scope",
                )
        with self._lock:
            if (result.run_id != self._run_id or result.generation != expected_generation
                    or self._generation != expected_generation):
                raise SceneQueryError(SceneQueryErrorCode.STALE_GENERATION,
                                      "scene pose grant changed generation during the read")
        return result

    @_contain_public_planning_errors
    def subscribe(self, query: SceneQuery | None = None, capacity: int = 16) -> SceneDeltaSubscription:
        if query is not None and type(query) is not SceneQuery:
            raise TypeError("scene query must be an exact SceneQuery or None")
        self._active()
        scoped = _scene_query_for_scope(query, self._entity_scope, self._provider)
        subscription = self._track_subscription(self._provider.subscribe_scene(scoped, capacity))
        try:
            self._active()
        except BaseException:
            subscription.close()
            raise
        return subscription


class _FrameQueryGrant(_PlanningGrantBase):
    __slots__ = ()

    @property
    def service_id(self) -> str:
        return cast(str, FRAME_QUERY_SERVICE_ID)

    def _active(self) -> None:
        revoked = False
        try:
            self._root_state(self.service_id)
        except PluginServiceRevokedError as error:
            _discard_exception(error)
            revoked = True
        if revoked:
            raise FrameQueryError(
                FrameQueryErrorCode.SERVICE_REVOKED,
                "frame query service grant is revoked",
                run_id=self._run_id,
                generation=self._generation,
            ) from None
        if self._provider.generation != self._generation:
            raise FrameQueryError(
                FrameQueryErrorCode.STALE_GENERATION,
                "frame query grant belongs to a stale runtime generation",
                run_id=self._run_id,
                generation=self._generation,
            ) from None

    @_contain_public_planning_errors
    def catalog(self, query: FrameQuery | None = None) -> FrameCatalogSnapshot:
        if query is not None and type(query) is not FrameQuery:
            raise TypeError("frame query must be an exact FrameQuery or None")
        self._active()
        scoped = _frame_query_for_scope(query, self._entity_scope, self._provider)
        result = self._provider.frame_catalog(scoped)
        if type(result) is not FrameCatalogSnapshot:
            raise FrameQueryError(
                FrameQueryErrorCode.SERVICE_ACCESS_DENIED,
                "planning-read provider returned an invalid frame catalog",
                run_id=self._run_id,
                generation=self._generation,
            ) from None
        return result

    @_contain_public_planning_errors
    def lookup(
        self,
        target_frame: str,
        source_frame: str,
        *,
        generation: int | None = None,
    ) -> TransformStamped:
        self._active()
        if self._entity_scope is not None:
            scoped_catalog = self._provider.frame_catalog(FrameQuery(entity_ids=self._entity_scope))
            available = {item.frame_id for item in scoped_catalog.frames}
            full = self._provider.frame_catalog()
            known = {item.frame_id for item in full.frames}
            for frame_id in (target_frame, source_frame):
                if frame_id in known and frame_id not in available:
                    raise FrameQueryError(
                        FrameQueryErrorCode.ENTITY_OUT_OF_SCOPE,
                        "requested frame belongs to an entity outside this grant",
                        run_id=self._run_id,
                        generation=self._generation,
                    ) from None
        result = self._provider.frame_lookup(target_frame, source_frame, generation=generation)
        if type(result) is not TransformStamped:
            raise FrameQueryError(
                FrameQueryErrorCode.SERVICE_ACCESS_DENIED,
                "planning-read provider returned an invalid frame transform",
                run_id=self._run_id,
                generation=self._generation,
            ) from None
        return result

    @_contain_public_planning_errors
    def subscribe(self, query: FrameQuery | None = None, capacity: int = 16) -> FrameDeltaSubscription:
        if query is not None and type(query) is not FrameQuery:
            raise TypeError("frame query must be an exact FrameQuery or None")
        self._active()
        scoped = _frame_query_for_scope(query, self._entity_scope, self._provider)
        subscription = self._track_subscription(self._provider.subscribe_frames(scoped, capacity))
        try:
            self._active()
        except BaseException:
            subscription.close()
            raise
        return subscription


class _SceneGeometryGrant(_PlanningGrantBase):
    __slots__ = (
        "_all_geometry_ids",
        "_batches",
        "_resources",
        "_scope_catalog_stamp",
        "_scope_geometry_ids",
        "_scope_query",
    )

    def __init__(
        self,
        provider: PlanningReadProvider,
        token: _RevocationToken,
        entity_scope: tuple[str, ...] | None,
    ) -> None:
        super().__init__(provider, token, entity_scope)
        self._resources: set[ResolvedGeometryResource] = set()
        self._batches: set[ResolvedGeometryResourceBatch] = set()
        self._scope_query = None if entity_scope is None else GeometryQuery(entity_ids=entity_scope)
        self._scope_catalog_stamp: tuple[int, int, int, str] | None = None
        self._scope_geometry_ids: frozenset[str] | None = None
        self._all_geometry_ids: frozenset[str] | None = None

    @property
    def service_id(self) -> str:
        return cast(str, SCENE_GEOMETRY_SERVICE_ID)

    @property
    @_contain_public_planning_errors
    def capabilities(self) -> GeometryCapabilities:
        self._active()
        return self._provider.geometry_capabilities

    def _active(self) -> None:
        revoked = False
        try:
            self._root_state(self.service_id)
        except PluginServiceRevokedError as error:
            _discard_exception(error)
            revoked = True
        if revoked:
            raise SceneGeometryError(
                SceneGeometryErrorCode.SERVICE_REVOKED,
                "scene geometry service grant is revoked",
                run_id=self._run_id,
                generation=self._generation,
            ) from None
        if self._provider.generation != self._generation:
            raise SceneGeometryError(
                SceneGeometryErrorCode.STALE_GENERATION,
                "scene geometry grant belongs to a stale runtime generation",
                run_id=self._run_id,
                generation=self._generation,
            ) from None

    @_contain_public_planning_errors
    def catalog(self, query: GeometryQuery | None = None) -> GeometryCatalogSnapshot:
        if query is not None and type(query) is not GeometryQuery:
            raise TypeError("geometry query must be an exact GeometryQuery or None")
        self._active()
        scoped = _geometry_query_for_scope(query, self._entity_scope, self._provider)
        result = self._provider.geometry_catalog(scoped)
        if type(result) is not GeometryCatalogSnapshot:
            raise SceneGeometryError(
                SceneGeometryErrorCode.SERVICE_ACCESS_DENIED,
                "planning-read provider returned an invalid geometry catalog",
                run_id=self._run_id,
                generation=self._generation,
            ) from None
        return result

    @_contain_public_planning_errors_async
    async def resolve(
        self,
        geometry_id: str,
        representation: GeometryRepresentation | str | None = None,
    ) -> ResolvedGeometryResource:
        self._active()
        if self._entity_scope is not None:
            scoped_ids, all_ids = self._compiled_geometry_scope()
            if geometry_id not in scoped_ids:
                code = (
                    SceneGeometryErrorCode.ENTITY_OUT_OF_SCOPE
                    if geometry_id in all_ids
                    else SceneGeometryErrorCode.GEOMETRY_NOT_FOUND
                )
                raise SceneGeometryError(
                    code,
                    "requested geometry is unavailable in this grant",
                    run_id=self._run_id,
                    generation=self._generation,
                ) from None
        resource = await self._provider.resolve_geometry(geometry_id, representation, self._scope_query)
        if not isinstance(resource, ResolvedGeometryResource):
            raise SceneGeometryError(
                SceneGeometryErrorCode.SERVICE_ACCESS_DENIED,
                "planning-read provider returned an invalid geometry resource",
                run_id=self._run_id,
                generation=self._generation,
            ) from None
        with self._lock:
            self._resources = {item for item in self._resources if not item.closed}
            self._resources.add(resource)
        try:
            self._active()
        except BaseException:
            resource.close()
            with self._lock:
                self._resources.discard(resource)
            raise
        return resource

    @_contain_public_planning_errors_async
    async def resolve_many(
        self,
        geometry_ids: tuple[str, ...] | None = None,
    ) -> ResolvedGeometryResourceBatch:
        self._active()
        if geometry_ids is not None and type(geometry_ids) is not tuple:
            raise TypeError("geometry_ids must be an exact tuple or None")
        if self._entity_scope is not None and geometry_ids is not None:
            scoped_ids, all_ids = self._compiled_geometry_scope()
            for geometry_id in geometry_ids:
                if type(geometry_id) is not str or not geometry_id:
                    raise TypeError("geometry_ids must contain exact non-empty strings")
                if geometry_id not in scoped_ids:
                    code = (
                        SceneGeometryErrorCode.ENTITY_OUT_OF_SCOPE
                        if geometry_id in all_ids
                        else SceneGeometryErrorCode.GEOMETRY_NOT_FOUND
                    )
                    raise SceneGeometryError(
                        code,
                        "requested geometry is unavailable in this grant",
                        run_id=self._run_id,
                        generation=self._generation,
                    ) from None
        batch = await self._provider.resolve_geometry_many(
            geometry_ids,
            self._scope_query,
        )
        if not isinstance(batch, ResolvedGeometryResourceBatch):
            raise SceneGeometryError(
                SceneGeometryErrorCode.SERVICE_ACCESS_DENIED,
                "planning-read provider returned an invalid geometry resource batch",
                run_id=self._run_id,
                generation=self._generation,
            ) from None
        with self._lock:
            self._batches = {item for item in self._batches if not item.closed}
            self._batches.add(batch)
        try:
            self._active()
        except BaseException:
            batch.close()
            with self._lock:
                self._batches.discard(batch)
            raise
        return batch

    def _compiled_geometry_scope(self) -> tuple[frozenset[str], frozenset[str]]:
        """Compile one revision's scope so point resolves remain O(1)."""

        full = self._provider.geometry_catalog()
        stamp = (
            full.generation,
            full.catalog_revision,
            full.geometry_revision,
            full.content_sha256,
        )
        with self._lock:
            if (
                self._scope_catalog_stamp == stamp
                and self._scope_geometry_ids is not None
                and self._all_geometry_ids is not None
            ):
                return self._scope_geometry_ids, self._all_geometry_ids
        scope = frozenset(self._entity_scope or ())
        all_ids = frozenset(item.geometry_id for item in full.entries)
        scoped_ids = frozenset(item.geometry_id for item in full.entries if item.entity_id in scope)
        with self._lock:
            self._scope_catalog_stamp = stamp
            self._scope_geometry_ids = scoped_ids
            self._all_geometry_ids = all_ids
        return scoped_ids, all_ids

    @_contain_public_planning_errors
    def transforms(self, query: GeometryQuery | None = None) -> GeometryTransformSnapshot:
        if query is not None and type(query) is not GeometryQuery:
            raise TypeError("geometry query must be an exact GeometryQuery or None")
        self._active()
        scoped = _geometry_query_for_scope(query, self._entity_scope, self._provider)
        result = self._provider.geometry_transforms(scoped)
        if type(result) is not GeometryTransformSnapshot:
            raise SceneGeometryError(
                SceneGeometryErrorCode.SERVICE_ACCESS_DENIED,
                "planning-read provider returned invalid geometry transforms",
                run_id=self._run_id,
                generation=self._generation,
            ) from None
        return result

    @_contain_public_planning_errors
    def subscribe(self, query: GeometryQuery | None = None, capacity: int = 16) -> GeometryDeltaSubscription:
        if query is not None and type(query) is not GeometryQuery:
            raise TypeError("geometry query must be an exact GeometryQuery or None")
        self._active()
        scoped = _geometry_query_for_scope(query, self._entity_scope, self._provider)
        subscription = self._track_subscription(self._provider.subscribe_geometry(scoped, capacity))
        try:
            self._active()
        except BaseException:
            subscription.close()
            raise
        return subscription

    async def _revoke(self, deadline: float) -> None:
        failures: list[Exception] = []
        try:
            await super()._revoke(deadline)
        except Exception as error:
            failures.append(error)
        with self._lock:
            resources = tuple(self._resources)
            batches = tuple(self._batches)
        for resource in resources:
            try:
                resource.close()
            except Exception as error:
                _discard_exception(error)
                failures.append(RuntimeError("planning geometry resource cleanup failed"))
            else:
                with self._lock:
                    self._resources.discard(resource)
        for batch in batches:
            try:
                batch.close()
            except Exception as error:
                _discard_exception(error)
                failures.append(RuntimeError("planning geometry resource batch cleanup failed"))
            else:
                with self._lock:
                    self._batches.discard(batch)
        if failures:
            raise ExceptionGroup("scene geometry grant revocation failed", failures)

    def _synchronize_generation(self, generation: int, deadline: float) -> None:
        failures: list[Exception] = []
        try:
            super()._synchronize_generation(generation, deadline)
        except Exception as error:
            failures.append(error)
        with self._lock:
            resources = tuple(self._resources)
            batches = tuple(self._batches)
        for resource in resources:
            try:
                resource.close()
            except Exception as error:
                _discard_exception(error)
                failures.append(RuntimeError("planning geometry resource cleanup failed"))
            else:
                with self._lock:
                    self._resources.discard(resource)
        for batch in batches:
            try:
                batch.close()
            except Exception as error:
                _discard_exception(error)
                failures.append(RuntimeError("planning geometry resource batch cleanup failed"))
            else:
                with self._lock:
                    self._batches.discard(batch)
        if failures:
            raise ExceptionGroup("scene geometry generation cleanup failed", failures)


def planning_service_grants(
    requested: tuple[str, ...],
    provider: PlanningReadProvider | None,
    token: _RevocationToken,
    binding: PluginBinding,
) -> Mapping[str, object]:
    """Create independent per-plugin wrappers for exact requested services."""

    result: dict[str, object] = {}
    demanded = _PROVIDER_SERVICE_KEYS.intersection(requested)
    if demanded and provider is None:
        raise ValueError("planning-read service grant requires the prepared provider")
    if provider is None:
        return result
    entity_scope = _planning_entity_scope(binding, provider)
    if "scene.query" in requested:
        result["scene.query"] = _SceneQueryGrant(provider, token, entity_scope)
    if "frame.query" in requested:
        result["frame.query"] = _FrameQueryGrant(provider, token, entity_scope)
    if "scene.geometry" in requested:
        result["scene.geometry"] = _SceneGeometryGrant(provider, token, entity_scope)
    return result


def _planning_entity_scope(
    binding: PluginBinding,
    provider: PlanningReadProvider,
) -> tuple[str, ...] | None:
    values = tuple(value for value in binding.bindings.values() if type(value) is str)
    if not values:
        return None
    catalog = provider.scene_catalog()
    known = {item.entity_id for item in catalog.entities}
    selected = set(values)
    unknown = selected - known
    if unknown:
        raise ValueError("compiled Plugin bindings reference entities absent from the planning scene")

    state = provider.scene_state()
    changed = True
    while changed:
        changed = False
        for attachment in state.attachments:
            if attachment.parent_entity_id in selected or attachment.child_entity_id in selected:
                before = len(selected)
                selected.update((attachment.parent_entity_id, attachment.child_entity_id))
                changed = changed or len(selected) != before

    geometry = provider.geometry_catalog()
    selected_entries = tuple(item for item in geometry.entries if item.entity_id in selected)
    interacting_layers = {
        layer
        for item in selected_entries
        for layer in (item.collision_filter.layer, *item.collision_filter.collides_with)
    }
    selected.update(
        item.entity_id
        for item in geometry.entries
        if item.collision_filter.layer in interacting_layers
        and any(
            selected_item.collision_filter.layer in item.collision_filter.collides_with
            or item.collision_filter.layer in selected_item.collision_filter.collides_with
            for selected_item in selected_entries
        )
    )
    return tuple(sorted(selected))


def _scene_query_for_scope(
    query: SceneQuery | None,
    scope: tuple[str, ...] | None,
    provider: PlanningReadProvider,
    *,
    catalog: SceneCatalogSnapshot | None = None,
) -> SceneQuery | None:
    if scope is None:
        return query
    # The locked grant scope needs no second capture when the caller supplies
    # no IDs. The final provider read still validates scope against fresh state.
    if query is not None and (query.entity_ids or query.link_ids):
        full = provider.scene_catalog() if catalog is None else catalog
        entities = {item.entity_id for item in full.entities}
        links = {item.link_id: item.entity_id for item in full.links}
        if set(query.entity_ids) - entities or set(query.link_ids) - set(links):
            raise SceneQueryError(
                SceneQueryErrorCode.ENTITY_NOT_FOUND,
                "scene query references an unknown entity or link",
                run_id=provider.run_id,
                generation=provider.generation,
            ) from None
        if set(query.entity_ids) - set(scope) or any(links[item] not in scope for item in query.link_ids):
            raise SceneQueryError(
                SceneQueryErrorCode.ENTITY_OUT_OF_SCOPE,
                "scene query references an entity outside this grant",
                run_id=provider.run_id,
                generation=provider.generation,
            ) from None
    return SceneQuery(
        entity_ids=scope if query is None or not query.entity_ids else query.entity_ids,
        link_ids=() if query is None else query.link_ids,
        kinds=() if query is None else query.kinds,
        enabled=None if query is None else query.enabled,
    )


def _frame_query_for_scope(
    query: FrameQuery | None,
    scope: tuple[str, ...] | None,
    provider: PlanningReadProvider,
) -> FrameQuery | None:
    if scope is None:
        return query
    if query is not None and (query.entity_ids or query.frame_ids):
        full = provider.frame_catalog()
        frames = {item.frame_id: item.owner_entity_id for item in full.frames}
        known_entities = {owner for owner in frames.values() if owner is not None}
        if set(query.frame_ids) - set(frames):
            raise FrameQueryError(
                FrameQueryErrorCode.FRAME_NOT_FOUND,
                "frame query references an unknown frame",
                run_id=provider.run_id,
                generation=provider.generation,
            ) from None
        if set(query.entity_ids) - known_entities:
            raise FrameQueryError(
                FrameQueryErrorCode.ENTITY_NOT_FOUND,
                "frame query references an unknown entity",
                run_id=provider.run_id,
                generation=provider.generation,
            ) from None
        if set(query.entity_ids) - set(scope) or any(
            frames[item] is not None and frames[item] not in scope for item in query.frame_ids
        ):
            raise FrameQueryError(
                FrameQueryErrorCode.ENTITY_OUT_OF_SCOPE,
                "frame query references an entity outside this grant",
                run_id=provider.run_id,
                generation=provider.generation,
            ) from None
    return FrameQuery(
        frame_ids=() if query is None else query.frame_ids,
        entity_ids=scope if query is None or not query.entity_ids else query.entity_ids,
        kinds=() if query is None else query.kinds,
    )


def _geometry_query_for_scope(
    query: GeometryQuery | None,
    scope: tuple[str, ...] | None,
    provider: PlanningReadProvider,
) -> GeometryQuery | None:
    if scope is None:
        return query
    if query is None:
        # ``scope`` was compiled from the locked binding when the grant was
        # created.  Re-reading and scanning the full scene catalog on every
        # unqualified access adds no protection.
        return GeometryQuery(entity_ids=scope)
    # Filter-only queries inherit the already compiled scope. Explicit IDs
    # still require the current catalog for existence-before-scope errors.
    if query.entity_ids:
        full = provider.scene_catalog()
        known_entities = {item.entity_id for item in full.entities}
        if set(query.entity_ids) - known_entities:
            raise SceneGeometryError(
                SceneGeometryErrorCode.ENTITY_NOT_FOUND,
                "geometry query references an unknown entity",
                run_id=provider.run_id,
                generation=provider.generation,
            ) from None
    if set(query.entity_ids) - set(scope):
        raise SceneGeometryError(
            SceneGeometryErrorCode.ENTITY_OUT_OF_SCOPE,
            "geometry query references an entity outside this grant",
            run_id=provider.run_id,
            generation=provider.generation,
        ) from None
    return GeometryQuery(
        entity_ids=scope if not query.entity_ids else query.entity_ids,
        aabb=query.aabb,
        motion_classes=query.motion_classes,
        collision_layers=query.collision_layers,
        purposes=query.purposes,
        representations=query.representations,
    )


def _discard_exception(error: BaseException) -> None:
    """Sever one caught error without mutating caller-owned nested exceptions."""

    try:
        values = BaseException.__getattribute__(error, "__dict__")
        implementation_traceback = BaseException.__getattribute__(error, "__traceback__")
    except BaseException:
        return
    if type(values) is dict:
        values.clear()
    try:
        BaseException.__setattr__(error, "args", ())
        BaseException.__setattr__(error, "__traceback__", None)
        BaseException.__setattr__(error, "__cause__", None)
        BaseException.__setattr__(error, "__context__", None)
    except BaseException:
        pass
    if implementation_traceback is not None:
        with suppress(BaseException):
            traceback.clear_frames(implementation_traceback)


__all__ = (
    "PlanningReadProvider",
    "planning_read_demand",
    "planning_service_grants",
    "validate_planning_read_provider",
)
