"""Stable imports for independently distributed TISL execution plugins.

Plugin packages should import contracts from this module instead of reaching
through service internals.  The execution factory remains trusted installed
Python code; this SDK is an API boundary, not an operating-system sandbox.
"""

from .contracts import (
    CONTROL_PROGRAM_KINDS,
    AdapterCapability,
    ClaimLevel,
    ControlEvent,
    ControlProgramBindingError,
    ControlStage,
    JsonValue,
    LivePoint,
    PLUGIN_CONTRACT_VERSION,
    PLUGIN_PARAMETERS_KEY,
    PluginContractError,
    PluginDescriptor,
    RunConfig,
    RunId,
    ScanAxis,
    QasmRunRequest,
    ScanRunRequest,
    resolve_control_program_binding,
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
    "CONTROL_PROGRAM_KINDS",
    "AdapterCapability",
    "BridgeLimits",
    "BridgeTransport",
    "CancellationAwarePointSink",
    "ClaimLevel",
    "ControlEvent",
    "ControlProgramBindingError",
    "ControlStage",
    "ExecutionAdapter",
    "JsonValue",
    "LivePoint",
    "PLUGIN_CONTRACT_VERSION",
    "PLUGIN_PARAMETERS_KEY",
    "PluginContractError",
    "PluginDescriptor",
    "PointSink",
    "QasmRunRequest",
    "RetryControlledExecutionAdapter",
    "RunConfig",
    "RunId",
    "ScanAxis",
    "ScanRunRequest",
    "resolve_control_program_binding",
    "ScriptLimits",
    "ScriptSpec",
]
