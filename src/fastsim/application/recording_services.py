"""Scoped read projections used by Record/Replay supporting plugins.

The objects in this module deliberately retain no backend, authority-command or
mutable ExecutionPlan reference.  They are application-owned capability handles;
the immutable values they return are portable across process and storage boundaries.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import threading
import urllib.parse
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib import metadata
from types import MappingProxyType
from typing import Protocol

from fastsim.api.recording import (
    EVENT_SUBSCRIBE_SERVICE_ID,
    RUN_LIFECYCLE_SERVICE_ID,
    RUN_MANIFEST_SERVICE_ID,
    FinalizerRegistrationRequest,
    RunCompletionRequest,
    RunCompletionSnapshot,
    ScopedFinalizerHandle,
)
from fastsim.control import ControlService
from fastsim.plan import ExecutionPlan, FrozenDict, content_digest, freeze, thaw
from fastsim.plugins.errors import PluginServiceRevokedError
from fastsim.runtime import (
    CommittedTickEnvelope,
    EncodedMediaDescriptor,
    RecordingHistoryUnavailableError,
    RuntimeEvent,
    RuntimeEventSubscription,
    RuntimeService,
)

_SHA256 = frozenset("0123456789abcdef")
_MAX_SUBSCRIPTION_CAPACITY = 65_536
_MAX_ITEM_BYTES = 1_048_576
_OVERLOAD_POLICIES = frozenset({"fail_run", "degrade_recording", "drop_oldest", "drop_newest"})
_SENSITIVE_KEYS = ("credential", "password", "secret", "token")
_PORTABLE_OBSERVATION_FIELDS = (
    "dtype",
    "entity_id",
    "failure_policy",
    "frame",
    "key",
    "max_age_ticks",
    "required",
    "schema",
    "shape",
    "unit",
)


class _RevocationPort(Protocol):
    def require_active(self, service_id: str) -> None: ...

    def revoked_error(self, service_id: str) -> PluginServiceRevokedError: ...


class _RunTerminalPort(Protocol):
    def snapshot(self) -> RunCompletionSnapshot: ...

    def request_completion(self, instance: str, request: RunCompletionRequest) -> object: ...

    def register_finalizer(
        self,
        instance: str,
        role: str,
        request: FinalizerRegistrationRequest,
        *,
        token: _RevocationPort,
        service_id: str,
    ) -> ScopedFinalizerHandle: ...


@dataclass(frozen=True, slots=True)
class RunLifecycleSnapshot:
    run_id: str
    plan_digest: str
    runtime_state: str
    application_state: str
    committed: CommittedTickEnvelope | None
    completion_state: str = "open"
    winning_request: FrozenDict[str, object] | None = None
    final_outcome: FrozenDict[str, object] | None = None
    completion: RunCompletionSnapshot | None = None
    schema: str = field(default="fastsim-run-lifecycle-snapshot/1", init=False)

    def __post_init__(self) -> None:
        _validate_identity(self.run_id, "lifecycle run_id")
        _validate_digest(self.plan_digest, "lifecycle plan_digest")
        _validate_identity(self.runtime_state, "lifecycle runtime_state")
        _validate_identity(self.application_state, "lifecycle application_state")
        _validate_identity(self.completion_state, "lifecycle completion_state")
        if self.committed is not None and type(self.committed) is not CommittedTickEnvelope:
            raise TypeError("lifecycle committed stamp must be a CommittedTickEnvelope or None")
        for label, value in (("winning_request", self.winning_request), ("final_outcome", self.final_outcome)):
            if value is not None and not isinstance(value, FrozenDict):
                raise TypeError(f"lifecycle {label} must be an immutable portable mapping or None")
        if self.completion is not None and type(self.completion) is not RunCompletionSnapshot:
            raise TypeError("lifecycle completion must be an exact RunCompletionSnapshot or None")


@dataclass(frozen=True, slots=True)
class RunLifecycleEnvelope:
    record_sequence: int | None
    lifecycle_sequence: int
    run_id: str
    plan_digest: str
    event_kind: str
    runtime_state: str
    published_monotonic_ns: int
    committed: CommittedTickEnvelope | None
    details: FrozenDict[str, object]
    _estimated_size_bytes: int = field(
        default=0,
        init=False,
        repr=False,
        compare=False,
        metadata={"portable": False},
    )
    schema: str = field(default="fastsim-run-lifecycle-envelope/1", init=False)

    def __post_init__(self) -> None:
        _validate_optional_sequence(self.record_sequence, "lifecycle record_sequence")
        _validate_positive_int(self.lifecycle_sequence, "lifecycle_sequence")
        _validate_positive_int(self.published_monotonic_ns, "lifecycle published_monotonic_ns")
        _validate_identity(self.run_id, "lifecycle run_id")
        _validate_digest(self.plan_digest, "lifecycle plan_digest")
        _validate_identity(self.event_kind, "lifecycle event_kind")
        _validate_identity(self.runtime_state, "lifecycle runtime_state")
        if self.committed is not None and type(self.committed) is not CommittedTickEnvelope:
            raise TypeError("lifecycle committed stamp must be a CommittedTickEnvelope or None")
        if not isinstance(self.details, FrozenDict):
            raise TypeError("lifecycle details must be an immutable portable mapping")
        object.__setattr__(self, "_estimated_size_bytes", _portable_size(self))

    @property
    def estimated_size_bytes(self) -> int:
        """Conservative byte charge for the portable encoded envelope."""

        return self._estimated_size_bytes


@dataclass(frozen=True, slots=True)
class PluginEventEnvelope:
    record_sequence: int | None
    journal_sequence: int
    run_id: str
    plan_digest: str
    publisher_instance: str
    local_topic: str
    qualified_topic: str
    published_monotonic_ns: int
    committed: CommittedTickEnvelope | None
    payload: Mapping[str, object]
    _estimated_size_bytes: int = field(
        default=0,
        init=False,
        repr=False,
        compare=False,
        metadata={"portable": False},
    )
    schema: str = field(default="fastsim-plugin-event-envelope/1", init=False)

    def __post_init__(self) -> None:
        _validate_optional_sequence(self.record_sequence, "plugin event record_sequence")
        _validate_positive_int(self.journal_sequence, "plugin event journal_sequence")
        _validate_positive_int(self.published_monotonic_ns, "plugin event published_monotonic_ns")
        for label in ("run_id", "publisher_instance", "local_topic", "qualified_topic"):
            _validate_identity(getattr(self, label), f"plugin event {label}")
        _validate_digest(self.plan_digest, "plugin event plan_digest")
        if self.committed is not None and type(self.committed) is not CommittedTickEnvelope:
            raise TypeError("plugin event committed stamp must be a CommittedTickEnvelope or None")
        if type(self.payload) is not type(MappingProxyType({})):
            raise TypeError("plugin event payload must retain the immutable published payload")
        object.__setattr__(self, "_estimated_size_bytes", _portable_size(self))

    @property
    def estimated_size_bytes(self) -> int:
        """Conservative byte charge for the portable encoded envelope."""

        return self._estimated_size_bytes


@dataclass(frozen=True, slots=True)
class RunManifestSnapshot:
    run_id: str
    plan_digest: str
    name: str
    seed: int
    rates: FrozenDict[str, object]
    launch_profile: str
    backend: FrozenDict[str, object]
    components: tuple[FrozenDict[str, object], ...]
    plugins: tuple[FrozenDict[str, object], ...]
    observations: tuple[FrozenDict[str, object], ...]
    control_targets: tuple[FrozenDict[str, object], ...]
    package_versions: FrozenDict[str, object]
    simulation_contract_digest: str
    replay_contract_digest: str
    schema: str = field(default="fastsim-run-manifest/1", init=False)

    def __post_init__(self) -> None:
        _validate_identity(self.run_id, "manifest run_id")
        _validate_digest(self.plan_digest, "manifest plan_digest")
        _validate_digest(self.simulation_contract_digest, "manifest simulation_contract_digest")
        _validate_digest(self.replay_contract_digest, "manifest replay_contract_digest")
        _validate_identity(self.name, "manifest name")
        _validate_identity(self.launch_profile, "manifest launch_profile")
        if type(self.seed) is not int:
            raise TypeError("manifest seed must be an exact integer")
        for label, value in (
            ("rates", self.rates),
            ("backend", self.backend),
            ("package_versions", self.package_versions),
        ):
            if not isinstance(value, FrozenDict):
                raise TypeError(f"manifest {label} must be an immutable portable mapping")
        for label, values in (
            ("components", self.components),
            ("plugins", self.plugins),
            ("observations", self.observations),
            ("control_targets", self.control_targets),
        ):
            if type(values) is not tuple or any(not isinstance(value, FrozenDict) for value in values):
                raise TypeError(f"manifest {label} must be a tuple of immutable portable mappings")


class ScopedRunLifecycleSubscription:
    __slots__ = ("_close_lock", "_instance", "_max_item_bytes", "_on_close", "_plan_digest", "_subscription", "_token")

    def __init__(
        self,
        subscription: RuntimeEventSubscription,
        token: _RevocationPort,
        *,
        instance: str,
        plan_digest: str,
        max_item_bytes: int,
        on_close: Callable[[ScopedRunLifecycleSubscription], None] | None = None,
    ) -> None:
        self._subscription = subscription
        self._token = token
        self._instance = instance
        self._plan_digest = plan_digest
        self._max_item_bytes = max_item_bytes
        self._on_close = on_close
        self._close_lock = threading.Lock()

    @property
    def closed(self) -> bool:
        return self._subscription.closed

    @property
    def dropped(self) -> int:
        return self._subscription.dropped

    def get(self, timeout: float | None = None) -> RunLifecycleEnvelope:
        self._token.require_active(RUN_LIFECYCLE_SERVICE_ID)
        event = self._subscription.get(timeout)
        envelope = _lifecycle_envelope(event, self._plan_digest)
        if envelope.estimated_size_bytes > self._max_item_bytes:
            self.close()
            raise RuntimeError("lifecycle envelope exceeds max_item_bytes")
        return envelope

    async def get_async(self, timeout: float | None = None) -> RunLifecycleEnvelope:
        return await asyncio.to_thread(self.get, timeout)

    def close(self) -> None:
        self._subscription.close()
        with self._close_lock:
            on_close, self._on_close = self._on_close, None
        if on_close is not None:
            on_close(self)


class ScopedRunLifecycleGrant:
    __slots__ = (
        "_application_state",
        "_coordinator",
        "_instance",
        "_mutation_lock",
        "_mutations_open",
        "_plan_digest",
        "_role",
        "_runtime",
        "_subscriptions",
        "_subscriptions_lock",
        "_token",
    )

    def __init__(
        self,
        runtime: RuntimeService,
        plan_digest: str,
        token: _RevocationPort,
        instance: str,
        *,
        role: str = "interface",
        coordinator: _RunTerminalPort | None = None,
        application_state: Callable[[], str] | None = None,
    ) -> None:
        self._runtime: RuntimeService | None = runtime
        self._plan_digest = plan_digest
        self._token = token
        self._instance = instance
        self._role = role
        self._mutation_lock = threading.Lock()
        self._mutations_open = True
        self._coordinator = coordinator
        self._application_state = application_state
        self._subscriptions: set[ScopedRunLifecycleSubscription] = set()
        self._subscriptions_lock = threading.Lock()

    @property
    def service_id(self) -> str:
        return RUN_LIFECYCLE_SERVICE_ID

    @property
    def snapshot(self) -> RunLifecycleSnapshot:
        self._token.require_active(self.service_id)
        runtime = self._runtime
        if runtime is None:
            raise self._token.revoked_error(self.service_id) from None
        snapshot = runtime.snapshot
        coordinator = self._coordinator
        completion = None if coordinator is None else coordinator.snapshot()
        winner = None if completion is None else completion.winner
        outcome = None if completion is None else completion.final_outcome
        return RunLifecycleSnapshot(
            run_id=snapshot.run_id,
            plan_digest=self._plan_digest,
            runtime_state=snapshot.state.value,
            application_state=("unavailable" if self._application_state is None else self._application_state()),
            committed=runtime.committed_tick,
            completion_state="open" if completion is None else completion.state,
            winning_request=(
                None
                if winner is None
                else freeze(
                    {
                        "request_id": winner.request_id,
                        "requester_instance": winner.requester_instance,
                        "completion_sequence": winner.completion_sequence,
                        "outcome": winner.outcome.value,
                        "reason_code": winner.reason_code,
                        "summary": winner.summary,
                    }
                )
            ),
            final_outcome=(
                None
                if outcome is None
                else freeze(
                    {
                        "outcome": outcome.outcome.value,
                        "reason_code": outcome.reason_code,
                        "stop_reason": outcome.stop_reason,
                        "degraded": outcome.degraded,
                        "source": outcome.source,
                        "required_finalizer_failures": outcome.required_finalizer_failures,
                        "optional_finalizer_failures": outcome.optional_finalizer_failures,
                    }
                )
            ),
            completion=completion,
        )

    def request_completion(self, request: RunCompletionRequest) -> object:
        self._token.require_active(self.service_id)
        with self._mutation_lock:
            if not self._mutations_open:
                raise PluginServiceRevokedError(
                    service_id=self.service_id,
                    instance=self._instance,
                    reason="terminal observer mode is read-only",
                ) from None
            coordinator = self._coordinator
            if coordinator is None:
                raise RuntimeError("Run completion coordination is unavailable")
            return coordinator.request_completion(self._instance, request)

    def register_finalizer(self, request: FinalizerRegistrationRequest) -> ScopedFinalizerHandle:
        self._token.require_active(self.service_id)
        with self._mutation_lock:
            if not self._mutations_open:
                raise PluginServiceRevokedError(
                    service_id=self.service_id,
                    instance=self._instance,
                    reason="terminal observer mode is read-only",
                ) from None
            coordinator = self._coordinator
            if coordinator is None:
                raise RuntimeError("Run finalizer coordination is unavailable")
            return coordinator.register_finalizer(
                self._instance,
                self._role,
                request,
                token=self._token,
                service_id=self.service_id,
            )

    def subscribe(
        self,
        capacity: int = 64,
        max_item_bytes: int = 1_048_576,
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> ScopedRunLifecycleSubscription:
        capacity, max_item_bytes = _validate_subscription_limits(capacity, max_item_bytes)
        with self._subscriptions_lock:
            self._token.require_active(self.service_id)
            runtime = self._runtime
            if runtime is None:
                raise self._token.revoked_error(self.service_id) from None
            scoped = ScopedRunLifecycleSubscription(
                runtime.subscribe_events(
                    capacity,
                    replay_history=replay_history,
                    from_record_sequence=from_record_sequence,
                ),
                self._token,
                instance=self._instance,
                plan_digest=self._plan_digest,
                max_item_bytes=max_item_bytes,
                on_close=self._forget_subscription,
            )
            self._subscriptions.add(scoped)
            return scoped

    def _forget_subscription(self, subscription: ScopedRunLifecycleSubscription) -> None:
        with self._subscriptions_lock:
            self._subscriptions.discard(subscription)

    def _restrict_to_readonly(self) -> None:
        """Linearize terminal-observer mutation revocation without closing reads."""

        with self._mutation_lock:
            self._mutations_open = False

    async def _revoke(self, deadline: float) -> None:
        del deadline
        self._restrict_to_readonly()
        with self._subscriptions_lock:
            subscriptions = tuple(self._subscriptions)
            self._subscriptions.clear()
            self._runtime = None
        for subscription in subscriptions:
            subscription.close()
        with self._mutation_lock:
            self._coordinator = None


class PluginEventSubscription:
    __slots__ = (
        "_capacity",
        "_closed",
        "_condition",
        "_dropped",
        "_failure",
        "_items",
        "_max_item_bytes",
        "_overload",
        "_topics",
    )

    def __init__(self, capacity: int, max_item_bytes: int, overload: str, topics: tuple[str, ...]) -> None:
        self._capacity, self._max_item_bytes = _validate_subscription_limits(capacity, max_item_bytes)
        if type(overload) is not str or overload not in _OVERLOAD_POLICIES:
            raise ValueError("event overload must be fail_run, degrade_recording, drop_oldest or drop_newest")
        if (
            type(topics) is not tuple
            or any(type(topic) is not str or not topic for topic in topics)
            or len(set(topics)) != len(topics)
        ):
            raise TypeError("event topics must be a unique tuple of non-empty prefixes")
        self._overload = overload
        self._topics = tuple(sorted(topics))
        self._items: deque[PluginEventEnvelope] = deque()
        self._dropped = 0
        self._closed = False
        self._failure: RuntimeError | None = None
        self._condition = threading.Condition()

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    @property
    def dropped(self) -> int:
        with self._condition:
            return self._dropped

    def _publish(self, envelope: PluginEventEnvelope) -> None:
        if self._topics and not any(envelope.qualified_topic.startswith(prefix) for prefix in self._topics):
            return
        item_bytes = envelope.estimated_size_bytes
        with self._condition:
            if self._closed:
                return
            if item_bytes > self._max_item_bytes:
                self._disconnect("plugin event exceeds max_item_bytes")
                return
            if len(self._items) >= self._capacity:
                self._dropped += 1
                if self._overload == "drop_newest":
                    return
                if self._overload == "drop_oldest":
                    self._items.popleft()
                else:
                    self._disconnect(f"plugin event subscription overloaded ({self._overload})")
                    return
            self._items.append(envelope)
            self._condition.notify()

    def _bootstrap(self, envelopes: tuple[PluginEventEnvelope, ...]) -> None:
        """Install an exact topic-filtered prefix before live publication begins."""

        selected = tuple(
            envelope
            for envelope in envelopes
            if not self._topics or any(envelope.qualified_topic.startswith(prefix) for prefix in self._topics)
        )
        if any(envelope.estimated_size_bytes > self._max_item_bytes for envelope in selected):
            raise RecordingHistoryUnavailableError("plugin event replay contains an item exceeding max_item_bytes")
        if len(selected) > self._capacity:
            raise RecordingHistoryUnavailableError("plugin event replay exceeds subscription capacity")
        with self._condition:
            if self._closed or self._items:
                raise RuntimeError("plugin event subscription cannot be bootstrapped")
            self._items.extend(selected)
            if selected:
                self._condition.notify_all()

    def _disconnect(self, reason: str) -> None:
        self._failure = RuntimeError(reason)
        self._closed = True
        self._condition.notify_all()

    def get(self, timeout: float | None = None) -> PluginEventEnvelope:
        if timeout is not None and (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise ValueError("event subscription timeout must be finite and non-negative")
        with self._condition:
            available = self._condition.wait_for(lambda: bool(self._items) or self._closed, timeout)
            if not available:
                raise TimeoutError("plugin event subscription timed out")
            if self._items:
                return self._items.popleft()
            if self._failure is not None:
                raise self._failure
            raise RuntimeError("plugin event subscription is closed")

    async def get_async(self, timeout: float | None = None) -> PluginEventEnvelope:
        return await asyncio.to_thread(self.get, timeout)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class ScopedPluginEventSubscription:
    __slots__ = ("_close_lock", "_on_close", "_subscription", "_token")

    def __init__(
        self,
        subscription: PluginEventSubscription,
        token: _RevocationPort,
        *,
        on_close: Callable[[ScopedPluginEventSubscription], None] | None = None,
    ) -> None:
        self._subscription = subscription
        self._token = token
        self._on_close = on_close
        self._close_lock = threading.Lock()

    @property
    def closed(self) -> bool:
        return self._subscription.closed

    @property
    def dropped(self) -> int:
        return self._subscription.dropped

    def get(self, timeout: float | None = None) -> PluginEventEnvelope:
        self._token.require_active(EVENT_SUBSCRIBE_SERVICE_ID)
        return self._subscription.get(timeout)

    async def get_async(self, timeout: float | None = None) -> PluginEventEnvelope:
        self._token.require_active(EVENT_SUBSCRIBE_SERVICE_ID)
        return await self._subscription.get_async(timeout)

    def close(self) -> None:
        self._subscription.close()
        with self._close_lock:
            on_close, self._on_close = self._on_close, None
        if on_close is not None:
            on_close(self)


class _EventSubscribePort(Protocol):
    def __call__(
        self,
        capacity: int,
        max_item_bytes: int,
        overload: str,
        topics: tuple[str, ...],
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> PluginEventSubscription: ...


class ScopedEventSubscribeGrant:
    __slots__ = ("_instance", "_subscribe", "_subscriptions", "_subscriptions_lock", "_token")

    def __init__(
        self,
        subscribe: _EventSubscribePort,
        token: _RevocationPort,
        instance: str,
    ) -> None:
        self._subscribe: _EventSubscribePort | None = subscribe
        self._token = token
        self._instance = instance
        self._subscriptions: set[ScopedPluginEventSubscription] = set()
        self._subscriptions_lock = threading.Lock()

    @property
    def service_id(self) -> str:
        return EVENT_SUBSCRIBE_SERVICE_ID

    def subscribe(
        self,
        capacity: int = 64,
        max_item_bytes: int = 1_048_576,
        overload: str = "drop_oldest",
        topics: tuple[str, ...] = (),
        *,
        replay_history: bool = False,
        from_record_sequence: int | None = None,
    ) -> ScopedPluginEventSubscription:
        with self._subscriptions_lock:
            self._token.require_active(self.service_id)
            subscribe = self._subscribe
            if subscribe is None:
                raise self._token.revoked_error(self.service_id) from None
            scoped = ScopedPluginEventSubscription(
                subscribe(
                    capacity,
                    max_item_bytes,
                    overload,
                    topics,
                    replay_history=replay_history,
                    from_record_sequence=from_record_sequence,
                ),
                self._token,
                on_close=self._forget_subscription,
            )
            self._subscriptions.add(scoped)
            return scoped

    def _forget_subscription(self, subscription: ScopedPluginEventSubscription) -> None:
        with self._subscriptions_lock:
            self._subscriptions.discard(subscription)

    async def _revoke(self, deadline: float) -> None:
        del deadline
        with self._subscriptions_lock:
            subscriptions = tuple(self._subscriptions)
            self._subscriptions.clear()
            self._subscribe = None
        for subscription in subscriptions:
            subscription.close()


class ScopedRunManifestGrant:
    __slots__ = ("_control", "_instance", "_media_descriptors", "_plan", "_runtime", "_token")

    def __init__(
        self,
        plan: ExecutionPlan,
        runtime: RuntimeService,
        control: ControlService,
        token: _RevocationPort,
        instance: str,
        media_descriptors: tuple[EncodedMediaDescriptor, ...] = (),
    ) -> None:
        if type(media_descriptors) is not tuple or any(
            type(descriptor) is not EncodedMediaDescriptor for descriptor in media_descriptors
        ):
            raise TypeError("run manifest media descriptors must be an exact immutable tuple")
        self._plan: ExecutionPlan | None = plan
        self._runtime: RuntimeService | None = runtime
        self._control: ControlService | None = control
        self._token = token
        self._instance = instance
        self._media_descriptors = media_descriptors

    @property
    def service_id(self) -> str:
        return RUN_MANIFEST_SERVICE_ID

    def get(self) -> RunManifestSnapshot:
        self._token.require_active(self.service_id)
        plan, runtime, control = self._plan, self._runtime, self._control
        if plan is None or runtime is None or control is None:
            raise self._token.revoked_error(self.service_id) from None
        if runtime.committed_tick is None:
            raise RuntimeError("run manifest is unavailable before Runtime prepare")
        return build_run_manifest(plan, runtime, control, media_descriptors=self._media_descriptors)

    async def _revoke(self, deadline: float) -> None:
        del deadline
        self._plan = None
        self._runtime = None
        self._control = None


def build_run_manifest(
    plan: ExecutionPlan,
    runtime: RuntimeService,
    control: ControlService,
    *,
    media_descriptors: tuple[EncodedMediaDescriptor, ...] = (),
) -> RunManifestSnapshot:
    runtime_values = thaw(plan.runtime)
    rates = {
        key: value for key, value in sorted(runtime_values.items()) if key.endswith("_hz") or key in {"rate_policy"}
    }
    contract_rates = dict(rates)
    physics_substeps = runtime_values.get("physics_substeps")
    if physics_substeps is not None:
        physics_hz = float(runtime_values["physics_hz"])
        native_physics_hz = physics_hz * physics_substeps
        physics_integration_contract = {
            "physics_hz": physics_hz,
            "physics_substeps": physics_substeps,
            "native_physics_hz": native_physics_hz,
            "native_physics_dt_seconds": 1.0 / native_physics_hz,
        }
        rates.update(
            {
                "requested_physics_substeps": physics_substeps,
                "physics_substeps": physics_substeps,
                "physics_substeps_source": "runtime.physics_substeps",
                "native_physics_hz": native_physics_hz,
                "native_physics_dt_seconds": 1.0 / native_physics_hz,
                "physics_integration_contract_digest": content_digest(physics_integration_contract),
            }
        )
    launch_profile = str(runtime_values.get("launch_profile", "default"))
    components = tuple(
        freeze(
            {
                "identity": component.identity,
                "kind": component.kind,
                "manifest_sha256": component.manifest_sha256,
                "resources": [
                    {
                        "dependencies": list(resource.dependencies),
                        "format": resource.format,
                        "name": resource.name,
                        "role": resource.role,
                        "sha256": resource.sha256,
                    }
                    for resource in component.resources
                ],
                "variant": component.variant,
                "version": component.version,
            }
        )
        for component in plan.components
    )
    plugin_records = thaw(plan.plugins)
    plugins = tuple(
        freeze(
            {
                "config_sha256": content_digest(record.get("config", {})),
                "identity": record["component"]["identity"],
                "instance": instance,
                "manifest_sha256": record["component"]["manifest_sha256"],
                "role": record["role"],
                "variant": record["component"]["variant"],
                "version": record["component"]["version"],
            }
        )
        for instance, record in sorted(plugin_records.items())
    )
    raw_observations = tuple(
        freeze(
            {
                "dtype": descriptor.dtype,
                "entity_id": descriptor.entity_id.value,
                "failure_policy": descriptor.failure_policy.value,
                "frame": descriptor.frame,
                "key": descriptor.key.value,
                "max_age_ticks": descriptor.max_age_ticks,
                "provider": descriptor.provider,
                "provider_version": descriptor.provider_version,
                "provenance": dict(descriptor.provenance),
                "required": descriptor.required,
                "schema": descriptor.schema,
                "shape": list(descriptor.shape),
                "unit": descriptor.unit,
            }
        )
        for descriptor in runtime.observations.descriptors
    )
    observations_by_key = {str(item["key"]): item for item in raw_observations}
    for descriptor in media_descriptors:
        item = freeze(_encoded_media_observation_contract(descriptor, raw_observations))
        if descriptor.source_channel in observations_by_key:
            raise ValueError("run manifest encoded media duplicates an observation descriptor")
        observations_by_key[descriptor.source_channel] = item
    observations = tuple(observations_by_key[key] for key in sorted(observations_by_key))
    control_targets = tuple(
        freeze(_portable_control_target(control.describe_target(resource))) for resource in control.target_resources()
    )
    entity_contract = _portable_entity_contract(thaw(plan.entities), backend=plan.backend)
    simulation_contract = {
        "control_targets": [thaw(item) for item in control_targets],
        "entities": entity_contract,
        "observations": [_portable_observation_contract(thaw(item)) for item in observations],
        "runtime": {"rates": contract_rates, "seed": runtime_values.get("seed", 0)},
    }
    _reject_sensitive_or_host_specific(simulation_contract)
    replay_rate_fields = ("control_hz", "physics_hz", "rate_policy")
    replay_rates = {key: contract_rates[key] for key in replay_rate_fields if key in contract_rates}
    replay_contract = {
        "control_targets": [thaw(item) for item in control_targets],
        "entities": {
            entity_id: value
            for entity_id, value in entity_contract.items()
            if not (isinstance(value, Mapping) and value.get("kind") == "sensor")
        },
        "runtime": {"rates": replay_rates, "seed": runtime_values.get("seed", 0)},
    }
    _reject_sensitive_or_host_specific(replay_contract)
    try:
        package_version = metadata.version("fastsim")
    except metadata.PackageNotFoundError:
        package_version = "0+local"
    return RunManifestSnapshot(
        run_id=runtime.snapshot.run_id,
        plan_digest=plan.digest,
        name=plan.name,
        seed=int(runtime_values.get("seed", 0)),
        rates=freeze(rates),
        launch_profile=launch_profile,
        backend=freeze({"alias": plan.backend, "contract_versions": ["fastsim-execution-plan/2"]}),
        components=components,
        plugins=plugins,
        observations=observations,
        control_targets=control_targets,
        package_versions=freeze({"fastsim": package_version}),
        simulation_contract_digest=content_digest(simulation_contract),
        replay_contract_digest=content_digest(replay_contract),
    )


def _encoded_media_observation_contract(
    descriptor: EncodedMediaDescriptor,
    observations: tuple[Mapping[str, object], ...] = (),
) -> dict[str, object]:
    attributes = descriptor.attributes
    required = (
        "projection_model",
        "distortion_model",
        "near_plane_m",
        "far_plane_m",
        "horizontal_fov_degrees",
        "pixel_convention",
        "optical_frame_convention",
    )
    if any(name not in attributes for name in required):
        raise ValueError("encoded media descriptor lacks camera calibration provenance")
    # Encoded media attributes are deliberately scalar-only. Calibration arrays
    # belong to the associated observation contract, never reconstructed defaults.
    calibration = None
    for observation in observations:
        provenance = observation.get("provenance", {})
        if (
            observation.get("entity_id") == descriptor.entity_id
            and observation.get("schema") == "sensor.camera.intrinsics@1"
            and isinstance(provenance, Mapping)
            and provenance.get("calibration_digest") == descriptor.calibration_digest
        ):
            calibration = dict(provenance)
            break
    if calibration is None and attributes["projection_model"] != "pinhole":
        raise ValueError("encoded media lacks matching camera intrinsics calibration observation")
    if calibration is not None:
        for name in required:
            if calibration.get(name) != attributes[name]:
                raise ValueError(f"encoded media calibration observation disagrees on {name}")
        if calibration.get("width_px") != descriptor.width_px or calibration.get("height_px") != descriptor.height_px:
            raise ValueError("encoded media calibration observation disagrees on resolution")
    return {
        "dtype": "uint8",
        "entity_id": descriptor.entity_id,
        "failure_policy": "fail_runtime" if descriptor.required else "isolate",
        "frame": "sensor",
        "key": descriptor.source_channel,
        "max_age_ticks": 0,
        "provider": "fastsim.media",
        "provider_version": "1",
        "provenance": calibration
        if calibration is not None
        else {
            "calibration_digest": descriptor.calibration_digest,
            "distortion_model": attributes["distortion_model"],
            "distortion_parameters": [],
            "far_plane_m": attributes["far_plane_m"],
            "height_px": descriptor.height_px,
            "horizontal_fov_degrees": attributes["horizontal_fov_degrees"],
            "near_plane_m": attributes["near_plane_m"],
            "optical_frame_convention": attributes["optical_frame_convention"],
            "pixel_convention": attributes["pixel_convention"],
            "projection_model": attributes["projection_model"],
            "width_px": descriptor.width_px,
        },
        "required": descriptor.required,
        "schema": "sensor.camera.rgb@1",
        "shape": [descriptor.height_px, descriptor.width_px, 3],
        "unit": "pixel",
    }


def _portable_control_target(capability: object) -> dict[str, object]:
    command_spaces = []
    for item in capability.command_spaces:
        command_spaces.append(
            {
                "allowed_frames": None if item.allowed_frames is None else list(item.allowed_frames),
                "axes": [{"name": axis.name, "units": list(axis.units)} for axis in item.axes],
                "command_space_id": item.command_space_id.value,
                "controller_ids": [value.value for value in item.controller_ids],
                "default_frame": item.default_frame,
                "frame_requirement": item.frame_requirement.value,
                "required_semantics": {key: list(value) for key, value in item.required_semantics.items()},
                "supports_linear": item.supports_linear,
                "unit_rule": item.unit_rule.value,
            }
        )
    return {
        "command_spaces": command_spaces,
        "controllers": [item.value for item in capability.controller_ids],
        "entity_id": capability.resource.entity_id.value,
        "max_command_rate_hz": capability.max_command_rate_hz,
        "resource_group": capability.resource.group.value,
    }


def _portable_observation_contract(observation: object) -> dict[str, object]:
    """Project a public observation record onto backend-neutral semantics.

    Provider identity and version remain in ``RunManifestSnapshot.observations`` for
    provenance, but do not determine whether the same logical recording can be
    replayed by another backend.
    """

    if not isinstance(observation, Mapping):
        raise TypeError("manifest observation records must be mappings")
    return {field: observation[field] for field in _PORTABLE_OBSERVATION_FIELDS}


def _portable_entity_contract(
    entities: Mapping[str, object],
    *,
    backend: str,
) -> dict[str, object]:
    result: dict[str, object] = {}
    fields = (
        "component",
        "enabled",
        "id",
        "initial_state",
        "kind",
        "mount",
        "params",
        "pose",
        "scale",
        "semantics",
    )
    for entity_id, value in sorted(entities.items()):
        if not isinstance(value, Mapping):
            raise TypeError("manifest entity records must be mappings")
        entity = {key: value.get(key) for key in fields if key in value}
        params = entity.get("params")
        if isinstance(params, Mapping):
            entity["params"] = _portable_entity_params(value, params, backend=backend)
        component = entity.get("component")
        if isinstance(component, Mapping):
            entity["component"] = {
                key: component[key] for key in ("identity", "manifest_sha256", "version") if key in component
            }
        result[entity_id] = entity
    return result


def _portable_entity_params(
    entity: Mapping[str, object],
    params: Mapping[str, object],
    *,
    backend: str,
) -> dict[str, object]:
    """Exclude only an exact, already-validated native drive profile."""

    if "articulation_drive" not in params:
        return dict(params)
    if entity.get("kind") not in {"articulation", "robot"}:
        raise ValueError("articulation_drive is valid only on articulation entities")
    profile = params["articulation_drive"]
    if not isinstance(profile, Mapping) or set(profile) != {"backend", "joints", "schema"}:
        raise ValueError("articulation_drive has an invalid portable profile shape")
    if profile["schema"] != "fastsim-articulation-drive-profile/1":
        raise ValueError("articulation_drive has an unsupported schema")
    profile_backend = profile["backend"]
    if profile_backend not in {"mujoco", "pybullet"}:
        raise ValueError("articulation_drive has an unsupported backend")
    if profile_backend != backend:
        raise ValueError("articulation_drive backend differs from the ExecutionPlan backend")
    component = entity.get("component")
    if not isinstance(component, Mapping) or component.get("variant") != profile_backend:
        raise ValueError("articulation_drive backend differs from the selected component variant")
    semantics = entity.get("semantics")
    declared = None if not isinstance(semantics, Mapping) else semantics.get("joints")
    if not isinstance(declared, (list, tuple)) or any(type(item) is not str for item in declared):
        raise ValueError("articulation_drive requires declared stable joints")
    joints = profile["joints"]
    if not isinstance(joints, Mapping) or not joints or len(joints) > len(declared):
        raise ValueError("articulation_drive joints have an invalid shape")
    declared_set = set(declared)
    for joint_name, settings in joints.items():
        if type(joint_name) is not str or joint_name not in declared_set or not isinstance(settings, Mapping):
            raise ValueError("articulation_drive contains an undeclared joint")
        fields = set(settings)
        if profile_backend == "mujoco":
            valid_fields = fields == {"position_damping", "position_stiffness"}
        else:
            valid_fields = fields in ({"position_gain"}, {"position_gain", "velocity_gain"})
        if not valid_fields:
            raise ValueError("articulation_drive contains invalid joint settings")
        for number in settings.values():
            if type(number) is not float or not math.isfinite(number):
                raise ValueError("articulation_drive settings must be canonical finite floats")
            if profile_backend == "mujoco" and number < 0.0:
                raise ValueError("MuJoCo articulation_drive settings must be nonnegative")
            if profile_backend == "pybullet" and not 0.0 <= number <= 1.0:
                raise ValueError("PyBullet articulation_drive gains must be in [0, 1]")
    # Native calibration remains in the locked Plan and full provenance but is
    # deliberately absent from the backend-neutral Replay compatibility digest.
    return {key: value for key, value in params.items() if key != "articulation_drive"}


def _reject_sensitive_or_host_specific(value: object, *, key: str = "") -> None:
    if any(marker in key.casefold() for marker in _SENSITIVE_KEYS):
        raise ValueError(f"manifest simulation contract contains forbidden sensitive field {key!r}")
    if isinstance(value, Mapping):
        for child_key, child in value.items():
            if type(child_key) is not str:
                raise TypeError("manifest mappings require exact string keys")
            _reject_sensitive_or_host_specific(child, key=child_key)
        return
    if isinstance(value, (tuple, list)):
        for child in value:
            _reject_sensitive_or_host_specific(child, key=key)
        return
    if type(value) is str:
        parsed = urllib.parse.urlsplit(value)
        if value.startswith("/") or parsed.query or parsed.fragment:
            raise ValueError("manifest simulation contract contains a host path or query-bearing URL")


def _lifecycle_envelope(event: RuntimeEvent, plan_digest: str) -> RunLifecycleEnvelope:
    return RunLifecycleEnvelope(
        record_sequence=event.record_sequence,
        lifecycle_sequence=event.sequence,
        run_id=event.run_id,
        plan_digest=plan_digest,
        event_kind=event.kind.value,
        runtime_state=event.state.value,
        published_monotonic_ns=event.published_monotonic_ns,
        committed=event.committed,
        details=freeze(dict(event.details)),
    )


def _portable_size(value: object) -> int:
    def portable(item: object) -> object:
        if item is None or type(item) in {bool, int, float, str}:
            return item
        if dataclasses.is_dataclass(item) and not isinstance(item, type):
            return {
                dataclass_field.name: portable(getattr(item, dataclass_field.name))
                for dataclass_field in dataclasses.fields(item)
                if dataclass_field.metadata.get("portable", True)
            }
        if isinstance(item, Mapping):
            return {key: portable(child) for key, child in item.items()}
        if isinstance(item, tuple | list):
            return [portable(child) for child in item]
        if isinstance(item, frozenset | set):
            return sorted((portable(child) for child in item), key=repr)
        return item

    return len(json.dumps(portable(value), ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"))


def _validate_subscription_limits(capacity: int, max_item_bytes: int) -> tuple[int, int]:
    if type(capacity) is not int or not 1 <= capacity <= _MAX_SUBSCRIPTION_CAPACITY:
        raise ValueError("subscription capacity must be an exact integer between 1 and 65536")
    if type(max_item_bytes) is not int or not 1 <= max_item_bytes <= _MAX_ITEM_BYTES:
        raise ValueError("subscription max_item_bytes must be an exact integer between 1 and 1048576")
    return capacity, max_item_bytes


def _validate_identity(value: object, label: str) -> None:
    if type(value) is not str or not value:
        raise TypeError(f"{label} must be an exact non-empty string")


def _validate_digest(value: object, label: str) -> None:
    if type(value) is not str or len(value) != 64 or any(character not in _SHA256 for character in value):
        raise TypeError(f"{label} must be a lowercase SHA-256 string")


def _validate_positive_int(value: object, label: str) -> None:
    if type(value) is not int or value <= 0:
        raise TypeError(f"{label} must be a positive exact integer")


def _validate_optional_sequence(value: object, label: str) -> None:
    if value is not None:
        _validate_positive_int(value, label)


__all__ = (
    "PluginEventEnvelope",
    "RunLifecycleEnvelope",
    "RunLifecycleSnapshot",
    "RunManifestSnapshot",
)
