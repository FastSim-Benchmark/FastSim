"""Optional per-user deployment preferences for FastSim operator tools.

The absence of this file is intentional and preserves the historical defaults.
Nothing in this module participates in Run compilation, ExecutionPlan identity, or
the simulation hot path.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import sys
import tempfile
import tomllib
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final

import tomli_w

_SCHEMA_VERSION: Final = 1
_MAX_SETTINGS_BYTES: Final = 1 << 20
_ENV_NAME: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SHA256: Final = re.compile(r"^[0-9a-fA-F]{64}$")
_SECTIONS: Final = frozenset(
    {
        "outputs",
        "paths",
        "registries",
        "network",
        "cli",
        "compute",
        "server",
        "viewer",
        "credentials",
    }
)


class UserSettingsError(ValueError):
    """Stable error raised for invalid or unsafe user settings."""

    __slots__ = ("code", "message", "path")

    def __init__(self, code: str, message: str, *, path: str | None = None) -> None:
        self.code = code
        self.path = path
        self.message = message
        rendered = f"{code}{f' [{path}]' if path else ''}: {message}"
        super().__init__(rendered)


@dataclass(frozen=True, slots=True)
class SettingDescriptor:
    key: str
    value_kind: str
    description: str
    environment: str | None = None


_DESCRIPTORS: Final = (
    SettingDescriptor("outputs.root", "path", "Default root for Run output artifacts", "FASTSIM_OUTPUT_ROOT"),
    SettingDescriptor(
        "paths.cache_root", "path", "Default cache root when a Project does not declare one", "FASTSIM_CACHE_ROOT"
    ),
    SettingDescriptor("paths.temp_root", "path", "Temporary-file root for FastSim CLI processes", "FASTSIM_TEMP_ROOT"),
    SettingDescriptor(
        "registries.sources", "registry_list", "Additional local or pinned HTTPS Registry indexes", "FASTSIM_REGISTRIES"
    ),
    SettingDescriptor("network.offline", "bool", "Forbid network downloads by default", "FASTSIM_OFFLINE"),
    SettingDescriptor(
        "network.timeout_s", "positive_float", "Default network timeout in seconds", "FASTSIM_NETWORK_TIMEOUT_S"
    ),
    SettingDescriptor("cli.language", "language", "Operator output language", "FASTSIM_LANGUAGE"),
    SettingDescriptor("cli.color", "color", "ANSI color policy", "FASTSIM_COLOR"),
    SettingDescriptor(
        "cli.output_format", "output_format", "Default human or machine output format", "FASTSIM_OUTPUT_FORMAT"
    ),
    SettingDescriptor("cli.log_level", "log_level", "Python and FastSim CLI log level", "FASTSIM_LOG_LEVEL"),
    SettingDescriptor("compute.gpu_ids", "gpu_list", "Default visible GPU identifiers", "FASTSIM_GPU_IDS"),
    SettingDescriptor(
        "compute.max_workers", "worker_count", "Maximum workers for explicit operator jobs", "FASTSIM_MAX_WORKERS"
    ),
    SettingDescriptor("server.default_url", "server_url", "Default FastSim Server URL", "FASTSIM_SERVER_URL"),
    SettingDescriptor(
        "viewer.cache_root", "path", "Prepared-frame cache root for FSR Viewer", "FASTSIM_VIEWER_CACHE_ROOT"
    ),
    SettingDescriptor(
        "viewer.cache_limit_gb", "positive_float", "FSR Viewer cache limit in GiB", "FASTSIM_VIEWER_CACHE_LIMIT_GB"
    ),
    SettingDescriptor(
        "credentials.registry_token_env", "env_name", "Environment variable containing a Registry bearer token"
    ),
)
SETTING_DESCRIPTORS: Final = MappingProxyType({item.key: item for item in _DESCRIPTORS})


@dataclass(frozen=True, slots=True)
class UserSettings:
    """One validated immutable settings snapshot."""

    path: Path
    exists: bool
    values: Mapping[str, object]

    def get(self, key: str, default: object = None) -> object:
        _descriptor(key)
        return self.values.get(key, default)

    def configured(self, key: str) -> bool:
        _descriptor(key)
        return key in self.values

    def to_nested_dict(self) -> dict[str, object]:
        result: dict[str, object] = {"schema_version": _SCHEMA_VERSION}
        for key, value in sorted(self.values.items()):
            section, field = key.split(".", 1)
            target = result.setdefault(section, {})
            assert isinstance(target, dict)
            target[field] = _portable_value(value)
        return result


@dataclass(frozen=True, slots=True)
class EffectiveSetting:
    key: str
    value: object | None
    source: str


def user_settings_path(*, environ: Mapping[str, str] | None = None) -> Path:
    """Return the settings path without creating it or its parent."""

    values = os.environ if environ is None else environ
    explicit = values.get("FASTSIM_SETTINGS_FILE")
    if explicit:
        return _absolute_path(explicit)
    if os.name == "nt":
        base = values.get("APPDATA")
        root = Path(base).expanduser() if base else Path.home() / "AppData" / "Roaming"
        return _absolute_path(root / "FastSim" / "config.toml")
    if sys.platform == "darwin":
        return _absolute_path(Path.home() / "Library" / "Application Support" / "FastSim" / "config.toml")
    xdg = values.get("XDG_CONFIG_HOME")
    root = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return _absolute_path(root / "fastsim" / "config.toml")


def load_user_settings(path: str | Path | None = None) -> UserSettings:
    """Read settings without creating a file when it is absent."""

    selected = user_settings_path() if path is None else _absolute_path(path)
    if not os.path.lexists(selected):
        return UserSettings(selected, False, MappingProxyType({}))
    payload = _read_bounded_regular_file(selected)
    try:
        raw = tomllib.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise UserSettingsError(
            "SETTINGS_PARSE_FAILED", "settings must be valid UTF-8 TOML", path=str(selected)
        ) from error
    values = _validate_document(raw, base=selected.parent)
    return UserSettings(selected, True, MappingProxyType(values))


def effective_setting(
    settings: UserSettings,
    key: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> EffectiveSetting:
    """Resolve environment over persisted settings without supplying a new default."""

    descriptor = _descriptor(key)
    env = os.environ if environ is None else environ
    if descriptor.environment and descriptor.environment in env:
        raw = env[descriptor.environment]
        parsed = parse_setting_values(key, (raw,), base=Path.cwd(), environment=True)
        return EffectiveSetting(key, parsed, f"environment:{descriptor.environment}")
    if key in settings.values:
        return EffectiveSetting(key, settings.values[key], "user_config")
    return EffectiveSetting(key, None, "default")


def set_user_setting(
    key: str,
    raw_values: Sequence[str],
    *,
    path: str | Path | None = None,
) -> UserSettings:
    selected = user_settings_path() if path is None else _absolute_path(path)
    current = load_user_settings(selected)
    value = parse_setting_values(key, raw_values, base=Path.cwd())
    values = dict(current.values)
    values[key] = value
    _write_settings(selected, values)
    return load_user_settings(selected)


def unset_user_setting(key: str, *, path: str | Path | None = None) -> tuple[UserSettings, bool]:
    selected = user_settings_path() if path is None else _absolute_path(path)
    current = load_user_settings(selected)
    _descriptor(key)
    if key not in current.values:
        return current, False
    values = dict(current.values)
    del values[key]
    if values:
        _write_settings(selected, values)
    else:
        _unlink_settings(selected)
    return load_user_settings(selected), True


def reset_user_settings(*, path: str | Path | None = None) -> bool:
    selected = user_settings_path() if path is None else _absolute_path(path)
    if not os.path.lexists(selected):
        return False
    _read_bounded_regular_file(selected)
    _unlink_settings(selected)
    return True


def replace_user_settings(
    document: Mapping[str, object],
    *,
    path: str | Path | None = None,
) -> UserSettings:
    selected = user_settings_path() if path is None else _absolute_path(path)
    values = _validate_document(dict(document), base=selected.parent)
    if values:
        _write_settings(selected, values)
    else:
        if os.path.lexists(selected):
            _unlink_settings(selected)
    return load_user_settings(selected)


def parse_setting_values(
    key: str,
    raw_values: Sequence[str],
    *,
    base: Path,
    environment: bool = False,
) -> object:
    descriptor = _descriptor(key)
    if not raw_values or any(type(value) is not str for value in raw_values):
        raise UserSettingsError("SETTING_VALUE_REQUIRED", "setting requires one or more string values", path=key)
    values = tuple(raw_values)
    if environment and descriptor.value_kind in {"registry_list", "gpu_list"}:
        if descriptor.value_kind == "gpu_list":
            values = tuple(part for part in values[0].split(",") if part)
        elif values[0].lstrip().startswith("["):
            try:
                decoded = json.loads(values[0])
            except json.JSONDecodeError as error:
                raise UserSettingsError(
                    "SETTING_REGISTRIES_INVALID",
                    "FASTSIM_REGISTRIES JSON must be an array of strings",
                    path=key,
                ) from error
            if type(decoded) is not list or any(type(item) is not str for item in decoded):
                raise UserSettingsError(
                    "SETTING_REGISTRIES_INVALID",
                    "FASTSIM_REGISTRIES JSON must be an array of strings",
                    path=key,
                )
            values = tuple(decoded)
        elif values[0].startswith("https://"):
            values = (values[0],)
        else:
            values = tuple(part for part in values[0].split(os.pathsep) if part)
    if descriptor.value_kind not in {"registry_list", "gpu_list"} and len(values) != 1:
        raise UserSettingsError("SETTING_VALUE_COUNT", "setting requires exactly one value", path=key)
    raw: object = list(values) if descriptor.value_kind in {"registry_list", "gpu_list"} else values[0]
    return _validate_value(key, raw, base=base)


def parse_registry_source(value: str) -> tuple[str, str | None, Path | None]:
    """Return canonical URI, digest and local path for one configured Registry source."""

    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme in {"http", "https"}:
        if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None:
            raise UserSettingsError("REGISTRY_SOURCE_INVALID", "remote Registry sources require secret-free HTTPS")
        try:
            fragment = urllib.parse.parse_qs(parsed.fragment, strict_parsing=True)
        except ValueError as error:
            raise UserSettingsError(
                "REGISTRY_DIGEST_REQUIRED",
                "remote Registry source must end with #sha256=<64 hex digits>",
            ) from error
        digests = fragment.get("sha256", [])
        if set(fragment) != {"sha256"} or len(digests) != 1 or _SHA256.fullmatch(digests[0]) is None:
            raise UserSettingsError(
                "REGISTRY_DIGEST_REQUIRED",
                "remote Registry source must end with #sha256=<64 hex digits>",
            )
        uri = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
        return uri, digests[0].lower(), None
    if parsed.scheme == "file":
        local = Path(urllib.parse.unquote(parsed.path)).resolve(strict=False)
    elif parsed.scheme:
        raise UserSettingsError("REGISTRY_SOURCE_INVALID", f"unsupported Registry scheme {parsed.scheme!r}")
    else:
        local = Path(value).expanduser().resolve(strict=False)
    return local.as_uri(), None, local


def _descriptor(key: str) -> SettingDescriptor:
    if type(key) is not str or key not in SETTING_DESCRIPTORS:
        available = ", ".join(SETTING_DESCRIPTORS)
        raise UserSettingsError("SETTING_UNKNOWN", f"unknown setting; available keys: {available}", path=str(key))
    return SETTING_DESCRIPTORS[key]


def _validate_document(raw: object, *, base: Path) -> dict[str, object]:
    if type(raw) is not dict:
        raise UserSettingsError("SETTINGS_DOCUMENT_INVALID", "settings document must be a TOML table")
    version = raw.get("schema_version")
    if type(version) is not int or version != _SCHEMA_VERSION:
        raise UserSettingsError("SETTINGS_SCHEMA_UNSUPPORTED", "schema_version must be 1", path="schema_version")
    unknown_sections = sorted(set(raw) - _SECTIONS - {"schema_version"})
    if unknown_sections:
        raise UserSettingsError("SETTINGS_SECTION_UNKNOWN", f"unknown sections: {', '.join(unknown_sections)}")
    values: dict[str, object] = {}
    for section in sorted(_SECTIONS):
        table = raw.get(section)
        if table is None:
            continue
        if type(table) is not dict:
            raise UserSettingsError("SETTINGS_SECTION_INVALID", "section must be a TOML table", path=section)
        allowed = {key.split(".", 1)[1] for key in SETTING_DESCRIPTORS if key.startswith(f"{section}.")}
        unknown = sorted(set(table) - allowed)
        if unknown:
            raise UserSettingsError(
                "SETTING_UNKNOWN",
                f"unknown fields: {', '.join(unknown)}",
                path=section,
            )
        for field, value in table.items():
            key = f"{section}.{field}"
            values[key] = _validate_value(key, value, base=base)
    return values


def _validate_value(key: str, value: object, *, base: Path) -> object:
    kind = _descriptor(key).value_kind
    if kind == "path":
        if type(value) is not str or not value.strip() or "\x00" in value:
            raise UserSettingsError("SETTING_PATH_INVALID", "path must be a non-empty string", path=key)
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        return str(candidate.resolve(strict=False))
    if kind == "bool":
        if type(value) is bool:
            return value
        if type(value) is str and value.lower() in {"true", "false", "1", "0", "yes", "no"}:
            return value.lower() in {"true", "1", "yes"}
        raise UserSettingsError("SETTING_BOOLEAN_INVALID", "value must be true or false", path=key)
    if kind == "positive_float":
        try:
            number = float(value) if isinstance(value, (str, int, float)) and not isinstance(value, bool) else math.nan
        except (OverflowError, ValueError):
            number = math.nan
        if not math.isfinite(number) or number <= 0.0:
            raise UserSettingsError("SETTING_NUMBER_INVALID", "value must be finite and positive", path=key)
        return number
    if kind == "worker_count":
        try:
            number = int(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else -1
        except ValueError:
            number = -1
        if not 1 <= number <= 256:
            raise UserSettingsError("SETTING_WORKERS_INVALID", "worker count must be in [1,256]", path=key)
        return number
    if kind == "gpu_list":
        if type(value) is not list or not value:
            raise UserSettingsError("SETTING_GPU_IDS_INVALID", "gpu_ids must contain one or more IDs", path=key)
        gpu_ids: list[int] = []
        for item in value:
            try:
                gpu = int(item) if type(item) in {str, int} and type(item) is not bool else -1
            except ValueError:
                gpu = -1
            if gpu < 0 or gpu > 4095 or gpu in gpu_ids:
                raise UserSettingsError(
                    "SETTING_GPU_IDS_INVALID", "GPU IDs must be unique integers in [0,4095]", path=key
                )
            gpu_ids.append(gpu)
        return tuple(gpu_ids)
    if kind == "registry_list":
        if type(value) is not list:
            raise UserSettingsError("SETTING_REGISTRIES_INVALID", "Registry sources must be a list", path=key)
        registry_sources: list[str] = []
        for item in value:
            if type(item) is not str or not item or "\x00" in item:
                raise UserSettingsError("SETTING_REGISTRIES_INVALID", "Registry source must be a string", path=key)
            uri, digest, local = parse_registry_source(item)
            canonical = str(local) if local is not None else f"{uri}#sha256={digest}"
            if canonical in registry_sources:
                raise UserSettingsError("SETTING_REGISTRIES_INVALID", "Registry sources must be unique", path=key)
            registry_sources.append(canonical)
        return tuple(registry_sources)
    if kind == "language":
        if not isinstance(value, str) or value not in {"en", "zh-CN"}:
            raise UserSettingsError("SETTING_LANGUAGE_INVALID", "language must be en or zh-CN", path=key)
        return value
    if kind == "color":
        if not isinstance(value, str) or value not in {"auto", "always", "never"}:
            raise UserSettingsError("SETTING_COLOR_INVALID", "color must be auto, always or never", path=key)
        return value
    if kind == "output_format":
        if not isinstance(value, str) or value not in {"rich", "plain", "json"}:
            raise UserSettingsError(
                "SETTING_OUTPUT_FORMAT_INVALID", "output format must be rich, plain or json", path=key
            )
        return value
    if kind == "log_level":
        if type(value) is not str or value.lower() not in {"debug", "info", "warning", "error", "critical"}:
            raise UserSettingsError(
                "SETTING_LOG_LEVEL_INVALID",
                "log level must be debug, info, warning, error or critical",
                path=key,
            )
        return value.lower()
    if kind == "server_url":
        if type(value) is not str:
            raise UserSettingsError("SETTING_SERVER_URL_INVALID", "server URL must be a string", path=key)
        try:
            parsed = urllib.parse.urlsplit(value)
        except ValueError:
            raise UserSettingsError(
                "SETTING_SERVER_URL_INVALID", "server URL must be a valid HTTP(S) base URL", path=key
            ) from None
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise UserSettingsError(
                "SETTING_SERVER_URL_INVALID",
                "server URL must be a secret-free HTTP(S) base URL",
                path=key,
            )
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
    if kind == "env_name":
        if type(value) is not str or _ENV_NAME.fullmatch(value) is None:
            raise UserSettingsError("SETTING_ENV_NAME_INVALID", "value must be an environment variable name", path=key)
        return value
    raise AssertionError(kind)


def _portable_value(value: object) -> object:
    if type(value) is tuple:
        return [_portable_value(item) for item in value]
    return value


def _absolute_path(value: str | os.PathLike[str]) -> Path:
    """Normalize spelling without dereferencing the final settings-file symlink."""

    return Path(os.path.abspath(os.path.expanduser(os.fspath(value))))


def _read_bounded_regular_file(path: Path) -> bytes:
    try:
        metadata = path.lstat()
    except OSError as error:
        raise UserSettingsError("SETTINGS_READ_FAILED", "settings file cannot be inspected", path=str(path)) from error
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise UserSettingsError(
            "SETTINGS_FILE_UNSAFE", "settings path must be a regular non-symlink file", path=str(path)
        )
    if metadata.st_size > _MAX_SETTINGS_BYTES:
        raise UserSettingsError("SETTINGS_FILE_TOO_LARGE", "settings file exceeds 1 MiB", path=str(path))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or opened.st_size > _MAX_SETTINGS_BYTES:
                raise UserSettingsError(
                    "SETTINGS_FILE_UNSAFE",
                    "settings path must remain a bounded regular file while it is read",
                    path=str(path),
                )
            with os.fdopen(descriptor, "rb", closefd=True) as stream:
                descriptor = -1
                payload = stream.read(_MAX_SETTINGS_BYTES + 1)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
    except UserSettingsError:
        raise
    except OSError as error:
        raise UserSettingsError("SETTINGS_READ_FAILED", "settings file cannot be read", path=str(path)) from error
    if len(payload) > _MAX_SETTINGS_BYTES:
        raise UserSettingsError("SETTINGS_FILE_TOO_LARGE", "settings file exceeds 1 MiB", path=str(path))
    return payload


def _write_settings(path: Path, values: Mapping[str, object]) -> None:
    document = UserSettings(path, True, values).to_nested_dict()
    payload = tomli_w.dumps(document).encode("utf-8")
    if len(payload) > _MAX_SETTINGS_BYTES:
        raise UserSettingsError("SETTINGS_FILE_TOO_LARGE", "settings file exceeds 1 MiB", path=str(path))
    try:
        parent_existed = path.parent.exists()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not path.parent.is_dir():
            raise OSError("settings parent is not a directory")
        if not parent_existed:
            os.chmod(path.parent, 0o700)
        descriptor, staging_name = tempfile.mkstemp(prefix=".config.toml.", dir=path.parent)
        staging = Path(staging_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb", closefd=True) as stream:
                descriptor = -1
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staging, path)
            os.chmod(path, 0o600)
            _sync_directory(path.parent)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            staging.unlink(missing_ok=True)
    except OSError as error:
        raise UserSettingsError(
            "SETTINGS_WRITE_FAILED", "settings file could not be written atomically", path=str(path)
        ) from error


def _unlink_settings(path: Path) -> None:
    try:
        path.unlink()
        _sync_directory(path.parent)
    except FileNotFoundError:
        return
    except OSError as error:
        raise UserSettingsError(
            "SETTINGS_REMOVE_FAILED", "settings file could not be removed", path=str(path)
        ) from error


def _sync_directory(path: Path) -> None:
    """Best-effort directory durability on platforms that support directory fsync."""

    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = (
    "SETTING_DESCRIPTORS",
    "EffectiveSetting",
    "SettingDescriptor",
    "UserSettings",
    "UserSettingsError",
    "effective_setting",
    "load_user_settings",
    "parse_registry_source",
    "parse_setting_values",
    "replace_user_settings",
    "reset_user_settings",
    "set_user_setting",
    "unset_user_setting",
    "user_settings_path",
)
