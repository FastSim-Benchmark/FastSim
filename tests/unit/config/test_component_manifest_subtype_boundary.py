from __future__ import annotations

import gc
import weakref
from typing import Any

import pytest

import fastsim.config.registry as registry_module
from fastsim.config import ComponentManifest, ComponentRegistry, ComponentVersion
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import FrozenDict

_TOKEN = "COMPONENT_MANIFEST_NATIVE_TOKEN_MUST_NOT_ESCAPE"
_MANIFEST_FIELDS = (
    "identity",
    "version",
    "kind",
    "capabilities",
    "requires",
    "defaults",
    "semantics",
    "config_schema",
    "variants",
    "source",
    "provider",
    "digest",
)


class _NativeError(RuntimeError):
    pass


class _HostileString(str):
    native_handle = object()

    @property
    def __class__(self) -> type[Any]:
        raise _NativeError(_TOKEN)

    def __eq__(self, other: object) -> bool:
        raise _NativeError(_TOKEN, other)

    __hash__ = str.__hash__


class _HostileVersion(ComponentVersion):
    field_reads = 0

    @property
    def __class__(self) -> type[Any]:
        raise _NativeError(_TOKEN)

    def __getattribute__(self, name: str) -> Any:
        if name in {"major", "minor", "patch"}:
            type(self).field_reads += 1
            raise _NativeError(_TOKEN)
        return object.__getattribute__(self, name)

    def __eq__(self, other: object) -> bool:
        raise _NativeError(_TOKEN, other)

    def __str__(self) -> str:
        raise _NativeError(_TOKEN)


class _HostileManifest(ComponentManifest):
    field_reads = 0

    @property
    def __class__(self) -> type[Any]:
        raise _NativeError(_TOKEN)

    def __getattribute__(self, name: str) -> Any:
        if name in _MANIFEST_FIELDS:
            type(self).field_reads += 1
            raise _NativeError(_TOKEN)
        return object.__getattribute__(self, name)


class _SidecarFrozenDict(FrozenDict[str, Any]):
    pass


class _NativeFrozenDict(FrozenDict[str, Any]):
    owner: Any = None

    def items(self) -> Any:
        raise _NativeError(_TOKEN, self.owner)


class _CountingSlot:
    def __init__(self, name: str, descriptor: Any, calls: dict[str, int]) -> None:
        self.name = name
        self.descriptor = descriptor
        self.calls = calls

    def __get__(self, instance: Any, owner: type[Any]) -> Any:
        self.calls[self.name] += 1
        return self.descriptor.__get__(instance, owner)


def _base_manifest(*, defaults: dict[str, Any] | None = None) -> ComponentManifest:
    return ComponentManifest.from_mapping(
        {
            "schema": "fastsim-component/1",
            "id": "object://portable/manifest-subtype",
            "version": "1.2.3",
            "kind": "object",
            "defaults": defaults or {},
            "variants": {"*": {}},
        },
        source="<manifest-subtype-test>",
        provider="manifest-subtype-test",
    )


def _subtype_manifest(base: ComponentManifest, **replacements: Any) -> _HostileManifest:
    values = {
        field: descriptor.__get__(base, ComponentManifest)
        for field, descriptor in zip(
            _MANIFEST_FIELDS,
            registry_module._PREBUILT_MANIFEST_SLOT_DESCRIPTORS,
            strict=True,
        )
    }
    values.update(replacements)
    return _HostileManifest(*(values[field] for field in _MANIFEST_FIELDS))


def _assert_detached(error: ConfigCompileError) -> None:
    assert _TOKEN not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None
    for diagnostic in error.diagnostics:
        assert type(diagnostic.code) is str
        assert type(diagnostic.message) is str
        assert type(diagnostic.path) is str
        assert diagnostic.actual is None or type(diagnostic.actual) is str


