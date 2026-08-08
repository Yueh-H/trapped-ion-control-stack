"""HTTP + SSE 邊界。**stdlib only，表格驅動。**

不用 web 框架不是潔癖：這讓「clone 之後三個指令內跑出第一個 demo」
成為可驗證的事實，也讓測試不會因為缺套件而被靜默跳過。

路由**不在這個檔案裡宣告**——它們在 :mod:`tisl.service.api` 的一張表上，
而那張表同時餵給路由器、``GET /api/v1`` 的文件、與路由計數。
一個 if/elif 鏈沒辦法同時做這三件事，這是這次重構的動機。

**這一層沒有業務規則**（架構規則 A3）。編譯在 :mod:`tisl.compiler.describe`、
profile 在 :mod:`tisl.compiler.profile_store`、執行在 core。
理由很實際：一旦服務層開始做判斷，HTTP 觸發的執行與 CLI 觸發的執行
就會有兩套行為，而兩者的差異只有在出事時才會被發現。
"""

from __future__ import annotations

import ipaddress
import json
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from .. import __version__, registry
from ..contracts import (
    PARAMETER_WORKSPACE_REFERENCE_FIELD,
    DeviceTransport,
    RunConfig,
    RunId,
    ScanAxis,
)
from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue
from .api import (
    API_PREFIX,
    MAX_REQUEST_BODY_BYTES,
    ROUTE_COUNT,
    allowed_methods,
    descriptor,
    match,
)
from .devices import REFERENCE_NOTICE, make_reference_registry
from .persistence import ControlStoreConflict
from .runs import RunManager
from .security import AuthorizationError

if TYPE_CHECKING:
    from ..core import DeviceRegistry, ParameterWorkspaceStore
    from .hardware import HardwareControlPlane

#: SSE 連線的上限。沒有上限的串流是一個無界成長的資源。
SSE_MAX_SECONDS = 300.0


class _ThreadingHTTPServerV6(ThreadingHTTPServer):
    """IPv6 counterpart used only for an explicit IPv6 loopback literal."""

    address_family = socket.AF_INET6


def _is_numeric_loopback_address(host: str) -> bool:
    """Whether *host* is a numeric address inside the local trust boundary."""

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or (
        isinstance(address, ipaddress.IPv6Address)
        and address.ipv4_mapped is not None
        and address.ipv4_mapped.is_loopback
    )


def _is_loopback_server_address(server_address: object) -> bool:
    """Verify the address the socket actually bound, not just its input."""

    if not isinstance(server_address, tuple) or not server_address:
        return False
    host = server_address[0]
    return isinstance(host, str) and _is_numeric_loopback_address(host)


def _reject_json_constant(value: str) -> None:
    del value
    raise ValueError("non-finite JSON number is not allowed")


def _config_from_payload(payload: dict[str, Any]) -> RunConfig:
    axes = tuple(
        ScanAxis(
            block=a["block"], param=a["param"],
            start=a["start"], stop=a["stop"], points=a["points"],
        )
        for a in payload.get("axes", [])
    )
    return RunConfig(
        profile_id=payload.get("profile_id", "adhoc"),
        adapter=payload.get("adapter", "sim"),
        axes=axes,
        shots=payload.get("shots", 100),
        qubits=tuple(payload.get("qubits", [0])),
        seed=payload.get("seed"),
        analysis=payload.get("analysis", "rabi"),
        label=payload.get("label", "run"),
        extras=payload.get("extras", {}),
    )


