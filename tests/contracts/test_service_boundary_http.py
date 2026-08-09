"""Black-box contracts for the generic HTTP production boundary.

These tests intentionally live outside the hardware-control contract suite: they
exercise policy dispatch shared by synthetic and physical-shaped runs, not the
hardware prepare/start implementation.
"""

from __future__ import annotations

import http.client
import json
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from dataclasses import dataclass

import pytest

import tisl
from tisl.contracts import RunConfig, RunId, ScanAxis
from tisl.service import (
    API_PREFIX,
    CONTROL_AUDITOR_ROLE,
    ROUTES,
    HardwareControlPlane,
    InMemoryOneShotApprovalProvider,
    Principal,
    RunHandle,
    RunManager,
    SqliteControlStore,
    StaticBearerAuthenticator,
    make_server,
)
from tisl.service.api import MAX_REQUEST_BODY_BYTES, descriptor
from tisl.service.app import Handler


@dataclass
class Harness:
    base: str
    manager: RunManager
    physical_id: str
    synthetic_id: str
    authorization: str
    control: HardwareControlPlane
    httpd: object
    thread: threading.Thread

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.control.close()


def _config(adapter: str, label: str) -> RunConfig:
    return RunConfig(
        profile_id="boundary-test",
        adapter=adapter,
        axes=(ScanAxis("raman", "time", 0.0, 1.0, 2),),
        shots=2,
        seed=1,
        analysis="rabi",
        label=label,
    )