def test_nominal_manifest_subtype_is_copied_without_dynamic_reads_or_sidecars() -> None:
    base = _base_manifest(defaults={"mass": 1})
    defaults = _SidecarFrozenDict({"mass": 1})
    defaults.native_handle = object()
    version = _HostileVersion(1, 2, 3)
    source = _subtype_manifest(
        base,
        identity=_HostileString(base.identity),
        version=version,
        kind=_HostileString(base.kind),
        defaults=defaults,
        source=_HostileString(base.source),
        provider=_HostileString(base.provider),
        digest=_HostileString(base.digest),
    )
    object.__setattr__(source, "native_handle", object())
    _HostileManifest.field_reads = 0
    _HostileVersion.field_reads = 0

    registered = ComponentRegistry().register(source)

    assert type(registered) is ComponentManifest
    assert type(registered.version) is ComponentVersion
    assert type(registered.identity) is str
    assert type(registered.defaults) is FrozenDict
    assert registered.defaults["mass"] == 1
    assert not hasattr(registered, "native_handle")
    assert not hasattr(registered.defaults, "native_handle")
    assert _HostileManifest.field_reads == 0
    assert _HostileVersion.field_reads == 0


def test_manifest_and_version_slots_are_each_captured_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _base_manifest()
    source = _subtype_manifest(base, version=_HostileVersion(1, 2, 3))
    manifest_calls = dict.fromkeys(_MANIFEST_FIELDS, 0)
    version_calls = dict.fromkeys(("major", "minor", "patch"), 0)
    manifest_slots = tuple(
        _CountingSlot(name, descriptor, manifest_calls)
        for name, descriptor in zip(
            _MANIFEST_FIELDS,
            registry_module._PREBUILT_MANIFEST_SLOT_DESCRIPTORS,
            strict=True,
        )
    )
    version_slots = tuple(
        _CountingSlot(name, descriptor, version_calls)
        for name, descriptor in zip(
            ("major", "minor", "patch"),
            registry_module._COMPONENT_VERSION_SLOT_DESCRIPTORS,
            strict=True,
        )
    )
    monkeypatch.setattr(registry_module, "_PREBUILT_MANIFEST_SLOT_DESCRIPTORS", manifest_slots)
    monkeypatch.setattr(registry_module, "_COMPONENT_VERSION_SLOT_DESCRIPTORS", version_slots)
    _HostileManifest.field_reads = 0
    _HostileVersion.field_reads = 0

    registered = ComponentRegistry().register(source)

    assert type(registered) is ComponentManifest
    assert manifest_calls == dict.fromkeys(_MANIFEST_FIELDS, 1)
    assert version_calls == dict.fromkeys(("major", "minor", "patch"), 1)
    assert _HostileManifest.field_reads == 0
    assert _HostileVersion.field_reads == 0


@pytest.mark.parametrize("missing_field", _MANIFEST_FIELDS)
def test_missing_nominal_manifest_slot_is_a_stable_detached_error(missing_field: str) -> None:
    source = _subtype_manifest(_base_manifest())
    ComponentManifest.__dict__[missing_field].__delete__(source)

    with pytest.raises(ConfigCompileError) as caught:
        ComponentRegistry().register(source)

    assert {item.code for item in caught.value.diagnostics} == {"INVALID_COMPONENT_MANIFEST_OBJECT"}
    _assert_detached(caught.value)


def _capture_native_field_failure() -> tuple[ConfigCompileError, weakref.ReferenceType[_HostileManifest]]:
    source: _HostileManifest | None = _subtype_manifest(_base_manifest())
    poisoned = _NativeFrozenDict({"safe": 1})
    poisoned.owner = source
    ComponentManifest.__dict__["defaults"].__set__(source, poisoned)
    reference = weakref.ref(source)
    try:
        ComponentRegistry().register(source)
    except ConfigCompileError as error:
        source = None
        poisoned = None
        return error, reference
    raise AssertionError("the hostile nested field must be rejected")


def test_native_field_exception_is_sanitized_and_traceback_releases_manifest() -> None:
    error, reference = _capture_native_field_failure()
    gc.collect()

    assert reference() is None
    assert {item.code for item in error.diagnostics} == {"PORTABLE_VALUE_INSPECTION_FAILED"}
    _assert_detached(error)


def test_illegal_nested_manifest_value_fails_closed_before_registration() -> None:
    source = _subtype_manifest(
        _base_manifest(),
        defaults=FrozenDict({"nested": object()}),
    )
    registry = ComponentRegistry()

    with pytest.raises(ConfigCompileError) as caught:
        registry.register(source)

    assert {item.code for item in caught.value.diagnostics} == {"UNSUPPORTED_CONFIG_VALUE"}
    assert registry.providers == ()
    _assert_detached(caught.value)
