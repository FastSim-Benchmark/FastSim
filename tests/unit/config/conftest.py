from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from fastsim.assets import ResourceResolver
from fastsim.config import ComponentRegistry, ConfigCompiler


@dataclass
class ComponentWorld:
    root: Path
    registry: ComponentRegistry
    resolver: ResourceResolver
    assets: dict[str, Path] = field(default_factory=dict)

    def register(
        self,
        identity: str,
        kind: str,
        *,
        version: str = "1.0.0",
        stable: bool = True,
        capabilities: list[str] | None = None,
        requires: list[str] | None = None,
        defaults: dict[str, Any] | None = None,
        semantics: dict[str, Any] | None = None,
        config_schema: dict[str, Any] | None = None,
        variants: dict[str, Any] | None = None,
        with_resource: bool = False,
        provider: str = "test",
        schema: str | None = None,
    ):
        semantics = copy.deepcopy(semantics or {})
        if kind == "plugin":
            plugin_semantics = semantics.setdefault("plugin", {})
            if isinstance(plugin_semantics, dict):
                suffix = identity.removeprefix("plugin://").replace("/", "-")
                plugin_semantics.setdefault(
                    "runtime",
                    {
                        "api_version": "fastsim-plugin-runtime/1",
                        "distribution": f"fastsim-test-{suffix}",
                        "distribution_version": version,
                        "entry_point": suffix.replace("-", "."),
                        "value": "fastsim_test_plugins:create_factory",
                    },
                )
                plugin_semantics.setdefault("role", "extension")
                plugin_semantics.setdefault(
                    "bindings",
                    {
                        "allowed_entity_kinds": ["articulation", "robot"],
                        "implicit": "scenario_aliases",
                        "mode": "dynamic",
                    },
                )
                plugin_semantics.setdefault("services", {"optional": [], "required": []})
                if plugin_semantics["role"] == "control_producer":
                    plugin_semantics.setdefault("control", {"target_discovery": "bound_entities"})
        safe_name = identity.replace("://", "-").replace("/", "-")
        manifest_dir = self.root / "manifests" / safe_name / version
        manifest_dir.mkdir(parents=True, exist_ok=True)
        if variants is None:
            variant: dict[str, Any] = {}
            if with_resource:
                asset_path = manifest_dir / "asset.bin"
                payload = f"asset:{identity}:{version}".encode()
                asset_path.write_bytes(payload)
                self.assets[identity] = asset_path
                variant["resources"] = {
                    "model": {
                        "uri": "asset.bin",
                        "sha256": hashlib.sha256(payload).hexdigest(),
                        "role": "simulation",
                        "format": "binary",
                    }
                }
            variants = {"*": variant}
        manifest = {
            "schema": schema or ("fastsim-component/2" if kind == "plugin" else "fastsim-component/1"),
            "id": identity,
            "version": version,
            "kind": kind,
            "capabilities": capabilities or [],
            "requires": requires or [],
            "defaults": defaults or {},
            "semantics": semantics,
            "config_schema": config_schema or {},
            "variants": variants,
        }
        return self.registry.register(
            manifest,
            stable=stable,
            source=str(manifest_dir / "manifest.yaml"),
            provider=provider,
        )

    def compiler(
        self,
        *,
        backend_capabilities: dict[str, set[str]] | None = None,
        plugin_access_limits: dict[str, Any] | None = None,
    ) -> ConfigCompiler:
        return ConfigCompiler(
            self.registry,
            self.resolver,
            backend_capabilities=backend_capabilities,
            plugin_access_limits=plugin_access_limits,
        )

    def register_full_catalog(self) -> None:
        self.register("scene://room", "environment", with_resource=True)
        self.register("object://cube", "object", with_resource=True)
        self.register(
            "articulation://microwave",
            "articulation",
            semantics={
                "groups": {"door": ["door_hinge"]},
                "joints": ["door_hinge"],
                "links": ["door"],
            },
            with_resource=True,
        )
        robot_semantics = {
            "frames": ["base", "tool0", "camera_mount"],
            "groups": {"arm": ["joint1", "joint2"], "base": [], "gripper": []},
            "joints": ["joint1", "joint2"],
            "links": ["base_link", "wrist"],
        }
        self.register("robot://franka", "robot", semantics=robot_semantics, with_resource=True)
        self.register("robot://mobile", "robot", semantics=robot_semantics, with_resource=True)
        self.register("deformable://cloth", "deformable", capabilities=["soft_body"], with_resource=True)
        self.register("fluid://water", "fluid", capabilities=["fluid"], with_resource=True)
        self.register(
            "sensor://rgbd",
            "sensor",
            semantics={
                "channels": {
                    "depth": {"dtype": "float32", "frame": "camera", "shape": [480, 640], "unit": "m"},
                    "rgb": {"dtype": "uint8", "frame": "camera", "shape": [480, 640, 3], "unit": "1"},
                },
                "frames": ["camera"],
            },
        )
        self.register("light://dome", "light")
        self.register(
            "plugin://example/rulebased",
            "plugin",
            capabilities=["plugin.control_producer"],
            defaults={"planner_timeout_s": 10.0},
            semantics={
                "plugin": {
                    "role": "control_producer",
                    "bindings": {
                        "allowed_entity_kinds": ["articulation", "robot"],
                        "implicit": "scenario_aliases",
                        "mode": "dynamic",
                    },
                    "control": {"target_discovery": "bound_entities"},
                    "services": {
                        "optional": ["frame.query", "scene.geometry", "scene.query"],
                        "required": ["control", "control.targets"],
                    },
                }
            },
            config_schema={
                "type": "object",
                "properties": {
                    "planner_timeout_s": {"minimum": 0.1, "type": "number"},
                    "program": {"type": "string"},
                },
                "required": ["program"],
                "additionalProperties": False,
            },
        )
        self.register(
            "plugin://fastsim/record",
            "plugin",
            defaults={"profile": "replayable"},
            semantics={"plugin": {"role": "data_consumer"}},
            config_schema={
                "type": "object",
                "properties": {
                    "profile": {"enum": ["replayable", "training"], "type": "string"},
                    "streams": {"items": {"type": "string"}, "type": "array"},
                },
                "additionalProperties": False,
            },
        )


@pytest.fixture
def component_world(tmp_path: Path) -> ComponentWorld:
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    return ComponentWorld(tmp_path, ComponentRegistry(), resolver)


@pytest.fixture
def minimal_run() -> dict[str, Any]:
    return {
        "schema": "fastsim/2",
        "name": "minimal",
        "backend": "isaaclab",
        "scenario": {"scene": {"objects": {"cube": {"use": "object://cube"}}}},
    }
