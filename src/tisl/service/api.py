"""API 契約 —— **一張表，三個用途。**

同一份 :data:`ROUTES` 同時是：

1. **路由器**：dispatch 直接查這張表（見 :mod:`tisl.service.app`）
2. **文件**：``GET /api/v1`` 由這張表生成
3. **數字**：``ROUTE_COUNT = len(ROUTES)``

第 3 點是這次重構的動機之一。在這之前 ``ROUTE_COUNT`` 是一個手寫的 ``9``，
由一個斷言 ``== 9`` 的測試「保護」——那個測試只證明兩個手寫的 9 相等，
不證明伺服器真的有 9 個路由。這個 repo 的規則是「任何規模數字必須量出來」
（見 capabilities.yaml 的 ``counting_rules``），而 API 路由數是它自己
README 上的一個數字。這裡把它變成量出來的。

## 版本化

所有 API 路由都在 ``/api/v1`` 底下。前端因此可以被獨立部署、
獨立於伺服器升級——而「前後端分離」如果沒有一個**穩定且有版本的介面**，
就只是把檔案放在不同資料夾而已。

PyQt desktop client 是獨立 package，只依賴這份 API 契約；service 不 import GUI。
因此 headless backend 不需要 Qt 或 display server，兩者可以獨立部署與升級。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..contracts import (
    API_PREFIX,
    API_VERSION,
    PARAMETER_WORKSPACE_PATH,
    PARAMETER_WORKSPACE_REFERENCE_FIELD,
    PARAMETER_WORKSPACE_SCHEMA,
)



@dataclass(frozen=True, slots=True)
class Route:
    """一條路由。``path`` 用 ``{name}`` 標示參數。"""

    method: str
    path: str
    handler: str
    summary: str
    #: 回應的媒體型別。SSE 不是 JSON，client 要知道。
    media: str = "application/json"
    #: 請求主體的欄位（僅供文件；驗證在 core，不在這裡）。
    request_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.method not in ("GET", "POST", "PUT", "PATCH"):
            raise ValueError(f"{self.path}: unsupported method {self.method}")
        if not self.path.startswith("/"):
            raise ValueError(f"route path must be absolute, got {self.path!r}")
        if not self.summary.strip():
            raise ValueError(f"{self.path}: a route without a summary is an undocumented route")

    @property
    def is_api(self) -> bool:
        return self.path.startswith(API_PREFIX)

    @property
    def params(self) -> tuple[str, ...]:
        return tuple(re.findall(r"\{(\w+)\}", self.path))

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method, "path": self.path, "summary": self.summary,
            "media": self.media, "params": list(self.params),
            "request_fields": list(self.request_fields),
        }


ROUTES: tuple[Route, ...] = (
    # --- 後設 ---------------------------------------------------------------
    Route("GET", f"{API_PREFIX}", "api_descriptor",
          "This document: every route, generated from the same table the router uses."),
    Route("GET", f"{API_PREFIX}/health", "health",
          "Liveness plus stream-broker counters."),
    Route("GET", PARAMETER_WORKSPACE_PATH, "parameter_workspace",
          "Read the active versioned parameter and selection snapshot."),
    Route("PUT", PARAMETER_WORKSPACE_PATH, "replace_parameter_workspace",
          "Atomically replace active namespaced values and selections using revision/hash CAS.",
          request_fields=("expected_revision", "expected_sha256", "values", "selection")),
    Route("PATCH", PARAMETER_WORKSPACE_PATH, "patch_parameter_workspace",
          "Atomically merge namespaced values or selections using revision/hash CAS.",
          request_fields=("expected_revision", "expected_sha256", "values", "selection")),

    # --- 唯讀查詢：跑之前先看得到 --------------------------------------------
    Route("GET", f"{API_PREFIX}/lanes", "lanes",
          "Execution lanes and the claim level each one can never exceed."),
    Route("GET", f"{API_PREFIX}/profiles", "profiles",
          "Device profiles: built-in references plus anything in TISL_PROFILE_DIR."),
    Route("GET", f"{API_PREFIX}/profiles/{{profile_id}}", "profile",
          "One device profile, including its content hash and what it does not prove."),
    Route("GET", f"{API_PREFIX}/devices", "devices",
          "Allowlisted deterministic reference devices, aliases, and method schemas."),
    Route("GET", f"{API_PREFIX}/devices/{{device_name}}", "device",
          "Resolve one device or alias and return its callable schema."),
    Route("POST", f"{API_PREFIX}/devices/{{device_name}}/calls/{{method}}", "call_device",
          "Call one method through the registry allowlist; arbitrary attributes are inaccessible.",
          request_fields=("args", "kwargs")),
    Route("GET", f"{API_PREFIX}/automation/blocks", "automation_blocks",
          "Every allowlisted device method represented as one composable automation block."),
    Route("GET", f"{API_PREFIX}/automation/profiles", "automation_profiles",
          "Bundled and external declarative device-automation profiles."),
    Route("GET", f"{API_PREFIX}/automation/profiles/{{profile_id}}", "automation_profile",
          "One automation profile with typed parameters, ordered blocks, and content hash."),
    Route("POST", f"{API_PREFIX}/automation/plans/compile", "compile_automation_plan",
          "Resolve and preflight an automation profile without constructing a driver or doing I/O.",
          request_fields=("profile_id", "parameters")),
    Route("POST", f"{API_PREFIX}/automation/plans/execute", "execute_automation_plan",
          "Compile server-side, lock every device resource, execute, and compensate failures.",
          request_fields=("profile_id", "parameters", "plan_sha256", "dry_run")),
    Route("POST", f"{API_PREFIX}/programs/compile", "compile_program",
          "Compile a circuit against a profile and return the pulse table plus every "
          "scannable address. Executes nothing.",
          request_fields=("qasm", "profile", "overrides")),
    Route("GET", f"{API_PREFIX}/blocks", "blocks",
          "Every discovered sequence block and its sweepable parameter schema."),
    Route("POST", f"{API_PREFIX}/sequences/compile", "compile_sequence",
          "Compile an ordered block sequence into one pulse schedule and address space. "
          "Executes nothing.",
          request_fields=("sequence", "profile", "overrides")),
    Route("POST", f"{API_PREFIX}/optimizations", "optimize_program",
          "Compile, apply allowlisted deterministic passes, and verify ideal-state fidelity.",
          request_fields=("qasm", "profile", "passes", "seed")),
    Route("GET", f"{API_PREFIX}/control-optimizers", "control_optimizers",
          "Registered Rabi and entangling-gate parameter optimizers with input schemas."),
    Route("POST", f"{API_PREFIX}/control-optimizations", "optimize_control",
          "Run a deterministic host-side control-parameter optimization; executes no hardware.",
          request_fields=("optimizer_id", "profile", "parameters")),
    Route("GET", f"{API_PREFIX}/scans", "scans",
          "Saved scan configurations: built-in examples plus anything in TISL_SCAN_DIR. "
          "Read-only — this service has no authentication, so it has no write endpoints."),
    Route("GET", f"{API_PREFIX}/scans/{{scan_id}}", "scan",
          "One saved scan configuration, shaped like a POST /runs body."),
    Route("GET", f"{API_PREFIX}/autocalibration/recipes", "autocalibration_recipes",
          "Registered calibration recipes and their fit-quality/writeback contracts."),
    Route("GET", f"{API_PREFIX}/autocalibration/graph", "autocalibration_graph",
          "Calibration dependencies and the current dependency-first recalibration plan."),
    Route("POST", f"{API_PREFIX}/autocalibration/previews", "preview_autocalibration",
          "Derive a synthetic, non-persistable candidate from a completed server-side run.",
          request_fields=("recipe_id", "run_id")),
    Route("POST", f"{API_PREFIX}/autocalibration/commits", "commit_autocalibration",
          "Fail closed unless a server-side trusted-real evidence provider authorizes writeback.",
          request_fields=("candidate_id",)),

    # --- 執行 ----------------------------------------------------------------
    Route("GET", f"{API_PREFIX}/runs", "list_runs", "Every run this process knows about."),
    Route("POST", f"{API_PREFIX}/runs", "submit_run",
          "Submit a run. Returns 202 and a run id; poll or subscribe for progress.",
          request_fields=("adapter", "axes", "shots", "seed", "analysis", "label",
                          "profile_id", "qubits", "extras")),
    Route("GET", f"{API_PREFIX}/runs/{{run_id}}", "get_run",
          "One run: state, fit, and the full evidence bundle once it settles."),
    Route("POST", f"{API_PREFIX}/runs/{{run_id}}/terminate", "terminate_run",
          "Ask a run to stop at the next point boundary, keeping partial evidence."),
    Route("GET", f"{API_PREFIX}/runs/{{run_id}}/stream", "stream_run",
          "Server-sent events for one run.", media="text/event-stream"),
    Route("GET", f"{API_PREFIX}/stream", "stream_follow",
          "Server-sent events, follow mode: whichever run is current.",
          media="text/event-stream"),

)

#: 路由數。**量出來的**，不是宣告的。
ROUTE_COUNT = len(ROUTES)
API_ROUTE_COUNT = sum(1 for route in ROUTES if route.is_api)


def _pattern(path: str) -> re.Pattern[str]:
    # 參數不吃斜線：否則 /runs/{run_id} 會把 /runs/abc/stream 整段吞掉，
    # 而症狀是「串流端點回了一個 404 JSON」——很難查。
    escaped = re.escape(path).replace(r"\{", "{").replace(r"\}", "}")
    return re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", escaped) + "$")


_COMPILED: tuple[tuple[Route, re.Pattern[str]], ...] = tuple(
    (route, _pattern(route.path)) for route in ROUTES
)


def match(method: str, path: str) -> tuple[Route, dict[str, str]] | None:
    """找出處理這個請求的路由，以及它的路徑參數。

    先比對字面路由再比對帶參數的：``/api/v1/runs`` 與
    ``/api/v1/runs/{run_id}`` 兩者都能匹配前者的路徑，順序決定對錯。
    表的宣告順序就是優先序，所以那個順序是契約的一部分。
    """
    for route, pattern in _COMPILED:
        if route.method != method:
            continue
        found = pattern.match(path)
        if found:
            return route, found.groupdict()
    return None


def allowed_methods(path: str) -> tuple[str, ...]:
    """這個路徑支援哪些方法。用來把「方法錯了」與「路徑不存在」分開回報。"""
    return tuple(sorted({
        route.method for route, pattern in _COMPILED if pattern.match(path)
    }))


def descriptor() -> dict[str, Any]:
    """``GET /api/v1`` 的內容。與路由器讀同一張表，所以不可能漂移。"""
    from ..compiler.blocks import catalog
    from ..analysis import names as analysis_names
    from ..simulation import experiment_catalog
    from ..automation.profile_store import available as automation_profiles
    from ..calibration.autocal import recipe_catalog
    from ..optimization import (
        CONTROL_OPTIMIZATION_SCHEMA,
        DEFAULT_PASSES,
        DEFAULT_SEED,
        SCHEMA_VERSION,
        control_optimizer_catalog,
    )

    return {
        "api_version": API_VERSION,
        "prefix": API_PREFIX,
        "route_count": ROUTE_COUNT,
        "api_route_count": API_ROUTE_COUNT,
        "routes": [route.to_dict() for route in ROUTES],
        "schemas": {
            "device_call": {
                "args": "optional JSON array of positional arguments",
                "kwargs": "optional JSON object of named arguments",
            },
            "parameter_workspace": {
                "schema_version": PARAMETER_WORKSPACE_SCHEMA,
                "path": PARAMETER_WORKSPACE_PATH,
                "reference_field": PARAMETER_WORKSPACE_REFERENCE_FIELD,
                "keys": "namespaced active value/selection identifiers; domain schemas stay in registries",
                "writes": "PUT replaces; PATCH merges; both require expected_revision and expected_sha256",
                "execution_binding": (
                    "once initialized, managed execution fields require this reference "
                    "and must equal the active snapshot"
                ),
            },
            "run_request": {
                "registered_analyses": analysis_names(),
                "synthetic_models": experiment_catalog(),
                "experiment_profile": "id from GET /api/v1/scans",
                "extras": "optional lane-owned typed JSON object",
            },
            "optimization_request": {
                "qasm": "required OpenQASM string",
                "profile": "required profile id or inline profile object",
                "passes": [candidate.pass_id for candidate in DEFAULT_PASSES],
                "seed_default": DEFAULT_SEED,
                "result_schema_version": SCHEMA_VERSION,
            },
            "control_optimization_request": {
                "optimizer_id": "required id from GET /api/v1/control-optimizers",
                "profile": "required profile id or inline profile object",
                "parameters": "optional optimizer-specific JSON object",
                "registered_optimizers": [
                    item["optimizer_id"] for item in control_optimizer_catalog()
                ],
                "result_schema_version": CONTROL_OPTIMIZATION_SCHEMA,
            },
            "sequence_request": {
                "sequence": "required object with ordered blocks, qasm, and qubits",
                "profile": "required profile id or inline profile object",
                "overrides": "optional map of schedule addresses to numeric values",
                "registered_blocks": [item["block_id"] for item in catalog()],
            },
            "automation_request": {
                "profile_id": "required id from GET /api/v1/automation/profiles",
                "parameters": "optional typed parameter overrides",
                "plan_sha256": "required for execute; must equal the current server-side compile",
                "dry_run": "optional bool; validates and traces without device calls",
                "registered_profiles": sorted(automation_profiles()),
            },
            "autocalibration_preview": {
                "recipe_id": "required id from GET /api/v1/autocalibration/recipes",
                "run_id": "required completed server-side run id",
                "registered_recipes": [item.recipe_id for item in recipe_catalog()],
                "writeback": "disabled without a server-side trusted-real evidence provider",
            },
        },
        "notes": [
            "Every route here is hand-written. No framework-generated documentation "
            "routes are counted — inflating an API surface with them is a common and "
            "conveniently flattering mistake.",
            "The optional PyQt6 desktop is a separate API client. The headless service "
            "does not import Qt or mount frontend assets.",
        ],
    }
