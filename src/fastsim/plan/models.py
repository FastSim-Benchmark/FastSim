"""Immutable products emitted by the clean FastSim ConfigCompiler."""

from __future__ import annotations

import os
import re
import tempfile
import urllib.parse
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import PlanLookupError, PlanWriteError
from .immutable import FrozenDict, ImmutableValue, _safe_type_name, content_digest, freeze, thaw
from .ingress import MAX_PORTABLE_PATH_BYTES, _resolve_bounded_path
from .paths import DottedPathEscapeError, join_path, split_path

_PLUGIN_INSTANCE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_ARTIFACT_FORMAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PLUGIN_COMPONENT_FIELDS = frozenset({"identity", "manifest_sha256", "variant", "version"})
_PLUGIN_ARTIFACT_FIELDS = frozenset({"cache_hit", "format", "local_path", "requested_uri", "resolved_uri", "sha256"})


@dataclass(frozen=True, slots=True)
class ResourceRecord:
    """One resolved content-addressed component resource."""

    name: str
    role: str
    format: str
    requested_uri: str
    resolved_uri: str
    local_path: str
    sha256: str
    cache_hit: bool
    dependencies: tuple[str, ...] = ()

    def to_dict(self, *, portable: bool = False) -> dict[str, Any]:
        result = {
            "format": self.format,
            "name": self.name,
            "requested_uri": self.requested_uri,
            "role": self.role,
            "sha256": self.sha256,
        }
        if self.dependencies:
            result["dependencies"] = list(self.dependencies)
        if not portable:
            result.update(
                {
                    "cache_hit": self.cache_hit,
                    "local_path": self.local_path,
                    "resolved_uri": self.resolved_uri,
                }
            )
        return result

    def to_scenario_dict(self) -> dict[str, Any]:
        """Project stable resource meaning into ScenarioPlan and entity lowering."""

        result = {
            "format": self.format,
            "name": self.name,
            "role": self.role,
            "sha256": self.sha256,
        }
        if self.dependencies:
            result["dependencies"] = list(self.dependencies)
        return result


@dataclass(frozen=True, slots=True)
class ResolvedComponent:
    """An exact component manifest and selected backend variant."""

    requested: str
    identity: str
    version: str
    kind: str
    manifest_sha256: str
    manifest_source: str
    variant: str
    capabilities: tuple[str, ...]
    requires: tuple[str, ...]
    semantics: FrozenDict[str, ImmutableValue]
    defaults: FrozenDict[str, ImmutableValue]
    config_schema: FrozenDict[str, ImmutableValue]
    resources: tuple[ResourceRecord, ...]

    def to_dict(self, *, portable: bool = False) -> dict[str, Any]:
        result = {
            "capabilities": list(self.capabilities),
            "config_schema": thaw(self.config_schema),
            "defaults": thaw(self.defaults),
            "identity": self.identity,
            "kind": self.kind,
            "manifest_sha256": self.manifest_sha256,
            "requested": self.requested,
            "requires": list(self.requires),
            "resources": [resource.to_dict(portable=portable) for resource in self.resources],
            "semantics": thaw(self.semantics),
            "variant": self.variant,
            "version": self.version,
        }
        if not portable:
            result["manifest_source"] = self.manifest_source
        return result


