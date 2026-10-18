from __future__ import annotations

import asyncio
import time
from dataclasses import replace

import numpy as np
import pytest
from test_service_broker import _Backend, _broker, _Executor, _plan, _plugin, _roots

from fastsim.application.recording_services import (
    PluginEventEnvelope,
    RunLifecycleEnvelope,
    RunManifestSnapshot,
    build_run_manifest,
)
from fastsim.application.services import ServiceBroker
from fastsim.control import ControlService
from fastsim.plan import ExecutionPlan, freeze
from fastsim.plugins import PluginBinding, PluginServiceRevokedError
from fastsim.runtime import (
    EntityId,
    ObservationDescriptor,
    ObservationKey,
    ProviderFailurePolicy,
    RecordingCaptureContext,
    RecordingSource,
    RuntimeEventKind,
    RuntimeKernel,
    RuntimeService,
)


class _ManifestObservationProvider:
    def __init__(self, descriptor: ObservationDescriptor) -> None:
        self._descriptor = descriptor

    @property
    def descriptor(self) -> ObservationDescriptor:
        return self._descriptor

    def sample(self, context: object) -> object:
        del context
        return np.zeros(self._descriptor.shape, dtype=self._descriptor.dtype)


def _manifest_for(
    descriptor: ObservationDescriptor | None = None,
    *,
    plan: ExecutionPlan | None = None,
) -> RunManifestSnapshot:
    selected_plan = plan or _plan({})
    kernel, runtime, control, _ = _roots(selected_plan)
    if descriptor is not None:
        kernel.observations.register(_ManifestObservationProvider(descriptor))
    try:
        return build_run_manifest(selected_plan, runtime, control)
    finally:
        kernel.close()


def _logical_joint_observation(**changes: object) -> ObservationDescriptor:
    descriptor = ObservationDescriptor(
        key=ObservationKey("robot.joint_position"),
        entity_id=EntityId("robots.droid"),
        schema="fastsim.robot.joint-position@1",
        shape=(7,),
        dtype="float64",
        frame="base",
        unit="rad",
        provider="unirobosim.isaaclab.joints",
        provider_version="0.10.2",
        required=True,
        failure_policy=ProviderFailurePolicy.FAIL_RUNTIME,
        max_age_ticks=0,
    )
    return replace(descriptor, **changes)


def test_lifecycle_projection_uses_the_runtime_committed_source_and_revokes_subscription() -> None:
    plan = _plan(
        {
            "observer": _plugin(
                "plugin://example/observer",
                role="interface",
                services=["run.lifecycle"],
            )
        }
    )
    broker, kernel, _ = _broker(plan)
    lifecycle = broker.grant(PluginBinding.from_plan(plan, "observer")).require("run.lifecycle")
    subscription = lifecycle.subscribe(capacity=32, max_item_bytes=4096)
    assert lifecycle.snapshot.committed is None
    assert lifecycle.snapshot.application_state == "unavailable"

    kernel.prepare()
    assert lifecycle.snapshot.committed == kernel.committed_tick
    projected = []
    while True:
        try:
            projected.append(subscription.get(0.001))
        except TimeoutError:
            break
    observation_commit = next(
        item for item in projected if item.event_kind == RuntimeEventKind.OBSERVATION_COMMITTED.value
    )
    assert isinstance(observation_commit, RunLifecycleEnvelope)
    assert observation_commit.committed == kernel.committed_tick
    assert observation_commit.record_sequence is None
    assert observation_commit.published_monotonic_ns > 0
    assert 0 < observation_commit.estimated_size_bytes < 4096

    asyncio.run(broker.revoke("observer", "projection revoked"))
    assert subscription.closed
    with pytest.raises(PluginServiceRevokedError, match="projection revoked"):
        subscription.get(0.0)
    kernel.close()


