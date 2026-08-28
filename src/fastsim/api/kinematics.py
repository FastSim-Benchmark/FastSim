"""Public application-side kinematics solve contracts.

FastSim owns model selection, authoritative state capture, lifecycle fencing and
provider execution.  The mathematical value objects and provider results remain
defined by the independently distributed solver SPI.
"""

from __future__ import annotations

from enum import StrEnum
from importlib import import_module
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from fastsim_kinematics_solver_spi import IKRequest, IKSolveResponse

KINEMATICS_SOLVE_SERVICE_ID = "fastsim.kinematics.solve@1"
DEFAULT_KINEMATICS_SOLVER_ID = "kinematics-solver://fastsim/portable"


class KinematicsSolveErrorCode(StrEnum):
    """Stable Core failures outside a solver's ordinary result envelope."""

    SERVICE_UNAVAILABLE = "service_unavailable"
    SOLVER_NOT_FOUND = "solver_not_found"
    ENTITY_NOT_FOUND = "entity_not_found"
    ENTITY_NOT_ROBOT = "entity_not_robot"
    MODEL_UNAVAILABLE = "model_unavailable"
    MODEL_UNSUPPORTED = "model_unsupported"
    STALE_GENERATION = "stale_generation"
    STATE_UNAVAILABLE = "state_unavailable"
    REQUEST_CONFLICT = "request_conflict"
    CAPACITY_EXHAUSTED = "capacity_exhausted"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    PROVIDER_FAILURE = "provider_failure"
    CLOSED = "closed"


class KinematicsSolveError(RuntimeError):
    """Bounded deterministic failure raised by ``kinematics.solve@1``."""

    __slots__ = ("code", "entity_id", "generation", "message", "request_id", "run_id")

    def __init__(
        self,
        code: KinematicsSolveErrorCode | str,
        message: str,
        *,
        request_id: str | None = None,
        run_id: str | None = None,
        generation: int | None = None,
        entity_id: str | None = None,
    ) -> None:
        try:
            canonical_code = code if isinstance(code, KinematicsSolveErrorCode) else KinematicsSolveErrorCode(code)
        except (TypeError, ValueError) as error:
            raise TypeError("kinematics solve error code is invalid") from error
        if type(message) is not str or not message:
            raise TypeError("kinematics solve error message must be an exact non-empty string")
        for label, value in (("request_id", request_id), ("run_id", run_id), ("entity_id", entity_id)):
            if value is not None and (type(value) is not str or not value):
                raise TypeError(f"kinematics solve error {label} must be a non-empty exact string or None")
        if generation is not None and (type(generation) is not int or generation <= 0):
            raise TypeError("kinematics solve error generation must be a positive exact integer or None")
        self.code = canonical_code
        self.message = message[:4096]
        self.request_id = request_id
        self.run_id = run_id
        self.generation = generation
        self.entity_id = entity_id
        super().__init__(self.message)
        self.__cause__ = None
        self.__context__ = None


@runtime_checkable
class KinematicsSolveService(Protocol):
    """Asynchronous, solve-only Application service."""

    @property
    def service_id(self) -> str: ...

    async def solve(self, request: IKRequest) -> IKSolveResponse: ...


_SPI_EXPORTS = frozenset(
    {
        "KINEMATICS_SOLVER_API_VERSION",
        "CancellationFlag",
        "CollisionMode",
        "IKFailureCode",
        "IKRequest",
        "IKSolution",
        "IKSolveResponse",
        "JointLock",
        "JointState",
        "JointType",
        "KinematicsContractError",
        "KinematicsModel",
        "KinematicsModelError",
        "KinematicsSolver",
        "KinematicsSolverDescriptor",
        "KinematicsSolverFactory",
        "Pose",
        "SolveCancellation",
        "SolveStatus",
    }
)


def __getattr__(name: str) -> object:
    """Load optional solver value types only when a caller explicitly asks."""

    if name not in _SPI_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    try:
        module = import_module("fastsim_kinematics_solver_spi")
    except ModuleNotFoundError as error:
        raise ModuleNotFoundError(
            "FastSim kinematics types require the optional 'kinematics' extra "
            "or an installed fastsim-kinematics-solver-spi package"
        ) from error
    return getattr(module, name)


__all__ = (
    "DEFAULT_KINEMATICS_SOLVER_ID",
    "KINEMATICS_SOLVE_SERVICE_ID",
    "KinematicsSolveError",
    "KinematicsSolveErrorCode",
    "KinematicsSolveService",
)
