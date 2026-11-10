"""Bounded portable selectors for on-demand native drive readback."""

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SimulationArticulationDiagnosticsRequest:
    entity_id: str
    joint_names: tuple[str, ...]

    def __post_init__(self) -> None:
        if type(self.entity_id) is not str or not re.fullmatch(
            r"(?:robots|articulations)\.[A-Za-z][A-Za-z0-9_-]{0,127}", self.entity_id,
        ):
            raise ValueError("invalid articulation entity ID")
        if type(self.joint_names) is not tuple or not 1 <= len(self.joint_names) <= 32:
            raise ValueError("select one to 32 joints")
        if any(type(n) is not str or not n or len(n) > 1024 or "\x00" in n for n in self.joint_names):
            raise ValueError("joint names must be bounded text")
        if len(set(self.joint_names)) != len(self.joint_names):
            raise ValueError("joint names must be unique")
