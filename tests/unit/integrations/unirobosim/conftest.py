from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from fastsim.plan import (
    ExecutionPlan,
    ResolvedComponent,
    ResourceRecord,
    ScenarioPlan,
    content_digest,
    freeze,
)


def _seal(plan: ExecutionPlan) -> ExecutionPlan:
    return replace(plan, digest=content_digest(plan.to_dict(include_digest=False, portable=True)))


def _scenario_for_entity(entity_id: str, entity: dict[str, object]) -> ScenarioPlan:
    if entity_id == "environment":
        scene = {"environment": entity}
    else:
        group, name = entity_id.split(".", maxsplit=1)
        scene = {group: {name: entity}}
    frozen_scene = freeze(scene)
    return ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=freeze({"authoring_path": "scenario", "kind": "inline"}),
        scene=frozen_scene,
        behavior=None,
        evaluation=None,
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scene,
                "schema": "fastsim-scenario-plan/1",
            }
        ),
    )


@pytest.fixture
def plan_factory(tmp_path: Path):
    urdf_asset = (tmp_path / "robot.urdf").resolve()
    urdf_asset.write_text("<robot name='unit-test'/>", encoding="utf-8")
    usd_asset = (tmp_path / "robot.usdc").resolve()
    usd_asset.write_bytes(b"PXR-USDC\x00unit-test")
    default_joint_names = tuple(f"panda_joint{index}" for index in range(1, 8))

    def make(
        *,
        backend: str = "pybullet",
        scale: tuple[float, float, float] = (1.0, 1.0, 1.0),
        xyz_m: tuple[object, ...] = (0.0, 0.0, 0.0),
        quat_xyzw: tuple[object, ...] = (0.0, 0.0, 0.0, 1.0),
        joint_names: tuple[str, ...] | None = None,
        joint_units: dict[str, str] | None = None,
        initial_joints: dict[str, object] | None = None,
        resource_sha256: str | None = None,
        entity_kind: str = "robot",
        entity_id: str = "robots.franka",
        enabled: bool = True,
        capabilities: tuple[str, ...] = (),
        plugins: dict[str, object] | None = None,
        precedence: tuple[str, ...] = (),
        groups: dict[str, list[str]] | None = None,
        embedded_base_joints: dict[str, object] | None = None,
        launch_profile: str = "headless",
    ) -> ExecutionPlan:
        selected_joint_names = default_joint_names if joint_names is None else joint_names
        if backend == "isaaclab":
            asset = usd_asset
            media_type = "model/vnd.usd"
        else:
            asset = urdf_asset
            media_type = "model/vnd.urdf+xml"
        asset_digest = hashlib.sha256(asset.read_bytes()).hexdigest()
        semantics: dict[str, object] = {
            "groups": {"arm": list(selected_joint_names)} if groups is None else groups,
            "joint_units": ({name: "rad" for name in selected_joint_names} if joint_units is None else joint_units),
            "joints": list(selected_joint_names),
        }
        if embedded_base_joints is not None:
            semantics["embedded_base_joints"] = embedded_base_joints
        resource = ResourceRecord(
            name="model",
            role="simulation",
            format=media_type,
            requested_uri=str(asset),
            resolved_uri=asset.as_uri(),
            local_path=str(asset),
            sha256=resource_sha256 or asset_digest,
            cache_hit=True,
        )
        component = ResolvedComponent(
            requested="robot://droid",
            identity="robot://droid",
            version="1.0.0",
            kind="robot",
            manifest_sha256="a" * 64,
            manifest_source=str(tmp_path / "manifest.yaml"),
            variant=backend,
            capabilities=capabilities,
            requires=(),
            semantics=freeze(semantics),
            defaults=freeze({}),
            config_schema=freeze({}),
            resources=(resource,),
        )
        entity = {
            "capabilities": list(capabilities),
            "component": {
                "identity": component.identity,
                "manifest_sha256": component.manifest_sha256,
                "variant": component.variant,
                "version": component.version,
            },
            "enabled": enabled,
            "id": entity_id,
            "initial_state": {"joints": initial_joints or {}},
            "kind": entity_kind,
            "mount": None,
            "params": {},
            "pose": {"quat_xyzw": list(quat_xyzw), "xyz_m": list(xyz_m)},
            "resources": [resource.to_scenario_dict()],
            "scale": list(scale),
            "semantics": semantics,
        }
        plan = ExecutionPlan(
            schema="fastsim-execution-plan/2",
            name="unit-unirobosim",
            backend=backend,
            runtime=freeze(
                {
                    "control_hz": 240.0,
                    "launch_profile": launch_profile,
                    "physics_hz": 240.0,
                    "rate_policy": "exact",
                    "seed": 17,
                    "sensor_hz": {},
                }
            ),
            scenario=_scenario_for_entity(entity_id, entity),
            entities=freeze({entity_id: entity}),
            control=freeze({"default_robot": "franka", "precedence": list(precedence)}),
            plugins=freeze(plugins or {}),
            components=(component,),
            provenance=freeze({}),
            authoring_sha256="b" * 64,
            effective_sha256="c" * 64,
            digest="",
        )
        return _seal(plan)

    return make