class Handler(BaseHTTPRequestHandler):
    server_version = f"tisl/{__version__}"
    manager: RunManager
    devices: DeviceRegistry
    parameter_workspace: ParameterWorkspaceStore
    hardware_control: HardwareControlPlane | None = None
    request_principal: Any = None
    now_fn = staticmethod(lambda: time.strftime("%Y%m%d-%H%M%S"))

    def log_message(self, fmt: str, *args: Any) -> None:  # 靜音；測試不需要 stderr 噪音
        pass

    # ------------------------------------------------------------------ dispatch

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET", None)

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch_json("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch_json("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch_json("PATCH")

    def _dispatch_json(self, method: str) -> None:
        if self.headers.get("Transfer-Encoding") is not None:
            self.close_connection = True
            self._json(400, {"error": "transfer-encoded request bodies are not supported"})
            return
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length or 0)
        except (TypeError, ValueError):
            self.close_connection = True
            self._json(400, {"error": "Content-Length must be a non-negative integer"})
            return
        if length < 0:
            self.close_connection = True
            self._json(400, {"error": "Content-Length must be a non-negative integer"})
            return
        if length > MAX_REQUEST_BODY_BYTES:
            # Do not read an attacker-controlled oversized body into memory.  The
            # connection must close because unread bytes cannot become a next request.
            self.close_connection = True
            self._json(413, {
                "error": "request body exceeds the service limit",
                "max_bytes": MAX_REQUEST_BODY_BYTES,
            })
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(
                raw or b"{}",
                parse_constant=_reject_json_constant,
            )
        except (json.JSONDecodeError, ValueError) as exc:
            self._json(400, {"error": f"invalid json: {exc}"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "request body must be a JSON object"})
            return
        self._dispatch(method, payload)

    def _dispatch(self, method: str, payload: dict[str, Any] | None) -> None:
        path = urlparse(self.path).path
        if len(path) > 1:
            path = path.rstrip("/") or "/"

        found = match(method, path)
        if found is None:
            # 「方法不對」與「路徑不存在」是兩件事。混成一個 404 會讓
            # 前端的錯誤處理猜不到該修什麼。
            others = allowed_methods(path)
            if others:
                self.send_response(405)
                self.send_header("Allow", ", ".join(others))
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._json(404, {"error": "no such route", "path": path,
                                 "hint": f"GET {API_PREFIX} lists every route"})
            return

        route, params = found
        try:
            self.request_principal = None
            if route.role_policy == "required":
                assert route.required_role is not None
                self.request_principal = self._authenticate_role(route.required_role)
            elif route.role_policy == "required_for_hardware_run":
                handle = self.manager.get(params["run_id"])
                if handle is not None and handle.hardware:
                    assert route.required_role is not None
                    self.request_principal = self._authenticate_role(route.required_role)
            getattr(self, f"_h_{route.handler}")(params, payload or {})
        except _ClientError as exc:
            self._json(exc.status, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001 —— 未預期例外也必須是 JSON，不是 HTML traceback
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def _authenticate_role(self, required_role: str):
        if self.hardware_control is None:
            raise _ClientError(
                "authenticated control services are disabled on this server", 503,
            )
        try:
            return self.hardware_control.authenticate_role(
                self.headers.get("Authorization"), required_role,
            )
        except AuthorizationError as exc:
            status = 401 if "authentication is required" in str(exc) else 403
            raise _ClientError(str(exc), status) from exc

    # ------------------------------------------------------------------ handlers

    def _h_api_descriptor(self, _params, _payload) -> None:
        self._json(200, descriptor())

    def _h_health(self, _params, _payload) -> None:
        self._json(200, {"status": "ok", "routes": ROUTE_COUNT, **self.manager.broker.stats()})

    def _h_parameter_workspace(self, _params, _payload) -> None:
        self._json(200, self.parameter_workspace.snapshot().to_dict())

    def _validate_parameter_workspace_reference(self, payload: dict[str, Any]):
        """Require and resolve the one active snapshot once it contains managed inputs."""

        reference = payload.get(PARAMETER_WORKSPACE_REFERENCE_FIELD)
        active_workspace = self.parameter_workspace.snapshot()
        if reference is None:
            if active_workspace.values or active_workspace.selection:
                raise _ClientError(
                    "parameter workspace reference is required: reload the active "
                    "revision before submitting managed inputs",
                    409,
                )
            return active_workspace
        if not isinstance(reference, dict):
            raise _ClientError(
                f"field {PARAMETER_WORKSPACE_REFERENCE_FIELD!r} must be an object"
            )
        active = active_workspace.reference()
        if reference != active:
            raise _ClientError(
                "parameter workspace is stale: reload the active revision before submitting; "
                f"active revision={active['revision']}, sha256={active['sha256']}",
                409,
            )
        return active_workspace

    @staticmethod
    def _same_json(left: Any, right: Any) -> bool:
        return json.dumps(
            left, ensure_ascii=False, allow_nan=False,
            sort_keys=True, separators=(",", ":"),
        ) == json.dumps(
            right, ensure_ascii=False, allow_nan=False,
            sort_keys=True, separators=(",", ":"),
        )

    @staticmethod
    def _bind_workspace_value(
        workspace,
        payload: dict[str, Any],
        *,
        workspace_key: str,
        payload_field: str,
        normalize=lambda value: value,
    ) -> None:
        if workspace_key not in workspace.values:
            return
        actual = normalize(payload.get(payload_field))
        expected = normalize(workspace.values[workspace_key])
        if (
            payload_field not in payload
            or not Handler._same_json(actual, expected)
        ):
            raise _ClientError(
                f"field {payload_field!r} does not match active Parameter Workspace "
                f"value {workspace_key!r}",
                409,
            )

    @staticmethod
    def _bind_workspace_selection(
        workspace,
        payload: dict[str, Any],
        *,
        workspace_key: str,
        payload_field: str,
    ) -> None:
        if workspace_key not in workspace.selection:
            return
        if (
            payload_field not in payload
            or not Handler._same_json(
                payload.get(payload_field), workspace.selection[workspace_key]
            )
        ):
            raise _ClientError(
                f"field {payload_field!r} does not match active Parameter Workspace "
                f"selection {workspace_key!r}",
                409,
            )

    @staticmethod
    def _bind_workspace_run_extras(workspace, payload: dict[str, Any]) -> None:
        extras = payload.get("extras")
        if not isinstance(extras, dict):
            extras = {}
        expected = workspace.values.get(WorkspaceValue.EXPERIMENT_EXTRAS)
        if isinstance(expected, dict) and any(
            key not in extras or not Handler._same_json(extras[key], value)
            for key, value in expected.items()
        ):
            raise _ClientError(
                "field 'extras' does not contain the active Parameter Workspace "
                f"value {WorkspaceValue.EXPERIMENT_EXTRAS!r}",
                409,
            )
        readout = workspace.values.get(WorkspaceValue.SCAN_READOUT_SOURCE)
        if (
            WorkspaceValue.SCAN_READOUT_SOURCE in workspace.values
            and (
                "readout_source" not in extras
                or not Handler._same_json(extras["readout_source"], readout)
            )
        ):
            raise _ClientError(
                "field 'extras.readout_source' does not match active Parameter Workspace "
                f"value {WorkspaceValue.SCAN_READOUT_SOURCE!r}",
                409,
            )
        if "program" not in str(payload.get("adapter", "")):
            return

        def sequence_without_qasm(value: Any) -> Any:
            if not isinstance(value, dict):
                return value
            return {key: item for key, item in value.items() if key != "qasm"}

        for workspace_key, extra_field, normalize in (
            (WorkspaceValue.DEVICE_PROFILE, "profile", lambda value: value),
            (WorkspaceValue.SEQUENCE_DOCUMENT, "sequence", sequence_without_qasm),
        ):
            if workspace_key not in workspace.values:
                continue
            if (
                extra_field not in extras
                or not Handler._same_json(
                    normalize(extras[extra_field]),
                    normalize(workspace.values[workspace_key]),
                )
            ):
                raise _ClientError(
                    f"field 'extras.{extra_field}' does not match active Parameter "
                    f"Workspace value {workspace_key!r}",
                    409,
                )

    def _bind_run_workspace(self, payload: dict[str, Any]) -> None:
        """Bind both synthetic and physical preparation to the same active inputs."""

        workspace = self._validate_parameter_workspace_reference(payload)
        for workspace_key, payload_field in (
            (WorkspaceValue.SCAN_ADAPTER, "adapter"),
            (WorkspaceValue.SCAN_ANALYSIS, "analysis"),
            (WorkspaceValue.SCAN_SHOTS, "shots"),
            (WorkspaceValue.SCAN_SEED, "seed"),
            (WorkspaceValue.SCAN_AXES, "axes"),
            (WorkspaceValue.SCAN_QUBITS, "qubits"),
        ):
            self._bind_workspace_value(
                workspace,
                payload,
                workspace_key=workspace_key,
                payload_field=payload_field,
            )
        self._bind_workspace_selection(
            workspace,
            payload,
            workspace_key=WorkspaceSelection.EXPERIMENT_PROFILE,
            payload_field="profile_id",
        )
        self._bind_workspace_run_extras(workspace, payload)

    def _update_parameter_workspace(self, payload, *, partial: bool) -> None:
        from ..contracts import ParameterWorkspaceContractError, ParameterWorkspaceUpdate
        from ..core import ParameterWorkspaceConflict

        try:
            update = ParameterWorkspaceUpdate.from_dict(payload, partial=partial)
            workspace = self.parameter_workspace.apply(update)
        except ParameterWorkspaceContractError as exc:
            raise _ClientError(str(exc)) from exc
        except ParameterWorkspaceConflict as exc:
            raise _ClientError(str(exc), 409) from exc
        self._json(200, workspace.to_dict())

    def _h_replace_parameter_workspace(self, _params, payload) -> None:
        self._update_parameter_workspace(payload, partial=False)

    def _h_patch_parameter_workspace(self, _params, payload) -> None:
        self._update_parameter_workspace(payload, partial=True)

    def _h_lanes(self, _params, _payload) -> None:
        self._json(200, [
            {"backend_id": bid, "max_claim_level": d.capability.max_claim_level.value,
             "synthetic": d.capability.synthetic,
             "requires_human_approval": d.capability.requires_human_approval,
             "submission_path": (
                 f"{API_PREFIX}/runs" if d.capability.synthetic
                 and not d.capability.requires_human_approval
                 else f"{API_PREFIX}/hardware/runs/prepare"
             ),
             "summary": d.summary,
             "extra_limits": list(d.capability.extra_limits)}
            for bid, d in sorted(registry.all_descriptors().items())
        ])

    def _h_profiles(self, _params, _payload) -> None:
        from ..compiler import profile_store

        self._json(200, [
            profile_store.describe(profile)
            for _, profile in sorted(profile_store.available().items())
        ])

    def _h_profile(self, params, _payload) -> None:
        from ..compiler import profile_store

        try:
            profile = profile_store.load(params["profile_id"])
        except profile_store.ProfileStoreError as exc:
            raise _ClientError(str(exc), 404) from exc
        self._json(200, {**profile_store.describe(profile), "profile": profile.to_dict()})

    def _h_devices(self, _params, _payload) -> None:
        self._json(200, {**REFERENCE_NOTICE, **self.devices.describe_all()})

    def _h_device(self, params, _payload) -> None:
        from ..core import DeviceRegistryError

        try:
            resolved = self.devices.describe(params["device_name"])
        except DeviceRegistryError as exc:
            raise _ClientError(str(exc), 404) from exc
        self._json(200, {**REFERENCE_NOTICE, **resolved})

    def _h_call_device(self, params, payload) -> None:
        from ..core import DeviceRegistryError

        if not isinstance(payload, dict):
            raise _ClientError("request body must be a JSON object")
        args = payload.get("args", [])
        kwargs = payload.get("kwargs", {})
        if not isinstance(args, list):
            raise _ClientError("field 'args' must be a JSON array")
        if not isinstance(kwargs, dict):
            raise _ClientError("field 'kwargs' must be a JSON object")
        try:
            # Resolve first so unknown devices are distinct from rejected calls.
            self.devices.describe(params["device_name"])
        except DeviceRegistryError as exc:
            raise _ClientError(str(exc), 404) from exc
        if self.devices.transport(params["device_name"]) is not DeviceTransport.SIMULATED:
            raise _ClientError(
                "raw physical-device calls are disabled; use an authenticated, "
                "interlocked automation executor",
                403,
            )
        try:
            result = self.devices.call(
                params["device_name"], params["method"], *args, **kwargs
            )
        except DeviceRegistryError as exc:
            raise _ClientError(str(exc)) from exc
        self._json(200, {**REFERENCE_NOTICE, **result.to_dict()})

    def _h_automation_blocks(self, _params, _payload) -> None:
        from ..automation import block_catalog

        self._json(200, block_catalog(self.devices))

    def _h_automation_profiles(self, _params, _payload) -> None:
        from ..automation.profile_store import available

        self._json(200, [
            profile.to_dict() for _, profile in sorted(available().items())
        ])

    def _h_automation_profile(self, params, _payload) -> None:
        from ..automation.profile_store import ProfileStoreError, load

        try:
            profile = load(params["profile_id"])
        except ProfileStoreError as exc:
            raise _ClientError(str(exc), 404) from exc
        self._json(200, profile.to_dict())

    def _automation_plan(self, payload):
        from ..automation import AutomationEngine, AutomationError
        from ..automation.profile_store import ProfileStoreError, load

        if not isinstance(payload, dict):
            raise _ClientError("request body must be a JSON object")
        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_selection(
            workspace,
            payload,
            workspace_key=WorkspaceSelection.AUTOMATION_PROFILE,
            payload_field="profile_id",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.AUTOMATION_PARAMETERS,
            payload_field="parameters",
        )
        profile_id = payload.get("profile_id")
        parameters = payload.get("parameters", {})
        if not isinstance(profile_id, str) or not profile_id:
            raise _ClientError("field 'profile_id' is required")
        if not isinstance(parameters, dict):
            raise _ClientError("field 'parameters' must be a JSON object")
        try:
            profile = load(profile_id)
            return profile, AutomationEngine(self.devices).compile(profile, parameters)
        except ProfileStoreError as exc:
            raise _ClientError(str(exc), 404) from exc
        except AutomationError as exc:
            raise _ClientError(str(exc)) from exc

    def _h_compile_automation_plan(self, _params, payload) -> None:
        profile, plan = self._automation_plan(payload)
        self._json(200, {
            "profile": profile.to_dict(),
            "plan": plan.to_dict(),
            "executed": False,
        })

    def _h_execute_automation_plan(self, _params, payload) -> None:
        from ..automation import AutomationEngine, AutomationError

        dry_run = payload.get("dry_run", False)
        if type(dry_run) is not bool:
            raise _ClientError("field 'dry_run' must be bool")
        expected_hash = payload.get("plan_sha256")
        if not isinstance(expected_hash, str) or len(expected_hash) != 64:
            raise _ClientError(
                "field 'plan_sha256' is required; compile the exact profile and parameters first"
            )
        _profile, plan = self._automation_plan(payload)
        if plan.sha256() != expected_hash:
            raise _ClientError(
                "automation plan is stale: the profile or parameters changed after preflight; "
                "compile again before execution",
                409,
            )
        try:
            result = AutomationEngine(self.devices).execute(plan, dry_run=dry_run)
        except AutomationError as exc:
            raise _ClientError(str(exc)) from exc
        self._json(200, result.to_dict())

    def _h_compile_program(self, _params, payload) -> None:
        from ..compiler import profile_store
        from ..compiler.describe import describe_program

        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.DEVICE_PROFILE,
            payload_field="profile",
        )
        qasm = payload.get("qasm")
        if not isinstance(qasm, str) or not qasm.strip():
            raise _ClientError("field 'qasm' is required")
        spec = payload.get("profile", "magic")
        try:
            profile = (profile_store.load(spec) if isinstance(spec, str)
                       else profile_store.DeviceProfile.from_dict(spec))
            self._json(200, describe_program(qasm, profile,
                                             overrides=payload.get("overrides") or {}))
        except Exception as exc:  # noqa: BLE001 —— 編譯錯誤是使用者的輸入問題
            raise _ClientError(str(exc)) from exc

    def _h_blocks(self, _params, _payload) -> None:
        from ..compiler.blocks import catalog

        self._json(200, catalog())

    def _h_compile_sequence(self, _params, payload) -> None:
        from ..compiler import profile_store
        from ..compiler.sequence import describe_sequence
        from ..contracts import SequenceConfig

        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.DEVICE_PROFILE,
            payload_field="profile",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.SEQUENCE_DOCUMENT,
            payload_field="sequence",
            normalize=lambda value: (
                {key: item for key, item in value.items() if key != "qasm"}
                if isinstance(value, dict)
                else value
            ),
        )
        sequence = payload.get("sequence")
        if not isinstance(sequence, dict):
            raise _ClientError("field 'sequence' is required and must be a JSON object")
        spec = payload.get("profile", "magic-reference")
        try:
            profile = (profile_store.load(spec) if isinstance(spec, str)
                       else profile_store.DeviceProfile.from_dict(spec))
            config = SequenceConfig.from_dict(sequence)
            self._json(200, describe_sequence(
                config, profile, overrides=payload.get("overrides") or {}
            ))
        except Exception as exc:  # noqa: BLE001 - sequence errors are client input
            raise _ClientError(str(exc)) from exc

    def _h_optimize_program(self, _params, payload) -> None:
        from ..compiler import profile_store
        from ..optimization import (
            DEFAULT_PASSES,
            DEFAULT_SEED,
            OptimizationError,
            compile_optimize_simulate,
        )

        if not isinstance(payload, dict):
            raise _ClientError("request body must be a JSON object")
        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.DEVICE_PROFILE,
            payload_field="profile",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.PROGRAM_PASSES,
            payload_field="passes",
        )
        qasm = payload.get("qasm")
        if not isinstance(qasm, str) or not qasm.strip():
            raise _ClientError("field 'qasm' is required")
        pass_ids = payload.get("passes")
        if pass_ids is not None and (
            not isinstance(pass_ids, list) or not all(isinstance(item, str) for item in pass_ids)
        ):
            raise _ClientError("field 'passes' must be a JSON array of pass ids")
        available = {candidate.pass_id: candidate for candidate in DEFAULT_PASSES}
        unknown = sorted(set(pass_ids or ()) - set(available))
        if unknown:
            raise _ClientError(
                f"unknown optimization passes {unknown}; available={sorted(available)}"
            )
        selected = None if pass_ids is None else tuple(available[item] for item in pass_ids)
        spec = payload.get("profile", "magic-reference")
        try:
            profile = (profile_store.load(spec) if isinstance(spec, str)
                       else profile_store.DeviceProfile.from_dict(spec))
            result = compile_optimize_simulate(
                qasm, profile, seed=payload.get("seed", DEFAULT_SEED), passes=selected
            )
        except (OptimizationError, profile_store.ProfileStoreError, ValueError, TypeError) as exc:
            raise _ClientError(str(exc)) from exc
        self._json(200, result.to_dict())

    def _h_control_optimizers(self, _params, _payload) -> None:
        from ..optimization import control_optimizer_catalog

        self._json(200, control_optimizer_catalog())

    def _h_optimize_control(self, _params, payload) -> None:
        from ..compiler import profile_store
        from ..optimization import ControlOptimizationError, optimize_control

        if not isinstance(payload, dict):
            raise _ClientError("request body must be a JSON object")
        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_selection(
            workspace,
            payload,
            workspace_key=WorkspaceSelection.CONTROL_OPTIMIZER,
            payload_field="optimizer_id",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.DEVICE_PROFILE,
            payload_field="profile",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.OPTIMIZATION_PARAMETERS,
            payload_field="parameters",
        )
        optimizer_id = payload.get("optimizer_id")
        if not isinstance(optimizer_id, str) or not optimizer_id:
            raise _ClientError("field 'optimizer_id' is required")
        parameters = payload.get("parameters", {})
        if not isinstance(parameters, dict):
            raise _ClientError("field 'parameters' must be a JSON object")
        spec = payload.get("profile", "magic-reference")
        try:
            profile = (profile_store.load(spec) if isinstance(spec, str)
                       else profile_store.DeviceProfile.from_dict(spec))
            result = optimize_control(optimizer_id, profile, parameters)
        except (
            ControlOptimizationError,
            profile_store.ProfileStoreError,
            ValueError,
            TypeError,
        ) as exc:
            raise _ClientError(str(exc)) from exc
        self._json(200, result.to_dict())

    def _h_scans(self, _params, _payload) -> None:
        from .. import scan_store

        self._json(200, [scan for _, scan in sorted(scan_store.available().items())])

    def _h_scan(self, params, _payload) -> None:
        from .. import scan_store

        try:
            self._json(200, scan_store.load(params["scan_id"]))
        except scan_store.ScanStoreError as exc:
            raise _ClientError(str(exc), 404) from exc

    def _h_autocalibration_recipes(self, _params, _payload) -> None:
        from ..calibration.autocal import recipe_catalog

        self._json(200, [recipe.to_dict() for recipe in recipe_catalog()])

    def _h_autocalibration_graph(self, _params, _payload) -> None:
        from ..calibration.autocal import DEFAULT_GRAPH

        self._json(200, DEFAULT_GRAPH.to_dict({}, now_h=time.monotonic() / 3600.0))

    def _h_preview_autocalibration(self, _params, payload) -> None:
        from ..calibration.autocal import AutoCalibrationError, preview

        workspace = self._validate_parameter_workspace_reference(payload)
        self._bind_workspace_selection(
            workspace,
            payload,
            workspace_key=WorkspaceSelection.AUTOCAL_RECIPE,
            payload_field="recipe_id",
        )
        self._bind_workspace_value(
            workspace,
            payload,
            workspace_key=WorkspaceValue.AUTOCAL_RUN_ID,
            payload_field="run_id",
        )
        recipe_id = payload.get("recipe_id")
        run_id = payload.get("run_id")
        if not isinstance(recipe_id, str) or not recipe_id:
            raise _ClientError("field 'recipe_id' is required")
        if not isinstance(run_id, str) or not run_id:
            raise _ClientError("field 'run_id' is required")
        handle = self.manager.get(run_id)
        if handle is None:
            raise _ClientError("unknown run", 404)
        if handle.result is None:
            raise _ClientError("run has not produced a completed result", 409)
        try:
            candidate = preview(
                recipe_id,
                handle.result.fit,
                run_id=run_id,
                content_hash=handle.result.evidence.content_sha256(),
            )
        except AutoCalibrationError as exc:
            raise _ClientError(str(exc)) from exc
        self._json(200, candidate.to_dict())

    def _h_commit_autocalibration(self, _params, _payload) -> None:
        raise _ClientError(
            "calibration writeback is disabled: this service has no trusted-real "
            "measurement provider, and request payloads cannot grant that authority",
            409,
        )

    def _h_list_runs(self, _params, _payload) -> None:
        self._json(200, self.manager.list_runs())

    def _h_submit_run(self, _params, payload) -> None:
        try:
            self._bind_run_workspace(payload)
            cfg = _config_from_payload(payload)
            adapter = self.manager.resolve_adapter(cfg.adapter)
            if (
                not adapter.capability.synthetic
                or adapter.capability.requires_human_approval
            ):
                raise _ClientError(
                    "approval-gated or non-synthetic adapters cannot use POST /runs; "
                    "use /hardware/runs/prepare then /hardware/runs/start",
                    409,
                )
            handle = self.manager.submit(cfg, now=self.now_fn())
        except _ClientError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _ClientError(str(exc)) from exc
        self._json(202, {"run_id": str(handle.run_id)})

    def _h_get_run(self, params, _payload) -> None:
        handle = self.manager.get(params["run_id"])
        if handle is None:
            raise _ClientError("unknown run", 404)
        self._json(200, handle.to_dict())

    def _h_run_events(self, params, _payload) -> None:
        try:
            events = self.manager.durable_events(params["run_id"])
        except RuntimeError as exc:
            raise _ClientError(str(exc), 503) from exc
        if events is None:
            raise _ClientError("unknown run", 404)
        self._json(200, events)

    def _h_terminate_run(self, params, _payload) -> None:
        if self.manager.get(params["run_id"]) is None:
            raise _ClientError("unknown run", 404)
        ok = self.manager.cancel(params["run_id"])
        if not ok:
            raise _ClientError("run is already settled and cannot be cancelled", 409)
        self._json(200, {"cancelled": True, "run_id": params["run_id"]})

    def _h_maintenance_control_store_status(self, _params, _payload) -> None:
        assert self.hardware_control is not None and self.request_principal is not None
        try:
            from .control_store_ops import verify_control_store

            report = verify_control_store(self.hardware_control.store.path)
            response = report.to_public_dict()
        except Exception as exc:  # noqa: BLE001 - never expose store inspection details
            raise _ClientError("control store inspection is unavailable", 503) from exc
        self._json(200, response)

    def _h_hardware_status(self, _params, _payload) -> None:
        assert self.hardware_control is not None and self.request_principal is not None
        self._json(200, self.hardware_control.status())

    def _h_prepare_hardware_run(self, _params, payload) -> None:
        assert self.hardware_control is not None and self.request_principal is not None
        try:
            self._bind_run_workspace(payload)
            plan = self.hardware_control.prepare(
                _config_from_payload(payload), principal=self.request_principal,
            )
        except _ClientError:
            raise
        except Exception as exc:  # contract/admission error is a rejected request
            raise _ClientError(str(exc), 409) from exc
        self._json(200, plan)

    def _h_start_hardware_run(self, _params, payload) -> None:
        assert self.hardware_control is not None and self.request_principal is not None
        for field in ("plan_sha256", "approval_id", "idempotency_key"):
            value = payload.get(field)
            if type(value) is not str or not value.strip():
                raise _ClientError(f"field {field!r} is required")
        try:
            response = self.hardware_control.start(
                plan_sha256=payload["plan_sha256"],
                approval_id=payload["approval_id"],
                idempotency_key=payload["idempotency_key"],
                principal=self.request_principal,
                now=self.now_fn(),
            )
        except ControlStoreConflict as exc:
            raise _ClientError(str(exc), 409) from exc
        except Exception as exc:
            raise _ClientError(str(exc), 409) from exc
        self._json(202, response)

    def _h_software_inhibit(self, _params, payload) -> None:
        assert self.hardware_control is not None and self.request_principal is not None
        reason = payload.get("reason")
        if type(reason) is not str or not reason.strip():
            raise _ClientError("field 'reason' is required")
        try:
            response = self.hardware_control.software_inhibit(
                principal=self.request_principal, reason=reason,
            )
        except Exception as exc:
            raise _ClientError(str(exc), 409) from exc
        if response.get("durable_latched") is not True:
            self._json(503, {
                **response,
                "error": (
                    "software stop was dispatched, but the inhibit was not "
                    "durably persisted"
                ),
            })
            return
        self._json(200, response)

    def _h_stream_run(self, params, _payload) -> None:
        try:
            target = RunId(params["run_id"])
        except ValueError as exc:
            raise _ClientError(str(exc), 400) from exc
        if self.manager.get(str(target)) is None:
            raise _ClientError("unknown run", 404)
        if self.manager.broker.view(target) is None:
            raise _ClientError(
                "live stream is unavailable for this recovered run; use the durable events endpoint",
                409,
            )
        self._sse(target)

    def _h_stream_follow(self, _params, _payload) -> None:
        self._sse(None)

    # ------------------------------------------------------------------ 工具

    def _json(self, code: int, payload: Any) -> None:
        # RFC 8259 JSON has no NaN/Infinity literals.  Serialize before sending
        # headers so an accidental non-finite result fails as a clean JSON 500.
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sse(self, target: RunId | None) -> None:
        # Resolve/validate every run-specific input before committing the 200
        # response.  Once SSE headers are sent, a later JSON error would corrupt
        # the HTTP stream and leave the client waiting on a phantom run.
        sub = self.manager.broker.subscribe(target)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            deadline = time.monotonic() + SSE_MAX_SECONDS
            while time.monotonic() < deadline:
                self.manager.tick()
                events = sub.drain()
                if not events:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    time.sleep(0.05)
                    continue
                for event in events:
                    chunk = (
                        f"event: {event['type']}\n"
                        f"data: {json.dumps(event, ensure_ascii=False, allow_nan=False)}\n\n"
                    )
                    self.wfile.write(chunk.encode("utf-8"))
                self.wfile.flush()
                if any(e["type"] == "terminal" for e in events):
                    return
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            self.manager.broker.unsubscribe(sub)