def test_event_subscribe_filters_qualified_topics_and_stamps_the_latest_commit() -> None:
    plan = _plan(
        {
            "publisher": _plugin("plugin://example/publisher", services=["event.publish"]),
            "recorder": _plugin(
                "plugin://example/recorder",
                role="data_consumer",
                services=["event.subscribe"],
            ),
        }
    )
    broker, kernel, _ = _broker(plan)
    publisher = broker.grant(PluginBinding.from_plan(plan, "publisher")).require("event.publish")
    event_service = broker.grant(PluginBinding.from_plan(plan, "recorder")).require("event.subscribe")
    subscription = event_service.subscribe(
        capacity=4,
        max_item_bytes=4096,
        overload="drop_oldest",
        topics=("plugin/publisher/action.",),
    )
    kernel.prepare()

    publisher.publish("diagnostic", {"ignored": True})
    publisher.publish("action.finished", {"ok": True})
    envelope = subscription.get(0.1)
    assert isinstance(envelope, PluginEventEnvelope)
    assert envelope.journal_sequence == 2
    assert envelope.local_topic == "action.finished"
    assert envelope.qualified_topic == "plugin/publisher/action.finished"
    assert envelope.committed == kernel.committed_tick
    assert envelope.record_sequence is None
    assert 0 < envelope.estimated_size_bytes < 4096

    asyncio.run(broker.revoke("recorder", "event stream revoked"))
    assert subscription.closed
    with pytest.raises(PluginServiceRevokedError, match="event stream revoked"):
        subscription.get(0.0)
    kernel.close()


def test_scoped_event_subscription_can_atomically_bootstrap_pre_prepare_history() -> None:
    plan = _plan(
        {
            "publisher": _plugin("plugin://example/publisher", services=["event.publish"]),
            "recorder": _plugin(
                "plugin://example/recorder",
                role="data_consumer",
                services=["event.subscribe"],
            ),
        }
    )
    capture = RecordingCaptureContext("run-1", {RecordingSource.PLUGIN_EVENT})
    broker, kernel, _ = _broker(plan, recording_capture=capture)
    publisher = broker.grant(PluginBinding.from_plan(plan, "publisher")).require("event.publish")
    event_service = broker.grant(PluginBinding.from_plan(plan, "recorder")).require("event.subscribe")
    publisher.publish("ready", {"before": "subscribe"})
    subscription = event_service.subscribe(
        capacity=4,
        max_item_bytes=4096,
        overload="fail_run",
        replay_history=True,
        from_record_sequence=1,
    )
    envelope = subscription.get(0)
    assert envelope.qualified_topic == "plugin/publisher/ready"
    assert envelope.record_sequence == 1
    subscription.close()
    kernel.close()


def test_scoped_lifecycle_subscription_can_bootstrap_runtime_prepare_history() -> None:
    plan = _plan(
        {
            "recorder": _plugin(
                "plugin://example/recorder",
                role="data_consumer",
                services=["run.lifecycle"],
            )
        }
    )
    capture = RecordingCaptureContext("run-1", {RecordingSource.LIFECYCLE})
    kernel = RuntimeKernel(
        plan,
        _Backend(),
        run_id=capture.run_id,
        record_sequence_allocator=capture.allocator_for(RecordingSource.LIFECYCLE),
        observation_record_sequence_allocator=None,
    )
    runtime = RuntimeService(kernel)
    broker = ServiceBroker(
        plan,
        runtime,
        ControlService(_Executor()),
        recording_capture=capture,
    )
    lifecycle = broker.grant(PluginBinding.from_plan(plan, "recorder")).require("run.lifecycle")
    kernel.prepare()
    subscription = lifecycle.subscribe(
        capacity=64,
        max_item_bytes=4096,
        replay_history=True,
        from_record_sequence=1,
    )
    first = subscription.get(0)
    assert first.record_sequence == 1
    assert first.event_kind == RuntimeEventKind.COMMAND_ACCEPTED.value
    subscription.close()
    kernel.close()


