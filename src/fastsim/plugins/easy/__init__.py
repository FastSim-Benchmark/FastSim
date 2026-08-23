"""FastSim's single beginner-facing plugin capture and control API."""

from .client import PluginClient, PluginControlClient
from .values import (
    CaptureTarget,
    ControlResult,
    JointPath,
    PluginCapture,
    PluginCaptureView,
    PluginClientError,
    PluginControlStatus,
    PluginTargetView,
    RawControlResult,
    TrackResult,
)

__all__ = (
    "CaptureTarget",
    "ControlResult",
    "JointPath",
    "PluginCapture",
    "PluginCaptureView",
    "PluginClient",
    "PluginClientError",
    "PluginControlClient",
    "PluginControlStatus",
    "PluginTargetView",
    "RawControlResult",
    "TrackResult",
)