@dataclass(frozen=True, slots=True)
class ScenarioPlan:
    """Canonical immutable meaning of the static Scenario for one Run."""

    schema: str
    source: FrozenDict[str, ImmutableValue]
    scene: FrozenDict[str, ImmutableValue]
    behavior: FrozenDict[str, ImmutableValue] | None
    evaluation: FrozenDict[str, ImmutableValue] | None
    digest: str

    def to_dict(self, *, include_digest: bool = True) -> dict[str, Any]:
        result = {
            "behavior": thaw(self.behavior) if self.behavior is not None else None,
            "evaluation": thaw(self.evaluation) if self.evaluation is not None else None,
            "scene": thaw(self.scene),
            "schema": self.schema,
            "source": thaw(self.source),
        }
        if include_digest:
            result["digest"] = self.digest
        return result


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    """Complete immutable input consumed by a future ApplicationRuntime."""

    schema: str
    name: str
    backend: str
    runtime: FrozenDict[str, ImmutableValue]
    scenario: ScenarioPlan
    entities: FrozenDict[str, ImmutableValue]
    control: FrozenDict[str, ImmutableValue]
    plugins: FrozenDict[str, ImmutableValue]
    components: tuple[ResolvedComponent, ...]
    provenance: FrozenDict[str, ImmutableValue]
    authoring_sha256: str
    effective_sha256: str
    digest: str

    def to_dict(self, *, include_digest: bool = True, portable: bool = False) -> dict[str, Any]:
        result = {
            "authoring_sha256": self.authoring_sha256,
            "backend": self.backend,
            "components": [component.to_dict(portable=portable) for component in self.components],
            "control": thaw(self.control),
            "effective_sha256": self.effective_sha256,
            "entities": thaw(self.entities),
            "name": self.name,
            "plugins": plugin_records_to_dict(self.plugins, portable=portable),
            "provenance": thaw(self.provenance),
            "runtime": thaw(self.runtime),
            "scenario": self.scenario.to_dict(),
            "schema": self.schema,
        }
        if include_digest:
            result["digest"] = self.digest
        return result


@dataclass(frozen=True, slots=True)
class CompiledObservationDemand:
    """Immutable union of explicitly compiled plugin observation demand."""

    channels: tuple[str, ...]
    source_instances: tuple[str, ...]
    schema: str = "fastsim-compiled-observation-demand/1"

    def __post_init__(self) -> None:
        if self.schema != "fastsim-compiled-observation-demand/1":
            raise ValueError("compiled observation demand schema is unsupported")
        if (
            type(self.channels) is not tuple
            or any(
                type(channel) is not str
                or "." not in channel
                or re.fullmatch(r"[A-Za-z][A-Za-z0-9]*(?:[._:/-][A-Za-z0-9]+)*", channel) is None
                for channel in self.channels
            )
            or len(set(self.channels)) != len(self.channels)
            or self.channels != tuple(sorted(self.channels))
        ):
            raise ValueError("compiled observation demand channels must be a sorted unique string tuple")
        if (
            type(self.source_instances) is not tuple
            or any(
                type(instance) is not str or _PLUGIN_INSTANCE_RE.fullmatch(instance) is None
                for instance in self.source_instances
            )
            or len(set(self.source_instances)) != len(self.source_instances)
            or self.source_instances != tuple(sorted(self.source_instances))
        ):
            raise ValueError("compiled observation demand sources must be sorted unique plugin instances")
        if bool(self.channels) != bool(self.source_instances):
            raise ValueError("compiled observation demand channels and sources must both be empty or non-empty")

    @classmethod
    def from_plan(cls, plan: ExecutionPlan) -> CompiledObservationDemand:
        """Derive demand solely from locked requirements narrowed by locked access."""

        if type(plan) is not ExecutionPlan:
            raise TypeError("compiled observation demand requires an exact ExecutionPlan")
        plugins = thaw(plan.plugins)
        channels: set[str] = set()
        sources: list[str] = []
        for instance, plugin in sorted(plugins.items()):
            if not isinstance(plugin, dict):
                raise ValueError("compiled plugin record must be a mapping")
            requirements = plugin.get("requirements")
            access = plugin.get("access")
            if not isinstance(requirements, dict) or not isinstance(access, dict):
                raise ValueError("compiled plugin demand requires mapping requirements and access")
            declared = requirements.get("observation_demand")
            if declared is None:
                continue
            observe = access.get("observe")
            if (
                not isinstance(declared, list)
                or any(type(channel) is not str or not channel for channel in declared)
                or declared != sorted(set(declared))
                or not isinstance(observe, list)
                or any(type(channel) is not str or not channel for channel in observe)
            ):
                raise ValueError("compiled plugin observation demand is malformed")
            effective = set(declared) & set(observe)
            if effective:
                sources.append(instance)
                channels.update(effective)
        return cls(tuple(sorted(channels)), tuple(sorted(sources)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "channels": list(self.channels),
            "schema": self.schema,
            "source_instances": list(self.source_instances),
        }


@dataclass(frozen=True, slots=True)
class Explanation:
    """Provenance explanation for one effective path."""

    path: str
    value: ImmutableValue
    origin: FrozenDict[str, ImmutableValue]

    def to_dict(self) -> dict[str, Any]:
        return {"origin": thaw(self.origin), "path": self.path, "value": thaw(self.value)}


@dataclass(frozen=True, slots=True)
class DiffEntry:
    """One semantic difference between two compiled runs."""

    path: str
    before: ImmutableValue
    after: ImmutableValue

    def to_dict(self) -> dict[str, Any]:
        return {"after": thaw(self.after), "before": thaw(self.before), "path": self.path}


@dataclass(frozen=True, slots=True)
class LockVerification:
    """Result of verifying a serialized run lock."""

    valid: bool
    lock_path: str
    plan_digest: str
    checked_resources: int
    problems: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_resources": self.checked_resources,
            "lock_path": self.lock_path,
            "plan_digest": self.plan_digest,
            "problems": list(self.problems),
            "valid": self.valid,
        }


