"""與 backend 無關的編排核心。

**這個套件不得 import 任何具體 adapter**（由 tests/architecture 強制）。
它只認識 :mod:`tisl.core.ports` 定義的 port。
"""

from .broker import (
    BrokerCapacityReservation,
    DEFAULT_COMMIT_TIMEOUT_S,
    StreamBroker,
    StreamCapacityError,
    StreamCapacityLimits,
    Subscriber,
)
from .device_database import (
    DEVICE_DATABASE_SCHEMA,
    DeviceDatabase,
    DeviceDatabaseError,
    load_device_database,
)
from .device_registry import BoundDevice, DeviceFactory, DeviceRegistry, DeviceRegistryError
from .evidence import build_bundle, limits_for
from .faults import Fault, FaultKind, RetryPolicy
from .hardware import HardwareAdmission, admit_hardware_execution
from .lifecycle import InvalidTransition, RunLifecycle, derive_public_status
from .pipeline import Pipeline, RunContext
from .ports import (
    ArtifactWriter,
    CancellationAwarePointSink,
    ExecutionAdapter,
    HardwareExecutionAdapter,
    PointSink,
    RetryControlledExecutionAdapter,
)
from .parameter_workspace import (
    ParameterWorkspaceConflict,
    ParameterWorkspaceStore,
    ParameterWorkspaceStoreError,
)
from .preflight import PreflightReport, PreflightResult, run_all
from .runtime import Experiment, ExperimentRunResult, ExperimentRuntime, StageTrace

__all__ = [
    "DEFAULT_COMMIT_TIMEOUT_S",
    "DEVICE_DATABASE_SCHEMA",
    "BoundDevice",
    "ArtifactWriter",
    "BrokerCapacityReservation",
    "CancellationAwarePointSink",
    "DeviceFactory",
    "DeviceDatabase",
    "DeviceDatabaseError",
    "DeviceRegistry",
    "DeviceRegistryError",
    "ExecutionAdapter",
    "HardwareExecutionAdapter",
    "HardwareAdmission",
    "Experiment",
    "ExperimentRunResult",
    "ExperimentRuntime",
    "Fault",
    "FaultKind",
    "InvalidTransition",
    "Pipeline",
    "ParameterWorkspaceConflict",
    "ParameterWorkspaceStore",
    "ParameterWorkspaceStoreError",
    "PointSink",
    "PreflightReport",
    "PreflightResult",
    "RetryPolicy",
    "RetryControlledExecutionAdapter",
    "RunContext",
    "RunLifecycle",
    "StreamBroker",
    "StreamCapacityError",
    "StreamCapacityLimits",
    "Subscriber",
    "StageTrace",
    "build_bundle",
    "admit_hardware_execution",
    "derive_public_status",
    "limits_for",
    "load_device_database",
    "run_all",
]