def test_manifest_is_post_prepare_immutable_sanitized_and_revocable() -> None:
    plan = _plan(
        {
            "observer": _plugin(
                "plugin://example/observer",
                role="interface",
                services=["run.manifest"],
                config={"private_token": "must-not-leak"},
            )
        }
    )
    broker, kernel, _ = _broker(plan)
    manifest_service = broker.grant(PluginBinding.from_plan(plan, "observer")).require("run.manifest")
    with pytest.raises(RuntimeError, match="before Runtime prepare"):
        manifest_service.get()

    kernel.prepare()
    manifest = manifest_service.get()
    assert isinstance(manifest, RunManifestSnapshot)
    assert manifest.schema == "fastsim-run-manifest/1"
    assert manifest.plan_digest == plan.digest
    assert manifest.simulation_contract_digest != plan.digest
    assert manifest.replay_contract_digest != plan.digest
    assert manifest.backend["alias"] == "oracle"
    assert manifest.plugins[0]["config_sha256"]
    assert "must-not-leak" not in repr(manifest)
    assert "manifest_source" not in repr(manifest)

    asyncio.run(broker.revoke("observer", "manifest revoked"))
    with pytest.raises(PluginServiceRevokedError, match="manifest revoked"):
        manifest_service.get()
    kernel.close()


def test_manifest_retains_observation_provider_provenance_without_digesting_it() -> None:
    calibration = {
        "calibration_digest": "a" * 64,
        "height_px": 720,
        "optical_frame_convention": "opencv",
        "projection_model": "pinhole",
        "width_px": 1280,
    }
    isaac = _manifest_for(
        _logical_joint_observation(
            provider="unirobosim.isaaclab.joints",
            provider_version="0.10.2",
            provenance=calibration,
        )
    )
    mujoco = _manifest_for(
        _logical_joint_observation(
            provider="unirobosim.mujoco.joints",
            provider_version="0.9.4",
            provenance={**calibration, "calibration_digest": "b" * 64},
        )
    )

    assert isaac.observations[0]["provider"] == "unirobosim.isaaclab.joints"
    assert isaac.observations[0]["provider_version"] == "0.10.2"
    assert mujoco.observations[0]["provider"] == "unirobosim.mujoco.joints"
    assert mujoco.observations[0]["provider_version"] == "0.9.4"
    assert isaac.observations[0]["provenance"]["calibration_digest"] == "a" * 64
    assert isaac.observations[0]["provenance"]["width_px"] == 1280
    assert isaac.simulation_contract_digest == mujoco.simulation_contract_digest
    assert isaac.replay_contract_digest == mujoco.replay_contract_digest


def test_replay_contract_ignores_render_only_sensor_entities_and_rates() -> None:
    baseline_plan = _plan({})
    sensor = {
        "component": {
            "identity": "sensor://fastsim/replay-camera",
            "manifest_sha256": "d" * 64,
            "variant": "isaaclab",
            "version": "1.0.0",
        },
        "enabled": True,
        "id": "sensors.replay-camera",
        "initial_state": {},
        "kind": "sensor",
        "mount": None,
        "params": {"height_px": 720, "width_px": 1280},
        "pose": {"quat_xyzw": [0.0, 0.0, 0.0, 1.0], "xyz_m": [2.0, -2.0, 1.5]},
        "resources": [],
        "scale": [1.0, 1.0, 1.0],
        "semantics": {"sensor_type": "camera"},
    }
    rendered_plan = replace(
        baseline_plan,
        entities=freeze({"sensors.replay-camera": sensor}),
        runtime=freeze({**dict(baseline_plan.runtime), "sensor_hz": {"sensors.replay-camera.camera.rgb": 20}}),
    )

    baseline = _manifest_for(plan=baseline_plan)
    rendered = _manifest_for(plan=rendered_plan)

    assert baseline.simulation_contract_digest != rendered.simulation_contract_digest
    assert baseline.replay_contract_digest == rendered.replay_contract_digest


def test_replay_contract_still_rejects_dynamics_rate_changes() -> None:
    baseline_plan = _plan({})
    changed_plan = replace(
        baseline_plan,
        runtime=freeze({**dict(baseline_plan.runtime), "physics_hz": 120}),
    )

    assert _manifest_for(plan=baseline_plan).replay_contract_digest != _manifest_for(
        plan=changed_plan
    ).replay_contract_digest


