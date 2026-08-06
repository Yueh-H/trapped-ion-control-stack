"""跨模組型別。所有人的共同語言。

**這個套件不得 import 本 repo 的任何其他模組**（由 tests/architecture 強制）。
理由：共同語言不能有方向。一旦 contracts 依賴 core，core 就無法在不動 contracts
的情況下演進，而 contracts 的每次改動又會波及所有人。
"""

from .calibration import CalibrationEntry, CalibrationRejected, DataSource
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
from .run import ConfigError, RunConfig, RunResult, ScanAxis
from .telemetry import LifecycleEvent, LivePoint, Outcome, Phase, TerminalState

__all__ = [
    "ARTIFACT_REQUIRED_FROM",
    "PHYSICAL_CLAIM_LEVEL",
    "Acceptance",
    "AdapterCapability",
    "AdmissionError",
    "ApprovalToken",
    "Artifact",
    "CalibrationEntry",
    "CalibrationRef",
    "CalibrationRejected",
    "ClaimLevel",
    "ConfigError",
    "DataSource",
    "DeviceCapabilities",
    "EvidenceBundle",
    "EvidenceContractError",
    "LaneInfo",
    "LifecycleEvent",
    "LivePoint",
    "Outcome",
    "Phase",
    "Provenance",
    "RunConfig",
    "RunId",
    "RunResult",
    "ScanAxis",
    "TerminalState",
    "hardware_claim_eligible",
    "sha256_of",
    "sha256_of_bytes",
]
