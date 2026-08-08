"""Negative API contracts required by the pre-hardware operations runbook.

These tests deliberately verify only guarantees already enforced by the current
reference service. They do not claim that TLS, global authorization, backup,
restore, approval durability, or onsite safe-state evidence exists.
"""

from __future__ import annotations

import ipaddress
import socket

import pytest

from tisl.service import (
    API_PREFIX,
    ROUTES,
    RunManager,
    make_server,
)


def test_every_http_route_is_versioned_and_has_policy() -> None:
    assert ROUTES
    for route in ROUTES:
        assert route.path == API_PREFIX or route.path.startswith(f"{API_PREFIX}/")
        assert route.effect
        assert route.idempotency
        assert route.safety_class
        assert route.role_policy


def test_no_http_operations_route_can_mutate_recovery_or_grant_approval() -> None:
    forbidden_segments = {
        "approval",
        "approvals",
        "backup",
        "clear",
        "grant",
        "reset",
        "restore",
    }
    violations: list[str] = []
    for route in ROUTES:
        literal_segments = {
            segment.lower()
            for segment in route.path.split("/")
            if segment and not segment.startswith("{")
        }
        if literal_segments & forbidden_segments:
            violations.append(f"{route.method} {route.path}")
    assert violations == []


def test_every_write_route_declares_effect_idempotency_and_safety() -> None:
    write_routes = [route for route in ROUTES if route.method != "GET"]
    assert write_routes
    for route in write_routes:
        assert route.effect != "read"
        assert route.idempotency not in {"", "not_applicable"}
        assert route.safety_class not in {"", "read_only"}


@pytest.mark.parametrize("host", ["0.0.0.0", "localhost", "localhost.example"])
def test_strict_local_only_server_refuses_non_numeric_loopback_bind(host: str) -> None:
    manager = RunManager(source_commit="pre-hardware-operations-contract")
    httpd = None
    try:
        with pytest.raises(ValueError, match="must bind to a numeric loopback address"):
            httpd = make_server(
                manager,
                host=host,
                port=0,
            )
    finally:
        if httpd is not None:
            httpd.server_close()


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_strict_local_only_server_accepts_loopback_hosts(host: str) -> None:
    httpd = make_server(
        RunManager(source_commit="pre-hardware-operations-contract"),
        host=host,
        port=0,
    )
    try:
        assert httpd.server_address[1] > 0
    finally:
        httpd.server_close()


def test_strict_local_only_server_never_resolves_hostnames(monkeypatch) -> None:
    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("strict bind must not resolve hostnames")

    monkeypatch.setattr(socket, "getaddrinfo", fail_if_called)
    with pytest.raises(ValueError, match="hostnames are not accepted"):
        make_server(
            RunManager(source_commit="pre-hardware-operations-contract"),
            host="localhost",
            port=0,
        )


def test_strict_local_only_server_closes_unexpected_bound_socket(monkeypatch) -> None:
    from tisl.service import app

    class BoundOutsideLoopback:
        server_address = (str(ipaddress.ip_address(0xC0000201)), 8410)
        closed = False

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def server_close(self) -> None:
            type(self).closed = True

    monkeypatch.setattr(app, "_BoundedThreadingHTTPServer", BoundOutsideLoopback)
    with pytest.raises(ValueError, match="bound socket must use a numeric loopback"):
        make_server(
            RunManager(source_commit="pre-hardware-operations-contract"),
            host="127.0.0.1",
            port=0,
        )
    assert BoundOutsideLoopback.closed is True
