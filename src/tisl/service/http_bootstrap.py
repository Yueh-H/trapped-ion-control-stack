"""Composition and process bootstrap for the stdlib HTTP service.

The public facade remains :mod:`tisl.service.app`.  Functions here receive the
handler and transport seams explicitly, which keeps the composition root
testable without importing the route handler back into this module.
"""

from __future__ import annotations

import ipaddress
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

from ..contracts import API_PREFIX
from ..observability import ObservabilityHub
from .api import ROUTE_COUNT
from .devices import make_reference_registry
from .http_runtime import (
    HTTP_CONNECTION_TIMEOUT_S,
    HTTP_MAX_WORKERS,
    _BoundedThreadingHTTPServer,
    _ThreadingHTTPServerV6,
    _is_loopback_server_address,
    _is_numeric_loopback_address,
)

if TYPE_CHECKING:
    from ..core import DeviceRegistry, ParameterWorkspaceStore
    from .hardware import HardwareControlPlane
    from .runs import RunManager


def _bound_http_origin(server_address: object) -> str:
    """Format the numeric address actually bound by the server as an HTTP URL."""

    if not isinstance(server_address, tuple) or len(server_address) < 2:
        raise ValueError("server_address must contain a numeric host and port")
    host, port = server_address[:2]
    if not isinstance(host, str) or type(port) is not int:
        raise ValueError("server_address must contain a numeric host and port")
    address = ipaddress.ip_address(host.split("%", 1)[0])
    url_host = f"[{host.replace('%', '%25')}]" if address.version == 6 else host
    return f"http://{url_host}:{port}"


def compose_server(
    handler_base: type[BaseHTTPRequestHandler],
    manager: RunManager,
    *,
    host: str = "127.0.0.1",
    port: int = 8420,
    devices: DeviceRegistry | None = None,
    parameter_workspace: ParameterWorkspaceStore | None = None,
    parameter_workspace_path: str | Path | None = None,
    hardware_control: HardwareControlPlane | None = None,
    observability: ObservabilityHub | None = None,
    calibration_repository: object | None = None,
    http_max_workers: int = HTTP_MAX_WORKERS,
    http_connection_timeout_s: float = HTTP_CONNECTION_TIMEOUT_S,
    bounded_server_type: type[_BoundedThreadingHTTPServer] = _BoundedThreadingHTTPServer,
    ipv6_server_type: type[_BoundedThreadingHTTPServer] = _ThreadingHTTPServerV6,
    numeric_loopback_guard: Callable[[str], bool] = _is_numeric_loopback_address,
    bound_loopback_guard: Callable[[object], bool] = _is_loopback_server_address,
) -> ThreadingHTTPServer:
    """Bind a handler and controller graph to one bounded loopback server."""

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
    owned_repository = None
    if calibration_repository is None:
        # Ephemeral by default: the bundled service persists calibration state only
        # when a composition root hands it a file-backed repository.  Status output
        # always says which it is.  Because we created it, we also close it with
        # the server; an injected repository stays the caller's to close.
        from ..calibration.repository import SqliteCalibrationRepository

        owned_repository = SqliteCalibrationRepository()
        calibration_repository = owned_repository
    # The built-in stdlib service is never a network security perimeter. Keep
    # every composition on loopback; a deployment-owned local reverse proxy is
    # responsible for remote TLS, authentication, authorization, and limits.
    if not numeric_loopback_guard(host):
        raise ValueError(
            "the built-in TISL service is loopback-only and must bind to a numeric "
            "loopback address (IPv4 or IPv6); hostnames are not accepted; "
            "a deployment proxy owns remote TLS and authentication"
        )
    handler = type(
        "BoundHandler",
        (handler_base,),
        {
            "manager": manager,
            "devices": devices if devices is not None else make_reference_registry(),
            "parameter_workspace": workspace,
            "hardware_control": hardware_control,
            "observability": hub,
            "calibration_repository": calibration_repository,
            "sse_lock": threading.Lock(),
            "sse_active": {"run": 0, "follow": 0},
        },
    )
    address = ipaddress.ip_address(host)
    server_type = ipv6_server_type if address.version == 6 else bounded_server_type
    server = server_type(
        (host, port),
        handler,
        max_workers=http_max_workers,
        connection_timeout_s=http_connection_timeout_s,
        observability=hub,
    )
    if owned_repository is not None:
        original_close = server.server_close

        def _close_with_repository() -> None:
            try:
                original_close()
            finally:
                owned_repository.close()

        server.server_close = _close_with_repository  # type: ignore[method-assign]
    if not bound_loopback_guard(server.server_address):
        server.server_close()
        raise ValueError(
            "the built-in TISL service is loopback-only and the bound socket must "
            "use a numeric loopback address"
        )
    return server


def serve_http_service(
    server_factory: Callable[..., ThreadingHTTPServer],
    *,
    host: str = "127.0.0.1",
    port: int = 8420,
    source_commit: str = "unknown",
) -> None:
    """Build the default controller graph and serve it until interrupted."""

    from .hardware import (
        HardwareControlPlane,
        default_control_store_path,
        default_lease_path,
    )
    from .parameter_workspace import default_parameter_workspace_path
    from .persistence import SqliteControlStore
    from .runs import RunManager
    from .security import DisabledAuthenticator, InMemoryOneShotApprovalProvider

    observability = ObservabilityHub(log_stream=sys.stdout)
    hardware_control: HardwareControlPlane | None = None
    try:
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
        server = server_factory(
            manager,
            host=host,
            port=port,
            parameter_workspace_path=default_parameter_workspace_path(),
            hardware_control=hardware_control,
            observability=observability,
        )
        try:
            origin = _bound_http_origin(
                getattr(server, "server_address", (host, port)),
            )
            print(f"tisl service on {origin}", file=sys.stderr)
            print(
                f"  API       : {origin}{API_PREFIX}   ({ROUTE_COUNT} routes)",
                file=sys.stderr,
            )
            print(
                f"  desktop   : tisl gui --api-url {origin}",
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
        try:
            if hardware_control is not None:
                hardware_control.close()
        finally:
            observability.close(timeout_s=2.0)
