"""Shared physical position admission tolerances for exact captured starts."""

from types import MappingProxyType

# A physics solver may publish a captured start just outside an authored limit.
# Only the complete, exact first captured waypoint receives this allowance.
CAPTURED_START_LIMIT_TOLERANCE = MappingProxyType({"rad": 2.0e-5, "m": 2.0e-5})
