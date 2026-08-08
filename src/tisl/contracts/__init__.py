"""跨模組型別。所有人的共同語言。

**這個套件不得 import 本 repo 的任何其他模組**（由 tests/architecture 強制）。
理由：共同語言不能有方向。一旦 contracts 依賴 core，core 就無法在不動 contracts
的情況下演進，而 contracts 的每次改動又會波及所有人。
"""

from .calibration import CalibrationEntry, CalibrationRejected, DataSource
from .automation import (
    AUTOMATION_PLAN_SCHEMA,
    AUTOMATION_PROFILE_SCHEMA,
    ActionPhase,
    AutomationContractError,
    AutomationParameterSpec,
    AutomationPlan,
    AutomationProfile,
    AutomationStepTemplate,
    CompensationTemplate,
    DeviceAction,
)
from .capability import (
    AdapterCapability,
    AdmissionError,
    ApprovalToken,
    DeviceCapabilities,
)
from .claims import (
    ARTIFACT_REQUIRED_FROM,
    PHYSICAL_CLAIM_LEVEL,
    ClaimLevel,
    hardware_claim_eligible,
)
from .device_api import (
    DeviceCallResult,
    DeviceContractError,
    DeviceMethodSpec,
    DeviceParameterSpec,
    DeviceSpec,
    DeviceTransport,
    JsonValue,
    ValueKind,
    json_safe,
)
from .evidence import (
    Acceptance,
    Artifact,
    CalibrationRef,
    EvidenceBundle,
    EvidenceContractError,
    LaneInfo,
    Provenance,
    sha256_of,
    sha256_of_bytes,
)
from .ids import RunId
from .http import (
    API_PREFIX,
    API_VERSION,
    PARAMETER_WORKSPACE_PATH,
    PARAMETER_WORKSPACE_RESOURCE,
)
from .hardware import (
    HardwareContractError,
    HardwareNotReadyError,
    HardwareReadiness,
    HardwareSafetyDocuments,
    HardwareStopReport,
)
from .parameter_workspace import (
    PARAMETER_WORKSPACE_REFERENCE_FIELD,
    PARAMETER_WORKSPACE_SCHEMA,
    ParameterWorkspace,
    ParameterWorkspaceContractError,
    ParameterWorkspaceUpdate,
)
from .run import ConfigError, RunConfig, RunResult, ScanAxis
from .sequence import (
    BlockParameterSpec,
    BlockRequest,
    BlockSpec,
    SequenceConfig,
    SequenceContractError,
)
from .telemetry import LifecycleEvent, LivePoint, Outcome, Phase, TerminalState

__all__ = [
    "AUTOMATION_PLAN_SCHEMA",
    "AUTOMATION_PROFILE_SCHEMA",
    "API_PREFIX",
    "API_VERSION",
    "ARTIFACT_REQUIRED_FROM",
    "PHYSICAL_CLAIM_LEVEL",
    "Acceptance",
    "ActionPhase",
    "AdapterCapability",
    "AdmissionError",
    "ApprovalToken",
    "Artifact",
    "AutomationContractError",
    "AutomationParameterSpec",
    "AutomationPlan",
    "AutomationProfile",
    "AutomationStepTemplate",
    "BlockParameterSpec",
    "BlockRequest",
    "BlockSpec",
    "CalibrationEntry",
    "CalibrationRef",
    "CalibrationRejected",
    "ClaimLevel",
    "ConfigError",
    "CompensationTemplate",
    "DataSource",
    "DeviceCapabilities",
    "DeviceCallResult",
    "DeviceAction",
    "DeviceContractError",
    "DeviceMethodSpec",
    "DeviceParameterSpec",
    "DeviceSpec",
    "DeviceTransport",
    "EvidenceBundle",
    "EvidenceContractError",
    "HardwareContractError",
    "HardwareNotReadyError",
    "HardwareReadiness",
    "HardwareSafetyDocuments",
    "HardwareStopReport",
    "LaneInfo",
    "LifecycleEvent",
    "LivePoint",
    "JsonValue",
    "Outcome",
    "PARAMETER_WORKSPACE_SCHEMA",
    "PARAMETER_WORKSPACE_REFERENCE_FIELD",
    "PARAMETER_WORKSPACE_PATH",
    "PARAMETER_WORKSPACE_RESOURCE",
    "ParameterWorkspace",
    "ParameterWorkspaceContractError",
    "ParameterWorkspaceUpdate",
    "Phase",
    "Provenance",
    "RunConfig",
    "RunId",
    "RunResult",
    "ScanAxis",
    "SequenceConfig",
    "SequenceContractError",
    "TerminalState",
    "ValueKind",
    "hardware_claim_eligible",
    "json_safe",
    "sha256_of",
    "sha256_of_bytes",
]
