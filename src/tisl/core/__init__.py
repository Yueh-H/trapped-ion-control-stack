"""與 backend 無關的編排核心。

**這個套件不得 import 任何具體 adapter**（由 tests/architecture 強制）。
它只認識 :mod:`tisl.core.ports` 定義的 port。
"""

from .broker import DEFAULT_COMMIT_TIMEOUT_S, StreamBroker, Subscriber
from .evidence import build_bundle, limits_for
from .faults import Fault, FaultKind, RetryPolicy
from .lifecycle import InvalidTransition, RunLifecycle, derive_public_status
from .pipeline import Pipeline, RunContext
from .ports import ExecutionAdapter, PointSink
from .preflight import PreflightReport, PreflightResult, run_all

__all__ = [
    "DEFAULT_COMMIT_TIMEOUT_S",
    "ExecutionAdapter",
    "Fault",
    "FaultKind",
    "InvalidTransition",
    "Pipeline",
    "PointSink",
    "PreflightReport",
    "PreflightResult",
    "RetryPolicy",
    "RunContext",
    "RunLifecycle",
    "StreamBroker",
    "Subscriber",
    "build_bundle",
    "derive_public_status",
    "limits_for",
    "run_all",
]
