from __future__ import annotations

from dataclasses import FrozenInstanceError, replace

import pytest

import fastsim.api as api
from fastsim.api import (
    SCENARIO_PROJECTION_SCHEMA,
    SCENARIO_READ_SERVICE_ID,
    SCENARIO_READ_SERVICE_KEY,
    ScenarioComponentSelection,
    ScenarioIdentity,
    ScenarioReadError,
    ScenarioReadErrorCode,
    ScenarioSection,
)


def _selection() -> ScenarioComponentSelection:
    return ScenarioComponentSelection(
        identity="scenario://home/heat-food",
        requested="scenario://home/heat-food@^1.2",
        version="1.2.3",
        variant="*",
        manifest_sha256="a" * 64,
    )


def test_public_identifiers_and_exports_are_exact() -> None:
    assert SCENARIO_READ_SERVICE_KEY == "scenario.read"
    assert SCENARIO_READ_SERVICE_ID == "fastsim.scenario.read@1"
    assert SCENARIO_PROJECTION_SCHEMA == "fastsim-scenario-projection/1"
    assert tuple(ScenarioSection) == (
        ScenarioSection.SCENE,
        ScenarioSection.BEHAVIOR,
        ScenarioSection.EVALUATION,
    )
    for name in (
        "SCENARIO_PROJECTION_SCHEMA",
        "SCENARIO_READ_SERVICE_ID",
        "SCENARIO_READ_SERVICE_KEY",
        "FrozenMapping",
        "ScenarioComponentSelection",
        "ScenarioIdentity",
        "ScenarioReadError",
        "ScenarioReadErrorCode",
        "ScenarioReadService",
        "ScenarioSection",
    ):
        assert name in api.__all__
        assert hasattr(api, name)


def test_identity_and_selected_component_are_frozen_and_strict() -> None:
    selected = _selection()
    identity = ScenarioIdentity(
        run_id="run-1",
        plan_digest="b" * 64,
        scenario_digest="c" * 64,
        source_kind="component",
        selected_component=selected,
    )

    assert identity.schema == SCENARIO_PROJECTION_SCHEMA
    assert identity.selected_component is selected
    with pytest.raises(FrozenInstanceError):
        identity.run_id = "other"  # type: ignore[misc]
    with pytest.raises(ValueError, match="inline Scenario"):
        replace(identity, source_kind="inline")
    with pytest.raises(TypeError, match="exact selected component"):
        replace(identity, selected_component=None)
    with pytest.raises(TypeError, match="lowercase SHA-256"):
        replace(identity, plan_digest="B" * 64)


def test_scenario_error_is_bounded_typed_and_carries_stable_envelope() -> None:
    error = ScenarioReadError(
        ScenarioReadErrorCode.SCENARIO_SECTION_DENIED,
        "x" * 2_000,
        run_id="run-1",
    )

    assert error.code == "SCENARIO_SECTION_DENIED"
    assert error.service_id == SCENARIO_READ_SERVICE_ID
    assert error.run_id == "run-1"
    assert error.generation is None
    assert len(error.message) == 1024
    assert str(error).startswith("SCENARIO_SECTION_DENIED: ")
    with pytest.raises(TypeError, match="not part of the @1 contract"):
        ScenarioReadError("UNKNOWN", "bad")
    with pytest.raises(TypeError, match="positive integer"):
        ScenarioReadError(ScenarioReadErrorCode.SERVICE_REVOKED, "bad", generation=0)
