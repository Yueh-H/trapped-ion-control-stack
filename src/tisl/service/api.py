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
from typing import Any, cast

from ..contracts import (
    API_PREFIX,
    API_VERSION,
    PARAMETER_WORKSPACE_PATH,
    PARAMETER_WORKSPACE_REFERENCE_FIELD,
    PARAMETER_WORKSPACE_SCHEMA,
)
from ..contracts.plugin import PLUGIN_CATALOG_PATH, PLUGIN_CATALOG_SCHEMA
from .api_schemas import RouteLike, route_schema_refs, schema_catalog
from .security import CONTROL_AUDITOR_ROLE


#: Global cap for JSON request bodies.  The stdlib server is intentionally
#: small; deployment proxies may choose a lower cap, never a higher implicit one.
MAX_REQUEST_BODY_BYTES = 1_048_576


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
    #: Observable side-effect class.  Physical control never shares a policy
    #: with ordinary computation or synthetic execution.
    effect: str = ""
    #: Deployment role required by the route.  ``None`` means public within
    #: the bound interface, not that a physical adapter may be selected.
    required_role: str | None = None
    #: Whether the role is unconditional or only required when ``{run_id}``
    #: resolves to a physical run.  This keeps synthetic desktop workflows
    #: anonymous without leaving the shared terminate route fail-open.
    role_policy: str = "public"
    #: Retry contract advertised to clients.
    idempotency: str = ""
    #: Safety boundary enforced by the handler/core path.
    safety_class: str = ""

    def __post_init__(self) -> None:
        if self.method not in ("GET", "POST", "PUT", "PATCH"):
            raise ValueError(f"{self.path}: unsupported method {self.method}")
        if not self.path.startswith("/"):
            raise ValueError(f"route path must be absolute, got {self.path!r}")
        if not self.summary.strip():
            raise ValueError(f"{self.path}: a route without a summary is an undocumented route")
        if self.effect not in {
            "read", "compute", "configuration", "synthetic_execution",
            "run_control", "physical_control",
        }:
            raise ValueError(f"{self.path}: invalid or missing effect policy")
        if self.idempotency not in {
            "not_applicable", "content_addressed", "compare_and_set",
            "required", "latched", "best_effort", "none",
        }:
            raise ValueError(f"{self.path}: invalid or missing idempotency policy")
        if self.safety_class not in {
            "read_only", "no_device_io", "synthetic_only",
            "conditional_physical_control", "physical_control", "disabled",
        }:
            raise ValueError(f"{self.path}: invalid or missing safety class")
        if self.role_policy not in {
            "public", "required", "required_for_hardware_run",
        }:
            raise ValueError(f"{self.path}: invalid role policy {self.role_policy!r}")
        if (self.required_role is None) != (self.role_policy == "public"):
            raise ValueError(
                f"{self.path}: public routes cannot require a role and protected "
                "routes must name one"
            )
        if (
            self.role_policy == "required_for_hardware_run"
            and "{run_id}" not in self.path
        ):
            raise ValueError(
                f"{self.path}: hardware-run role policy requires a run_id path parameter"
            )
        if self.effect == "physical_control" and self.required_role != "physical_operator":
            raise ValueError(f"{self.path}: physical control requires physical_operator")
        if self.effect == "physical_control" and self.role_policy != "required":
            raise ValueError(f"{self.path}: physical control role must be unconditional")
        if self.effect == "run_control" and (
            self.required_role != "physical_operator"
            or self.role_policy != "required_for_hardware_run"
        ):
            raise ValueError(
                f"{self.path}: shared run control must protect hardware runs"
            )
        if self.method == "GET" and self.effect != "read":
            raise ValueError(f"{self.path}: GET routes must be read-only")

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
            "effect": self.effect,
            "required_role": self.required_role,
            "role_policy": self.role_policy,
            "idempotency": self.idempotency,
            "safety_class": self.safety_class,
            "contracts": route_schema_refs(self.method, self.path),
        }


def _read(
    path: str, handler: str, summary: str, *, media: str = "application/json",
    required_role: str | None = None, role_policy: str | None = None,
) -> Route:
    resolved_policy = role_policy or ("required" if required_role else "public")
    return Route(
        "GET", path, handler, summary, media=media,
        effect="read", required_role=required_role,
        role_policy=resolved_policy,
        idempotency="not_applicable", safety_class="read_only",
    )