def test_manifest_records_explicit_physics_substeps_and_native_integration_rate() -> None:
    original_plan = _plan({})
    baseline_plan = replace(
        original_plan,
        backend="isaaclab",
        runtime=freeze({**dict(original_plan.runtime), "physics_hz": 60.0, "control_hz": 60.0}),
    )
    explicit_plan = replace(
        baseline_plan,
        backend="isaaclab",
        runtime=freeze(
            {
                **dict(baseline_plan.runtime),
                "physics_hz": 60.0,
                "control_hz": 60.0,
                "physics_substeps": 4,
            }
        ),
    )

    baseline = _manifest_for(plan=baseline_plan)
    explicit = _manifest_for(plan=explicit_plan)

    assert "physics_substeps" not in baseline.rates
    assert explicit.rates["requested_physics_substeps"] == 4
    assert explicit.rates["physics_substeps"] == 4
    assert explicit.rates["physics_substeps_source"] == "runtime.physics_substeps"
    assert explicit.rates["native_physics_hz"] == 240.0
    assert explicit.rates["native_physics_dt_seconds"] == pytest.approx(1 / 240)
    assert len(explicit.rates["physics_integration_contract_digest"]) == 64
    assert explicit.simulation_contract_digest == baseline.simulation_contract_digest
    assert explicit.replay_contract_digest == baseline.replay_contract_digest


@pytest.mark.parametrize(
    "changes",
    (
        {"key": ObservationKey("robot.joint_velocity")},
        {"entity_id": EntityId("robots.other")},
        {"schema": "fastsim.robot.joint-position@2"},
        {"shape": (8,)},
        {"dtype": "float32"},
        {"frame": "world"},
        {"unit": "dimensionless"},
        {"required": False},
        {"failure_policy": ProviderFailurePolicy.ISOLATE},
        {"max_age_ticks": 2},
    ),
    ids=(
        "key",
        "entity",
        "schema",
        "shape",
        "dtype",
        "frame",
        "unit",
        "required",
        "failure-policy",
        "max-age",
    ),
)
def test_manifest_digest_changes_for_each_logical_observation_contract_field(changes: dict[str, object]) -> None:
    baseline = _manifest_for(_logical_joint_observation())
    changed = _manifest_for(_logical_joint_observation(**changes))

    assert baseline.simulation_contract_digest != changed.simulation_contract_digest


def test_manifest_digest_already_excludes_backend_alias_selected_variant_and_resource() -> None:
    base_plan = _plan({})

    def backend_plan(alias: str, variant: str, resource: str) -> ExecutionPlan:
        entity = {
            "component": {
                "identity": "robot://fastsim/droid",
                "manifest_sha256": "e" * 64,
                "variant": variant,
                "version": "1.0.0",
            },
            "enabled": True,
            "id": "robots.droid",
            "initial_state": {},
            "kind": "robot",
            "mount": None,
            "params": {},
            "pose": {"quat_xyzw": [0.0, 0.0, 0.0, 1.0], "xyz_m": [0.0, 0.0, 0.0]},
            "resources": [{"name": "model", "resolved_uri": resource}],
            "scale": [1.0, 1.0, 1.0],
            "semantics": {"category": "robot", "joints": ["panda_joint1"]},
        }
        return replace(base_plan, backend=alias, entities=freeze({"robots.droid": entity}))

    isaac = _manifest_for(plan=backend_plan("isaaclab", "isaaclab", "file:///assets/droid.usd"))
    mujoco = _manifest_for(plan=backend_plan("mujoco", "mujoco", "file:///assets/droid.xml"))

    assert isaac.backend["alias"] == "isaaclab"
    assert mujoco.backend["alias"] == "mujoco"
    assert isaac.simulation_contract_digest == mujoco.simulation_contract_digest


