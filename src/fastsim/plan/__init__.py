"""Immutable compiled execution-plan contracts."""

from .errors import PlanError, PlanLookupError, PlanWriteError
from .immutable import FrozenDict, ImmutableValue, canonical_json, content_digest, freeze, snapshot, thaw
from .models import (
    CompiledObservationDemand,
    CompiledRun,
    DiffEntry,
    ExecutionPlan,
    Explanation,
    LockVerification,
    ResolvedComponent,
    ResourceRecord,
    ScenarioPlan,
)
from .paths import DottedPathEscapeError, encode_path_segment, join_path, split_path

__all__ = (
    "CompiledObservationDemand",
    "CompiledRun",
    "DiffEntry",
    "DottedPathEscapeError",
    "ExecutionPlan",
    "Explanation",
    "FrozenDict",
    "ImmutableValue",
    "LockVerification",
    "PlanError",
    "PlanLookupError",
    "PlanWriteError",
    "ResolvedComponent",
    "ResourceRecord",
    "ScenarioPlan",
    "canonical_json",
    "content_digest",
    "encode_path_segment",
    "freeze",
    "join_path",
    "snapshot",
    "split_path",
    "thaw",
)