def _compute(
    path: str, handler: str, summary: str, *, request_fields: tuple[str, ...] = (),
) -> Route:
    return Route(
        "POST", path, handler, summary, request_fields=request_fields,
        effect="compute", idempotency="content_addressed", safety_class="no_device_io",
    )


def _configure(
    method: str, path: str, handler: str, summary: str,
    *, request_fields: tuple[str, ...] = (),
) -> Route:
    return Route(
        method, path, handler, summary, request_fields=request_fields,
        effect="configuration", idempotency="compare_and_set", safety_class="no_device_io",
    )


def _synthetic(
    path: str, handler: str, summary: str, *, request_fields: tuple[str, ...] = (),
    idempotency: str = "none", safety_class: str = "synthetic_only",
) -> Route:
    return Route(
        "POST", path, handler, summary, request_fields=request_fields,
        effect="synthetic_execution", idempotency=idempotency, safety_class=safety_class,
    )


def _physical(
    path: str, handler: str, summary: str, *, request_fields: tuple[str, ...] = (),
    idempotency: str,
) -> Route:
    return Route(
        "POST", path, handler, summary, request_fields=request_fields,
        effect="physical_control", required_role="physical_operator",
        role_policy="required",
        idempotency=idempotency, safety_class="physical_control",
    )


def _run_control(path: str, handler: str, summary: str) -> Route:
    return Route(
        "POST", path, handler, summary,
        effect="run_control", required_role="physical_operator",
        role_policy="required_for_hardware_run",
        idempotency="best_effort", safety_class="conditional_physical_control",
    )


