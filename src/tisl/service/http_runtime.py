"""Bounded stdlib HTTP transport primitives for the service boundary.

This module owns socket admission, numeric-loopback validation, and the small
payload helpers shared by :mod:`tisl.service.app`.  It deliberately knows
nothing about routes or service composition so importing it cannot construct a
controller or start a server.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
from http.server import ThreadingHTTPServer
from typing import Any

from ..contracts import RunConfig, ScanAxis
from ..observability import ObservabilityHub


HTTP_MAX_WORKERS = 64
HTTP_CONNECTION_TIMEOUT_S = 10.0
_SocketRequest = socket.socket | tuple[bytes, socket.socket]


class _AbsoluteSocketReadDeadline:
    """Interrupt one request read after an absolute wall-clock duration.

    ``socket.settimeout`` is an inactivity timeout: a peer that sends one byte
    before each timeout can retain a worker forever.  This watchdog is armed
    while the request line, headers, and optional JSON body are read.  The
    handler disarms it before producing a response, so a long SSE response is
    not constrained by the request-read deadline.
    """

    def __init__(self, connection: socket.socket, timeout_s: float) -> None:
        self._connection = connection
        self._lock = threading.Lock()
        self._active = True
        self._expired = False
        self._timer = threading.Timer(timeout_s, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire(self) -> None:
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._expired = True
        try:
            # Interrupt a blocked request-line/header/body read without
            # shutting down the response half of the socket.
            self._connection.shutdown(socket.SHUT_RD)
        except OSError:
            # The peer may have disconnected concurrently.
            pass

    def finish(self) -> bool:
        """Disarm the watchdog and report whether the deadline was met."""

        with self._lock:
            self._active = False
            met_deadline = not self._expired
        self._timer.cancel()
        return met_deadline


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Thread-per-connection server with hard admission and read bounds."""

    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type,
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

    def process_request(self, request: _SocketRequest, client_address: object) -> None:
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
            request_socket = request[1] if isinstance(request, tuple) else request
            request_socket.settimeout(self._connection_timeout_s)
            super().process_request(request, client_address)
        except Exception:
            self._release_worker()
            raise

    def process_request_thread(
        self,
        request: _SocketRequest,
        client_address: object,
    ) -> None:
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
            "retention": (
                "request line, headers, and body share one absolute read deadline; "
                "response streaming is excluded; excess connections are closed "
                "before a worker starts"
            ),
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
            block=axis["block"],
            param=axis["param"],
            start=axis["start"],
            stop=axis["stop"],
            points=axis["points"],
        )
        for axis in payload.get("axes", [])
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


class _ClientError(Exception):
    """A client-input error carrying its own HTTP status code."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status
