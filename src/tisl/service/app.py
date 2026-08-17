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

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from .. import __version__
from ..observability import ObservabilityHub
from ..public_errors import GENERIC_INTERNAL_ERROR_MESSAGE, public_exception_message
from .api import (
    API_PREFIX,
    MAX_REQUEST_BODY_BYTES,
    allowed_methods,
    match,
)
from .http_catalog_routes import CatalogRoutes
from .http_bootstrap import compose_server as _compose_server
from .http_bootstrap import serve_http_service as _serve_http_service
from .http_compute_routes import ComputeRoutes
from .http_run_routes import RunRoutes
from .http_runtime import (
    HTTP_CONNECTION_TIMEOUT_S,
    HTTP_MAX_WORKERS,
    _AbsoluteSocketReadDeadline,
    _BoundedThreadingHTTPServer,
    _ClientError,
    _ThreadingHTTPServerV6,
    _config_from_payload as _config_from_payload,
    _is_loopback_server_address,
    _is_numeric_loopback_address,
    _reject_json_constant,
)
from .http_streaming_routes import SSE_MAX_SECONDS as SSE_MAX_SECONDS
from .http_streaming_routes import StreamingRoutes
from .runs import RunManager
from .security import AuthorizationError, Principal

if TYPE_CHECKING:
    from ..core import DeviceRegistry, ParameterWorkspaceStore
    from .hardware import HardwareControlPlane

OBSERVED_HTTP_METHODS = frozenset({
    "GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD", "TRACE", "CONNECT",
})


class Handler(
    CatalogRoutes,
    ComputeRoutes,
    RunRoutes,
    StreamingRoutes,
    BaseHTTPRequestHandler,
):
    server_version = f"tisl/{__version__}"
    manager: RunManager
    devices: DeviceRegistry
    parameter_workspace: ParameterWorkspaceStore
    hardware_control: HardwareControlPlane | None = None
    observability: ObservabilityHub
    calibration_repository: Any = None
    request_principal: Any = None
    now_fn = staticmethod(lambda: time.strftime("%Y%m%d-%H%M%S"))
    sse_lock = threading.Lock()
    sse_active = {"run": 0, "follow": 0}
    _request_read_deadline: _AbsoluteSocketReadDeadline | None = None

    def handle_one_request(self) -> None:
        """Apply an absolute deadline only to request input, not its response."""

        timeout_s = float(getattr(
            self.server,
            "_connection_timeout_s",
            HTTP_CONNECTION_TIMEOUT_S,
        ))
        self._request_read_deadline = _AbsoluteSocketReadDeadline(
            self.connection,
            timeout_s,
        )
        try:
            super().handle_one_request()
        finally:
            self._finish_request_read_deadline()

    def _finish_request_read_deadline(self) -> bool:
        deadline = self._request_read_deadline
        if deadline is None:
            return True
        self._request_read_deadline = None
        return deadline.finish()

    def _request_input_complete(self, *, head: bool = False) -> bool:
        if self._finish_request_read_deadline():
            return True
        self.close_connection = True
        if head:
            self.send_response(408)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._json(408, {"error": "request read deadline exceeded"})
        return False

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
        self._observe_request(
            "GET",
            lambda: self._dispatch("GET", None)
            if self._request_input_complete()
            else None,
        )

    def do_POST(self) -> None:  # noqa: N802
        self._observe_request("POST", lambda: self._dispatch_json("POST"))

    def do_PUT(self) -> None:  # noqa: N802
        self._observe_request("PUT", lambda: self._dispatch_json("PUT"))

    def do_PATCH(self) -> None:  # noqa: N802
        self._observe_request("PATCH", lambda: self._dispatch_json("PATCH"))

    def do_DELETE(self) -> None:  # noqa: N802
        self._observe_request(
            "DELETE",
            lambda: self._dispatch("DELETE", None)
            if self._request_input_complete()
            else None,
        )

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._observe_request(
            "OPTIONS",
            lambda: self._dispatch("OPTIONS", None)
            if self._request_input_complete()
            else None,
        )

    def do_HEAD(self) -> None:  # noqa: N802
        # HEAD must never emit a response body.  No route currently declares
        # HEAD, so preserve 405-vs-404 semantics with an empty response.
        self._observe_request(
            "HEAD",
            lambda: self._dispatch_head()
            if self._request_input_complete(head=True)
            else None,
        )

    def do_TRACE(self) -> None:  # noqa: N802
        self._observe_request(
            "TRACE",
            lambda: self._dispatch("TRACE", None)
            if self._request_input_complete()
            else None,
        )

    def do_CONNECT(self) -> None:  # noqa: N802
        self._observe_request(
            "CONNECT",
            lambda: self._dispatch("CONNECT", None)
            if self._request_input_complete()
            else None,
        )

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

    def _observe_request(self, method: str, dispatch: Callable[[], None]) -> None:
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
            if not self._request_input_complete():
                return
            self.close_connection = True
            self._json(400, {"error": "transfer-encoded request bodies are not supported"})
            return
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length or 0)
        except (TypeError, ValueError):
            if not self._request_input_complete():
                return
            self.close_connection = True
            self._json(400, {"error": "Content-Length must be a non-negative integer"})
            return
        if length < 0:
            if not self._request_input_complete():
                return
            self.close_connection = True
            self._json(400, {"error": "Content-Length must be a non-negative integer"})
            return
        self._request_bytes = length
        if length > MAX_REQUEST_BODY_BYTES:
            if not self._request_input_complete():
                return
            # Do not read an attacker-controlled oversized body into memory.  The
            # connection must close because unread bytes cannot become a next request.
            self.close_connection = True
            self._json(413, {
                "error": "request body exceeds the service limit",
                "max_bytes": MAX_REQUEST_BODY_BYTES,
            })
            return
        raw = self.rfile.read(length) if length else b"{}"
        if not self._request_input_complete():
            return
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
            self._json(500, {
                "error": public_exception_message(
                    exc,
                    fallback=GENERIC_INTERNAL_ERROR_MESSAGE,
                ),
            })

    def _authenticate_role(self, required_role: str) -> Principal:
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
    calibration_repository: object | None = None,
    http_max_workers: int = HTTP_MAX_WORKERS,
    http_connection_timeout_s: float = HTTP_CONNECTION_TIMEOUT_S,
) -> ThreadingHTTPServer:
    """Compose the public HTTP boundary around ``Handler``."""

    return _compose_server(
        Handler,
        manager,
        host=host,
        port=port,
        devices=devices,
        parameter_workspace=parameter_workspace,
        parameter_workspace_path=parameter_workspace_path,
        hardware_control=hardware_control,
        observability=observability,
        calibration_repository=calibration_repository,
        http_max_workers=http_max_workers,
        http_connection_timeout_s=http_connection_timeout_s,
        bounded_server_type=_BoundedThreadingHTTPServer,
        ipv6_server_type=_ThreadingHTTPServerV6,
        numeric_loopback_guard=_is_numeric_loopback_address,
        bound_loopback_guard=_is_loopback_server_address,
    )


def serve(*, host: str = "127.0.0.1", port: int = 8420, source_commit: str = "unknown") -> None:
    """Run the default local-only service composition."""

    _serve_http_service(
        make_server,
        host=host,
        port=port,
        source_commit=source_commit,
    )
