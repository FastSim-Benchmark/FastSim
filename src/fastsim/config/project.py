"""Deterministic project discovery and ConfigCompiler construction."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastsim.assets import ResourceResolver
from fastsim.diagnostics import ConfigCompileError, Diagnostic
from fastsim.plan.immutable import _safe_type_name

from .codecs import load_config_file
from .compiler import ConfigCompiler
from .ingress import _resolve_config_path
from .plugin_contract import compile_plugin_access_limits
from .registry import PROJECT_SCHEMA, ComponentRegistry

PROJECT_FILE = Path(".fastsim/project.yaml")
PROJECT_FILES = tuple(Path(".fastsim") / f"project.{suffix}" for suffix in ("yaml", "yml", "json", "toml"))
_PROJECT_FIELDS = {
    "schema",
    "registries",
    "installed_packages",
    "trusted_roots",
    "cache_dir",
    "offline",
    "backend_capabilities",
    "plugin_access_limits",
}
_REGISTRY_FIELDS = {"path", "uri", "sha256", "name"}


@dataclass(frozen=True, slots=True)
class ProjectContext:
    """Resolved project services shared by CLI and programmatic callers."""

    root: Path
    config_path: Path | None
    registry: ComponentRegistry
    resolver: ResourceResolver
    backend_capabilities: dict[str, tuple[str, ...]]
    plugin_access_limits: dict[str, dict[str, Any]] | None

    def compiler(self) -> ConfigCompiler:
        """Create a compiler over this project's exact Registry snapshot."""

        return ConfigCompiler(
            self.registry,
            self.resolver,
            backend_capabilities=self.backend_capabilities,
            plugin_access_limits=self.plugin_access_limits,
            plugin_access_limits_source=(
                "project.plugin_access_limits" if self.plugin_access_limits is not None else "manifest"
            ),
        )


def discover_project(start: str | Path) -> Path | None:
    """Find the nearest exact `.fastsim/project.yaml` without scanning trees."""

    candidate, path_failure = _resolve_config_path(start)
    start = ""
    if path_failure is not None or candidate is None:
        raise _project_input_error("project_start", path_failure)
    if _project_path_is_file(candidate, path="project_start"):
        candidate = candidate.parent
    for directory in (candidate, *candidate.parents):
        matches = tuple(
            project_path
            for relative in PROJECT_FILES
            if _project_path_is_file(project_path := directory / relative, path=str(project_path))
        )
        if len(matches) > 1:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="AMBIGUOUS_PROJECT_CONFIG",
                        message="only one project.yaml, project.yml, project.json, or project.toml may exist",
                        path=str(directory / ".fastsim"),
                        suggestions=tuple(str(path) for path in matches),
                    )
                ]
            )
        if matches:
            return matches[0]
    return None