class _ClientError(Exception):
    """使用者輸入的問題。帶著它自己的 HTTP 狀態碼。"""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def make_server(
    manager: RunManager,
    *,
    host: str = "127.0.0.1",
    port: int = 8420,
    devices: DeviceRegistry | None = None,
    parameter_workspace: ParameterWorkspaceStore | None = None,
    parameter_workspace_path: str | Path | None = None,
    hardware_control: "HardwareControlPlane | None" = None,
) -> ThreadingHTTPServer:
    from ..core import ParameterWorkspaceStore
    from .parameter_workspace import persistent_parameter_workspace_store

    if manager.control_recovery_pending:
        raise ValueError(
            "cannot expose a RunManager with deferred recovery before "
            "HardwareControlPlane acquires controller-instance ownership"
        )
    if parameter_workspace is not None and parameter_workspace_path is not None:
        raise ValueError(
            "pass parameter_workspace or parameter_workspace_path, not both"
        )
    workspace = parameter_workspace or (
        persistent_parameter_workspace_store(parameter_workspace_path)
        if parameter_workspace_path is not None
        else ParameterWorkspaceStore()
    )
    if hardware_control is not None and hardware_control.manager is not manager:
        raise ValueError("hardware_control must coordinate the same RunManager")
    # The built-in stdlib service is never a network security perimeter.  Keep
    # every composition on loopback; a deployment-owned local reverse proxy is
    # responsible for remote TLS, authentication, authorization, and limits.
    if not _is_numeric_loopback_address(host):
        raise ValueError(
            "the built-in TISL service is loopback-only and must bind to a numeric "
            "loopback address (IPv4 or IPv6); hostnames are not accepted; "
            "a deployment proxy owns remote TLS and authentication"
        )
    handler = type(
        "BoundHandler",
        (Handler,),
        {
            "manager": manager,
            "devices": devices if devices is not None else make_reference_registry(),
            "parameter_workspace": workspace,
            "hardware_control": hardware_control,
        },
    )
    address = ipaddress.ip_address(host)
    server_type = _ThreadingHTTPServerV6 if address.version == 6 else ThreadingHTTPServer
    server = server_type((host, port), handler)
    if not _is_loopback_server_address(server.server_address):
        server.server_close()
        raise ValueError(
            "the built-in TISL service is loopback-only and the bound socket must "
            "use a numeric loopback address"
        )
    return server


