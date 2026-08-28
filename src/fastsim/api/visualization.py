"""Public FastSim developer-visualization API.

The implementation lives in a layer-neutral contract module so Runtime and backend
integrations never depend back on the public Application facade.
"""

from fastsim._visualization_contract import (
    VISUALIZATION_NATIVE_OVERLAY_CAPABILITY,
    VISUALIZATION_SERVICE_ID,
    VISUALIZATION_SERVICE_KEY,
    VisualizationClearResult,
    VisualizationError,
    VisualizationErrorCode,
    VisualizationEventRecord,
    VisualizationLifetime,
    VisualizationLifetimeMode,
    VisualizationMetricRecord,
    VisualizationPrimitive,
    VisualizationPrimitiveKind,
    VisualizationPublishResult,
    VisualizationService,
    VisualizationSeverity,
    VisualizationSnapshot,
    boxes,
    labels,
    lines,
    points,
    poses,
    trajectory,
)

__all__ = (
    "VISUALIZATION_NATIVE_OVERLAY_CAPABILITY",
    "VISUALIZATION_SERVICE_ID",
    "VISUALIZATION_SERVICE_KEY",
    "VisualizationClearResult",
    "VisualizationError",
    "VisualizationErrorCode",
    "VisualizationEventRecord",
    "VisualizationLifetime",
    "VisualizationLifetimeMode",
    "VisualizationMetricRecord",
    "VisualizationPrimitive",
    "VisualizationPrimitiveKind",
    "VisualizationPublishResult",
    "VisualizationService",
    "VisualizationSeverity",
    "VisualizationSnapshot",
    "boxes",
    "labels",
    "lines",
    "points",
    "poses",
    "trajectory",
)