def load_project(
    start: str | Path,
    *,
    project_file: str | Path | None = None,
    extra_indexes: tuple[str | Path, ...] = (),
    offline_override: bool | None = None,
    default_cache_dir: str | Path | None = None,
    resolver_timeout_seconds: float = 30.0,
    bearer_tokens_by_origin: Mapping[str, str] | None = None,
    require_project: bool = True,
) -> ProjectContext:
    """Load one project configuration and its explicitly enumerated indexes."""

    if project_file is not None:
        start_path = None
        start_failure = None
        explicit_project_path, project_failure = _resolve_config_path(project_file)
    else:
        start_path, start_failure = _resolve_config_path(start)
        explicit_project_path = None
        project_failure = None
    resolved_extra_indexes: list[Path] = []
    extra_failure: tuple[int, str] | None = None
    try:
        for index, raw_extra_index in enumerate(extra_indexes):
            resolved, failure = _resolve_config_path(raw_extra_index)
            if failure is not None or resolved is None:
                extra_failure = (index, failure or "unavailable")
                break
            resolved_extra_indexes.append(resolved)
    except Exception as exc:
        extra_failure = (-1, _safe_type_name(type(exc)))
    raw_extra_index = None
    start = ""
    project_file = None
    extra_indexes = ()
    if project_failure is not None:
        raise _project_input_error("project_file", project_failure)
    if explicit_project_path is None and (start_failure is not None or start_path is None):
        raise _project_input_error("project_start", start_failure)
    if extra_failure is not None:
        raise _project_input_error(f"extra_indexes.{extra_failure[0]}", extra_failure[1])

    if explicit_project_path is not None:
        discovered = explicit_project_path
    else:
        assert start_path is not None
        discovered = discover_project(start_path)
    if discovered is None:
        if require_project and not resolved_extra_indexes:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="PROJECT_CONFIG_NOT_FOUND",
                        message="no .fastsim/project.yaml was found; pass --project or --registry explicitly",
                        path=str(start_path),
                    )
                ]
            )
        root = _start_directory(start_path)
        data: dict[str, Any] = {}
    else:
        data = load_config_file(discovered).data
        root = discovered.parent.parent
        _validate_project(data, discovered)

    trusted_roots = [root]
    for index, value in enumerate(data.get("trusted_roots", [])):
        trusted_roots.append(_resolve_project_path(value, path=f"trusted_roots.{index}", base=root))
    for index_path in resolved_extra_indexes:
        trusted_roots.append(index_path.parent)
    trusted_roots = list(dict.fromkeys(trusted_roots))

    if "cache_dir" in data or default_cache_dir is None:
        cache_value = data.get("cache_dir", ".fastsim/cache")
        cache_path = _resolve_project_path(cache_value, path="cache_dir", base=root)
    else:
        cache_path = Path(default_cache_dir).expanduser().resolve(strict=False)
    offline = data.get("offline", False) if offline_override is None else offline_override
    resolver = ResourceResolver(
        trusted_roots=trusted_roots,
        cache_dir=cache_path,
        offline=offline,
        timeout_seconds=resolver_timeout_seconds,
        bearer_tokens_by_origin=bearer_tokens_by_origin,
    )
    registry = ComponentRegistry()
    for index, entry in enumerate(data.get("registries", [])):
        provider = str(entry.get("name") or f"project:{index}")
        if "path" in entry:
            index_path = _resolve_project_path(entry["path"], path=f"registries.{index}.path", base=root)
            registry.load_index(index_path, resolver=resolver, provider=provider)
        else:
            registry.load_index_uri(
                entry["uri"],
                sha256=entry["sha256"],
                resolver=resolver,
                base_dir=root,
                provider=provider,
            )
    for path in resolved_extra_indexes:
        registry.load_index(path, resolver=resolver, provider=f"explicit:{path}")
    if data.get("installed_packages", True):
        registry.load_installed_packages(resolver=resolver)

    capabilities = {backend: tuple(sorted(values)) for backend, values in data.get("backend_capabilities", {}).items()}
    plugin_access_limits = data.get("plugin_access_limits") if "plugin_access_limits" in data else None
    return ProjectContext(
        root=root,
        config_path=discovered,
        registry=registry,
        resolver=resolver,
        backend_capabilities=capabilities,
        plugin_access_limits=plugin_access_limits,
    )