def serve(*, host: str = "127.0.0.1", port: int = 8420, source_commit: str = "unknown") -> None:
    from .parameter_workspace import default_parameter_workspace_path
    from .hardware import HardwareControlPlane, default_control_store_path, default_lease_path
    from .persistence import SqliteControlStore
    from .security import DisabledAuthenticator, InMemoryOneShotApprovalProvider

    control_path = default_control_store_path()
    control_store = SqliteControlStore(control_path)
    manager = RunManager(
        source_commit=source_commit,
        store=control_store,
        recover_incomplete=False,
    )
    hardware_control = HardwareControlPlane(
        manager,
        store=control_store,
        authenticator=DisabledAuthenticator(),
        approvals=InMemoryOneShotApprovalProvider(),
        lease_path=default_lease_path(control_path),
    )
    try:
        server = make_server(
            manager,
            host=host,
            port=port,
            parameter_workspace_path=default_parameter_workspace_path(),
            hardware_control=hardware_control,
        )
        print(f"tisl service on http://{host}:{port}")
        print(f"  API       : http://{host}:{port}{API_PREFIX}   ({ROUTE_COUNT} routes)")
        print("  desktop   : tisl gui --api-url " f"http://{host}:{port}")
        print("  physical  : disabled (inject authenticated operator + approval provider)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    finally:
        hardware_control.close()