ROUTES: tuple[Route, ...] = (
    # --- 後設 ---------------------------------------------------------------
    _read(f"{API_PREFIX}", "api_descriptor",
          "This document: every route, generated from the same table the router uses."),
    _read(f"{API_PREFIX}/health", "health",
          "Process liveness plus stream-broker counters; not hardware readiness."),
    _read(f"{API_PREFIX}/observability", "observability",
          "Bounded structured metrics, alert policy, trace events, and capacity status."),
    _read(PARAMETER_WORKSPACE_PATH, "parameter_workspace",
          "Read the active versioned parameter and selection snapshot."),
    _configure("PUT", PARAMETER_WORKSPACE_PATH, "replace_parameter_workspace",
               "Atomically replace active namespaced values and selections using revision/hash CAS.",
               request_fields=("expected_revision", "expected_sha256", "values", "selection")),
    _configure("PATCH", PARAMETER_WORKSPACE_PATH, "patch_parameter_workspace",
               "Atomically merge namespaced values or selections using revision/hash CAS.",
               request_fields=("expected_revision", "expected_sha256", "values", "selection")),

    # --- 唯讀查詢：跑之前先看得到 --------------------------------------------
    _read(f"{API_PREFIX}/lanes", "lanes",
          "Execution lanes and the claim level each one can never exceed."),
    _read(PLUGIN_CATALOG_PATH, "plugins",
          "Versioned execution-plugin metadata, typed configuration, capabilities, and limits."),
    _read(f"{API_PREFIX}/profiles", "profiles",
          "Device profiles: built-in references plus anything in TISL_PROFILE_DIR."),
    _read(f"{API_PREFIX}/profiles/{{profile_id}}", "profile",
          "One device profile, including its content hash and what it does not prove."),
    _read(f"{API_PREFIX}/devices", "devices",
          "Allowlisted deterministic reference devices, aliases, and method schemas."),
    _read(f"{API_PREFIX}/devices/{{device_name}}", "device",
          "Resolve one device or alias and return its callable schema."),
    _synthetic(f"{API_PREFIX}/devices/{{device_name}}/calls/{{method}}", "call_device",
               "Call one simulated method through the allowlist; physical raw calls are forbidden.",
               request_fields=("args", "kwargs")),
    _read(f"{API_PREFIX}/automation/blocks", "automation_blocks",
          "Every allowlisted device method represented as one composable automation block."),
    _read(f"{API_PREFIX}/automation/profiles", "automation_profiles",
          "Bundled and external declarative device-automation profiles."),
    _read(f"{API_PREFIX}/automation/profiles/{{profile_id}}", "automation_profile",
          "One automation profile with typed parameters, ordered blocks, and content hash."),
    _compute(f"{API_PREFIX}/automation/plans/compile", "compile_automation_plan",
             "Resolve and preflight an automation profile without constructing a driver or doing I/O.",
             request_fields=("profile_id", "parameters")),
    _synthetic(f"{API_PREFIX}/automation/plans/execute", "execute_automation_plan",
               "Execute an allowlisted simulated automation plan; physical resources remain disabled.",
               request_fields=("profile_id", "parameters", "plan_sha256", "dry_run")),
    _compute(f"{API_PREFIX}/programs/compile", "compile_program",
             "Compile a circuit and return the pulse table plus scannable addresses; executes nothing.",
             request_fields=("qasm", "profile", "overrides")),
    _read(f"{API_PREFIX}/blocks", "blocks",
          "Every discovered sequence block and its sweepable parameter schema."),
    _compute(f"{API_PREFIX}/sequences/compile", "compile_sequence",
             "Compile an ordered block sequence into a pulse schedule; executes nothing.",
             request_fields=("sequence", "profile", "overrides")),
    _compute(f"{API_PREFIX}/optimizations", "optimize_program",
             "Compile, apply deterministic passes, and verify ideal-state fidelity.",
             request_fields=("qasm", "profile", "passes", "seed")),
    _read(f"{API_PREFIX}/control-optimizers", "control_optimizers",
          "Registered Rabi and entangling-gate parameter optimizers with input schemas."),
    _compute(f"{API_PREFIX}/control-optimizations", "optimize_control",
             "Run deterministic host-side control optimization; executes no hardware.",
             request_fields=("optimizer_id", "profile", "parameters")),
    _read(f"{API_PREFIX}/scans", "scans",
          "Saved scan configurations: built-in examples plus TISL_SCAN_DIR."),
    _read(f"{API_PREFIX}/scans/{{scan_id}}", "scan",
          "One saved scan configuration, shaped like a POST /runs body."),
    _read(f"{API_PREFIX}/autocalibration/recipes", "autocalibration_recipes",
          "Registered calibration recipes and their fit-quality/writeback contracts."),
    _read(f"{API_PREFIX}/autocalibration/graph", "autocalibration_graph",
          "Calibration dependencies and the current dependency-first recalibration plan."),
    _read(f"{API_PREFIX}/autocalibration/status", "autocalibration_status",
          "Derived freshness of every graph node instance under one view; query view=staged|baseline, "
          "qubit=int or pair=i,j, target=node_id, graph=id."),
    _read(f"{API_PREFIX}/autocalibration/values", "autocalibration_values",
          "Current or historical stored values for one key; query key=, view=, history=1, limit=."),
    _compute(f"{API_PREFIX}/autocalibration/plans", "plan_autocalibration",
             "Derive the maintain plan for a target (stale ancestor chain, gating checks, budget); "
             "nothing is submitted or staged.",
             request_fields=("target", "qubit", "pair", "view", "graph", "force", "budget_runs")),
    _compute(f"{API_PREFIX}/autocalibration/previews", "preview_autocalibration",
             "Derive a synthetic, non-persistable candidate from a completed server-side run; "
             "optional qubit / pair bind a per_qubit / per_pair recipe's key template.",
             request_fields=("recipe_id", "run_id", "qubit", "pair")),
    _synthetic(f"{API_PREFIX}/autocalibration/commits", "commit_autocalibration",
               "Disabled without a server-owned trusted-real evidence provider.",
               request_fields=("candidate_id",), safety_class="disabled"),

    # --- 執行 ----------------------------------------------------------------
    _read(f"{API_PREFIX}/runs", "list_runs",
          "Current and recovered durable runs. Query offset=int64>=0 and "
          "limit=1..10000; X-Has-More/X-Next-Offset describe the bare-list page. "
          "Legacy unpaged requests fail explicitly if history exceeds 1000 runs."),
    _synthetic(f"{API_PREFIX}/runs", "submit_run",
               "Submit a non-physical run; approval-gated adapters are rejected.",
               request_fields=("adapter", "axes", "shots", "seed", "analysis", "label",
                               "profile_id", "qubits", "extras")),
    _read(f"{API_PREFIX}/runs/{{run_id}}", "get_run",
          "One run: state, fit, and the full evidence bundle once it settles."),
    _read(f"{API_PREFIX}/runs/{{run_id}}/events", "run_events",
          "Durable lifecycle/control/point events. Query after_sequence=int64>=0 "
          "and limit=1..10000; X-Has-More/X-Next-Sequence describe the bare-list page. "
          "Legacy unpaged requests fail explicitly if history exceeds 1000 events."),
    _run_control(f"{API_PREFIX}/runs/{{run_id}}/terminate", "terminate_run",
                 "Request graceful stop at the next point boundary; physical runs require "
                 "a physical_operator and this is not an E-stop."),
    _read(f"{API_PREFIX}/runs/{{run_id}}/stream", "stream_run",
          "Server-sent events for one run.", media="text/event-stream"),
    _read(f"{API_PREFIX}/stream", "stream_follow",
          "Server-sent events, follow mode: whichever run is current.",
          media="text/event-stream"),

    # --- 維運觀測：只揭露固定、去識別的 control-store 摘要 -------------------
    _read(f"{API_PREFIX}/maintenance/control-store/status",
          "maintenance_control_store_status",
          "Authenticated read-only control-store integrity and audit summary.",
          required_role=CONTROL_AUDITOR_ROLE),

    # --- 實體控制邊界：預設無憑證即不可用 ------------------------------------
    _read(f"{API_PREFIX}/hardware/status", "hardware_status",
          "Persistent software-inhibit, audit integrity and active physical-run status.",
          required_role="physical_operator"),
    _physical(f"{API_PREFIX}/hardware/runs/prepare", "prepare_hardware_run",
              "Create a hash-bound plan from server-owned admission and fresh readback; no output.",
              request_fields=("adapter", "axes", "shots", "seed", "analysis", "label",
                              "profile_id", "qubits", "extras"),
              idempotency="content_addressed"),
    _physical(f"{API_PREFIX}/hardware/runs/start", "start_hardware_run",
              "Start an exact prepared plan with one-shot approval and an idempotency key.",
              request_fields=("plan_sha256", "approval_id", "idempotency_key"),
              idempotency="required"),
    _physical(f"{API_PREFIX}/hardware/software-inhibit", "software_inhibit",
              "Persistently latch and dispatch a software stop; not a physical interlock.",
              request_fields=("reason",), idempotency="latched"),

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
        "limits": {"request_body_bytes": MAX_REQUEST_BODY_BYTES},
        "routes": [route.to_dict() for route in ROUTES],
        "schema_catalog": schema_catalog(cast(tuple[RouteLike, ...], ROUTES)),
        "schemas": {
            "plugin_catalog": {
                "schema_version": PLUGIN_CATALOG_SCHEMA,
                "path": PLUGIN_CATALOG_PATH,
                "configuration": (
                    "config_schema.parameters is directly consumable by SchemaParameterForm; "
                    "plugin factories are never exposed"
                ),
            },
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
                "physical_lanes": (
                    "rejected here; use authenticated hardware prepare/start"
                ),
            },
            "hardware_control": {
                "prepare": (
                    "server-owned capability admission plus a time-bounded readiness snapshot"
                ),
                "start": (
                    "exact plan_sha256 + out-of-band one-shot approval_id + idempotency_key"
                ),
                "authorization": "physical_operator role; disabled by default",
                "software_inhibit": (
                    "persistent and latched, but not a certified physical interlock or E-stop"
                ),
                "reset": "out of band only after independently verified safe state",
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
            "Route effect, role, idempotency and safety metadata come from the same table "
            "as routing and documentation.",
            "The hardware API is a default-deny software boundary. It cannot certify "
            "electrical output, a physical interlock, readback accuracy, or ion behavior.",
        ],
    }


__all__ = [
    "API_PREFIX",
    "API_ROUTE_COUNT",
    "MAX_REQUEST_BODY_BYTES",
    "PARAMETER_WORKSPACE_PATH",
    "ROUTE_COUNT",
    "ROUTES",
    "Route",
    "allowed_methods",
    "descriptor",
    "match",
]
