"""Strict Core configuration for particle-fluid reservoirs and emitters.

The generic compiler owns only where these declarations are attached.  This
module owns their authoring schema and lowers it to the existing backend-neutral
``Fluid*`` runtime contracts before serializing a canonical Scenario shape.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from fastsim.diagnostics import Diagnostic
from fastsim.plan import ResolvedComponent, thaw
from fastsim.plan.fluid import (
    FluidAttachment,
    FluidEmitterRequest,
    FluidReservoirSpec,
    FluidTrigger,
    FluidTriggerMode,
)

FLUID_DECLARATION_FIELDS = frozenset({"reservoirs", "emitters"})

_RESERVOIR_FIELDS = frozenset({"capacity_ml", "initial_volume_ml"})
_EMITTER_FIELDS = frozenset(
    {
        "bind",
        "position_m",
        "orientation_xyzw",
        "direction",
        "inherit_velocity",
        "reservoir",
        "flow",
        "limit",
        "trigger",
        "enabled",
        "seed",
    }
)
_BIND_FIELDS = frozenset({"entity", "link"})
_FLOW_FIELDS = frozenset(
    {"rate_ml_s", "rate_particles_s", "speed_m_s", "spread_radius_m", "spray_half_angle_deg"}
)
_LIMIT_FIELDS = frozenset({"particle_count", "volume_ml", "duration_s"})
_TRIGGER_FIELDS = frozenset({"mode", "start_angle_deg", "stop_angle_deg"})
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


def compile_fluid_declarations(
    reservoirs_value: Any,
    emitters_value: Any,
    *,
    fluid_id: str,
    path: str,
    diagnostics: list[Diagnostic],
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, Any]]]:
    """Validate and canonicalize declarations below one fluid entity."""

    reservoirs = _compile_reservoirs(
        reservoirs_value,
        fluid_id=fluid_id,
        path=f"{path}.reservoirs",
        diagnostics=diagnostics,
    )
    emitters = _compile_emitters(
        emitters_value,
        fluid_id=fluid_id,
        reservoirs=reservoirs,
        path=f"{path}.emitters",
        diagnostics=diagnostics,
    )
    return reservoirs, emitters


def validate_and_resolve_fluid_bindings(
    scene: dict[str, Any],
    aliases: Mapping[str, str],
    entity_components: Mapping[str, ResolvedComponent],
    diagnostics: list[Diagnostic],
) -> None:
    """Resolve outlet parents and enforce service-global declaration IDs."""

    fluids = scene.get("fluids")
    if not isinstance(fluids, dict):
        return
    entities = _scene_entities(scene)
    reservoir_owners: dict[str, str] = {}
    emitter_owners: dict[str, str] = {}
    for fluid_name, fluid in fluids.items():
        if not isinstance(fluid_name, str) or not isinstance(fluid, dict):
            continue
        fluid_path = f"scenario.scene.fluids.{fluid_name}"
        for reservoir_id in fluid.get("reservoirs", {}):
            owner = reservoir_owners.setdefault(str(reservoir_id), fluid_name)
            if owner != fluid_name:
                diagnostics.append(
                    Diagnostic(
                        code="DUPLICATE_FLUID_RESERVOIR_ID",
                        message=f"reservoir ID is already declared by fluids.{owner}",
                        path=f"{fluid_path}.reservoirs.{reservoir_id}",
                    )
                )
        emitters = fluid.get("emitters", {})
        if not isinstance(emitters, dict):
            continue
        for emitter_id, emitter in emitters.items():
            emitter_path = f"{fluid_path}.emitters.{emitter_id}"
            owner = emitter_owners.setdefault(str(emitter_id), fluid_name)
            if owner != fluid_name:
                diagnostics.append(
                    Diagnostic(
                        code="DUPLICATE_FLUID_EMITTER_ID",
                        message=f"emitter ID is already declared by fluids.{owner}",
                        path=emitter_path,
                    )
                )
            bind = emitter.get("bind") if isinstance(emitter, dict) else None
            if not isinstance(bind, dict):
                continue
            authored_entity = bind.get("entity")
            qualified = aliases.get(authored_entity) if isinstance(authored_entity, str) else None
            component = entity_components.get(qualified) if qualified is not None else None
            target = entities.get(qualified) if qualified is not None else None
            if qualified is None:
                diagnostics.append(
                    Diagnostic(
                        code="UNKNOWN_FLUID_EMITTER_BINDING",
                        message="bind.entity must name an enabled scene entity",
                        path=f"{emitter_path}.bind.entity",
                        actual=authored_entity,
                    )
                )
                continue
            if (
                component is None
                or component.kind not in {"environment", "object", "articulation", "robot"}
                or not isinstance(target, dict)
                or target.get("enabled") is not True
            ):
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_FLUID_EMITTER_BINDING",
                        message="bind.entity must name an enabled environment, object, articulation, or robot",
                        path=f"{emitter_path}.bind.entity",
                        actual=authored_entity,
                    )
                )
                continue
            bind["entity"] = qualified
            link = bind.get("link")
            if link is None:
                continue
            semantics = thaw(component.semantics)
            declared = semantics.get("links", []) if isinstance(semantics, dict) else []
            link_names = set(declared) if isinstance(declared, (dict, list)) else set()
            if link not in link_names:
                diagnostics.append(
                    Diagnostic(
                        code="UNKNOWN_FLUID_EMITTER_LINK",
                        message="bind.link must name a link declared by the target component",
                        path=f"{emitter_path}.bind.link",
                        actual=link,
                    )
                )


def strip_fluid_declarations(entity: Mapping[str, Any]) -> dict[str, Any]:
    """Return the physical entity record consumed by backend projection."""

    return {field: value for field, value in entity.items() if field not in FLUID_DECLARATION_FIELDS}


def validate_locked_fluid_declarations(entity: dict[str, Any], path: str, problems: list[str]) -> None:
    """Reject non-canonical declaration shapes in a portable lock."""

    reservoirs = entity.get("reservoirs")
    known_reservoirs: set[str] = set()
    if reservoirs is not None:
        if not isinstance(reservoirs, dict) or not reservoirs:
            problems.append(f"{path}.reservoirs must be a non-empty mapping when present")
        else:
            for name, raw in reservoirs.items():
                item_path = f"{path}.reservoirs.{name}"
                if not _valid_name(name) or not isinstance(raw, dict):
                    problems.append(f"{item_path} must be a canonically named mapping")
                    continue
                _exact_fields(raw, _RESERVOIR_FIELDS, item_path, problems)
                try:
                    FluidReservoirSpec(name, "fluids.lock", raw["capacity_ml"], raw["initial_volume_ml"])
                except (KeyError, TypeError, ValueError) as error:
                    problems.append(f"{item_path} is invalid: {error}")
                else:
                    known_reservoirs.add(name)

    emitters = entity.get("emitters")
    if emitters is None:
        return
    if not isinstance(emitters, dict) or not emitters:
        problems.append(f"{path}.emitters must be a non-empty mapping when present")
        return
    for name, raw in emitters.items():
        item_path = f"{path}.emitters.{name}"
        if not _valid_name(name) or not isinstance(raw, dict):
            problems.append(f"{item_path} must be a canonically named mapping")
            continue
        _exact_fields(raw, _EMITTER_FIELDS, item_path, problems)
        sections = (
            ("bind", _BIND_FIELDS),
            ("flow", _FLOW_FIELDS),
            ("limit", _LIMIT_FIELDS),
            ("trigger", _TRIGGER_FIELDS),
        )
        for field, expected in sections:
            section = raw.get(field)
            if field == "bind" and section is None:
                continue
            if not isinstance(section, dict):
                problems.append(f"{item_path}.{field} must be a mapping")
            else:
                _exact_fields(section, expected, f"{item_path}.{field}", problems)
        reservoir = raw.get("reservoir")
        if reservoir is not None and (not isinstance(reservoir, str) or reservoir not in known_reservoirs):
            problems.append(f"{item_path}.reservoir must name a reservoir on the same fluid entity")
        try:
            _request_from_canonical("fluids.lock", name, raw)
        except (KeyError, TypeError, ValueError) as error:
            problems.append(f"{item_path} is invalid: {error}")


def _compile_reservoirs(
    value: Any,
    *,
    fluid_id: str,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, dict[str, float]]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        diagnostics.append(Diagnostic(code="MAPPING_REQUIRED", message="reservoirs must be a mapping", path=path))
        return {}
    compiled: dict[str, dict[str, float]] = {}
    for name, raw in value.items():
        item_path = f"{path}.{name}"
        if not _valid_name(name) or not isinstance(raw, dict):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_FLUID_RESERVOIR",
                    message="reservoir must be a canonically named mapping",
                    path=item_path,
                )
            )
            continue
        _unknown_fields(raw, _RESERVOIR_FIELDS, item_path, diagnostics)
        if "capacity_ml" not in raw:
            diagnostics.append(
                Diagnostic(
                    code="FLUID_RESERVOIR_CAPACITY_REQUIRED",
                    message="fluid reservoir requires capacity_ml",
                    path=f"{item_path}.capacity_ml",
                )
            )
            continue
        try:
            capacity = raw["capacity_ml"]
            spec = FluidReservoirSpec(
                reservoir_id=name,
                fluid_id=fluid_id,
                capacity_ml=capacity,
                initial_volume_ml=raw.get("initial_volume_ml", capacity),
            )
        except (TypeError, ValueError) as error:
            diagnostics.append(Diagnostic(code="INVALID_FLUID_RESERVOIR", message=str(error), path=item_path))
            continue
        compiled[name] = {"capacity_ml": spec.capacity_ml, "initial_volume_ml": spec.initial_volume_ml}
    return compiled


def _compile_emitters(
    value: Any,
    *,
    fluid_id: str,
    reservoirs: Mapping[str, object],
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, dict[str, Any]]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        diagnostics.append(Diagnostic(code="MAPPING_REQUIRED", message="emitters must be a mapping", path=path))
        return {}
    compiled: dict[str, dict[str, Any]] = {}
    for name, raw in value.items():
        item_path = f"{path}.{name}"
        if not _valid_name(name) or not isinstance(raw, dict):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_FLUID_EMITTER",
                    message="emitter must be a canonically named mapping",
                    path=item_path,
                )
            )
            continue
        _unknown_fields(raw, _EMITTER_FIELDS, item_path, diagnostics)
        flow = _mapping(raw.get("flow"), "flow", item_path, diagnostics)
        limit = _mapping(raw.get("limit", {}), "limit", item_path, diagnostics)
        bind = _mapping(raw.get("bind"), "bind", item_path, diagnostics, optional=True)
        assert isinstance(flow, dict)
        assert isinstance(limit, dict)
        _unknown_fields(flow, _FLOW_FIELDS, f"{item_path}.flow", diagnostics)
        _unknown_fields(limit, _LIMIT_FIELDS, f"{item_path}.limit", diagnostics)
        if bind is not None:
            _unknown_fields(bind, _BIND_FIELDS, f"{item_path}.bind", diagnostics)
        reservoir = raw.get("reservoir")
        if reservoir is not None and (not isinstance(reservoir, str) or reservoir not in reservoirs):
            diagnostics.append(
                Diagnostic(
                    code="UNKNOWN_FLUID_RESERVOIR",
                    message="reservoir must name a reservoir on the same fluid entity",
                    path=f"{item_path}.reservoir",
                    actual=reservoir,
                )
            )
        try:
            canonical = _request_from_authoring(fluid_id, name, raw, flow, limit, bind, item_path, diagnostics)
        except (TypeError, ValueError) as error:
            diagnostics.append(Diagnostic(code="INVALID_FLUID_EMITTER", message=str(error), path=item_path))
            continue
        compiled[name] = canonical
    return compiled


def _request_from_authoring(
    fluid_id: str,
    emitter_id: str,
    raw: dict[str, Any],
    flow: dict[str, Any],
    limit: dict[str, Any],
    bind: dict[str, Any] | None,
    item_path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    position = raw.get("position_m", (0.0, 0.0, 0.0))
    orientation = raw.get("orientation_xyzw", (0.0, 0.0, 0.0, 1.0))
    direction = raw.get("direction", (0.0, 0.0, -1.0))
    inherit_velocity = raw.get("inherit_velocity", True)
    attachment = None
    if bind is not None:
        entity = bind.get("entity")
        if not isinstance(entity, str) or not entity:
            raise ValueError("bind.entity must name a scene entity")
        attachment = FluidAttachment(
            parent=entity,
            link_name=bind.get("link"),
            position_m=position,
            orientation_xyzw=orientation,
            direction_local=direction,
            inherit_velocity=inherit_velocity,
        )
    elif "orientation_xyzw" in raw or "inherit_velocity" in raw:
        diagnostics.append(
            Diagnostic(
                code="FLUID_EMITTER_BIND_REQUIRED",
                message="orientation_xyzw and inherit_velocity are valid only for a bound emitter",
                path=f"{item_path}.bind",
            )
        )
    trigger = _trigger(raw.get("trigger"), f"{item_path}.trigger", diagnostics)
    request = FluidEmitterRequest(
        emitter_id=emitter_id,
        fluid_id=fluid_id,
        position_m=position,
        direction=direction,
        attachment=attachment,
        reservoir_id=raw.get("reservoir"),
        speed_m_s=flow.get("speed_m_s", 0.8),
        rate_particles_s=flow.get("rate_particles_s"),
        flow_rate_ml_s=flow.get("rate_ml_s"),
        particle_count=limit.get("particle_count"),
        volume_ml=limit.get("volume_ml"),
        duration_s=limit.get("duration_s"),
        spread_radius_m=flow.get("spread_radius_m", 0.012),
        spray_half_angle_rad=_radians(flow.get("spray_half_angle_deg", 0.0), "spray_half_angle_deg"),
        trigger=trigger,
        enabled=raw.get("enabled", True),
        seed=raw.get("seed", 0),
    )
    return _canonical_request(request)


def _request_from_canonical(fluid_id: str, emitter_id: str, raw: Mapping[str, Any]) -> FluidEmitterRequest:
    flow = raw["flow"]
    limit = raw["limit"]
    trigger = raw["trigger"]
    bind = raw["bind"]
    attachment = None
    if bind is not None:
        attachment = FluidAttachment(
            parent=bind["entity"],
            link_name=bind["link"],
            position_m=raw["position_m"],
            orientation_xyzw=raw["orientation_xyzw"],
            direction_local=raw["direction"],
            inherit_velocity=raw["inherit_velocity"],
        )
    return FluidEmitterRequest(
        emitter_id=emitter_id,
        fluid_id=fluid_id,
        position_m=raw["position_m"],
        direction=raw["direction"],
        attachment=attachment,
        reservoir_id=raw["reservoir"],
        speed_m_s=flow["speed_m_s"],
        rate_particles_s=flow["rate_particles_s"],
        flow_rate_ml_s=flow["rate_ml_s"],
        particle_count=limit["particle_count"],
        volume_ml=limit["volume_ml"],
        duration_s=limit["duration_s"],
        spread_radius_m=flow["spread_radius_m"],
        spray_half_angle_rad=math.radians(flow["spray_half_angle_deg"]),
        trigger=FluidTrigger(
            mode=FluidTriggerMode(trigger["mode"]),
            start_angle_rad=math.radians(trigger["start_angle_deg"]),
            stop_angle_rad=math.radians(trigger["stop_angle_deg"]),
        ),
        enabled=raw["enabled"],
        seed=raw["seed"],
    )


def _canonical_request(request: FluidEmitterRequest) -> dict[str, Any]:
    attachment = request.attachment
    return {
        "bind": (
            None
            if attachment is None
            else {"entity": attachment.parent, "link": attachment.link_name}
        ),
        "direction": list(request.direction if attachment is None else attachment.direction_local),
        "enabled": request.enabled,
        "flow": {
            "rate_ml_s": request.flow_rate_ml_s,
            "rate_particles_s": request.rate_particles_s,
            "speed_m_s": request.speed_m_s,
            "spread_radius_m": request.spread_radius_m,
            "spray_half_angle_deg": math.degrees(request.spray_half_angle_rad),
        },
        "inherit_velocity": True if attachment is None else attachment.inherit_velocity,
        "limit": {
            "duration_s": request.duration_s,
            "particle_count": request.particle_count,
            "volume_ml": request.volume_ml,
        },
        "orientation_xyzw": list(
            (0.0, 0.0, 0.0, 1.0) if attachment is None else attachment.orientation_xyzw
        ),
        "position_m": list(request.position_m if attachment is None else attachment.position_m),
        "reservoir": request.reservoir_id,
        "seed": request.seed,
        "trigger": {
            "mode": request.trigger.mode.value,
            "start_angle_deg": math.degrees(request.trigger.start_angle_rad),
            "stop_angle_deg": math.degrees(request.trigger.stop_angle_rad),
        },
    }


def _trigger(value: Any, path: str, diagnostics: list[Diagnostic]) -> FluidTrigger:
    if value is None:
        value = {}
    elif isinstance(value, str):
        value = {"mode": value}
    if not isinstance(value, dict):
        raise TypeError("trigger must be a mode string or mapping")
    _unknown_fields(value, _TRIGGER_FIELDS, path, diagnostics)
    try:
        mode = FluidTriggerMode(value.get("mode", "manual"))
    except (TypeError, ValueError):
        raise ValueError("trigger.mode must be manual or gravity_pour") from None
    return FluidTrigger(
        mode=mode,
        start_angle_rad=_radians(value.get("start_angle_deg", 35.0), "start_angle_deg"),
        stop_angle_rad=_radians(value.get("stop_angle_deg", 45.0), "stop_angle_deg"),
    )


def _mapping(
    value: Any,
    name: str,
    item_path: str,
    diagnostics: list[Diagnostic],
    *,
    optional: bool = False,
) -> dict[str, Any] | None:
    if value is None and optional:
        return None
    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(code="MAPPING_REQUIRED", message=f"{name} must be a mapping", path=f"{item_path}.{name}")
        )
        return {}
    return value


def _radians(value: Any, name: str) -> float:
    if type(value) not in {int, float} or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be finite")
    return math.radians(float(value))


def _unknown_fields(
    value: Mapping[str, Any],
    allowed: frozenset[str],
    path: str,
    diagnostics: list[Diagnostic],
) -> None:
    for field in sorted(set(value) - allowed):
        diagnostics.append(
            Diagnostic(code="UNKNOWN_FIELD", message=f"unknown field {field!r}", path=f"{path}.{field}")
        )


def _exact_fields(value: Mapping[str, Any], expected: frozenset[str], path: str, problems: list[str]) -> None:
    for field in sorted(expected - set(value)):
        problems.append(f"{path} is missing required field {field!r}")
    for field in sorted(set(value) - expected):
        problems.append(f"{path} contains unexpected field {field!r}")


def _valid_name(value: Any) -> bool:
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def _scene_entities(scene: Mapping[str, Any]) -> dict[str, Any]:
    entities: dict[str, Any] = {}
    environment = scene.get("environment")
    if isinstance(environment, dict):
        entities["environment"] = environment
    for group in ("objects", "articulations", "robots", "deformables", "fluids", "sensors", "lights"):
        values = scene.get(group)
        if isinstance(values, dict):
            entities.update({f"{group}.{name}": value for name, value in values.items()})
    return entities


__all__ = (
    "FLUID_DECLARATION_FIELDS",
    "compile_fluid_declarations",
    "strip_fluid_declarations",
    "validate_and_resolve_fluid_bindings",
    "validate_locked_fluid_declarations",
)