@dataclass(frozen=True, slots=True)
class CompiledRun:
    """Compilation result plus human inspection helpers."""

    source: str
    authoring: FrozenDict[str, ImmutableValue]
    effective: FrozenDict[str, ImmutableValue]
    execution_plan: ExecutionPlan

    def explain(self, path: str) -> Explanation:
        value = _lookup(self.effective, path)
        origin_value = self.execution_plan.provenance.get(path, FrozenDict({"kind": "generated"}))
        if not isinstance(origin_value, FrozenDict):
            origin_value = freeze({"kind": "generated"})
        assert isinstance(origin_value, FrozenDict)
        return Explanation(path=path, value=value, origin=origin_value)

    def diff(self, other: CompiledRun) -> tuple[DiffEntry, ...]:
        left = _flatten(self.effective)
        right = _flatten(other.effective)
        missing = freeze({"missing": True})
        return tuple(
            DiffEntry(path=path, before=left.get(path, missing), after=right.get(path, missing))
            for path in sorted(left.keys() | right.keys())
            if left.get(path, missing) != right.get(path, missing)
        )

    def lock_dict(self) -> dict[str, Any]:
        plan = self.execution_plan.to_dict(portable=True)
        resource_locations = [
            {
                "component": component.identity,
                "local_path": resource.local_path,
                "name": resource.name,
                "resolved_uri": resource.resolved_uri,
                "sha256": resource.sha256,
                "variant": component.variant,
                "version": component.version,
            }
            for component in self.execution_plan.components
            for resource in component.resources
        ]
        resource_locations.extend(_plugin_artifact_locations(self.execution_plan))
        locked_content = {"plan": plan, "resource_locations": resource_locations}
        return {
            "compiler": "fastsim",
            "lock_digest": content_digest(locked_content),
            "plan": plan,
            "resource_locations": resource_locations,
            "schema": "fastsim-lock/2",
            "source": self.source,
        }

    def write_lock(self, path: str | Path) -> Path:
        import yaml

        from .documents import TextDocumentError, ensure_bounded_utf8_document

        target, path_failure = _resolve_bounded_path(path, max_bytes=MAX_PORTABLE_PATH_BYTES)
        path = ""
        if path_failure is not None or target is None:
            raise PlanWriteError(
                "LOCK_WRITE_FAILED",
                f"lock output path cannot be resolved safely ({path_failure or 'unavailable'})",
                path="<lock-output-path>",
            ) from None
        payload = yaml.safe_dump(self.lock_dict(), allow_unicode=True, sort_keys=True)
        document_failure: TextDocumentError | None = None
        try:
            payload = ensure_bounded_utf8_document(payload)
        except TextDocumentError as exc:
            document_failure = exc
        if document_failure is not None:
            raise PlanWriteError(document_failure.code, document_failure.message, path=str(target))
        temporary_path: Path | None = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                prefix=f".{target.name}.",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(payload)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, target)
            temporary_path = None
        except (OSError, UnicodeError, TypeError, ValueError) as exc:
            raise PlanWriteError(
                "LOCK_WRITE_FAILED",
                f"lock cannot be written: {_safe_type_name(type(exc))}",
                path=str(target),
            ) from None
        finally:
            if temporary_path is not None:
                with suppress(OSError, TypeError, ValueError):
                    temporary_path.unlink(missing_ok=True)
        return target