def test_manifest_digest_excludes_backend_native_articulation_drive_profile_only() -> None:
    base_plan = _plan({})

    def backend_plan(backend: str, drive: dict[str, object], *, payload_mass: float = 0.0) -> ExecutionPlan:
        entity = {
            "component": {
                "identity": "robot://fastsim/droid",
                "manifest_sha256": "e" * 64,
                "variant": backend,
                "version": "1.0.0",
            },
            "enabled": True,
            "id": "robots.droid",
            "initial_state": {},
            "kind": "robot",
            "mount": None,
            "params": {
                "articulation_drive": drive,
                "payload_mass_kg": payload_mass,
            },
            "pose": {"quat_xyzw": [0.0, 0.0, 0.0, 1.0], "xyz_m": [0.0, 0.0, 0.0]},
            "resources": [],
            "scale": [1.0, 1.0, 1.0],
            "semantics": {"category": "robot", "joints": ["panda_joint1"]},
        }
        return replace(base_plan, backend=backend, entities=freeze({"robots.droid": entity}))

    mujoco = _manifest_for(
        plan=backend_plan(
            "mujoco",
            {
                "schema": "fastsim-articulation-drive-profile/1",
                "backend": "mujoco",
                "joints": {
                    "panda_joint1": {
                        "position_stiffness": 800.0,
                        "position_damping": 24.0,
                    }
                },
            },
        )
    )
    pybullet = _manifest_for(
        plan=backend_plan(
            "pybullet",
            {
                "schema": "fastsim-articulation-drive-profile/1",
                "backend": "pybullet",
                "joints": {"panda_joint1": {"position_gain": 0.1}},
            },
        )
    )
    changed_portable_param = _manifest_for(
        plan=backend_plan(
            "pybullet",
            {
                "schema": "fastsim-articulation-drive-profile/1",
                "backend": "pybullet",
                "joints": {"panda_joint1": {"position_gain": 0.1}},
            },
            payload_mass=1.0,
        )
    )

    assert mujoco.simulation_contract_digest == pybullet.simulation_contract_digest
    assert pybullet.simulation_contract_digest != changed_portable_param.simulation_contract_digest


@pytest.mark.parametrize(
    "malformed",
    (
        {"portable_semantic": "left"},
        {
            "schema": "fastsim-articulation-drive-profile/1",
            "backend": "pybullet",
            "joints": {"panda_joint1": {"position_gain": 1}},
        },
    ),
    ids=("unknown-shape", "noncanonical-number"),
)
def test_manifest_digest_fails_closed_for_malformed_articulation_drive(malformed: dict[str, object]) -> None:
    base_plan = _plan({})
    entity = {
        "component": {
            "identity": "robot://fastsim/droid",
            "manifest_sha256": "e" * 64,
            "variant": "pybullet",
            "version": "1.0.0",
        },
        "enabled": True,
        "id": "robots.droid",
        "initial_state": {},
        "kind": "robot",
        "mount": None,
        "params": {"articulation_drive": malformed},
        "pose": {"quat_xyzw": [0.0, 0.0, 0.0, 1.0], "xyz_m": [0.0, 0.0, 0.0]},
        "resources": [],
        "scale": [1.0, 1.0, 1.0],
        "semantics": {"joints": ["panda_joint1"]},
    }
    candidate = replace(base_plan, backend="pybullet", entities=freeze({"robots.droid": entity}))

    with pytest.raises(ValueError, match="articulation_drive"):
        _manifest_for(plan=candidate)


def test_manifest_digest_rejects_drive_profile_for_a_different_plan_backend() -> None:
    base_plan = _plan({})
    entity = {
        "component": {
            "identity": "robot://fastsim/droid",
            "manifest_sha256": "e" * 64,
            "variant": "mujoco",
            "version": "1.0.0",
        },
        "enabled": True,
        "id": "robots.droid",
        "initial_state": {},
        "kind": "robot",
        "mount": None,
        "params": {
            "articulation_drive": {
                "schema": "fastsim-articulation-drive-profile/1",
                "backend": "mujoco",
                "joints": {
                    "panda_joint1": {
                        "position_stiffness": 800.0,
                        "position_damping": 24.0,
                    }
                },
            }
        },
        "pose": {"quat_xyzw": [0.0, 0.0, 0.0, 1.0], "xyz_m": [0.0, 0.0, 0.0]},
        "resources": [],
        "scale": [1.0, 1.0, 1.0],
        "semantics": {"joints": ["panda_joint1"]},
    }
    candidate = replace(base_plan, backend="isaaclab", entities=freeze({"robots.droid": entity}))

    with pytest.raises(ValueError, match="ExecutionPlan backend"):
        _manifest_for(plan=candidate)


