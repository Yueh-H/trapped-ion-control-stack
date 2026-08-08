"""HTTP / SSE 邊界。**不含業務規則**（由架構測試 A3 強制）。

契約在 :mod:`tisl.service.api`；伺服器在 :mod:`tisl.service.app`；
PyQt 前端在 :mod:`tisl.gui`，只透過 ``/api/v1`` 與後端說話（由
``tests/architecture/test_frontend_backend_split.py`` 強制）。
"""

from .api import (
    API_PREFIX,
    API_ROUTE_COUNT,
    PARAMETER_WORKSPACE_PATH,
    ROUTE_COUNT,
    ROUTES,
    Route,
    descriptor,
    match,
)
from .app import Handler, make_server, serve
from .hardware import (
    HARDWARE_PLAN_SCHEMA,
    PHYSICAL_OPERATOR_ROLE,
    HardwareControlError,
    HardwareControlPlane,
)
from .persistence import ControlStoreError, SqliteCapacityLimits, SqliteControlStore
from .runs import (
    RunCapacityError,
    RunHandle,
    RunManager,
    RunRetentionPolicy,
    RunWorkLimits,
)
from .security import (
    CONTROL_AUDITOR_ROLE,
    DisabledAuthenticator,
    InMemoryOneShotApprovalProvider,
    Principal,
    StaticBearerAuthenticator,
)

__all__ = [
    "API_PREFIX",
    "API_ROUTE_COUNT",
    "PARAMETER_WORKSPACE_PATH",
    "ROUTES",
    "ROUTE_COUNT",
    "Handler",
    "HARDWARE_PLAN_SCHEMA",
    "PHYSICAL_OPERATOR_ROLE",
    "HardwareControlError",
    "HardwareControlPlane",
    "Route",
    "RunHandle",
    "RunManager",
    "RunCapacityError",
    "RunRetentionPolicy",
    "RunWorkLimits",
    "ControlStoreError",
    "CONTROL_AUDITOR_ROLE",
    "DisabledAuthenticator",
    "InMemoryOneShotApprovalProvider",
    "Principal",
    "SqliteControlStore",
    "SqliteCapacityLimits",
    "StaticBearerAuthenticator",
    "descriptor",
    "make_server",
    "match",
    "serve",
]
