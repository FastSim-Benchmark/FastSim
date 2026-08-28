"""FastSim public package.

FastSim is a clean application runtime built on the UniRoboSim boundary. Legacy
configuration and runtime compatibility are intentionally outside this package.
"""

from ._version import __version__
from .api.application import ApplicationAuthority, FastSimApplication, application_plan
from .api.application import application as app
from .api.kinematics import KinematicsSolveError, KinematicsSolveErrorCode
from .api.output import RunOutputPolicy
from .api.run import FastSimRun, open, open_plan
from .runtime import FluidAttachment, FluidEmitterRequest, FluidReservoirSpec, FluidTrigger

__all__ = (
    "ApplicationAuthority",
    "FastSimApplication",
    "FastSimRun",
    "FluidAttachment",
    "FluidEmitterRequest",
    "FluidReservoirSpec",
    "FluidTrigger",
    "KinematicsSolveError",
    "KinematicsSolveErrorCode",
    "RunOutputPolicy",
    "__version__",
    "app",
    "application_plan",
    "open",
    "open_plan",
)