def test_service_broker_rejects_event_subscribe_for_control_producers() -> None:
    plan = _plan(
        {
            "driver": _plugin(
                "plugin://example/driver",
                role="control_producer",
                services=["event.subscribe"],
            )
        }
    )
    broker, _, _ = _broker(plan)
    with pytest.raises(Exception, match="cannot receive"):
        broker.grant(PluginBinding.from_plan(plan, "driver"))


def test_control_producer_can_read_manifest_for_replay_compatibility() -> None:
    plan = _plan(
        {
            "replay": _plugin(
                "plugin://example/replay",
                role="control_producer",
                services=["run.manifest"],
            )
        }
    )
    broker, kernel, _ = _broker(plan)
    manifest = broker.grant(PluginBinding.from_plan(plan, "replay")).require("run.manifest")
    kernel.prepare()
    assert manifest.get().plan_digest == plan.digest
    kernel.close()


def test_record_subscription_limits_match_the_frozen_contract() -> None:
    plan = _plan(
        {
            "observer": _plugin(
                "plugin://example/observer",
                role="interface",
                services=["run.lifecycle"],
            )
        }
    )
    broker, _, _ = _broker(plan)
    lifecycle = broker.grant(PluginBinding.from_plan(plan, "observer")).require("run.lifecycle")
    with pytest.raises(ValueError, match="65536"):
        lifecycle.subscribe(capacity=65_537)
    with pytest.raises(ValueError, match="1048576"):
        lifecycle.subscribe(max_item_bytes=1_048_577)


def test_terminal_observer_restriction_revokes_mutation_and_retains_declared_reads() -> None:
    async def scenario() -> None:
        plan = _plan(
            {
                "dashboard": _plugin(
                    "plugin://example/dashboard",
                    role="interface",
                    services=["event.publish", "run.lifecycle", "run.manifest"],
                )
            }
        )
        broker, kernel, _ = _broker(plan)
        services = broker.grant(PluginBinding.from_plan(plan, "dashboard"))
        publisher = services.require("event.publish")
        lifecycle = services.require("run.lifecycle")
        manifest = services.require("run.manifest")
        kernel.prepare()
        publisher.publish("before-cut", {"ok": True})

        await broker.restrict_interfaces_to_terminal_observer(deadline=time.monotonic() + 1.0)
        with pytest.raises(PluginServiceRevokedError):
            publisher.publish("after-readonly", {})
        with pytest.raises(PluginServiceRevokedError, match="read-only"):
            lifecycle.request_completion(object())
        assert lifecycle.snapshot.runtime_state == "ready"
        assert manifest.get().plan_digest == plan.digest

        await broker.revoke("dashboard", "observer stopped")
        kernel.close()

    asyncio.run(scenario())


def test_data_consumer_event_publish_is_closed_before_semantic_cut_reads_remain_live() -> None:
    async def scenario() -> None:
        plan = _plan(
            {
                "record": _plugin(
                    "plugin://example/record",
                    role="data_consumer",
                    services=["event.publish", "run.lifecycle"],
                )
            }
        )
        broker, kernel, _ = _broker(plan)
        services = broker.grant(PluginBinding.from_plan(plan, "record"))
        publisher = services.require("event.publish")
        lifecycle = services.require("run.lifecycle")
        kernel.prepare()
        publisher.publish("before-cut", {"ok": True})

        await broker.revoke_role_service(
            "data_consumer",
            "event.publish",
            deadline=time.monotonic() + 1.0,
        )
        with pytest.raises(PluginServiceRevokedError):
            publisher.publish("after-cut", {})
        assert lifecycle.snapshot.runtime_state == "ready"

        await broker.revoke("record", "consumer stopped")
        kernel.close()

    asyncio.run(scenario())
