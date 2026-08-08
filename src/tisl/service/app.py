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
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

from .. import __version__, registry
from ..contracts import (
    PARAMETER_WORKSPACE_REFERENCE_FIELD,
    DeviceTransport,
    RunConfig,
    RunId,
    ScanAxis,
)
from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue
from ..core import StreamCapacityError
from ..observability import ObservationContext, ObservabilityHub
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
HTTP_MAX_WORKERS = 64
HTTP_CONNECTION_TIMEOUT_S = 10.0
OBSERVED_HTTP_METHODS = frozenset({
    "GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD", "TRACE", "CONNECT",
})


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Thread-per-connection server with hard admission and read bounds."""

    daemon_threads = True

    def __init__(
        self,
        server_address,
        request_handler_class,
        *,
        max_workers: int = HTTP_MAX_WORKERS,
        connection_timeout_s: float = HTTP_CONNECTION_TIMEOUT_S,
        observability: ObservabilityHub | None = None,
        bind_and_activate: bool = True,
    ) -> None:
        if type(max_workers) is not int or max_workers <= 0:
            raise ValueError("max_workers must be a positive integer")
        if (
            isinstance(connection_timeout_s, bool)
            or not isinstance(connection_timeout_s, (int, float))
            or not 0 < float(connection_timeout_s) <= 300.0
        ):
            raise ValueError("connection_timeout_s must be in (0, 300]")
        self._max_workers = max_workers
        self._connection_timeout_s = float(connection_timeout_s)
        self._worker_slots = threading.BoundedSemaphore(max_workers)
        self._capacity_lock = threading.Lock()
        self._active_workers = 0
        self._rejected_connections = 0
        self._observability = observability
        super().__init__(
            server_address,
            request_handler_class,
            bind_and_activate=bind_and_activate,
        )

    def _set_active_workers(self, delta: int) -> None:
        with self._capacity_lock:
            self._active_workers += delta
            active = self._active_workers
        if self._observability is not None:
            self._observability.set_gauge(
                "tisl_http_connections_active", float(active),
            )

    def _release_worker(self) -> None:
        self._set_active_workers(-1)
        self._worker_slots.release()

    def process_request(self, request, client_address) -> None:
        if not self._worker_slots.acquire(blocking=False):
            with self._capacity_lock:
                self._rejected_connections += 1
            if self._observability is not None:
                self._observability.increment("tisl_http_connections_rejected_total")
                self._observability.event(
                    "http.connection.capacity",
                    component="http",
                    operation="connection.admission",
                    outcome="capacity",
                    severity="warning",
                    attributes={"max_workers": self._max_workers},
                )
            self.shutdown_request(request)
            return
        try:
            self._set_active_workers(1)
            request.settimeout(self._connection_timeout_s)
            super().process_request(request, client_address)
        except Exception:
            self._release_worker()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release_worker()

    def capacity_status(self) -> dict[str, Any]:
        with self._capacity_lock:
            active = self._active_workers
            rejected = self._rejected_connections
        return {
            "active_workers": active,
            "rejected_connections_total": rejected,
            "limits": {
                "max_workers": self._max_workers,
                "connection_timeout_s": self._connection_timeout_s,
            },
            "retention": "accepted sockets time out; excess connections are closed before a worker starts",
        }


class _ThreadingHTTPServerV6(_BoundedThreadingHTTPServer):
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
    observability: ObservabilityHub
    request_principal: Any = None
    now_fn = staticmethod(lambda: time.strftime("%Y%m%d-%H%M%S"))
    sse_lock = threading.Lock()
    sse_active = {"run": 0, "follow": 0}

    def log_message(self, fmt: str, *args: Any) -> None:
        # BaseHTTPRequestHandler includes the raw request target in *args*.
        # Keep the framework diagnostic without copying query strings, bearer
        # tokens, or user payload into operational logs.
        self.observability.event(
            "http.server_message",
            component="http",
            operation="server_message",
            context=getattr(self, "_request_context", None),
            attributes={"message_template": fmt},
        )

    def send_response(self, code: int, message: str | None = None) -> None:
        self._response_status = code
        super().send_response(code, message)

    def send_header(self, keyword: str, value: str) -> None:
        # Framework-generated responses (notably the automatic 501 path) write
        # their body outside ``_json``.  Content-Length is the authoritative
        # bounded byte count for those responses.
        if keyword.lower() == "content-length":
            try:
                length = int(value)
            except (TypeError, ValueError):
                length = -1
            if length >= 0:
                self._response_bytes = length
        super().send_header(keyword, value)

    def send_error(
        self,
        code: int,
        message: str | None = None,
        explain: str | None = None,
    ) -> None:
        # BaseHTTPRequestHandler invokes send_error directly for an unknown
        # method token, before any do_* handler exists.  Bring that path under
        # the same access/correlation contract without recursively wrapping
        # errors raised by an already observed request.
        if getattr(self, "_request_observation_active", False):
            super().send_error(code, message, explain)
            return
        method = str(getattr(self, "command", "UNKNOWN") or "UNKNOWN")
        self._observe_request(
            method,
            lambda: super(Handler, self).send_error(code, message, explain),
        )

    def end_headers(self) -> None:
        context = getattr(self, "_request_context", None)
        if context is not None:
            self.send_header("X-Request-ID", context.request_id)
            self.send_header("X-Trace-ID", context.trace_id)
        super().end_headers()

    # ------------------------------------------------------------------ dispatch

    def do_GET(self) -> None:  # noqa: N802
        self._observe_request("GET", lambda: self._dispatch("GET", None))

    def do_POST(self) -> None:  # noqa: N802
        self._observe_request("POST", lambda: self._dispatch_json("POST"))

    def do_PUT(self) -> None:  # noqa: N802
        self._observe_request("PUT", lambda: self._dispatch_json("PUT"))

    def do_PATCH(self) -> None:  # noqa: N802
        self._observe_request("PATCH", lambda: self._dispatch_json("PATCH"))

    def do_DELETE(self) -> None:  # noqa: N802
        self._observe_request("DELETE", lambda: self._dispatch("DELETE", None))

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._observe_request("OPTIONS", lambda: self._dispatch("OPTIONS", None))

    def do_HEAD(self) -> None:  # noqa: N802
        # HEAD must never emit a response body.  No route currently declares
        # HEAD, so preserve 405-vs-404 semantics with an empty response.
        self._observe_request("HEAD", self._dispatch_head)

    def do_TRACE(self) -> None:  # noqa: N802
        self._observe_request("TRACE", lambda: self._dispatch("TRACE", None))

    def do_CONNECT(self) -> None:  # noqa: N802
        self._observe_request("CONNECT", lambda: self._dispatch("CONNECT", None))

    def _dispatch_head(self) -> None:
        path = urlparse(self.path).path
        if len(path) > 1:
            path = path.rstrip("/") or "/"
        others = allowed_methods(path)
        self.send_response(405 if others else 404)
        if others:
            self.send_header("Allow", ", ".join(others))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _observe_request(self, method: str, dispatch) -> None:
        observed_method = method if method in OBSERVED_HTTP_METHODS else "OTHER"
        path = urlparse(str(getattr(self, "path", "/"))).path
        if len(path) > 1:
            path = path.rstrip("/") or "/"
        found = match(method, path)
        route_id = found[0].handler if found is not None else (
            "method_not_allowed" if allowed_methods(path) else "unmatched"
        )
        self._request_context = self.observability.root_context()
        self._request_bytes = 0
        self._response_bytes = 0
        self._response_status = 0
        previous_active = getattr(self, "_request_observation_active", False)
        self._request_observation_active = True
        started_ns = time.monotonic_ns()
        raised = False
        with self.observability.activate(self._request_context):
            try:
                dispatch()
            except BaseException:
                raised = True
                raise
            finally:
                duration_s = max(
                    0.0, (time.monotonic_ns() - started_ns) / 1_000_000_000.0,
                )
                status = self._response_status or (500 if raised else 200)
                outcome = "error" if status >= 500 or raised else (
                    "rejected" if status >= 400 else "ok"
                )
                severity = "error" if outcome == "error" else (
                    "warning" if outcome == "rejected" else "info"
                )
                context = self._request_context
                self.observability.record_http_sizes(
                    method=observed_method,
                    route=route_id,
                    request_bytes=self._request_bytes,
                    response_bytes=self._response_bytes,
                )
                self.observability.event(
                    "http.access",
                    component="http",
                    operation=route_id,
                    outcome=outcome,
                    severity=severity,
                    context=context,
                    duration_s=duration_s,
                    attributes={
                        "method": observed_method,
                        "route": route_id,
                        "status": status,
                        "request_bytes": self._request_bytes,
                        "response_bytes": self._response_bytes,
                    },
                )
                self._request_observation_active = previous_active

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
        self._request_bytes = length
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

    def _h_observability(self, _params, _payload) -> None:
        query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        try:
            recent_limit = int(query.get("recent_limit", ["256"])[0])
        except (TypeError, ValueError) as exc:
            raise _ClientError("recent_limit must be an integer") from exc
        if not 1 <= recent_limit <= 512:
            raise _ClientError("recent_limit must be between 1 and 512")
        capacity = self.manager.capacity_status()
        server_capacity = getattr(self.server, "capacity_status", None)
        if callable(server_capacity):
            capacity["http_server"] = server_capacity()
        self._json(
            200,
            self.observability.snapshot(
                capacity=capacity,
                recent_event_limit=recent_limit,
            ),
        )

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

    def _h_plugins(self, _params, _payload) -> None:
        self._json(200, registry.plugin_catalog())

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
        query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        legacy_unpaged_request = "offset" not in query and "limit" not in query
        try:
            offset = int(query.get("offset", ["0"])[0])
            limit = int(query.get("limit", ["1000"])[0])
        except (TypeError, ValueError) as exc:
            raise _ClientError("offset and limit must be integers") from exc
        if not 0 <= offset <= 9_223_372_036_854_775_807:
            raise _ClientError("offset must fit a non-negative signed 64-bit integer")
        if not 1 <= limit <= 10_000:
            raise _ClientError("limit must be an integer between 1 and 10000")
        runs = self.manager.list_runs(limit=limit + 1, offset=offset)
        has_more = len(runs) > limit
        if legacy_unpaged_request and has_more:
            raise _ClientError(
                "durable run history exceeds the legacy 1000-run response; retry "
                "with offset and limit pagination parameters",
                409,
            )
        self._json(200, runs[:limit], headers={
            "X-Has-More": "true" if has_more else "false",
            "X-Next-Offset": str(offset + min(limit, len(runs))),
        })

    def _h_submit_run(self, _params, payload) -> None:
        try:
            self._bind_run_workspace(payload)
            cfg = _config_from_payload(payload)
            handle = self.manager.submit(cfg, now=self.now_fn())
        except _ClientError:
            raise
        except RuntimeError as exc:
            status = 409 if "cannot use POST /runs" in str(exc) else 400
            raise _ClientError(str(exc), status) from exc
        except Exception as exc:  # noqa: BLE001
            raise _ClientError(str(exc)) from exc
        response = {"run_id": str(handle.run_id)}
        if handle.observation_context is not None:
            response.update(
                request_id=handle.observation_context.request_id,
                trace_id=handle.observation_context.trace_id,
            )
        self._json(202, response)

    def _h_get_run(self, params, _payload) -> None:
        handle = self.manager.get(params["run_id"])
        if handle is None:
            raise _ClientError("unknown run", 404)
        self._json(200, handle.to_dict())

    def _h_run_events(self, params, _payload) -> None:
        query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        legacy_unpaged_request = "after_sequence" not in query and "limit" not in query
        try:
            after_sequence = int(query.get("after_sequence", ["0"])[0])
            limit = int(query.get("limit", ["1000"])[0])
        except (TypeError, ValueError) as exc:
            raise _ClientError("after_sequence and limit must be integers") from exc
        if not 0 <= after_sequence <= 9_223_372_036_854_775_807:
            raise _ClientError("after_sequence must fit a non-negative signed 64-bit integer")
        try:
            events = self.manager.durable_events(
                params["run_id"],
                after_sequence=after_sequence,
                limit=limit + 1 if 1 <= limit < 10_000 else limit,
            )
        except RuntimeError as exc:
            raise _ClientError(str(exc), 503) from exc
        except ValueError as exc:
            raise _ClientError(str(exc), 400) from exc
        if events is None:
            raise _ClientError("unknown run", 404)
        has_more = len(events) > limit or (limit == 10_000 and len(events) == limit)
        if legacy_unpaged_request and has_more:
            raise _ClientError(
                "durable history exceeds the legacy 1000-event response; retry with "
                "after_sequence and limit pagination parameters",
                409,
            )
        page = events[:limit]
        next_sequence = page[-1]["sequence"] if page else after_sequence
        self._json(200, page, headers={
            "X-Has-More": "true" if has_more else "false",
            "X-Next-Sequence": str(next_sequence),
        })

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
        status = self.hardware_control.status()
        inhibited = bool(status.get("software_inhibit", {}).get("latched"))
        degraded = bool(
            status.get("persistence_error")
            or status.get("durable_inhibit_failure")
            or status.get("audit_integrity_failure")
            or status.get("degraded")
        )
        self.observability.event(
            "hardware.status",
            component="hardware",
            operation="status",
            outcome="unsafe" if degraded else ("inhibited" if inhibited else "ok"),
            severity="error" if degraded else ("warning" if inhibited else "info"),
            attributes={
                "software_inhibit_latched": bool(
                    status.get("software_inhibit", {}).get("latched")
                ),
                "degraded": degraded,
            },
        )
        self._json(200, status)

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
        handle = self.manager.get(str(target))
        if handle is None:
            raise _ClientError("unknown run", 404)
        if self.manager.broker.view(target) is None:
            raise _ClientError(
                "live stream is unavailable for this recovered run; use the durable events endpoint",
                409,
            )
        if handle.observation_context is not None:
            linked = handle.observation_context.link_request(
                self._request_context.request_id,
            )
            self._request_context = linked
            with self.observability.activate(linked):
                self._sse(target)
            return
        self._sse(target)

    def _h_stream_follow(self, _params, _payload) -> None:
        self._sse(None)

    # ------------------------------------------------------------------ 工具

    def _json(
        self,
        code: int,
        payload: Any,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        # RFC 8259 JSON has no NaN/Infinity literals.  Serialize before sending
        # headers so an accidental non-finite result fails as a clean JSON 500.
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._response_bytes += len(body)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _sse(self, target: RunId | None) -> None:
        # Resolve/validate every run-specific input before committing the 200
        # response.  Once SSE headers are sent, a later JSON error would corrupt
        # the HTTP stream and leave the client waiting on a phantom run.
        mode = "run" if target is not None else "follow"
        stream_started_s = time.monotonic()
        try:
            sub = self.manager.broker.subscribe(target)
        except StreamCapacityError as exc:
            self.observability.increment(
                "tisl_sse_connections_total",
                labels={"mode": mode, "outcome": "capacity"},
            )
            raise _ClientError(str(exc), 429) from exc
        stream_outcome = "timeout"
        with self.sse_lock:
            self.sse_active[mode] += 1
            active = self.sse_active[mode]
        self.observability.set_gauge(
            "tisl_sse_connections_active", float(active), labels={"mode": mode},
        )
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
                    keepalive = b": keepalive\n\n"
                    self.wfile.write(keepalive)
                    self._response_bytes += len(keepalive)
                    self.wfile.flush()
                    time.sleep(0.05)
                    continue
                for event in events:
                    chunk = (
                        f"event: {event['type']}\n"
                        f"data: {json.dumps(event, ensure_ascii=False, allow_nan=False)}\n\n"
                    )
                    encoded = chunk.encode("utf-8")
                    self.wfile.write(encoded)
                    self._response_bytes += len(encoded)
                    self.observability.increment(
                        "tisl_sse_events_sent_total", labels={"mode": mode},
                    )
                    self.observability.increment(
                        "tisl_sse_bytes_sent_total",
                        float(len(encoded)),
                        labels={"mode": mode},
                    )
                self.wfile.flush()
                if any(e["type"] == "terminal" for e in events):
                    stream_outcome = "terminal"
                    return
        except (BrokenPipeError, ConnectionResetError):
            stream_outcome = "disconnected"
            return
        finally:
            self.manager.broker.unsubscribe(sub)
            with self.sse_lock:
                self.sse_active[mode] = max(0, self.sse_active[mode] - 1)
                active = self.sse_active[mode]
            self.observability.set_gauge(
                "tisl_sse_connections_active", float(active), labels={"mode": mode},
            )
            self.observability.increment(
                "tisl_sse_connections_total",
                labels={"mode": mode, "outcome": stream_outcome},
            )
            self.observability.event(
                "sse.connection",
                component="sse",
                operation="stream",
                outcome=stream_outcome,
                severity="warning" if stream_outcome == "disconnected" else "info",
                context=self._request_context,
                duration_s=max(0.0, time.monotonic() - stream_started_s),
                attributes={"mode": mode},
            )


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
    observability: ObservabilityHub | None = None,
    http_max_workers: int = HTTP_MAX_WORKERS,
    http_connection_timeout_s: float = HTTP_CONNECTION_TIMEOUT_S,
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
    hub = observability or manager.observability or ObservabilityHub()
    manager.bind_observability(hub)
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
            "observability": hub,
            "sse_lock": threading.Lock(),
            "sse_active": {"run": 0, "follow": 0},
        },
    )
    address = ipaddress.ip_address(host)
    server_type = _ThreadingHTTPServerV6 if address.version == 6 else _BoundedThreadingHTTPServer
    server = server_type(
        (host, port),
        handler,
        max_workers=http_max_workers,
        connection_timeout_s=http_connection_timeout_s,
        observability=hub,
    )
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

    observability = ObservabilityHub(log_stream=sys.stdout)
    control_path = default_control_store_path()
    control_store = SqliteControlStore(control_path, observability=observability)
    manager = RunManager(
        source_commit=source_commit,
        store=control_store,
        recover_incomplete=False,
        observability=observability,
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
            observability=observability,
        )
        print(f"tisl service on http://{host}:{port}", file=sys.stderr)
        print(
            f"  API       : http://{host}:{port}{API_PREFIX}   ({ROUTE_COUNT} routes)",
            file=sys.stderr,
        )
        print(
            "  desktop   : tisl gui --api-url " f"http://{host}:{port}",
            file=sys.stderr,
        )
        print(
            "  physical  : disabled (inject authenticated operator + approval provider)",
            file=sys.stderr,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    finally:
        hardware_control.close()
        observability.close(timeout_s=2.0)
