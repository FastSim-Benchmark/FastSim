"""FastSim public package.

FastSim is a clean application runtime built on the UniRoboSim boundary. Legacy
configuration and runtime compatibility are intentionally outside this package.
"""

from ._version import __version__
from .api.run import FastSimRun, open, open_plan

__all__ = ("FastSimRun", "__version__", "open", "open_plan")