def plugin_records_to_dict(
    plugins: Mapping[str, Any],
    *,
    portable: bool,
) -> dict[str, Any]:
    """Copy compiled plugin records and fail closed on malformed artifact state."""

    if not isinstance(plugins, Mapping):
        raise _invalid_plugin_artifact("plugins", "compiled plugins must be a mapping")
    try:
        frozen_plugins = plugins if isinstance(plugins, FrozenDict) else freeze(dict(plugins))
        if not isinstance(frozen_plugins, FrozenDict):  # pragma: no cover - mapping freeze invariant
            raise TypeError("compiled plugins did not freeze to a mapping")
        result = thaw(frozen_plugins)
    except Exception as exc:
        raise _invalid_plugin_artifact(
            "plugins",
            f"compiled plugins cannot be projected safely: {_safe_type_name(type(exc))}",
        ) from None

    artifact_records = _validated_plugin_artifact_records(result)
    if portable:
        for instance, artifact_id, _, artifact in artifact_records:
            if not isinstance(artifact, dict):
                raise _invalid_plugin_artifact(
                    f"plugins.{instance}.requirements.artifacts.{artifact_id}",
                    "portable artifact projection requires a copied mutable record",
                )
            artifact.pop("cache_hit", None)
            artifact.pop("local_path", None)
            artifact.pop("resolved_uri", None)
    return result


def _plugin_artifact_locations(plan: ExecutionPlan) -> list[dict[str, Any]]:
    locations: list[dict[str, Any]] = []
    for instance, artifact_id, component, artifact in _validated_plugin_artifact_records(plan.plugins):
        locations.append(
            {
                "component": component["identity"],
                "local_path": artifact["local_path"],
                "name": f"plugin/{instance}/{artifact_id}",
                "resolved_uri": artifact["resolved_uri"],
                "sha256": artifact["sha256"],
                "variant": component["variant"],
                "version": component["version"],
            }
        )
    return locations


