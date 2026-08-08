"""Stable imports for independently distributed TISL execution plugins.

Plugin packages should import contracts from this module instead of reaching
through service internals.  The execution factory remains trusted installed
Python code; this SDK is an API boundary, not an operating-system sandbox.
"""

from .contracts import (
    AdapterCapability,
    ClaimLevel,
    JsonValue,
    LivePoint,
    PLUGIN_CONTRACT_VERSION,
    PLUGIN_PARAMETERS_KEY,
    PluginContractError,
    PluginDescriptor,
    RunConfig,
    RunId,
    ScanAxis,
    ScriptLimits,
    ScriptSpec,
)
from .contracts.bridge import BridgeLimits, BridgeTransport
from .core.ports import (
    CancellationAwarePointSink,
    ExecutionAdapter,
    PointSink,
    RetryControlledExecutionAdapter,
)

__all__ = [
    "AdapterCapability",
    "BridgeLimits",
    "BridgeTransport",
    "CancellationAwarePointSink",
    "ClaimLevel",
    "ExecutionAdapter",
    "JsonValue",
    "LivePoint",
    "PLUGIN_CONTRACT_VERSION",
    "PLUGIN_PARAMETERS_KEY",
    "PluginContractError",
    "PluginDescriptor",
    "PointSink",
    "RetryControlledExecutionAdapter",
    "RunConfig",
    "RunId",
    "ScanAxis",
    "ScriptLimits",
    "ScriptSpec",
]