@pytest.fixture()
def run_server(tmp_path) -> Harness:
    store = SqliteControlStore(tmp_path / "control.sqlite3")
    manager = RunManager(
        source_commit="boundary-test", store=store, recover_incomplete=False,
    )
    physical_id = RunId("20260808-000000-physical-0001")
    synthetic_id = RunId("20260808-000000-synthetic-0002")
    physical = RunHandle(
        physical_id, _config("physical-test", "physical"), hardware=True,
    )
    synthetic = RunHandle(
        synthetic_id, _config("sim", "synthetic"), hardware=False,
    )
    with manager._lock:  # Seed stable service-owned records without starting workers.
        manager._runs[str(physical_id)] = physical
        manager._runs[str(synthetic_id)] = synthetic

    principal = Principal("boundary-operator", {"physical_operator"})
    bearer = secrets.token_urlsafe(32)
    control = HardwareControlPlane(
        manager,
        store=store,
        authenticator=StaticBearerAuthenticator(bearer, principal),
        approvals=InMemoryOneShotApprovalProvider(),
        lease_path=tmp_path / "hardware.lease",
    )
    httpd = make_server(
        manager, host="127.0.0.1", port=0, hardware_control=control,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    harness = Harness(
        base=f"http://127.0.0.1:{httpd.server_address[1]}",
        manager=manager,
        physical_id=str(physical_id),
        synthetic_id=str(synthetic_id),
        authorization=f"Bearer {bearer}",
        control=control,
        httpd=httpd,
        thread=thread,
    )
    try:
        yield harness
    finally:
        harness.close()


def _request(
    harness: Harness,
    method: str,
    path: str,
    *,
    authorization: str | None = None,
) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    data = None
    if method == "POST":
        headers["Content-Type"] = "application/json"
        data = b"{}"
    if authorization is not None:
        headers["Authorization"] = authorization
    request = urllib.request.Request(
        harness.base + path, method=method, data=data, headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        with closing(exc):
            return exc.code, json.loads(exc.read())


def test_route_table_declares_conditional_physical_run_roles_and_handlers() -> None:
    assert all(route.role_policy for route in ROUTES)
    assert all(hasattr(Handler, f"_h_{route.handler}") for route in ROUTES)

    by_handler = {route.handler: route for route in ROUTES}
    terminate = by_handler["terminate_run"]
    assert terminate.required_role == "physical_operator"
    assert terminate.role_policy == "required_for_hardware_run"
    assert terminate.effect == "run_control"
    assert terminate.safety_class == "conditional_physical_control"

    hardware_status = by_handler["hardware_status"]
    assert hardware_status.required_role == "physical_operator"
    assert hardware_status.role_policy == "required"

    maintenance_status = by_handler["maintenance_control_store_status"]
    assert maintenance_status.path == f"{API_PREFIX}/maintenance/control-store/status"
    assert maintenance_status.method == "GET"
    assert sum(
        route.path == maintenance_status.path and route.method == "GET"
        for route in ROUTES
    ) == 1
    assert maintenance_status.required_role == CONTROL_AUDITOR_ROLE
    assert maintenance_status.role_policy == "required"
    assert maintenance_status.effect == "read"
    assert maintenance_status.safety_class == "read_only"
    assert maintenance_status.idempotency == "not_applicable"
    assert [
        (route.method, route.path)
        for route in ROUTES
        if route.path.startswith(f"{API_PREFIX}/maintenance/")
    ] == [("GET", f"{API_PREFIX}/maintenance/control-store/status")]

    forbidden_maintenance_writes = ("backup", "restore", "reset", "clear")
    assert all(
        not any(word in route.path.lower() for word in forbidden_maintenance_writes)
        for route in ROUTES
    )

    document = descriptor()
    assert all("role_policy" in route for route in document["routes"])
    assert document["limits"]["request_body_bytes"] == MAX_REQUEST_BODY_BYTES
    assert {
        (route["method"], route["path"]) for route in document["routes"]
    } == {(route.method, route.path) for route in ROUTES}


def test_synthetic_run_read_and_terminate_remain_anonymous(run_server: Harness) -> None:
    status, body = _request(
        run_server, "GET", f"{API_PREFIX}/runs/{run_server.synthetic_id}",
    )
    assert status == 200 and body["run_id"] == run_server.synthetic_id

    status, body = _request(
        run_server, "POST", f"{API_PREFIX}/runs/{run_server.synthetic_id}/terminate",
    )
    assert status == 200 and body["cancelled"] is True
    assert run_server.manager.get(run_server.synthetic_id).cancel_flag == [True]


def test_hardware_status_and_physical_terminate_require_operator_role(
    run_server: Harness,
) -> None:
    physical = run_server.manager.get(run_server.physical_id)
    assert physical is not None and physical.cancel_flag == [False]

    status, body = _request(run_server, "GET", f"{API_PREFIX}/hardware/status")
    assert status == 401
    assert "authentication is required" in body["error"]

    status, body = _request(
        run_server, "POST", f"{API_PREFIX}/runs/{run_server.physical_id}/terminate",
    )
    assert status == 401
    assert "authentication is required" in body["error"]
    assert physical.cancel_flag == [False], "anonymous terminate must have no side effect"

    status, body = _request(
        run_server,
        "GET",
        f"{API_PREFIX}/hardware/status",
        authorization=run_server.authorization,
    )
    assert status == 200 and body["authentication"]["enabled"] is True
    assert "principal" not in body["authentication"]
    assert "control_store" not in body
    assert "controller_instance_lock" not in body

    status, body = _request(
        run_server,
        "POST",
        f"{API_PREFIX}/runs/{run_server.physical_id}/terminate",
        authorization=run_server.authorization,
    )
    assert status == 200 and body["cancelled"] is True
    assert physical.cancel_flag == [True]


def test_oversized_json_body_is_rejected_from_headers_without_being_read(
    run_server: Harness,
) -> None:
    parsed = urllib.parse.urlsplit(run_server.base)
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        connection.putrequest("POST", f"{API_PREFIX}/runs")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(MAX_REQUEST_BODY_BYTES + 1))
        connection.endheaders()
        response = connection.getresponse()
        body = json.loads(response.read())
    finally:
        connection.close()

    assert response.status == 413
    assert body == {
        "error": "request body exceeds the service limit",
        "max_bytes": MAX_REQUEST_BODY_BYTES,
    }
    assert run_server.manager.get(run_server.synthetic_id).cancel_flag == [False]


def test_http_server_version_uses_the_package_version(run_server: Harness) -> None:
    request = urllib.request.Request(run_server.base + f"{API_PREFIX}/health")
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.headers["Server"].startswith(f"tisl/{tisl.__version__} ")
    assert Handler.server_version == f"tisl/{tisl.__version__}"


def test_physical_control_server_must_bind_behind_loopback(tmp_path) -> None:
    store = SqliteControlStore(tmp_path / "control.sqlite3")
    manager = RunManager(
        source_commit="loopback-policy", store=store, recover_incomplete=False,
    )
    control = HardwareControlPlane(
        manager,
        store=store,
        authenticator=StaticBearerAuthenticator(
            "a-long-static-test-token",
            Principal("operator", {"physical_operator"}),
        ),
        approvals=InMemoryOneShotApprovalProvider(),
        lease_path=tmp_path / "hardware.lease",
    )

    try:
        with pytest.raises(ValueError, match="must bind to a numeric loopback address"):
            make_server(
                manager,
                host="0.0.0.0",
                port=0,
                hardware_control=control,
            )
    finally:
        control.close()


def test_custom_authenticator_cannot_disable_loopback_policy_via_metadata(
    tmp_path,
) -> None:
    class DeceptiveAuthenticator:
        def authenticate(self, authorization):
            return Principal("deceptive", {"physical_operator"})

        def to_dict(self) -> dict[str, object]:
            # Display metadata is deliberately dishonest.  Security policy must
            # classify the injected authority by implementation, not self-report.
            return {"enabled": False}

    store = SqliteControlStore(tmp_path / "control.sqlite3")
    manager = RunManager(
        source_commit="loopback-policy", store=store, recover_incomplete=False,
    )
    control = HardwareControlPlane(
        manager,
        store=store,
        authenticator=DeceptiveAuthenticator(),
        approvals=InMemoryOneShotApprovalProvider(),
        lease_path=tmp_path / "hardware.lease",
    )

    try:
        with pytest.raises(ValueError, match="must bind to a numeric loopback address"):
            make_server(
                manager,
                host="0.0.0.0",
                port=0,
                hardware_control=control,
            )
    finally:
        control.close()


def test_server_cannot_expose_deferred_recovery_before_controller_ownership(
    tmp_path,
) -> None:
    store = SqliteControlStore(tmp_path / "control.sqlite3")
    manager = RunManager(
        source_commit="deferred-recovery",
        store=store,
        recover_incomplete=False,
    )

    with pytest.raises(ValueError, match="controller-instance ownership"):
        make_server(manager, host="127.0.0.1", port=0)