def _validated_plugin_artifact_records(
    plugins: Mapping[str, Any],
) -> tuple[tuple[str, str, Mapping[str, Any], Mapping[str, Any]], ...]:
    """Return canonical artifact records only after validating their full private shape."""

    if not isinstance(plugins, Mapping):
        raise _invalid_plugin_artifact("plugins", "compiled plugins must be a mapping")
    try:
        items = tuple(plugins.items())
    except Exception as exc:
        raise _invalid_plugin_artifact(
            "plugins",
            f"compiled plugins cannot be inspected safely: {_safe_type_name(type(exc))}",
        ) from None
    for instance, _ in items:
        if not isinstance(instance, str) or _PLUGIN_INSTANCE_RE.fullmatch(instance) is None:
            raise _invalid_plugin_artifact("plugins", "plugin instance names must be stable identifiers")

    records: list[tuple[str, str, Mapping[str, Any], Mapping[str, Any]]] = []
    for instance, plugin in sorted(items, key=lambda item: item[0]):
        plugin_path = f"plugins.{instance}"
        if not isinstance(plugin, Mapping):
            raise _invalid_plugin_artifact(plugin_path, "compiled plugin record must be a mapping")
        requirements = plugin.get("requirements")
        if not isinstance(requirements, Mapping):
            raise _invalid_plugin_artifact(
                f"{plugin_path}.requirements",
                "compiled plugin requirements must be a mapping",
            )
        if "artifacts" not in requirements:
            continue
        artifacts = requirements.get("artifacts")
        if not isinstance(artifacts, Mapping):
            raise _invalid_plugin_artifact(
                f"{plugin_path}.requirements.artifacts",
                "compiled plugin artifacts must be a mapping",
            )

        component = plugin.get("component")
        if not isinstance(component, Mapping):
            raise _invalid_plugin_artifact(
                f"{plugin_path}.component",
                "artifact-bearing plugin component must be a mapping",
            )
        component_fields = frozenset(component)
        if component_fields != _PLUGIN_COMPONENT_FIELDS:
            raise _invalid_shape(
                f"{plugin_path}.component",
                actual=component_fields,
                expected=_PLUGIN_COMPONENT_FIELDS,
            )
        for field in ("identity", "variant", "version"):
            value = component.get(field)
            if not isinstance(value, str) or not value or "\0" in value or len(value) > 512:
                raise _invalid_plugin_artifact(
                    f"{plugin_path}.component.{field}",
                    f"component {field} must be a non-empty portable string",
                )
        manifest_sha256 = component.get("manifest_sha256")
        if not isinstance(manifest_sha256, str) or _SHA256_RE.fullmatch(manifest_sha256) is None:
            raise _invalid_plugin_artifact(
                f"{plugin_path}.component.manifest_sha256",
                "component manifest_sha256 must match lowercase [0-9a-f]{64}",
            )

        try:
            artifact_items = tuple(artifacts.items())
        except Exception as exc:
            raise _invalid_plugin_artifact(
                f"{plugin_path}.requirements.artifacts",
                f"compiled plugin artifacts cannot be inspected safely: {_safe_type_name(type(exc))}",
            ) from None
        for artifact_id, _ in artifact_items:
            if not isinstance(artifact_id, str) or _PLUGIN_INSTANCE_RE.fullmatch(artifact_id) is None:
                raise _invalid_plugin_artifact(
                    f"{plugin_path}.requirements.artifacts",
                    "artifact IDs must be stable identifiers",
                )
        for artifact_id, artifact_value in sorted(artifact_items, key=lambda item: item[0]):
            artifact_path = f"{plugin_path}.requirements.artifacts.{artifact_id}"
            if not isinstance(artifact_value, Mapping):
                raise _invalid_plugin_artifact(artifact_path, "compiled artifact record must be a mapping")
            fields = frozenset(artifact_value)
            if fields != _PLUGIN_ARTIFACT_FIELDS:
                raise _invalid_shape(artifact_path, actual=fields, expected=_PLUGIN_ARTIFACT_FIELDS)
            _validate_plugin_artifact_values(artifact_value, artifact_path)
            records.append((instance, artifact_id, component, artifact_value))
    return tuple(records)


def _validate_plugin_artifact_values(artifact: Mapping[str, Any], path: str) -> None:
    if type(artifact.get("cache_hit")) is not bool:
        raise _invalid_plugin_artifact(f"{path}.cache_hit", "cache_hit must be boolean")
    artifact_format = artifact.get("format")
    if (
        not isinstance(artifact_format, str)
        or len(artifact_format) > 64
        or _ARTIFACT_FORMAT_RE.fullmatch(artifact_format) is None
    ):
        raise _invalid_plugin_artifact(f"{path}.format", "format must be a stable artifact format")
    local_path = artifact.get("local_path")
    if (
        not isinstance(local_path, str)
        or not local_path
        or "\0" in local_path
        or len(local_path) > 4_096
        or not Path(local_path).is_absolute()
    ):
        raise _invalid_plugin_artifact(
            f"{path}.local_path",
            "local_path must be a non-empty absolute portable path",
        )
    for field in ("requested_uri", "resolved_uri"):
        if not _artifact_uri_is_sanitized(
            artifact.get(field),
            resolved=field == "resolved_uri",
        ):
            raise _invalid_plugin_artifact(
                f"{path}.{field}",
                f"{field} must be a sanitized portable URI",
            )
    sha256 = artifact.get("sha256")
    if not isinstance(sha256, str) or _SHA256_RE.fullmatch(sha256) is None:
        raise _invalid_plugin_artifact(
            f"{path}.sha256",
            "sha256 must match lowercase [0-9a-f]{64}",
        )


