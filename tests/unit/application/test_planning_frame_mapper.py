from __future__ import annotations

from dataclasses import replace

import pytest
from tests.unit.application.test_service_broker import _plan as _broker_plan

from fastsim.api.frames import FrameKind
from fastsim.application._planning_provider import (
    _locked_planning_frame_intents,
    _map_frame,
    _validate_named_frame_closure,
)
from fastsim.plan import content_digest, freeze


def _semantics(entries: dict[str, object]) -> dict[str, object]:
    return {
        "groups": {"arm": ["joint_a"]},
        "joints": ["joint_a"],
        "links": ["hand"],
        "planning_frames": {
            "schema": "fastsim-planning-frames/2",
            "entries": entries,
        },
    }


def _entry(kind: str, *, owner: str | None = "hand") -> dict[str, object]:
    return {
        "kind": kind,
        "owner_link": owner,
        "source": {"kind": "native_named", "name": f"native {kind}"},
    }


def _plan(entities: dict[str, object]):
    candidate = replace(_broker_plan({}), entities=freeze(entities), digest="")
    return replace(candidate, digest=content_digest(candidate.to_dict(include_digest=False, portable=True)))


def _api():
    import unirobosim.api as api

    return api


def test_mapper_restores_all_four_public_kinds_without_exposing_native_source() -> None:
    api = _api()
    entries = {
        "ee": _entry("ee"),
        "reference": _entry("reference", owner=None),
        "sensor": _entry("sensor"),
        "tool": _entry("tool"),
    }
    plan = _plan(
        {
            "robots.alpha": {
                "enabled": True,
                "kind": "robot",
                "semantics": _semantics(entries),
            }
        }
    )
    intents = _locked_planning_frame_intents(plan)
    entity_ids = {"provider.alpha": "robots.alpha"}
    link = api.PlanningLinkDescriptor(
        "link.alpha.hand",
        "provider.alpha",
        "hand",
        "frame.alpha.hand",
    )
    raw_links = {link.link_id: link}
    expected = {
        "ee": FrameKind.EE,
        "reference": FrameKind.REFERENCE,
        "sensor": FrameKind.SENSOR,
        "tool": FrameKind.TOOL,
    }

    mapped = {}
    for name in sorted(entries):
        owner_link_id = None if name == "reference" else link.link_id
        raw = api.PlanningFrameDescriptor(
            f"frame.alpha.{name}",
            api.PlanningFrameKind.NAMED,
            "frame.alpha.hand",
            "provider.alpha",
            owner_link_id,
            name,
        )
        mapped[name] = _map_frame(api, raw, entity_ids, raw_links, intents)

    assert {name: descriptor.kind for name, descriptor in mapped.items()} == expected
    assert all(not hasattr(descriptor, "source") for descriptor in mapped.values())


def test_mapper_rejects_undeclared_missing_duplicate_and_wrong_owner() -> None:
    api = _api()
    plan = _plan(
        {
            "robots.alpha": {
                "enabled": True,
                "kind": "robot",
                "semantics": _semantics({"tcp": _entry("ee")}),
            }
        }
    )
    intents = _locked_planning_frame_intents(plan)
    entity_ids = {"provider.alpha": "robots.alpha", "provider.beta": "robots.beta"}
    alpha = api.PlanningLinkDescriptor("link.alpha.hand", "provider.alpha", "hand", "frame.alpha.hand")
    beta = api.PlanningLinkDescriptor("link.beta.hand", "provider.beta", "hand", "frame.beta.hand")
    raw_links = {alpha.link_id: alpha, beta.link_id: beta}

    undeclared = api.PlanningFrameDescriptor(
        "frame.alpha.unknown",
        api.PlanningFrameKind.NAMED,
        "frame.alpha.hand",
        "provider.alpha",
        alpha.link_id,
        "unknown",
    )
    with pytest.raises(RuntimeError, match="not declared"):
        _map_frame(api, undeclared, entity_ids, raw_links, intents)

    wrong_owner = api.PlanningFrameDescriptor(
        "frame.alpha.tcp",
        api.PlanningFrameKind.NAMED,
        "frame.alpha.hand",
        "provider.alpha",
        beta.link_id,
        "tcp",
    )
    with pytest.raises(RuntimeError, match="owner differs"):
        _map_frame(api, wrong_owner, entity_ids, raw_links, intents)

    with pytest.raises(RuntimeError, match="do not close exactly"):
        _validate_named_frame_closure({}, intents)
    with pytest.raises(RuntimeError, match="do not close exactly"):
        _validate_named_frame_closure({("robots.alpha", "tcp"): 2}, intents)


def test_same_physical_name_is_isolated_by_locked_robot_owner() -> None:
    api = _api()
    plan = _plan(
        {
            "robots.alpha": {
                "enabled": True,
                "kind": "robot",
                "semantics": _semantics({"tcp": _entry("ee")}),
            },
            "robots.beta": {
                "enabled": True,
                "kind": "robot",
                "semantics": _semantics({"tcp": _entry("tool")}),
            },
        }
    )
    intents = _locked_planning_frame_intents(plan)
    entity_ids = {"provider.alpha": "robots.alpha", "provider.beta": "robots.beta"}
    alpha_link = api.PlanningLinkDescriptor("link.alpha.hand", "provider.alpha", "hand", "frame.alpha.hand")
    beta_link = api.PlanningLinkDescriptor("link.beta.hand", "provider.beta", "hand", "frame.beta.hand")
    raw_links = {alpha_link.link_id: alpha_link, beta_link.link_id: beta_link}

    alpha = _map_frame(
        api,
        api.PlanningFrameDescriptor(
            "frame.alpha.tcp",
            api.PlanningFrameKind.NAMED,
            "frame.alpha.hand",
            "provider.alpha",
            alpha_link.link_id,
            "tcp",
        ),
        entity_ids,
        raw_links,
        intents,
    )
    beta = _map_frame(
        api,
        api.PlanningFrameDescriptor(
            "frame.beta.tcp",
            api.PlanningFrameKind.NAMED,
            "frame.beta.hand",
            "provider.beta",
            beta_link.link_id,
            "tcp",
        ),
        entity_ids,
        raw_links,
        intents,
    )

    assert alpha.owner_entity_id == "robots.alpha"
    assert alpha.kind is FrameKind.EE
    assert beta.owner_entity_id == "robots.beta"
    assert beta.kind is FrameKind.TOOL


def test_mapper_rejects_explicit_null_locked_declaration() -> None:
    plan = _plan(
        {
            "robots.alpha": {
                "enabled": True,
                "kind": "robot",
                "semantics": {"groups": {}, "planning_frames": None},
            }
        }
    )

    with pytest.raises(RuntimeError, match="planning_frames has an invalid shape"):
        _locked_planning_frame_intents(plan)