def _validate_project(data: dict[str, Any], source: Path) -> None:
    diagnostics: list[Diagnostic] = []
    if data.get("schema") != PROJECT_SCHEMA:
        diagnostics.append(
            Diagnostic(
                code="UNSUPPORTED_PROJECT_SCHEMA",
                message=f"project schema must be {PROJECT_SCHEMA!r}",
                path="schema",
                actual=data.get("schema"),
            )
        )
    unknown = sorted(set(data) - _PROJECT_FIELDS)
    if unknown:
        diagnostics.append(
            Diagnostic(code="UNKNOWN_PROJECT_FIELD", message=f"unknown fields: {', '.join(unknown)}", path=str(source))
        )
    registries = data.get("registries", [])
    if not isinstance(registries, list):
        diagnostics.append(
            Diagnostic(code="INVALID_PROJECT_REGISTRIES", message="registries must be a list", path="registries")
        )
        registries = []
    for index, entry in enumerate(registries):
        path = f"registries.{index}"
        if not isinstance(entry, dict):
            diagnostics.append(
                Diagnostic(code="INVALID_PROJECT_REGISTRY", message="registry entry must be a mapping", path=path)
            )
            continue
        entry_unknown = sorted(set(entry) - _REGISTRY_FIELDS)
        if entry_unknown:
            diagnostics.append(
                Diagnostic(
                    code="UNKNOWN_PROJECT_REGISTRY_FIELD",
                    message=f"unknown fields: {', '.join(entry_unknown)}",
                    path=path,
                )
            )
        has_path = isinstance(entry.get("path"), str)
        has_uri = isinstance(entry.get("uri"), str)
        if has_path == has_uri:
            diagnostics.append(
                Diagnostic(
                    code="PROJECT_REGISTRY_LOCATION_REQUIRED",
                    message="registry entry requires exactly one of path or uri",
                    path=path,
                )
            )
        if has_path and "\0" in entry["path"]:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PROJECT_PATH",
                    message="registry path must not contain NUL characters",
                    path=f"{path}.path",
                )
            )
        if has_uri and not isinstance(entry.get("sha256"), str):
            diagnostics.append(
                Diagnostic(
                    code="REMOTE_REGISTRY_DIGEST_REQUIRED",
                    message="remote registry requires an exact sha256",
                    path=f"{path}.sha256",
                )
            )
        if "sha256" in entry and not has_uri:
            diagnostics.append(
                Diagnostic(
                    code="LOCAL_REGISTRY_DIGEST_FORBIDDEN",
                    message="sha256 belongs only to a remote registry entry",
                    path=f"{path}.sha256",
                )
            )
        if "name" in entry and not isinstance(entry["name"], str):
            diagnostics.append(
                Diagnostic(code="INVALID_REGISTRY_NAME", message="name must be a string", path=f"{path}.name")
            )
    roots = data.get("trusted_roots", [])
    if not isinstance(roots, list) or any(not isinstance(value, str) for value in roots):
        diagnostics.append(
            Diagnostic(
                code="INVALID_TRUSTED_ROOTS",
                message="trusted_roots must be a list of paths",
                path="trusted_roots",
            )
        )
    elif any("\0" in value for value in roots):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PROJECT_PATH",
                message="trusted_roots paths must not contain NUL characters",
                path="trusted_roots",
            )
        )
    for key in ("cache_dir",):
        if key in data and not isinstance(data[key], str):
            diagnostics.append(Diagnostic(code="INVALID_PROJECT_PATH", message=f"{key} must be a path", path=key))
        elif key in data and "\0" in data[key]:
            diagnostics.append(
                Diagnostic(code="INVALID_PROJECT_PATH", message=f"{key} must not contain NUL characters", path=key)
            )
    for key in ("offline", "installed_packages"):
        if key in data and not isinstance(data[key], bool):
            diagnostics.append(Diagnostic(code="BOOLEAN_REQUIRED", message=f"{key} must be boolean", path=key))
    backend_capabilities = data.get("backend_capabilities", {})
    if not isinstance(backend_capabilities, dict) or any(
        not isinstance(backend, str)
        or not isinstance(values, list)
        or any(not isinstance(value, str) for value in values)
        for backend, values in getattr(backend_capabilities, "items", lambda: ())()
    ):
        diagnostics.append(
            Diagnostic(
                code="INVALID_BACKEND_CAPABILITIES",
                message="backend_capabilities must map backend ids to string lists",
                path="backend_capabilities",
            )
        )
    if "plugin_access_limits" in data:
        compile_plugin_access_limits(
            data["plugin_access_limits"],
            path="plugin_access_limits",
            diagnostics=diagnostics,
        )
    if diagnostics:
        raise ConfigCompileError(diagnostics)


def _start_directory(start: str | Path) -> Path:
    value = _resolve_project_path(start, path="project_start")
    return value.parent if value.suffix else value


def _resolve_project_path(value: str | Path, *, path: str, base: Path | None = None) -> Path:
    try:
        candidate = Path(value)
        if base is not None and not candidate.is_absolute():
            candidate = base / candidate
        return candidate.resolve()
    except (OSError, TypeError, ValueError) as exc:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="INVALID_PROJECT_PATH",
                    message=f"project path cannot be resolved: {_safe_type_name(type(exc))}",
                    path=path,
                )
            ]
        ) from None


def _project_input_error(path: str, actual: str | None) -> ConfigCompileError:
    return ConfigCompileError(
        [
            Diagnostic(
                code="INVALID_PROJECT_PATH",
                message="project path cannot be resolved safely",
                path=path,
                actual=actual or "unavailable",
            )
        ]
    )


def _project_path_is_file(value: Path, *, path: str) -> bool:
    try:
        return value.is_file()
    except (OSError, TypeError, ValueError) as exc:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="INVALID_PROJECT_PATH",
                    message=f"project path cannot be inspected: {_safe_type_name(type(exc))}",
                    path=path,
                )
            ]
        ) from None


__all__ = ("PROJECT_FILE", "PROJECT_FILES", "ProjectContext", "discover_project", "load_project")