def _artifact_uri_is_sanitized(value: Any, *, resolved: bool) -> bool:
    if not isinstance(value, str) or not value or len(value) > 2_048 or "\0" in value:
        return False
    try:
        parsed = urllib.parse.urlsplit(value)
        _ = parsed.port
    except ValueError:
        return False
    scheme = parsed.scheme.lower()
    if (
        parsed.scheme != scheme
        or scheme not in {"", "file", "https"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "%" in parsed.netloc
    ):
        return False
    if resolved and scheme not in {"file", "https"}:
        return False
    if scheme == "file":
        return not parsed.netloc and parsed.path.startswith("/")
    if scheme == "https":
        return bool(parsed.netloc and parsed.hostname)
    return not parsed.netloc


def _invalid_shape(path: str, *, actual: frozenset[Any], expected: frozenset[str]) -> PlanWriteError:
    missing = ", ".join(sorted(expected - actual)) or "<none>"
    unexpected = ", ".join(sorted(repr(field) for field in actual - expected)) or "<none>"
    return _invalid_plugin_artifact(
        path,
        f"compiled record has invalid fields; missing: {missing}; unexpected: {unexpected}",
    )


def _invalid_plugin_artifact(path: str, message: str) -> PlanWriteError:
    return PlanWriteError("PLAN_PLUGIN_ARTIFACT_INVALID", message, path=path)


def _lookup(root: FrozenDict[str, ImmutableValue], path: str) -> ImmutableValue:
    if not isinstance(path, str):
        raise PlanLookupError(
            "EXPLAIN_PATH_NOT_FOUND",
            f"effective path must be a string, got {_safe_type_name(type(path))}",
            path="<explain-path>",
        )
    current: ImmutableValue = root
    if not path:
        return current
    try:
        segments = split_path(path)
    except DottedPathEscapeError as exc:
        raise PlanLookupError(exc.code, str(exc), path=path) from None
    for segment in segments:
        if isinstance(current, FrozenDict):
            try:
                current = current[segment]
            except KeyError:
                raise _explain_path_not_found(path) from None
        elif isinstance(current, tuple):
            index = _explain_list_index(segment)
            if index is None:
                raise _explain_path_not_found(path)
            try:
                current = current[index]
            except IndexError:
                raise _explain_path_not_found(path) from None
        else:
            raise _explain_path_not_found(path)
    return current


def _explain_list_index(segment: str) -> int | None:
    if not segment or len(segment) > 10 or not segment.isascii() or not segment.isdecimal():
        return None
    try:
        return int(segment)
    except (TypeError, ValueError, OverflowError):  # pragma: no cover - preconditions guarantee conversion
        return None


def _explain_path_not_found(path: str) -> PlanLookupError:
    return PlanLookupError("EXPLAIN_PATH_NOT_FOUND", "effective path does not exist", path=path)


def _flatten(root: FrozenDict[str, ImmutableValue]) -> dict[str, ImmutableValue]:
    flattened: dict[str, ImmutableValue] = {}

    def visit(value: ImmutableValue, path: str) -> None:
        if isinstance(value, FrozenDict):
            if not value:
                flattened[path] = value
            for key, item in value.items():
                visit(item, join_path(path, key))
        elif isinstance(value, tuple):
            if not value:
                flattened[path] = value
            for index, item in enumerate(value):
                visit(item, join_path(path, index))
        else:
            flattened[path] = value

    visit(root, "")
    return flattened


__all__ = (
    "CompiledObservationDemand",
    "CompiledRun",
    "DiffEntry",
    "ExecutionPlan",
    "Explanation",
    "LockVerification",
    "ResolvedComponent",
    "ResourceRecord",
)
