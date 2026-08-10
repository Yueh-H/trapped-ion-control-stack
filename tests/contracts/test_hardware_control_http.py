"""Black-box contracts for the authenticated physical-control HTTP boundary.

Every HTTP assertion uses a real loopback socket.  The fake adapter is explicitly
non-synthetic and approval-required, but performs no external I/O.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tisl import registry
from tisl.contracts import (
    AdapterCapability,
    ClaimLevel,
    DeviceCapabilities,
    HardwareReadiness,
    HardwareSafetyDocuments,
    HardwareStopReport,
    LivePoint,
    RunConfig,
    ScanAxis,
    sha256_of,
)
from tisl.core import HardwareExecutionAdapter
from tisl.gui.api_client import ApiClient
from tisl.public_errors import GENERIC_INTERNAL_ERROR_MESSAGE
from tisl.service import API_PREFIX, ROUTES, RunCapacityError, RunManager, make_server
from tisl.service.app import Handler
from tisl.service.control_store_ops import verify_control_store
from tisl.service.hardware import (
    HardwareControlError,
    HardwareControlPlane,
    HardwareControllerInstanceLock,
    HardwareLeaseCoordinator,
)
from tisl.service.persistence import (
    CONTROL_STORE_TABLES,
    ControlStoreConflict,
    ControlStoreError,
    SqliteControlStore,
)
from tisl.service.security import (
    ApprovalError,
    CONTROL_AUDITOR_ROLE,
    DisabledAuthenticator,
    InMemoryOneShotApprovalProvider,
    Principal,
    StaticBearerAuthenticator,
)


ROOT = Path(__file__).resolve().parents[2]
TOKEN = "test-deployment-physical-operator-token"
OPERATOR = Principal("operator", {"physical_operator"})
AUDITOR = Principal("auditor", {CONTROL_AUDITOR_ROLE})
PHYSICAL_BODY: dict[str, Any] = {
    "profile_id": "physical-reference",
    "adapter": "physical-test",
    "label": "physical-http",
    "shots": 10,
    "seed": 7,
    "analysis": "linear",
    "axes": [
        {
            "block": "raman",
            "param": "time",
            "start": 0.0,
            "stop": 1.0,
            "points": 1,
        }
    ],
    "qubits": [0],
}


class MutableClock:
    def __init__(self, value: float = 1_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class FakePhysicalAdapter:
    """Injectable physical-shaped adapter with observable call boundaries."""

    name = "physical-test"
    resource_ids = ("trap-controller",)

    def __init__(self, clock: MutableClock) -> None:
        self.clock = clock
        self.state_revision = 1
        self.limits_document = {"max_amplitude": 0.1, "units": "normalized"}
        self.calibration_document = {"revision": 1, "source": "test-fixture"}
        self.command_manifest_document = {"commands": ["set", "measure"]}
        self.limits_sha256: str | None = None
        self.calibration_sha256: str | None = None
        self.command_manifest_sha256: str | None = None
        self.documents_device_id = "trap-controller"
        self.documents_config_sha256: str | None = None
        self.timeout_s = 30.0
        self.resource_ids = ("trap-controller",)
        self.capability_notes = ""
        self.stop_adapter = self.name
        self.stop_device_id = "trap-controller"
        self.stop_inhibited = True
        self.stop_safe_state_confirmed = True
        self.preflight_calls = 0
        self.execute_calls = 0
        self.safe_state_calls = 0
        self.emergency_stop_calls = 0
        self.execute_started = threading.Event()
        self.execute_release = threading.Event()
        self.execute_release.set()

    @property
    def capability(self) -> AdapterCapability:
        return AdapterCapability(
            adapter=self.name,
            max_claim_level=ClaimLevel.ELECTRICALLY_VERIFIED,
            requires_human_approval=True,
            synthetic=False,
            extra_limits=("fake physical adapter; no external instrument was contacted",),
        )

    @property
    def device_capabilities(self) -> DeviceCapabilities:
        return DeviceCapabilities(
            device_id="trap-controller",
            addressable_qubits=frozenset({0}),
            measurable_qubits=frozenset({0}),
            features=frozenset({"single_tone"}),
            notes=self.capability_notes,
        )

    def hardware_safety_documents(self, cfg) -> HardwareSafetyDocuments:
        return HardwareSafetyDocuments(
            device_id=self.documents_device_id,
            config_sha256=self.documents_config_sha256 or cfg.sha256(),
            limits=self.limits_document,
            calibration=self.calibration_document,
            command_manifest=self.command_manifest_document,
        )

    def hardware_preflight(self, cfg) -> HardwareReadiness:
        self.preflight_calls += 1
        documents = self.hardware_safety_documents(cfg)
        return HardwareReadiness(
            adapter=self.name,
            device_id="trap-controller",
            device_serial="TEST-SERIAL-001",
            firmware_version="test-1.0",
            state_revision=self.state_revision,
            acquired_at_s=self.clock(),
            max_age_s=30.0,
            capability_sha256=self.device_capabilities.sha256(),
            limits_sha256=self.limits_sha256 or documents.limits_sha256,
            calibration_sha256=(
                self.calibration_sha256 or documents.calibration_sha256
            ),
            command_manifest_sha256=(
                self.command_manifest_sha256 or documents.command_manifest_sha256
            ),
            interlock_ok=True,
            safe_state_ok=True,
            readback_ok=True,
        )

    def execution_timeout_s(self, _cfg) -> float:
        return self.timeout_s

    def execute(self, cfg, run_id, sink) -> None:
        self.execute_calls += 1
        self.execute_started.set()
        if not self.execute_release.wait(timeout=5):
            raise RuntimeError("test adapter was not released")
        dark = cfg.shots // 2
        sink(
            LivePoint(
                run_id=run_id,
                index=0,
                x=0.0,
                y=0.5,
                shots=cfg.shots,
                counts=(dark, cfg.shots - dark),
            )
        )

    def safe_state(self, _reason: str) -> HardwareStopReport:
        self.safe_state_calls += 1
        return self._stop_report("pipeline safe-state")

    def emergency_stop(self, _reason: str) -> HardwareStopReport:
        self.emergency_stop_calls += 1
        self.execute_release.set()
        return self._stop_report("software inhibit dispatched")

    def _stop_report(self, detail: str) -> HardwareStopReport:
        return HardwareStopReport(
            adapter=self.stop_adapter,
            device_id=self.stop_device_id,
            inhibited=self.stop_inhibited,
            safe_state_confirmed=self.stop_safe_state_confirmed,
            completed_at_s=self.clock(),
            detail=detail,
        )


assert isinstance(FakePhysicalAdapter(MutableClock()), HardwareExecutionAdapter)


@dataclass
class SocketHarness:
    base: str
    manager: RunManager
    adapter: FakePhysicalAdapter
    store: SqliteControlStore
    approvals: InMemoryOneShotApprovalProvider
    control: HardwareControlPlane
    clock: MutableClock
    httpd: Any
    thread: threading.Thread
    token: str = TOKEN

    def close(self) -> None:
        self.adapter.execute_release.set()
        for handle in self.manager.list_runs():
            active = self.manager.get(str(handle["run_id"]))
            if active is not None and active.thread is not None:
                active.thread.join(timeout=5)
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        if self.control is not None:
            try:
                self.control.close()
            except HardwareControlError:
                # Fault-injection tests deliberately retain unsafe leases.  Production
                # has no force-unlock API; the test process performs explicit raw
                # cleanup only after every worker has settled.
                if self.manager.active_hardware():
                    raise
                with self.control._run_leases_lock:
                    retained = tuple(self.control._open_run_leases.values())
                for lease in retained:
                    self.control._release_run_lease(lease)
                if (
                    self.control._audit_integrity_failed.is_set()
                    or self.control._durable_inhibit_failed.is_set()
                    or self.control._settlement_metadata_failed.is_set()
                ):
                    self.control.controller_instance.release()
                    self.control._closed = True
                elif retained:
                    self.control.close()
                else:
                    raise


@pytest.fixture()
def server_factory(tmp_path: Path):
    harnesses: list[SocketHarness] = []
    sequence = 0

    def start(*, authenticator: object | None = None) -> SocketHarness:
        nonlocal sequence
        sequence += 1
        clock = MutableClock()
        adapter = FakePhysicalAdapter(clock)
        store = SqliteControlStore(tmp_path / f"control-{sequence}.sqlite3", now=clock)

        def resolve(adapter_id: str):
            return adapter if adapter_id == adapter.name else registry.get(adapter_id)

        manager = RunManager(
            source_commit="hardware-http-test",
            adapter_resolver=resolve,
            store=store,
            wall_clock=clock,
            recover_incomplete=False,
        )
        approvals = InMemoryOneShotApprovalProvider(clock=clock)
        selected_authenticator = authenticator or StaticBearerAuthenticator(TOKEN, OPERATOR)
        control = HardwareControlPlane(
            manager,
            store=store,
            authenticator=selected_authenticator,  # type: ignore[arg-type]
            approvals=approvals,
            lease_path=tmp_path / f"controller-{sequence}.lease",
            clock=clock,
        )
        httpd = make_server(
            manager,
            host="127.0.0.1",
            port=0,
            hardware_control=control,
        )
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        harness = SocketHarness(
            base=f"http://127.0.0.1:{httpd.server_address[1]}",
            manager=manager,
            adapter=adapter,
            store=store,
            approvals=approvals,
            control=control,
            clock=clock,
            httpd=httpd,
            thread=thread,
        )
        harnesses.append(harness)
        return harness

    try:
        yield start
    finally:
        for harness in reversed(harnesses):
            harness.close()


def request(
    harness: SocketHarness,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    token: str | None = TOKEN,
) -> tuple[int, Any]:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = None if method == "GET" else json.dumps(payload or {}).encode("utf-8")
    outbound = urllib.request.Request(
        harness.base + path,
        data=data,
        method=method,
        headers=headers,
    )
    with urllib.request.urlopen(outbound, timeout=5) as response:
        return response.status, json.loads(response.read())


def rejected(
    harness: SocketHarness,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    token: str | None = TOKEN,
) -> tuple[int, dict[str, Any]]:
    with pytest.raises(urllib.error.HTTPError) as caught:
        request(harness, method, path, payload, token=token)
    with closing(caught.value) as response:
        return response.code, json.loads(response.read())


def prepare(harness: SocketHarness, body: dict[str, Any] | None = None) -> dict[str, Any]:
    status, plan = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/prepare",
        body or PHYSICAL_BODY,
    )
    assert status == 200
    return plan


def grant(harness: SocketHarness, plan_sha256: str, *, ttl_s: float = 10.0) -> str:
    return harness.approvals.grant(
        plan_sha256=plan_sha256,
        principal=OPERATOR,
        expires_at=harness.clock() + ttl_s,
    )


@pytest.mark.parametrize(
    ("method_name", "http_method", "path", "payload"),
    [
        ("status", "GET", f"{API_PREFIX}/hardware/status", None),
        (
            "prepare",
            "POST",
            f"{API_PREFIX}/hardware/runs/prepare",
            PHYSICAL_BODY,
        ),
        (
            "start",
            "POST",
            f"{API_PREFIX}/hardware/runs/start",
            {
                "plan_sha256": "a" * 64,
                "approval_id": "unexpected-route-probe",
                "idempotency_key": "unexpected-route-probe",
            },
        ),
        (
            "software_inhibit",
            "POST",
            f"{API_PREFIX}/hardware/software-inhibit",
            {"reason": "unexpected route probe"},
        ),
    ],
)
def test_unexpected_hardware_route_exceptions_are_redacted_http_500(
    server_factory,
    monkeypatch,
    method_name: str,
    http_method: str,
    path: str,
    payload: dict[str, Any] | None,
) -> None:
    harness = server_factory()
    private_detail = "token=synthetic-route-probe host=private.invalid /srv/control.sock"

    def fail(*_args, **_kwargs):
        raise RuntimeError(private_detail)

    monkeypatch.setattr(harness.control, method_name, fail)
    code, response = rejected(harness, http_method, path, payload)

    assert code == 500
    assert response == {"error": GENERIC_INTERNAL_ERROR_MESSAGE}
    assert private_detail not in json.dumps(response)


def weaken_idempotency_schema(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(
            """
            ALTER TABLE idempotency RENAME TO idempotency_original;
            CREATE TABLE idempotency (
                principal TEXT NOT NULL,
                request_key TEXT NOT NULL,
                request_sha256 TEXT NOT NULL,
                status TEXT NOT NULL,
                response_json TEXT,
                created_at_s REAL NOT NULL,
                updated_at_s REAL NOT NULL
            );
            INSERT INTO idempotency SELECT * FROM idempotency_original;
            DROP TABLE idempotency_original;
            """
        )


def delete_sqlite_sequence_schema(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        schema_version = int(
            connection.execute("PRAGMA schema_version").fetchone()[0]
        )
        connection.execute("PRAGMA writable_schema = ON")
        cursor = connection.execute(
            "DELETE FROM sqlite_schema "
            "WHERE type = 'table' AND name = 'sqlite_sequence'"
        )
        assert cursor.rowcount == 1
        connection.execute(f"PRAGMA schema_version = {schema_version + 1}")
        connection.execute("PRAGMA writable_schema = OFF")
        connection.commit()


def start_body(plan: dict[str, Any], approval_id: str, key: str) -> dict[str, str]:
    return {
        "plan_sha256": plan["plan_sha256"],
        "approval_id": approval_id,
        "idempotency_key": key,
    }


def wait_done(harness: SocketHarness, run_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        _status, run = request(
            harness,
            "GET",
            f"{API_PREFIX}/runs/{run_id}",
            token=None,
        )
        if run["done"]:
            return run
        time.sleep(0.01)
    pytest.fail(f"run {run_id} did not settle")


def control_plane_subprocess(
    store_path: Path,
    lease_path: Path,
) -> subprocess.CompletedProcess[str]:
    script = """
import sys
from tisl.service import DisabledAuthenticator, InMemoryOneShotApprovalProvider, RunManager
from tisl.service.hardware import HardwareControlError, HardwareControlPlane
from tisl.service.persistence import SqliteControlStore
store = SqliteControlStore(sys.argv[1])
manager = RunManager(
    source_commit='controller-contender', store=store, recover_incomplete=False,
)
print('ready', flush=True)
try:
    control = HardwareControlPlane(
        manager,
        store=store,
        authenticator=DisabledAuthenticator(),
        approvals=InMemoryOneShotApprovalProvider(),
        lease_path=sys.argv[2],
    )
except HardwareControlError:
    print('blocked', flush=True)
else:
    print('acquired', flush=True)
    control.close()
"""
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(ROOT / "src"), environment.get("PYTHONPATH", "")) if part
    )
    command = [sys.executable, "-c", script, str(store_path), str(lease_path)]
    return subprocess.run(
        command,
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_route_policy_is_complete_and_physical_handlers_exist() -> None:
    route_keys = [(route.method, route.path) for route in ROUTES]
    assert len(route_keys) == len(set(route_keys))
    assert all(hasattr(Handler, f"_h_{route.handler}") for route in ROUTES)
    assert all(route.effect and route.idempotency and route.safety_class for route in ROUTES)

    physical = [route for route in ROUTES if route.effect == "physical_control"]
    assert {route.path for route in physical} == {
        f"{API_PREFIX}/hardware/runs/prepare",
        f"{API_PREFIX}/hardware/runs/start",
        f"{API_PREFIX}/hardware/software-inhibit",
    }
    assert all(route.required_role == "physical_operator" for route in physical)
    assert all(route.safety_class == "physical_control" for route in physical)
    assert all("grant" not in route.path and "approval" not in route.path for route in ROUTES)


def test_missing_control_plane_is_503(tmp_path: Path) -> None:
    manager = RunManager(source_commit="disabled-test")
    httpd = make_server(manager, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    dummy = SocketHarness(
        base=f"http://127.0.0.1:{httpd.server_address[1]}",
        manager=manager,
        adapter=FakePhysicalAdapter(MutableClock()),
        store=SqliteControlStore(tmp_path / "unused.sqlite3"),
        approvals=InMemoryOneShotApprovalProvider(),
        control=None,  # type: ignore[arg-type]
        clock=MutableClock(),
        httpd=httpd,
        thread=thread,
    )
    try:
        code, body = rejected(
            dummy, "GET", f"{API_PREFIX}/hardware/status", token=None,
        )
        assert code == 503
        assert body == {
            "error": "authenticated control services are disabled on this server",
        }
    finally:
        dummy.close()


def test_control_plane_requires_run_manager_to_share_exact_control_store(tmp_path: Path) -> None:
    manager_store = SqliteControlStore(tmp_path / "manager.sqlite3")
    manager = RunManager(source_commit="store-invariant", store=manager_store)
    different_store = SqliteControlStore(tmp_path / "control.sqlite3")

    with pytest.raises(ValueError, match="must share the same SqliteControlStore"):
        HardwareControlPlane(
            manager,
            store=different_store,
            authenticator=DisabledAuthenticator(),
            approvals=InMemoryOneShotApprovalProvider(),
            lease_path=tmp_path / "controller.lease",
        )

    assert manager.control_store is manager_store


def test_control_plane_requires_recovery_to_be_deferred_until_instance_lock(
    tmp_path: Path,
) -> None:
    store = SqliteControlStore(tmp_path / "control.sqlite3")
    manager = RunManager(source_commit="unsafe-recovery-order", store=store)

    with pytest.raises(ValueError, match="recover_incomplete=False"):
        HardwareControlPlane(
            manager,
            store=store,
            authenticator=DisabledAuthenticator(),
            approvals=InMemoryOneShotApprovalProvider(),
            lease_path=tmp_path / "controller.lease",
        )


def test_startup_audit_tamper_is_rejected_and_durably_inhibited(
    tmp_path: Path,
) -> None:
    store_path = tmp_path / "tampered-startup.sqlite3"
    lease_path = tmp_path / "tampered-startup.lease"
    store = SqliteControlStore(store_path)
    store.append_audit(
        principal="startup-secret-principal",
        action="startup.test",
        target="controller",
        payload={"secret_audit_payload": "must-not-be-returned"},
    )
    with closing(sqlite3.connect(store_path)) as connection, connection:
        connection.execute(
            "UPDATE audit_log SET payload_json = ? WHERE sequence = 1",
            (json.dumps({"tampered": True}),),
        )
        connection.commit()

    blocked = control_plane_subprocess(store_path, lease_path)

    assert blocked.returncode == 0, blocked.stdout + blocked.stderr
    assert blocked.stdout.splitlines() == ["ready", "blocked"]
    with closing(sqlite3.connect(store_path)) as connection, connection:
        inhibit = json.loads(connection.execute(
            "SELECT value_json FROM control_state "
            "WHERE key = 'software_inhibit'"
        ).fetchone()[0])
    assert inhibit["latched"] is True
    assert inhibit["latched_by"] == "system:audit-integrity"
    with pytest.raises(ControlStoreError, match="audit"):
        SqliteControlStore(store_path).verify_audit()


def test_disabled_missing_wrong_and_underprivileged_auth_fail_closed(server_factory) -> None:
    disabled = server_factory(authenticator=DisabledAuthenticator())
    code, _body = rejected(
        disabled, "GET", f"{API_PREFIX}/hardware/status", token=None,
    )
    assert code == 401

    enabled = server_factory()
    assert rejected(enabled, "GET", f"{API_PREFIX}/hardware/status", token=None)[0] == 401
    assert rejected(enabled, "GET", f"{API_PREFIX}/hardware/status", token="wrong")[0] == 401

    viewer = Principal("viewer", {"viewer"})
    underprivileged = server_factory(
        authenticator=StaticBearerAuthenticator(TOKEN, viewer),
    )
    code, body = rejected(
        underprivileged, "GET", f"{API_PREFIX}/hardware/status",
    )
    assert code == 403
    assert "lacks required role" in body["error"]


def test_maintenance_role_is_checked_before_control_store_inspection(
    server_factory, monkeypatch,
) -> None:
    calls = 0

    def must_not_run(_path):
        nonlocal calls
        calls += 1
        raise AssertionError("unauthorized requests must not inspect the control store")

    fake_ops = types.ModuleType("tisl.service.control_store_ops")
    fake_ops.verify_control_store = must_not_run  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tisl.service.control_store_ops", fake_ops)

    auditor = server_factory(
        authenticator=StaticBearerAuthenticator(TOKEN, AUDITOR),
    )
    code, body = rejected(
        auditor,
        "GET",
        f"{API_PREFIX}/maintenance/control-store/status",
        token=None,
    )
    assert code == 401
    assert body == {"error": "authentication is required"}

    operator = server_factory()
    code, body = rejected(
        operator,
        "GET",
        f"{API_PREFIX}/maintenance/control-store/status",
    )
    assert code == 403
    assert f"lacks required role '{CONTROL_AUDITOR_ROLE}'" in body["error"]
    assert calls == 0


def test_maintenance_inspection_failure_is_sanitized(
    server_factory, monkeypatch,
) -> None:
    sensitive = "/private/control.sqlite3 bearer-secret audit payload"

    def fail_inspection(_path):
        raise RuntimeError(sensitive)

    fake_ops = types.ModuleType("tisl.service.control_store_ops")
    fake_ops.verify_control_store = fail_inspection  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tisl.service.control_store_ops", fake_ops)
    harness = server_factory(
        authenticator=StaticBearerAuthenticator(TOKEN, AUDITOR),
    )

    code, body = rejected(
        harness,
        "GET",
        f"{API_PREFIX}/maintenance/control-store/status",
    )

    assert code == 503
    assert body == {"error": "control store inspection is unavailable"}
    assert sensitive not in json.dumps(body)


def test_authorized_auditor_receives_only_the_public_inspection_shape(
    server_factory, monkeypatch,
) -> None:
    inspected: list[Path] = []
    public = {
        "valid": True,
        "verified": True,
        "reachable": True,
        "degraded": False,
        "kind": "database",
        "schema_version": 1,
        "full": False,
        "checks": {
            "quick_check": True,
            "integrity_check": None,
            "foreign_keys": True,
            "audit": True,
            "manifest": None,
        },
        "audit": {"valid": True, "entries": 0, "head_sha256": "0" * 64},
        "durable_inhibit": {"available": True, "latched": False},
        "runs": {"active": 0, "row_counts": {}},
        "storage": {
            "database_bytes": 0,
            "wal_bytes": 0,
            "shm_bytes": 0,
            "total_bytes": 0,
            "filesystem_free_bytes": 0,
        },
        "errors": [],
    }

    class Inspection:
        def to_public_dict(self) -> dict[str, Any]:
            return public

    def inspect(path: Path) -> Inspection:
        inspected.append(path)
        return Inspection()

    fake_ops = types.ModuleType("tisl.service.control_store_ops")
    fake_ops.verify_control_store = inspect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tisl.service.control_store_ops", fake_ops)
    harness = server_factory(
        authenticator=StaticBearerAuthenticator(TOKEN, AUDITOR),
    )

    status, body = request(
        harness,
        "GET",
        f"{API_PREFIX}/maintenance/control-store/status",
    )

    assert status == 200
    assert body == public
    assert inspected == [harness.store.path]
    assert str(harness.store.path) not in json.dumps(body)


def test_real_maintenance_status_is_fixed_shape_and_contains_no_sensitive_data(
    server_factory,
) -> None:
    harness = server_factory(
        authenticator=StaticBearerAuthenticator(TOKEN, AUDITOR),
    )

    status, body = request(
        harness,
        "GET",
        f"{API_PREFIX}/maintenance/control-store/status",
    )

    assert status == 200
    assert set(body) == {
        "valid",
        "verified",
        "reachable",
        "degraded",
        "kind",
        "schema_version",
        "full",
        "checks",
        "audit",
        "durable_inhibit",
        "runs",
        "storage",
        "errors",
    }
    assert set(body["checks"]) == {
        "quick_check", "integrity_check", "foreign_keys", "audit", "manifest",
    }
    assert set(body["audit"]) == {"valid", "entries", "head_sha256"}
    assert set(body["durable_inhibit"]) == {"available", "latched"}
    assert set(body["runs"]) == {"active", "row_counts"}
    assert set(body["storage"]) == {
        "database_bytes", "wal_bytes", "shm_bytes", "total_bytes",
        "filesystem_free_bytes",
    }
    assert set(body["runs"]["row_counts"]) == set(CONTROL_STORE_TABLES)
    assert body["valid"] is True
    assert body["verified"] is True
    assert body["degraded"] is False
    assert body["errors"] == []

    encoded = json.dumps(body, sort_keys=True)
    assert str(harness.store.path) not in encoded
    assert str(harness.control.controller_instance.path) not in encoded
    for forbidden in (
        AUDITOR.identity,
        OPERATOR.identity,
        TOKEN,
        "latched_by",
        "reason",
        "payload_json",
        "config_json",
        "snapshot_json",
        "response_json",
        "approval_id",
        "idempotency_key",
    ):
        assert forbidden not in encoded


def test_audit_tamper_is_a_degraded_200_without_audit_payload(
    server_factory,
) -> None:
    harness = server_factory(
        authenticator=StaticBearerAuthenticator(TOKEN, AUDITOR),
    )
    fixture_principal = "sensitive-audit-principal"
    fixture_payload = "sensitive-run-config"
    harness.store.append_audit(
        principal=fixture_principal,
        action="maintenance.test",
        target="control-store",
        payload={"run_config": fixture_payload},
    )
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        connection.execute(
            "UPDATE audit_log SET payload_json = ? WHERE sequence = 1",
            (json.dumps({"tampered": True}),),
        )
        connection.commit()

    status, body = request(
        harness,
        "GET",
        f"{API_PREFIX}/maintenance/control-store/status",
    )

    assert status == 200
    assert body["valid"] is False
    assert body["degraded"] is True
    assert body["checks"]["audit"] is False
    assert body["audit"]["valid"] is False
    assert body["errors"] == [{
        "code": "audit_hash_chain_failed",
        "message": "audit hash chain failed",
    }]
    encoded = json.dumps(body, sort_keys=True)
    assert fixture_principal not in encoded
    assert fixture_payload not in encoded
    assert "tampered" not in encoded


def test_hardware_status_remains_available_when_audit_verification_fails(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()

    sensitive = "injected audit payload that must not escape"

    def fail_audit_verification():
        raise RuntimeError(sensitive)

    monkeypatch.setattr(harness.store, "verify_audit", fail_audit_verification)
    status, body = request(
        harness, "GET", f"{API_PREFIX}/hardware/status",
    )

    assert status == 200
    assert body["active_hardware_runs"] == []
    assert body["volatile_inhibit"]["latched"] is True
    assert body["software_inhibit"]["latched"] is True
    assert body["persistence_error"] is None
    assert body["audit"] == {"valid": False, "verified": False}
    assert body["audit_error"] == "audit integrity verification failed"
    assert body["audit_integrity_failure"] is True
    assert body["degraded"] is True
    assert sensitive not in json.dumps(body)


def test_prepare_audit_failure_latches_and_touches_no_adapter(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    sensitive = "secret PREPARE audit payload"

    def fail_audit_verification():
        raise RuntimeError(sensitive)

    monkeypatch.setattr(harness.store, "verify_audit", fail_audit_verification)
    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/prepare",
        PHYSICAL_BODY,
    )

    assert code == 409
    assert body == {
        "error": "audit integrity verification failed; physical PREPARE is disabled",
    }
    assert sensitive not in json.dumps(body)
    assert harness.adapter.preflight_calls == 0
    assert harness.adapter.execute_calls == 0
    assert harness.store.inhibit_status()["latched"] is True
    assert harness.control._audit_integrity_failed.is_set()


def test_start_audit_failure_consumes_no_approval_and_executes_nothing(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    sensitive = "secret START audit payload"

    def fail_audit_verification():
        raise RuntimeError(sensitive)

    monkeypatch.setattr(harness.store, "verify_audit", fail_audit_verification)
    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "audit-failed-start"),
    )

    assert code == 409
    assert body == {
        "error": "audit integrity verification failed; physical START is disabled",
    }
    assert sensitive not in json.dumps(body)
    assert harness.adapter.preflight_calls == 1
    assert harness.adapter.execute_calls == 0
    with harness.control._run_leases_lock:
        assert harness.control._open_run_leases == {}
    approval = harness.approvals.consume(
        approval_id,
        plan_sha256=plan["plan_sha256"],
        principal=OPERATOR,
    )
    assert approval.plan_sha256 == plan["plan_sha256"]


def test_start_authorization_audit_failure_is_post_approval_and_pre_intent(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    original_append_audit = harness.store.append_audit

    def fail_start_authorized_audit(**kwargs):
        if kwargs["action"] == "hardware.run.start_authorized":
            raise RuntimeError("sensitive injected authorization audit failure")
        return original_append_audit(**kwargs)

    monkeypatch.setattr(harness.store, "append_audit", fail_start_authorized_audit)
    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "start-authorized-audit-failure"),
    )

    assert code == 409
    assert body == {
        "error": "hardware START authorization audit could not be persisted",
    }
    assert "sensitive" not in json.dumps(body)
    with pytest.raises(ApprovalError, match="already consumed"):
        harness.approvals.consume(
            approval_id,
            plan_sha256=plan["plan_sha256"],
            principal=OPERATOR,
        )
    assert harness.manager.list_runs() == []
    assert harness.manager.active_hardware() == []
    assert (
        harness.adapter.execute_calls,
        harness.adapter.safe_state_calls,
        harness.adapter.emergency_stop_calls,
    ) == (0, 0, 0)
    with harness.control._run_leases_lock:
        assert harness.control._open_run_leases == {}
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        assert connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM idempotency").fetchone()[0] == 0
        actions = {
            row[0]
            for row in connection.execute("SELECT action FROM audit_log").fetchall()
        }
    assert "hardware.run.start_authorized" not in actions
    assert "hardware.run.settled" not in actions
    assert harness.store.inhibit_status()["latched"] is True
    with pytest.raises(HardwareControlError, match="ownership was retained"):
        harness.control.close()
    assert harness.control.controller_instance._fd is not None


def test_start_audit_and_durable_latch_failure_remain_volatile_and_sticky(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])

    def fail_audit_verification():
        raise RuntimeError("secret corrupted audit row")

    def fail_latch(**_kwargs):
        raise RuntimeError("secret durable latch failure")

    monkeypatch.setattr(harness.store, "verify_audit", fail_audit_verification)
    monkeypatch.setattr(harness.store, "latch_inhibit", fail_latch)
    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "audit-and-latch-failed"),
    )

    assert code == 409
    assert "secret" not in json.dumps(body)
    assert harness.adapter.execute_calls == 0
    assert harness.store.inhibit_status() == {"latched": False}
    status = harness.control.status()
    assert status["volatile_inhibit"]["latched"] is True
    assert status["audit_integrity_failure"] is True
    assert status["durable_inhibit_failure"] is True
    assert status["degraded"] is True
    assert "secret" not in json.dumps(status)
    with pytest.raises(HardwareControlError, match="ownership was retained"):
        harness.control.close()
    assert harness.control.controller_instance._fd is not None
    approval = harness.approvals.consume(
        approval_id,
        plan_sha256=plan["plan_sha256"],
        principal=OPERATOR,
    )
    assert approval.plan_sha256 == plan["plan_sha256"]


def test_deleted_inhibit_row_blocks_start_without_consuming_approval(
    server_factory,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    harness.store.latch_inhibit(
        principal="sensitive-principal", reason="sensitive durable latch",
    )
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        connection.execute(
            "DELETE FROM control_state WHERE key = 'software_inhibit'"
        )
        connection.commit()

    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "deleted-inhibit-row"),
    )

    assert code == 409
    assert body == {
        "error": "audit integrity verification failed; physical START is disabled",
    }
    assert "sensitive" not in json.dumps(body)
    assert harness.adapter.preflight_calls == 1
    assert harness.adapter.execute_calls == 0
    approval = harness.approvals.consume(
        approval_id,
        plan_sha256=plan["plan_sha256"],
        principal=OPERATOR,
    )
    assert approval.plan_sha256 == plan["plan_sha256"]


@pytest.mark.parametrize("operation", ["PREPARE", "START"])
def test_mutated_required_schema_blocks_hardware_with_zero_side_effects(
    server_factory, operation: str,
) -> None:
    harness = server_factory()
    plan = prepare(harness) if operation == "START" else None
    approval_id = (
        grant(harness, plan["plan_sha256"])
        if plan is not None else None
    )
    preflight_before = harness.adapter.preflight_calls
    weaken_idempotency_schema(harness.store.path)

    if operation == "PREPARE":
        code, body = rejected(
            harness,
            "POST",
            f"{API_PREFIX}/hardware/runs/prepare",
            PHYSICAL_BODY,
        )
    else:
        assert plan is not None and approval_id is not None
        code, body = rejected(
            harness,
            "POST",
            f"{API_PREFIX}/hardware/runs/start",
            start_body(plan, approval_id, "mutated-schema-start"),
        )

    assert code == 409
    assert body == {
        "error": (
            "audit integrity verification failed; "
            f"physical {operation} is disabled"
        ),
    }
    assert harness.adapter.preflight_calls == preflight_before
    assert harness.adapter.execute_calls == 0
    if plan is not None and approval_id is not None:
        approval = harness.approvals.consume(
            approval_id,
            plan_sha256=plan["plan_sha256"],
            principal=OPERATOR,
        )
        assert approval.plan_sha256 == plan["plan_sha256"]


def test_missing_required_sqlite_sequence_fails_every_control_gate(
    server_factory,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    preflight_before = harness.adapter.preflight_calls
    valid = verify_control_store(harness.store.path)
    assert valid.valid is True
    assert "sqlite_sequence" not in CONTROL_STORE_TABLES
    assert "sqlite_sequence" not in valid.row_counts

    delete_sqlite_sequence_schema(harness.store.path)

    with pytest.raises(ControlStoreError, match="schema does not match"):
        SqliteControlStore(harness.store.path)
    with pytest.raises(ControlStoreError, match="schema does not match"):
        harness.store.verify_audit()
    offline = verify_control_store(harness.store.path)
    assert offline.valid is False
    assert {
        error["code"] for error in offline.to_public_dict()["errors"]
    } >= {"schema_definition_mismatch"}

    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "missing-sqlite-sequence"),
    )

    assert code == 409
    assert body == {
        "error": "audit integrity verification failed; physical START is disabled",
    }
    assert harness.adapter.preflight_calls == preflight_before
    assert harness.adapter.execute_calls == 0
    approval = harness.approvals.consume(
        approval_id,
        plan_sha256=plan["plan_sha256"],
        principal=OPERATOR,
    )
    assert approval.plan_sha256 == plan["plan_sha256"]


def test_ordinary_runs_reject_physical_adapter_without_touching_it(server_factory) -> None:
    harness = server_factory()

    code, body = rejected(harness, "POST", f"{API_PREFIX}/runs", PHYSICAL_BODY, token=None)

    assert code == 409
    assert "cannot use POST /runs" in body["error"]
    assert (harness.adapter.preflight_calls, harness.adapter.execute_calls) == (0, 0)


def test_physical_capacity_rejection_has_no_start_side_effects(server_factory) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    preflight_before = harness.adapter.preflight_calls
    filler = RunConfig(
        profile_id="capacity-filler",
        adapter="sim",
        axes=(ScanAxis("raman", "time", 0.0, 1.0, 10_000),),
        shots=1,
        qubits=(0,),
        analysis="linear",
        label="capacity-filler",
    )
    first = harness.manager._reserve_admission(filler)
    second = harness.manager._reserve_admission(filler)
    try:
        with pytest.raises(RunCapacityError, match="active run/work capacity"):
            harness.control.start(
                plan_sha256=plan["plan_sha256"],
                approval_id=approval_id,
                idempotency_key="capacity-side-effect-free",
                principal=OPERATOR,
                now="20260808-120000",
            )
    finally:
        harness.manager._release_admission(second)
        harness.manager._release_admission(first)

    assert harness.adapter.preflight_calls == preflight_before
    assert harness.control.status()["open_run_leases"] == 0
    assert harness.manager.active_hardware() == []
    assert harness.store.load_run_rows() == []
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        assert connection.execute("SELECT COUNT(*) FROM idempotency").fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM audit_log "
            "WHERE action = 'hardware.run.start_authorized'"
        ).fetchone()[0] == 0
    # Capacity rejection occurred before consuming the one-shot approval.
    approval = harness.approvals.consume(
        approval_id,
        plan_sha256=plan["plan_sha256"],
        principal=OPERATOR,
    )
    assert approval.plan_sha256 == plan["plan_sha256"]


def test_unsupported_qubit_is_rejected_before_hardware_preflight(server_factory) -> None:
    harness = server_factory()
    body = {**PHYSICAL_BODY, "qubits": [1]}

    code, response = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/prepare",
        body,
    )

    assert code == 409
    assert "cannot address qubits [1]" in response["error"]
    assert (harness.adapter.preflight_calls, harness.adapter.execute_calls) == (0, 0)


def test_prepare_grant_start_persists_control_events_and_caps_claim(server_factory) -> None:
    harness = server_factory()
    plan = prepare(harness)
    assert plan["prepared_by"] == OPERATOR.identity
    assert plan["claim_ceiling"] == "electrically_verified"
    assert plan["safety_documents"]["config_sha256"] == plan["config_sha256"]
    assert plan["safety_documents"]["device_id"] == "trap-controller"
    approval_id = grant(harness, plan["plan_sha256"])

    status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "happy-start"),
    )
    assert status == 202
    assert started["idempotent_replay"] is False

    run = wait_done(harness, started["run_id"])
    assert run["terminal_state"] == "completed"
    assert run["evidence"]["claim_level"] == "implemented"
    assert run["evidence"]["lane"]["max_claim_level"] == "electrically_verified"
    assert run["evidence"]["hardware_claim_eligible"] is False
    assert harness.adapter.preflight_calls == 3
    assert harness.adapter.safe_state_calls == 1

    _status, events = request(
        harness,
        "GET",
        f"{API_PREFIX}/runs/{started['run_id']}/events",
        token=None,
    )
    event_types = [event["event_type"] for event in events]
    assert "hardware_readiness" in event_types
    assert "hardware_safe_state" in event_types
    assert event_types.index("hardware_readiness") < event_types.index("hardware_safe_state")


def test_physical_snapshots_bind_exact_request_and_plan_but_synthetic_does_not(
    server_factory,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    key = "provenance-bound-start"
    expected_request_sha256 = sha256_of({
        "principal": OPERATOR.identity,
        "plan_sha256": plan["plan_sha256"],
        "idempotency_key": key,
    })
    harness.adapter.execute_release.clear()

    status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, grant(harness, plan["plan_sha256"]), key),
    )

    assert status == 202
    assert set(started) == {
        "run_id", "plan_sha256", "idempotent_replay", "execution_timeout_s",
    }
    assert started["idempotent_replay"] is False
    assert harness.adapter.execute_started.wait(timeout=5)
    active_row = next(
        row for row in harness.store.load_run_rows()
        if row["run_id"] == started["run_id"]
    )
    assert active_row["status"] == "active"
    assert active_row["snapshot"]["control_request_sha256"] == expected_request_sha256
    assert active_row["snapshot"]["control_plan_sha256"] == plan["plan_sha256"]
    assert active_row["snapshot"]["principal"] == OPERATOR.identity
    assert active_row["snapshot"]["synthetic"] is False
    assert active_row["snapshot"]["effective_config_sha256"] == plan["config_sha256"]
    active_public = harness.manager.get(started["run_id"])
    assert active_public is not None
    assert {
        "principal", "synthetic", "effective_config_sha256",
    }.isdisjoint(active_public.to_dict())

    harness.adapter.execute_release.set()
    terminal = wait_done(harness, started["run_id"])
    assert terminal["control_request_sha256"] == expected_request_sha256
    assert terminal["control_plan_sha256"] == plan["plan_sha256"]
    terminal_row = next(
        row for row in harness.store.load_run_rows()
        if row["run_id"] == started["run_id"]
    )
    assert terminal_row["snapshot"]["control_request_sha256"] == expected_request_sha256
    assert terminal_row["snapshot"]["control_plan_sha256"] == plan["plan_sha256"]
    assert terminal_row["snapshot"]["principal"] == OPERATOR.identity
    assert terminal_row["snapshot"]["synthetic"] is False
    assert terminal_row["snapshot"]["effective_config_sha256"] == plan["config_sha256"]
    assert {
        "principal", "synthetic", "effective_config_sha256",
    }.isdisjoint(terminal)

    synthetic_body = {
        "profile_id": "rabi_time_scan",
        "adapter": "sim",
        "label": "synthetic-provenance-negative",
        "shots": 10,
        "seed": 7,
        "analysis": "rabi",
        "axes": [{
            "block": "raman",
            "param": "time",
            "start": 0.0,
            "stop": 1.0,
            "points": 2,
        }],
    }
    synthetic_status, synthetic_started = request(
        harness, "POST", f"{API_PREFIX}/runs", synthetic_body, token=None,
    )
    assert synthetic_status == 202
    synthetic = wait_done(harness, synthetic_started["run_id"])
    assert "control_request_sha256" not in synthetic
    assert "control_plan_sha256" not in synthetic
    synthetic_row = next(
        row for row in harness.store.load_run_rows()
        if row["run_id"] == synthetic_started["run_id"]
    )
    assert "control_request_sha256" not in synthetic_row["snapshot"]
    assert "control_plan_sha256" not in synthetic_row["snapshot"]
    assert synthetic_row["snapshot"]["principal"] == "anonymous"
    assert synthetic_row["snapshot"]["synthetic"] is True
    synthetic_handle = harness.manager.get(synthetic_started["run_id"])
    assert synthetic_handle is not None
    assert synthetic_row["snapshot"]["effective_config_sha256"] == (
        synthetic_handle.config.sha256()
    )
    assert {
        "principal", "synthetic", "effective_config_sha256",
    }.isdisjoint(synthetic)

    reconstructed = RunManager(
        source_commit="public-snapshot-reconstruction",
        store=SqliteControlStore(harness.store.path, now=harness.clock),
    )
    for public_snapshot in reconstructed.list_runs():
        assert {
            "principal", "synthetic", "effective_config_sha256",
        }.isdisjoint(public_snapshot)


def test_idempotent_start_retry_returns_same_run_without_new_approval(server_factory) -> None:
    harness = server_factory()
    plan = prepare(harness)
    body = start_body(plan, grant(harness, plan["plan_sha256"]), "retry-key")

    first_status, first = request(
        harness, "POST", f"{API_PREFIX}/hardware/runs/start", body,
    )
    second_status, second = request(
        harness, "POST", f"{API_PREFIX}/hardware/runs/start", body,
    )

    assert (first_status, second_status) == (202, 202)
    assert first["run_id"] == second["run_id"]
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert set(first) == set(second) == {
        "run_id", "plan_sha256", "idempotent_replay", "execution_timeout_s",
    }
    wait_done(harness, first["run_id"])
    assert harness.adapter.execute_calls == 1


def test_completed_start_replay_remains_readable_when_audit_is_unavailable(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    key = "audit-unavailable-replay"
    body = start_body(plan, grant(harness, plan["plan_sha256"]), key)
    _status, first = request(
        harness, "POST", f"{API_PREFIX}/hardware/runs/start", body,
    )
    wait_done(harness, first["run_id"])

    def fail_audit_verification():
        raise RuntimeError("secret replay-time audit payload")

    monkeypatch.setattr(harness.store, "verify_audit", fail_audit_verification)
    replay = harness.control.start(
        plan_sha256=plan["plan_sha256"],
        approval_id="well-formed-but-not-needed-for-replay",
        idempotency_key=key,
        principal=OPERATOR,
        now="20260808-120000",
    )

    assert replay["run_id"] == first["run_id"]
    assert replay["idempotent_replay"] is True
    assert harness.adapter.execute_calls == 1
    assert harness.control._audit_integrity_failed.is_set() is False


def test_completed_start_replay_precedes_inhibit_but_remains_exactly_bound(
    server_factory,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    key = "lost-response-replay"
    _status, first = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, grant(harness, plan["plan_sha256"]), key),
    )
    wait_done(harness, first["run_id"])
    harness.control.software_inhibit(
        principal=OPERATOR,
        reason="inhibit after the committed START response was lost",
    )

    replay = harness.control.start(
        plan_sha256=plan["plan_sha256"],
        approval_id="syntactically-valid-but-no-longer-needed",
        idempotency_key=key,
        principal=OPERATOR,
        now="20260808-120001",
    )

    assert replay["run_id"] == first["run_id"]
    assert replay["idempotent_replay"] is True
    assert harness.adapter.execute_calls == 1
    with pytest.raises(ControlStoreConflict, match="different request"):
        harness.control.start(
            plan_sha256="f" * 64,
            approval_id="syntactically-valid",
            idempotency_key=key,
            principal=OPERATOR,
            now="20260808-120002",
        )
    with pytest.raises(HardwareControlError, match="inhibit"):
        harness.control.start(
            plan_sha256=plan["plan_sha256"],
            approval_id="syntactically-valid",
            idempotency_key="different-key",
            principal=OPERATOR,
            now="20260808-120003",
        )


def test_completed_start_replays_after_control_plane_reconstruction(server_factory) -> None:
    harness = server_factory()
    plan = prepare(harness)
    key = "restart-replay"
    _status, first = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, grant(harness, plan["plan_sha256"]), key),
    )
    wait_done(harness, first["run_id"])
    harness.control.software_inhibit(
        principal=OPERATOR,
        reason="durable inhibit before physical-control reconstruction",
    )
    harness.control.close()

    reconstructed_store = SqliteControlStore(harness.store.path, now=harness.clock)
    reconstructed_adapter = FakePhysicalAdapter(harness.clock)

    def resolve(adapter_id: str):
        return (
            reconstructed_adapter
            if adapter_id == reconstructed_adapter.name
            else registry.get(adapter_id)
        )

    reconstructed_manager = RunManager(
        source_commit="reconstructed-control",
        adapter_resolver=resolve,
        store=reconstructed_store,
        wall_clock=harness.clock,
        recover_incomplete=False,
    )
    reconstructed = HardwareControlPlane(
        reconstructed_manager,
        store=reconstructed_store,
        authenticator=DisabledAuthenticator(),
        approvals=InMemoryOneShotApprovalProvider(clock=harness.clock),
        lease_path=harness.control.leases.path,
        clock=harness.clock,
    )
    try:
        replay = reconstructed.start(
            plan_sha256=plan["plan_sha256"],
            approval_id="unknown-but-well-formed",
            idempotency_key=key,
            principal=OPERATOR,
            now="20260808-120004",
        )
        assert replay["run_id"] == first["run_id"]
        assert replay["idempotent_replay"] is True
        assert reconstructed_adapter.preflight_calls == 0

        other = Principal("another-operator", {"physical_operator"})
        with pytest.raises(HardwareControlError, match="inhibit"):
            reconstructed.start(
                plan_sha256=plan["plan_sha256"],
                approval_id="unknown-but-well-formed",
                idempotency_key=key,
                principal=other,
                now="20260808-120005",
            )
    finally:
        reconstructed.close()


def test_wrong_expired_and_reused_approvals_are_rejected(server_factory) -> None:
    wrong = server_factory()
    wrong_plan = prepare(wrong)
    wrong_approval = grant(wrong, "f" * 64)
    assert rejected(
        wrong,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(wrong_plan, wrong_approval, "wrong-plan"),
    )[0] == 409
    assert wrong.adapter.execute_calls == 0

    # The post-lease approval rejection occurs before submit; it must not leave
    # either the OS lease or the controller's tracked-open set behind.
    probe = HardwareLeaseCoordinator(wrong.control.leases.path).acquire(
        owner="pre-submit-rejection-probe",
        plan_sha256="e" * 64,
        resources=("trap-controller",),
    )
    probe.release()
    with wrong.control._run_leases_lock:
        assert wrong.control._open_run_leases == {}

    expired = server_factory()
    expired_plan = prepare(expired)
    expired_approval = grant(expired, expired_plan["plan_sha256"], ttl_s=1.0)
    expired.clock.value += 1.0
    code, body = rejected(
        expired,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(expired_plan, expired_approval, "expired"),
    )
    assert code == 409
    assert "expired" in body["error"]
    assert expired.adapter.execute_calls == 0

    reused = server_factory()
    reused_plan = prepare(reused)
    reused_approval = grant(reused, reused_plan["plan_sha256"])
    first_body = start_body(reused_plan, reused_approval, "first-use")
    _status, first = request(
        reused, "POST", f"{API_PREFIX}/hardware/runs/start", first_body,
    )
    wait_done(reused, first["run_id"])
    code, body = rejected(
        reused,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(reused_plan, reused_approval, "second-use"),
    )
    assert code == 409
    assert "already consumed" in body["error"]
    assert reused.adapter.execute_calls == 1


@pytest.mark.parametrize(
    ("field", "changed", "message"),
    [
        ("state_revision", 2, "hardware state changed after prepare"),
        ("limits_sha256", "e" * 64, "do not match the server-owned safety documents"),
        ("calibration_sha256", "e" * 64, "do not match the server-owned safety documents"),
        ("command_manifest_sha256", "e" * 64, "do not match the server-owned safety documents"),
        (
            "capability_notes",
            "changed server-owned capability",
            "hardware state changed after prepare",
        ),
    ],
)
def test_state_revision_or_hash_change_after_prepare_rejects_start(
    server_factory, field: str, changed: object, message: str,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    setattr(harness.adapter, field, changed)

    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, f"changed-{field}"),
    )

    assert code == 409
    assert message in body["error"]
    assert harness.adapter.execute_calls == 0


def test_execution_plugin_identity_drift_after_prepare_rejects_start(
    server_factory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    monkeypatch.setattr(
        harness.manager,
        "plugin_identity",
        lambda _adapter_id: {
            "descriptor": {"implementation_version": "changed"},
            "source": {"type": "test-drift"},
            "sha256": "e" * 64,
        },
    )

    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "changed-plugin-identity"),
    )

    assert code == 409
    assert "execution plugin identity changed" in body["error"]
    assert harness.adapter.execute_calls == 0


def test_safety_document_drift_after_prepare_rejects_start(server_factory) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    harness.adapter.limits_document = {
        "max_amplitude": 0.05,
        "units": "normalized",
    }

    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "changed-safety-documents"),
    )

    assert code == 409
    assert "hardware safety documents changed after prepare" in body["error"]
    assert harness.adapter.execute_calls == 0


def test_request_cannot_supply_or_override_server_safety_documents(server_factory) -> None:
    harness = server_factory()
    forged = {
        "device_id": "trap-controller",
        "config_sha256": "f" * 64,
        "limits": {"max_amplitude": 999},
        "calibration": {"revision": "forged"},
        "command_manifest": {"commands": ["anything"]},
    }

    plan = prepare(
        harness,
        {**PHYSICAL_BODY, "hardware_safety_documents": forged},
    )

    assert plan["safety_documents"]["limits"] == harness.adapter.limits_document
    assert plan["safety_documents"]["limits"] != forged["limits"]
    assert plan["safety_documents"]["config_sha256"] == plan["config_sha256"]


@pytest.mark.parametrize(
    ("field", "changed", "message"),
    [
        ("resource_ids", ("different-controller",), "resources changed"),
        ("timeout_s", 31.0, "timeout changed"),
    ],
)
def test_resource_or_timeout_change_after_prepare_rejects_start(
    server_factory, field: str, changed: object, message: str,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    setattr(harness.adapter, field, changed)

    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, f"changed-{field}"),
    )

    assert code == 409
    assert message in body["error"]
    assert harness.adapter.execute_calls == 0


def test_start_rehashes_persisted_plan_content(server_factory) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    tampered = json.loads(json.dumps(plan))
    tampered["config"]["shots"] += 1
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        connection.execute(
            "UPDATE prepared_plans SET payload_json = ? WHERE plan_sha256 = ?",
            (json.dumps(tampered), plan["plan_sha256"]),
        )

    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "tampered-plan"),
    )

    assert code == 409
    assert body == {
        "error": "audit integrity verification failed; physical START is disabled",
    }
    assert harness.adapter.preflight_calls == 1
    assert (
        harness.adapter.execute_calls,
        harness.adapter.safe_state_calls,
        harness.adapter.emergency_stop_calls,
    ) == (0, 0, 0)
    assert harness.manager.list_runs() == []
    approval = harness.approvals.consume(
        approval_id,
        plan_sha256=plan["plan_sha256"],
        principal=OPERATOR,
    )
    assert approval.plan_sha256 == plan["plan_sha256"]
    status = harness.control.status()
    assert status["volatile_inhibit"]["latched"] is True
    assert status["audit_integrity_failure"] is True
    assert status["degraded"] is True


def test_start_rehashes_embedded_readiness_document(server_factory) -> None:
    harness = server_factory()
    plan = prepare(harness)
    tampered = json.loads(json.dumps(plan))
    tampered["readiness"]["device_serial"] = "TAMPERED-SERIAL"
    body = dict(tampered)
    body.pop("plan_sha256")
    tampered_hash = sha256_of(body)
    tampered["plan_sha256"] = tampered_hash
    approval_id = grant(harness, tampered_hash)
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        connection.execute(
            """UPDATE prepared_plans SET plan_sha256 = ?, payload_json = ?
               WHERE plan_sha256 = ?""",
            (tampered_hash, json.dumps(tampered), plan["plan_sha256"]),
        )

    code, response = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            {"plan_sha256": tampered_hash},
            approval_id,
            "tampered-readiness",
        ),
    )

    assert code == 409
    assert response == {
        "error": "audit integrity verification failed; physical START is disabled",
    }
    assert harness.adapter.preflight_calls == 1
    assert (
        harness.adapter.execute_calls,
        harness.adapter.safe_state_calls,
        harness.adapter.emergency_stop_calls,
    ) == (0, 0, 0)
    assert harness.manager.list_runs() == []
    approval = harness.approvals.consume(
        approval_id,
        plan_sha256=tampered_hash,
        principal=OPERATOR,
    )
    assert approval.plan_sha256 == tampered_hash
    status = harness.control.status()
    assert status["volatile_inhibit"]["latched"] is True
    assert status["audit_integrity_failure"] is True
    assert status["degraded"] is True


def test_start_rehashes_embedded_safety_documents(server_factory) -> None:
    harness = server_factory()
    plan = prepare(harness)
    tampered = json.loads(json.dumps(plan))
    tampered["safety_documents"]["limits"]["max_amplitude"] = 999
    tampered["safety_documents_sha256"] = sha256_of(
        tampered["safety_documents"]
    )
    body = dict(tampered)
    body.pop("plan_sha256")
    tampered_hash = sha256_of(body)
    tampered["plan_sha256"] = tampered_hash
    approval_id = grant(harness, tampered_hash)
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        connection.execute(
            """UPDATE prepared_plans SET plan_sha256 = ?, payload_json = ?
               WHERE plan_sha256 = ?""",
            (tampered_hash, json.dumps(tampered), plan["plan_sha256"]),
        )

    code, response = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            {"plan_sha256": tampered_hash},
            approval_id,
            "tampered-safety-documents",
        ),
    )

    assert code == 409
    assert response == {
        "error": "audit integrity verification failed; physical START is disabled",
    }
    assert harness.adapter.preflight_calls == 1
    assert (
        harness.adapter.execute_calls,
        harness.adapter.safe_state_calls,
        harness.adapter.emergency_stop_calls,
    ) == (0, 0, 0)
    assert harness.manager.list_runs() == []
    approval = harness.approvals.consume(
        approval_id,
        plan_sha256=tampered_hash,
        principal=OPERATOR,
    )
    assert approval.plan_sha256 == tampered_hash
    status = harness.control.status()
    assert status["volatile_inhibit"]["latched"] is True
    assert status["audit_integrity_failure"] is True
    assert status["degraded"] is True


def test_unconfirmed_safe_state_latches_before_next_start(server_factory) -> None:
    harness = server_factory()
    harness.adapter.stop_safe_state_confirmed = False
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])

    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "unsafe-completion"),
    )
    run = wait_done(harness, started["run_id"])

    assert run["terminal_state"] == "failed"
    assert run["unsafe"] is True
    assert run["hardware_cleanup_complete"] is False
    assert "safe-state report" in run["unsafe_reason"]
    inhibit = harness.store.inhibit_status()
    assert inhibit["latched"] is True
    assert inhibit["latched_by"] == "system:hardware-safe-state"
    durable = harness.store.load_run_row(started["run_id"])
    assert durable is not None
    assert durable["snapshot"]["unsafe"] is True
    assert durable["snapshot"]["hardware_cleanup_complete"] is False
    with harness.control._run_leases_lock:
        assert len(harness.control._open_run_leases) == 1
    contender = HardwareLeaseCoordinator(harness.control.leases.path)
    with pytest.raises(HardwareControlError, match="another controller"):
        contender.acquire(
            owner="unsafe-safe-state-must-retain-lease",
            plan_sha256="c" * 64,
            resources=("trap-controller",),
        )
    with pytest.raises(HardwareControlError, match="per-run leases remain open"):
        harness.control.close()
    assert rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/prepare",
        PHYSICAL_BODY,
    )[0] == 409


def test_safe_state_exception_is_redacted_from_every_public_and_durable_sink(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    probe_value = "synthetic-" + "redaction-probe"
    probe_host = "private" + ".invalid"
    probe_path = "/" + "private/interlock.sock"
    diagnostic = (
        "to" + "ken=" + probe_value
        + " endpoint=https://" + probe_host
        + " path=" + probe_path
    )

    def fail_safe_state(_reason):
        raise RuntimeError(diagnostic)

    monkeypatch.setattr(harness.adapter, "safe_state", fail_safe_state)
    plan = prepare(harness)
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "safe-state-exception-redaction",
        ),
    )
    run = wait_done(harness, started["run_id"])
    _status, events = request(
        harness,
        "GET",
        f"{API_PREFIX}/runs/{started['run_id']}/events",
        token=None,
    )
    durable = harness.store.load_run_row(started["run_id"])
    assert durable is not None
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        terminal_audit = json.loads(connection.execute(
            "SELECT payload_json FROM audit_log WHERE action = ?",
            ("hardware.run.settled",),
        ).fetchone()[0])
    _status, hardware_status = request(
        harness, "GET", f"{API_PREFIX}/hardware/status",
    )

    assert run["terminal_state"] == "failed"
    assert run["unsafe_reason"] == "safe-state request failed (RuntimeError)"
    assert run["evidence"]["acceptance"]["reasons"] == [
        "Hardware safe-state request failed."
    ]
    safe_state_events = [
        event["payload"] for event in events
        if event["event_type"] == "hardware_safe_state"
    ]
    assert safe_state_events == [{
        "adapter": "physical-test",
        "device_id": "trap-controller",
        "error": "safe-state request failed (RuntimeError)",
        "persistent_inhibit_latched": True,
        "inhibit_error": None,
    }]
    assert terminal_audit["unsafe_reason"] == run["unsafe_reason"]
    all_sinks = json.dumps({
        "status": run,
        "hardware_status": hardware_status,
        "durable": durable,
        "events": events,
        "terminal_audit": terminal_audit,
    })
    assert probe_value not in all_sinks
    assert probe_host not in all_sinks
    assert probe_path not in all_sinks


@pytest.mark.parametrize(
    ("adapter_method", "public_message"),
    [
        ("hardware_safety_documents", "Hardware safety-document lookup failed."),
        ("hardware_preflight", "Hardware preflight failed."),
    ],
)
def test_adapter_boundary_exceptions_are_redacted_from_prepare_response(
    server_factory,
    monkeypatch,
    adapter_method: str,
    public_message: str,
) -> None:
    harness = server_factory()
    private_detail = "token=synthetic-adapter-probe host=private.invalid /srv/device.sock"

    def fail(_cfg):
        raise RuntimeError(private_detail)

    monkeypatch.setattr(harness.adapter, adapter_method, fail)
    code, response = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/prepare",
        PHYSICAL_BODY,
    )

    assert code == 409
    assert public_message in response["error"]
    assert private_detail not in json.dumps(response)


def test_adapter_readiness_issues_are_redacted_from_prepare_response(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    original_preflight = harness.adapter.hardware_preflight
    private_detail = "token=synthetic-readiness-probe host=private.invalid /srv/interlock.sock"

    def private_readiness(cfg):
        readiness = original_preflight(cfg)
        payload = readiness.to_dict()
        payload.pop("ready")
        payload["issues"] = (private_detail,)
        return HardwareReadiness(**payload)

    monkeypatch.setattr(harness.adapter, "hardware_preflight", private_readiness)
    code, response = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/prepare",
        PHYSICAL_BODY,
    )

    assert code == 409
    assert "Hardware readiness blocked execution." in response["error"]
    assert private_detail not in json.dumps(response)


def test_safe_state_journal_failure_is_unsafe_and_retains_lease(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    original_record_event = harness.store.record_run_event

    def fail_safe_state_event(**kwargs):
        if kwargs["event_type"] == "hardware_safe_state":
            raise ControlStoreError("injected safe-state journal failure")
        return original_record_event(**kwargs)

    monkeypatch.setattr(harness.store, "record_run_event", fail_safe_state_event)
    plan = prepare(harness)
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "safe-state-journal-failure",
        ),
    )
    run = wait_done(harness, started["run_id"])

    assert run["terminal_state"] == "failed"
    assert run["unsafe"] is True
    assert run["hardware_cleanup_complete"] is False
    assert "safe-state event persistence failed" in run["unsafe_reason"]
    assert "injected safe-state journal failure" not in json.dumps(run)
    inhibit = harness.store.inhibit_status()
    assert inhibit["latched"] is True
    assert inhibit["latched_by"] == "system:hardware-safe-state"
    durable_events = harness.store.run_events(started["run_id"])
    assert all(
        event["event_type"] != "hardware_safe_state"
        for event in durable_events
    )
    with harness.control._run_leases_lock:
        assert len(harness.control._open_run_leases) == 1
    contender = HardwareLeaseCoordinator(harness.control.leases.path)
    with pytest.raises(HardwareControlError, match="another controller"):
        contender.acquire(
            owner="missing-safe-state-journal-must-retain-lease",
            plan_sha256="d" * 64,
            resources=("trap-controller",),
        )


def test_inhibit_latched_before_active_registration_blocks_launch(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    original_submit = harness.manager._submit_authorized_hardware
    race_observed: list[dict[str, Any]] = []

    def submit_after_inhibit(*args, **kwargs):
        assert harness.manager.active_hardware() == []
        response = harness.control.software_inhibit(
            principal=OPERATOR,
            reason="deterministic inhibit before active registration",
        )
        assert response["adapter_reports"] == []
        race_observed.append(response)
        return original_submit(*args, **kwargs)

    monkeypatch.setattr(
        harness.manager,
        "_submit_authorized_hardware",
        submit_after_inhibit,
    )

    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "inhibit-before-register"),
    )

    assert code == 409
    assert "START launch" in body["error"]
    assert race_observed and race_observed[0]["software_inhibit"]["latched"] is True
    runs = harness.manager.list_runs()
    assert len(runs) == 1
    settled = wait_done(harness, runs[0]["run_id"])
    assert settled["terminal_state"] == "interrupted"
    assert harness.adapter.execute_calls == 0
    assert harness.adapter.emergency_stop_calls == 0


@pytest.mark.parametrize("drift", ["revision", "documents"])
def test_post_lease_admission_rejects_drift(
    server_factory, monkeypatch, drift: str,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    original_acquire = harness.control.leases.acquire

    def acquire_then_drift(**kwargs):
        lease = original_acquire(**kwargs)
        if drift == "revision":
            harness.adapter.state_revision += 1
        else:
            harness.adapter.limits_document = {
                "max_amplitude": 0.05,
                "units": "normalized",
            }
        return lease

    monkeypatch.setattr(harness.control.leases, "acquire", acquire_then_drift)

    code, body = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, f"post-lease-{drift}"),
    )

    assert code == 409
    expected = "hardware state changed" if drift == "revision" else "safety documents changed"
    assert expected in body["error"]
    assert harness.adapter.preflight_calls == 3
    assert harness.adapter.execute_calls == 0


def test_persistent_inhibit_is_idempotent_blocks_control_and_stops_active_adapter(
    server_factory,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    harness.adapter.execute_release.clear()
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "active-before-inhibit"),
    )
    assert harness.adapter.execute_started.wait(timeout=5)

    first_status, first = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/software-inhibit",
        {"reason": "operator test stop"},
    )
    assert first_status == 200
    assert first["software_inhibit"]["latched"] is True
    assert first["is_physical_interlock"] is False
    assert first["physical_interlock_required"] is True
    assert first["adapter_reports"][0]["run_id"] == started["run_id"]
    assert first["adapter_reports"][0]["accepted_as_adapter_contract"] is True
    assert harness.adapter.emergency_stop_calls == 1
    wait_done(harness, started["run_id"])

    _status, second = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/software-inhibit",
        {"reason": "a later request cannot rewrite the original latch"},
    )
    assert second["software_inhibit"] == first["software_inhibit"]
    assert SqliteControlStore(harness.store.path).inhibit_status() == first["software_inhibit"]

    assert rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/prepare",
        PHYSICAL_BODY,
    )[0] == 409


def test_untrusted_emergency_stop_report_remains_persistently_inhibited(
    server_factory,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    harness.adapter.execute_release.clear()
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "invalid-stop-report",
        ),
    )
    assert harness.adapter.execute_started.wait(timeout=5)
    harness.adapter.stop_device_id = "wrong-device"

    _status, response = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/software-inhibit",
        {"reason": "test invalid stop report"},
    )

    assert response["software_inhibit"]["latched"] is True
    assert response["adapter_reports"][0]["accepted_as_adapter_contract"] is False
    assert "not confirmed" in response["adapter_reports"][0]["warning"]
    assert SqliteControlStore(harness.store.path).inhibit_status()["latched"] is True
    wait_done(harness, started["run_id"])
    assert rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, grant(harness, plan["plan_sha256"]), "blocked-after-inhibit"),
    )[0] == 409


def test_unexpected_adapter_and_audit_stop_errors_are_redacted(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    harness.adapter.execute_release.clear()
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "redacted-stop-errors",
        ),
    )
    assert harness.adapter.execute_started.wait(timeout=5)
    private_detail = "token=synthetic-stop-probe host=private.invalid /srv/stop.sock"

    def fail_stop(_reason):
        harness.adapter.emergency_stop_calls += 1
        harness.adapter.execute_release.set()
        raise RuntimeError(private_detail)

    def fail_audit(**_kwargs):
        raise RuntimeError(private_detail)

    monkeypatch.setattr(harness.adapter, "emergency_stop", fail_stop)
    monkeypatch.setattr(harness.store, "append_audit", fail_audit)
    status, response = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/software-inhibit",
        {"reason": "redaction probe"},
    )

    assert status == 200
    assert response["adapter_reports"] == [{
        "run_id": started["run_id"],
        "error": "adapter emergency stop failed",
    }]
    assert response["audit_error"] == "control-store inhibit audit append failed"
    assert response["persistence_error"] == "control-store inhibit audit append failed"
    assert private_detail not in json.dumps(response)
    wait_done(harness, started["run_id"])


def test_inhibit_status_failure_is_fail_closed_and_redacted(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    private_detail = "token=synthetic-store-probe host=private.invalid /srv/store.sock"

    def fail_status():
        raise RuntimeError(private_detail)

    monkeypatch.setattr(harness.store, "inhibit_status", fail_status)
    code, response = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/prepare",
        PHYSICAL_BODY,
    )
    status_code, status = request(
        harness,
        "GET",
        f"{API_PREFIX}/hardware/status",
    )

    assert code == 409
    assert response["error"] == (
        "cannot verify persistent inhibit; physical PREPARE is disabled"
    )
    assert status_code == 200
    assert status["persistence_error"] == "control-store inhibit status unavailable"
    assert status["volatile_inhibit"]["reason"] == "cannot verify durable inhibit state"
    assert private_detail not in json.dumps({"response": response, "status": status})


def test_durable_latch_failure_still_stops_and_retains_lease(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    harness.adapter.execute_release.clear()
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "latch-failure-active",
        ),
    )
    assert harness.adapter.execute_started.wait(timeout=5)

    def fail_latch(**_kwargs):
        raise RuntimeError("injected durable latch failure")

    monkeypatch.setattr(harness.store, "latch_inhibit", fail_latch)
    code, response = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/software-inhibit",
        {"reason": "operator stop despite persistence failure"},
    )

    assert code == 503
    assert response["error"] == (
        "software stop was dispatched, but the inhibit was not durably persisted"
    )
    assert response["durable_latched"] is False
    assert response["persistence_error"] == "control-store inhibit persistence failed"
    assert "injected durable latch failure" not in json.dumps(response)
    assert response["volatile_inhibit"]["latched"] is True
    assert response["adapter_reports"][0]["run_id"] == started["run_id"]
    assert harness.adapter.emergency_stop_calls == 1
    run = wait_done(harness, started["run_id"])
    assert run["unsafe"] is True
    assert run["error"] == "durable inhibit persistence is unavailable at settlement"
    assert "terminal_state" not in run

    durable_row = harness.store.load_run_row(started["run_id"])
    assert durable_row is not None
    assert durable_row["status"] == "error"
    assert durable_row["snapshot"]["unsafe"] is True
    durable_lifecycle = [
        event["payload"]
        for event in harness.store.run_events(started["run_id"])
        if event["event_type"] == "lifecycle"
    ]
    assert durable_lifecycle[-1]["outcome"] == "failed"
    view = harness.manager.broker.view(run_id=started["run_id"])
    assert view is not None
    live_lifecycle = [
        event for event in view.events if event.get("type") == "lifecycle"
    ]
    assert live_lifecycle[-1]["outcome"] == "failed"
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        settled_audit = json.loads(connection.execute(
            "SELECT payload_json FROM audit_log WHERE action = ?",
            ("hardware.run.settled",),
        ).fetchone()[0])
    assert settled_audit["unsafe"] is True
    assert settled_audit["error"] == run["error"]

    status_code, status = request(
        harness, "GET", f"{API_PREFIX}/hardware/status",
    )
    assert status_code == 200
    assert status["software_inhibit"] == {"latched": False}
    assert status["volatile_inhibit"]["latched"] is True
    assert status["persistence_error"] is None
    assert status["durable_inhibit_failure"] is True
    assert status["open_run_leases"] == 1
    assert status["degraded"] is True

    with pytest.raises(HardwareControlError, match="durable inhibit persistence failed"):
        harness.control.close()
    assert harness.control.controller_instance._fd is not None

    alternate_lease_path = harness.control.leases.path.with_name(
        "alternate-after-retained-unsafe.lease"
    )
    blocked = control_plane_subprocess(harness.store.path, alternate_lease_path)
    assert blocked.returncode == 0, blocked.stdout + blocked.stderr
    assert blocked.stdout.splitlines() == ["ready", "blocked"]
    assert harness.adapter.execute_calls == 1

    assert rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/prepare",
        PHYSICAL_BODY,
    )[0] == 409
    contender = HardwareLeaseCoordinator(harness.control.leases.path)
    with pytest.raises(HardwareControlError, match="another controller"):
        contender.acquire(
            owner="must-remain-blocked",
            plan_sha256="f" * 64,
            resources=("trap-controller",),
        )


def test_idle_durable_inhibit_failure_retains_controller_ownership(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()

    def fail_latch(**_kwargs):
        raise RuntimeError("injected idle durable latch failure")

    monkeypatch.setattr(harness.store, "latch_inhibit", fail_latch)
    code, response = rejected(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/software-inhibit",
        {"reason": "idle persistence failure"},
    )
    assert code == 503
    assert response["volatile_inhibit"]["latched"] is True
    assert response["durable_latched"] is False
    with pytest.raises(HardwareControlError, match="durable inhibit persistence failed"):
        harness.control.close()
    assert harness.control.controller_instance._fd is not None

    blocked = control_plane_subprocess(
        harness.store.path,
        harness.control.leases.path.with_name("idle-failure-alternate.lease"),
    )
    assert blocked.returncode == 0, blocked.stdout + blocked.stderr
    assert blocked.stdout.splitlines() == ["ready", "blocked"]


def test_late_durable_inhibit_failure_withholds_lease_without_rewriting_terminal(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    original_finalize = harness.store.finalize_hardware_run
    settled_audit_entered = threading.Event()
    allow_settled_audit = threading.Event()

    def block_settled_audit(**kwargs):
        settled_audit_entered.set()
        assert allow_settled_audit.wait(timeout=5)
        return original_finalize(**kwargs)

    monkeypatch.setattr(
        harness.store, "finalize_hardware_run", block_settled_audit,
    )
    plan = prepare(harness)
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "late-durable-inhibit-failure",
        ),
    )
    assert settled_audit_entered.wait(timeout=5)

    # Model a durable-inhibit failure that became sticky after terminal
    # admission but before the independently serialized lease-release decision.
    harness.control._durable_inhibit_failed.set()
    allow_settled_audit.set()

    run = wait_done(harness, started["run_id"])
    assert run["terminal_state"] == "completed"
    assert run["unsafe"] is False
    assert run["hardware_cleanup_complete"] is False
    assert "release was withheld" in run["cleanup_warning"]
    durable = harness.store.load_run_row(started["run_id"])
    assert durable is not None
    assert durable["status"] == "completed"
    assert durable["snapshot"]["cleanup_warning"] == run["cleanup_warning"]
    status = harness.control.status()
    assert status["durable_inhibit_failure"] is True
    assert status["open_run_leases"] == 1
    contender = HardwareLeaseCoordinator(harness.control.leases.path)
    with pytest.raises(HardwareControlError, match="another controller"):
        contender.acquire(
            owner="late-inhibit-failure-must-retain-resource-lease",
            plan_sha256="f" * 64,
            resources=("trap-controller",),
        )


def test_physical_thread_start_failure_terminalizes_and_inhibits(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)

    def fail_start(_thread):
        raise RuntimeError("injected thread.start failure")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    with pytest.raises(HardwareControlError, match="physical worker startup failed"):
        harness.control.start(
            plan_sha256=plan["plan_sha256"],
            approval_id=grant(harness, plan["plan_sha256"]),
            idempotency_key="thread-start-failure",
            principal=OPERATOR,
            now="20260808-120000",
        )

    assert harness.manager.active_hardware() == []
    rows = harness.store.load_run_rows()
    assert len(rows) == 1
    assert rows[0]["status"] == "error"
    assert rows[0]["snapshot"]["unsafe"] is True
    assert rows[0]["snapshot"]["durable_finalized"] is True
    assert rows[0]["snapshot"]["principal"] == OPERATOR.identity
    assert rows[0]["snapshot"]["synthetic"] is False
    assert rows[0]["snapshot"]["effective_config_sha256"] == plan["config_sha256"]
    view = harness.manager.broker.view(rows[0]["run_id"])
    assert view is not None and view.committed is True
    lifecycle = [
        event["payload"]
        for event in harness.store.run_events(rows[0]["run_id"])
        if event["event_type"] == "lifecycle"
    ]
    assert lifecycle[-1]["phase"] == "finalized"
    assert lifecycle[-1]["outcome"] == "failed"
    assert lifecycle[-1]["detail"]["worker_started"] is False
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM audit_log WHERE action = 'hardware.run.settled'"
        ).fetchone()[0] == 1
    assert harness.store.inhibit_status()["latched"] is True
    contender = HardwareLeaseCoordinator(harness.control.leases.path)
    with pytest.raises(HardwareControlError, match="another controller"):
        contender.acquire(
            owner="blocked-after-startup-failure",
            plan_sha256="e" * 64,
            resources=("trap-controller",),
        )


def test_final_snapshot_failure_inhibits_and_retains_lease(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)

    def fail_snapshot(**_kwargs):
        raise RuntimeError("injected atomic finalization failure")

    monkeypatch.setattr(harness.store, "finalize_hardware_run", fail_snapshot)
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "final-snapshot-failure",
        ),
    )
    handle = harness.manager.get(started["run_id"])
    assert handle is not None and handle.thread is not None
    handle.thread.join(timeout=5)

    assert handle.unsafe is True
    assert handle.durable_finalized is False
    assert handle.error == "atomic terminal settlement persistence failed (RuntimeError)"
    assert harness.store.inhibit_status()["latched"] is True
    contender = HardwareLeaseCoordinator(harness.control.leases.path)
    with pytest.raises(HardwareControlError, match="another controller"):
        contender.acquire(
            owner="blocked-after-finalization-failure",
            plan_sha256="d" * 64,
            resources=("trap-controller",),
        )


def test_terminal_journal_failure_cannot_release_lease_or_admit_next_start(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    terminal_write_entered = threading.Event()
    release_terminal_write = threading.Event()

    def block_then_fail_terminal_commit(**_kwargs):
        terminal_write_entered.set()
        assert release_terminal_write.wait(timeout=5)
        raise ControlStoreError("injected blocked terminal journal failure")

    monkeypatch.setattr(
        harness.store, "finalize_hardware_run", block_then_fail_terminal_commit,
    )
    second_approval = grant(harness, plan["plan_sha256"])
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "terminal-lease-gate-first",
        ),
    )
    assert terminal_write_entered.wait(timeout=5)
    with harness.control._run_leases_lock:
        assert len(harness.control._open_run_leases) == 1

    contender = HardwareLeaseCoordinator(harness.control.leases.path)
    with pytest.raises(HardwareControlError, match="another controller"):
        contender.acquire(
            owner="must-stay-blocked-until-terminal-is-durable",
            plan_sha256="a" * 64,
            resources=("trap-controller",),
        )

    release_terminal_write.set()
    handle = harness.manager.get(started["run_id"])
    assert handle is not None and handle.thread is not None
    handle.thread.join(timeout=5)
    assert not handle.thread.is_alive()
    assert handle.unsafe is True
    assert handle.error == "atomic terminal settlement persistence failed (ControlStoreError)"
    assert harness.store.inhibit_status()["latched"] is True
    with harness.control._run_leases_lock:
        assert len(harness.control._open_run_leases) == 1
    with pytest.raises(HardwareControlError, match="software inhibit is latched"):
        harness.control.start(
            plan_sha256=plan["plan_sha256"],
            approval_id=second_approval,
            idempotency_key="terminal-lease-gate-second",
            principal=OPERATOR,
            now="20260808-120001",
        )


def test_ambiguous_lease_close_is_degraded_without_retroactive_run_failure(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    harness.adapter.execute_release.clear()
    plan = prepare(harness)
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "lease-close-failure-first",
        ),
    )
    assert harness.adapter.execute_started.wait(timeout=5)
    second_approval = grant(harness, plan["plan_sha256"])
    with harness.control._run_leases_lock:
        lease, = harness.control._open_run_leases.values()
        target_fd = lease._fd
    assert target_fd is not None

    close_entered = threading.Event()
    allow_close_return = threading.Event()
    original_close = os.close
    failed_target = False

    def block_then_fail_target_close(descriptor: int) -> None:
        nonlocal failed_target
        if descriptor == target_fd and not failed_target:
            failed_target = True
            # Model the real ambiguity: the kernel accepted close and released
            # flock, but userspace still receives an error. Retrying could now
            # close a peer descriptor after descriptor-number reuse.
            original_close(descriptor)
            close_entered.set()
            assert allow_close_return.wait(timeout=5)
            raise OSError("injected lease close failure")
        original_close(descriptor)

    monkeypatch.setattr(os, "close", block_then_fail_target_close)
    harness.adapter.execute_release.set()
    assert close_entered.wait(timeout=5)
    assert harness.control.status()["open_run_leases"] == 1
    with pytest.raises(HardwareControlError, match="hardware runs are active"):
        harness.control.close()

    contender = HardwareLeaseCoordinator(harness.control.leases.path)
    peer_lease = contender.acquire(
        owner="safe-after-durable-terminal",
        plan_sha256="b" * 64,
        resources=("trap-controller",),
    )
    peer_lease.release()

    second_errors: list[Exception] = []
    second_results: list[dict[str, Any]] = []

    def try_second_start() -> None:
        try:
            second_results.append(harness.control.start(
                plan_sha256=plan["plan_sha256"],
                approval_id=second_approval,
                idempotency_key="lease-close-failure-second",
                principal=OPERATOR,
                now="20260808-120002",
            ))
        except Exception as exc:  # noqa: BLE001 - asserted below
            second_errors.append(exc)

    second = threading.Thread(target=try_second_start)
    second.start()
    second.join(timeout=5)
    assert not second.is_alive()
    assert second_errors == []
    assert len(second_results) == 1
    second_settled = wait_done(harness, second_results[0]["run_id"])
    assert second_settled["terminal_state"] == "completed"

    allow_close_return.set()
    first = harness.manager.get(started["run_id"])
    assert first is not None and first.thread is not None
    first.thread.join(timeout=5)
    assert not first.thread.is_alive()
    settled = wait_done(harness, started["run_id"])
    assert settled["terminal_state"] == "completed"
    assert settled["unsafe"] is False
    assert "error" not in settled
    assert "ambiguous error" in settled["cleanup_warning"]
    durable = harness.store.load_run_row(started["run_id"])
    assert durable is not None
    assert durable["snapshot"]["hardware_cleanup_complete"] is True
    assert "ambiguous error" in durable["snapshot"]["cleanup_warning"]
    status = harness.control.status()
    assert status["lease_release_degraded"] is True
    assert status["degraded"] is True
    assert status["open_run_leases"] == 0


def test_settled_audit_failure_rewrites_error_latches_and_retains_lease(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    def fail_settled_audit(**_kwargs):
        raise RuntimeError("sensitive injected settled audit failure")

    monkeypatch.setattr(
        harness.store, "finalize_hardware_run", fail_settled_audit,
    )
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "settled-audit-failure",
        ),
    )
    run = wait_done(harness, started["run_id"])

    assert run["done"] is True
    assert run["unsafe"] is True
    assert run["error"] == "atomic terminal settlement persistence failed (RuntimeError)"
    assert run["unsafe_reason"] == run["error"]
    assert "terminal_state" not in run
    assert "sensitive" not in json.dumps(run)
    row = next(
        item for item in harness.store.load_run_rows()
        if item["run_id"] == started["run_id"]
    )
    assert row["status"] == "active"
    assert row["snapshot"]["done"] is False
    assert "terminal_state" not in row["snapshot"]
    assert row["snapshot"]["control_plan_sha256"] == plan["plan_sha256"]
    assert row["snapshot"]["principal"] == OPERATOR.identity
    assert row["snapshot"]["synthetic"] is False
    assert row["snapshot"]["effective_config_sha256"] == plan["config_sha256"]
    assert harness.store.inhibit_status()["latched"] is True
    status = harness.control.status()
    assert status["volatile_inhibit"]["latched"] is True
    assert status["open_run_leases"] == 1
    assert harness.manager.active_hardware() == []
    assert (
        harness.adapter.execute_calls,
        harness.adapter.safe_state_calls,
        harness.adapter.emergency_stop_calls,
    ) == (1, 1, 0)
    durable_lifecycle = [
        event["payload"]
        for event in harness.store.run_events(started["run_id"])
        if event["event_type"] == "lifecycle"
    ]
    assert durable_lifecycle[-1]["outcome"] == "failed"
    assert durable_lifecycle[-1]["detail"]["settlement_indeterminate"] is True
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        actions = [
            row[0]
            for row in connection.execute("SELECT action FROM audit_log").fetchall()
        ]
    assert "hardware.run.start_authorized" in actions
    assert "hardware.run.settled" not in actions
    with pytest.raises(HardwareControlError, match="settlement metadata persistence failed"):
        harness.control.close()
    assert harness.control.controller_instance._fd is not None


def test_settled_audit_total_durable_failure_keeps_volatile_error_and_lease(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    plan = prepare(harness)
    original_record_event = harness.store.record_run_event
    terminal_failure_started = threading.Event()

    def fail_all_terminal_audits(**_kwargs):
        terminal_failure_started.set()
        raise RuntimeError("injected terminal audit persistence outage")

    def fail_error_event(**kwargs):
        if terminal_failure_started.is_set():
            raise RuntimeError("injected error event persistence outage")
        return original_record_event(**kwargs)

    def fail_latch(**_kwargs):
        raise RuntimeError("injected inhibit persistence outage")

    monkeypatch.setattr(
        harness.store, "finalize_hardware_run", fail_all_terminal_audits,
    )
    monkeypatch.setattr(harness.store, "record_run_event", fail_error_event)
    monkeypatch.setattr(harness.store, "latch_inhibit", fail_latch)
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "settled-audit-total-durable-failure",
        ),
    )
    run = wait_done(harness, started["run_id"])

    assert run["done"] is True
    assert run["unsafe"] is True
    assert run["durable_finalized"] is False
    assert run["error"] == "atomic terminal settlement persistence failed (RuntimeError)"
    assert "terminal_state" not in run
    assert harness.store.inhibit_status() == {"latched": False}
    status = harness.control.status()
    assert status["volatile_inhibit"]["latched"] is True
    assert status["durable_inhibit_failure"] is True
    assert status["open_run_leases"] == 1
    assert status["degraded"] is True
    with closing(sqlite3.connect(harness.store.path)) as connection, connection:
        durable_status, durable_snapshot_json = connection.execute(
            "SELECT status, snapshot_json FROM runs WHERE run_id = ?",
            (started["run_id"],),
        ).fetchone()
    assert durable_status == "active"
    durable_snapshot = json.loads(durable_snapshot_json)
    assert durable_snapshot["done"] is False
    assert "terminal_state" not in durable_snapshot
    with pytest.raises(HardwareControlError, match="durable inhibit persistence failed"):
        harness.control.close()
    assert harness.control.controller_instance._fd is not None


def test_server_owned_run_deadline_latches_inhibit_and_dispatches_stop(server_factory) -> None:
    harness = server_factory()
    harness.adapter.timeout_s = 0.05
    plan = prepare(harness)
    approval_id = grant(harness, plan["plan_sha256"])
    harness.adapter.execute_release.clear()

    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(plan, approval_id, "watchdog-timeout"),
    )
    assert started["execution_timeout_s"] == pytest.approx(0.05)
    # The safety deadline begins when the launch gate opens. Under heavy CI
    # scheduling it may correctly dispatch stop before the worker enters the
    # fake adapter; adapter entry is not part of this watchdog contract.
    run = wait_done(harness, started["run_id"])

    assert run["done"] is True
    assert harness.adapter.emergency_stop_calls == 1
    latch = harness.store.inhibit_status()
    assert latch["latched"] is True
    assert latch["latched_by"] == "system:hardware-watchdog"
    assert "exceeded server-owned timeout" in latch["reason"]
    handle = harness.manager.get(started["run_id"])
    assert handle is not None and handle.observation_context is not None
    observability = harness.manager.observability
    assert observability is not None
    watchdog_persistence = [
        event for event in observability.snapshot()["recent_events"]
        if event["component"] == "persistence"
        and event["operation"] in {"inhibit.latch", "audit.append"}
        and event["run_id"] == started["run_id"]
    ]
    assert {event["operation"] for event in watchdog_persistence} == {
        "inhibit.latch", "audit.append",
    }
    assert {
        event["trace_id"] for event in watchdog_persistence
    } == {handle.observation_context.trace_id}


def test_desktop_api_client_exercises_the_authenticated_hardware_contract(server_factory) -> None:
    harness = server_factory()
    client = ApiClient(harness.base, bearer_token=TOKEN)

    status = client.hardware_status()
    assert status["software_inhibit"]["latched"] is False
    plan = client.prepare_hardware_run(PHYSICAL_BODY)
    approval_id = grant(harness, plan["plan_sha256"])
    started = client.start_hardware_run(
        plan_sha256=plan["plan_sha256"],
        approval_id=approval_id,
        idempotency_key="desktop-client-start",
    )
    run = wait_done(harness, started["run_id"])
    assert run["terminal_state"] == "completed"
    assert client.run_events(started["run_id"])

    inhibited = client.latch_software_inhibit("desktop operator requested inhibit")
    assert inhibited["software_inhibit"]["latched"] is True
    assert inhibited["is_physical_interlock"] is False


def test_hardware_lease_rejects_thread_and_process_contenders(tmp_path: Path) -> None:
    lease_path = tmp_path / "controller.lease"
    coordinator = HardwareLeaseCoordinator(lease_path)
    held = coordinator.acquire(
        owner="parent",
        plan_sha256="a" * 64,
        resources=("trap-controller",),
    )
    try:
        thread_errors: list[Exception] = []

        def contend() -> None:
            try:
                coordinator.acquire(
                    owner="thread",
                    plan_sha256="b" * 64,
                    resources=("trap-controller",),
                )
            except Exception as exc:  # noqa: BLE001 - assert exact type below
                thread_errors.append(exc)

        thread = threading.Thread(target=contend)
        thread.start()
        thread.join(timeout=5)
        assert len(thread_errors) == 1
        assert isinstance(thread_errors[0], HardwareControlError)

        script = """
import sys
from tisl.service.hardware import HardwareControlError, HardwareLeaseCoordinator
subject = HardwareLeaseCoordinator(sys.argv[1])
try:
    lease = subject.acquire(owner='child', plan_sha256='c' * 64,
                            resources=('trap-controller',))
except HardwareControlError:
    print('blocked')
    raise SystemExit(0)
lease.release()
raise SystemExit(2)
"""
        environment = dict(os.environ)
        environment["PYTHONPATH"] = os.pathsep.join(
            part for part in (str(ROOT / "src"), environment.get("PYTHONPATH", "")) if part
        )
        child = subprocess.run(
            [sys.executable, "-c", script, str(lease_path)],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert child.returncode == 0, child.stdout + child.stderr
        assert child.stdout.strip() == "blocked"
    finally:
        held.release()

    reacquired = coordinator.acquire(
        owner="after-release",
        plan_sha256="d" * 64,
        resources=("trap-controller",),
    )
    reacquired.release()


def test_controller_instance_lock_rejects_a_second_process_until_close(
    server_factory,
) -> None:
    harness = server_factory()
    assert harness.control.controller_instance.path != harness.control.leases.path
    alternate_lease_path = harness.control.leases.path.with_name("alternate-run.lease")

    blocked = control_plane_subprocess(harness.store.path, alternate_lease_path)
    assert isinstance(blocked, subprocess.CompletedProcess)
    assert blocked.returncode == 0, blocked.stdout + blocked.stderr
    assert blocked.stdout.splitlines() == ["ready", "blocked"]

    harness.control.close()
    acquired = control_plane_subprocess(harness.store.path, alternate_lease_path)
    assert isinstance(acquired, subprocess.CompletedProcess)
    assert acquired.returncode == 0, acquired.stdout + acquired.stderr
    assert acquired.stdout.splitlines() == ["ready", "acquired"]


def test_ambiguous_controller_close_is_fail_stop_and_never_retries_reused_fd(
    server_factory, monkeypatch, tmp_path: Path,
) -> None:
    harness = server_factory()
    target_fd = harness.control.controller_instance._fd
    assert target_fd is not None
    original_close = os.close
    replacement_fd: int | None = None
    injected = False

    def close_then_reuse_and_fail(descriptor: int) -> None:
        nonlocal replacement_fd, injected
        if descriptor == target_fd and not injected:
            injected = True
            original_close(descriptor)
            replacement_fd = os.open(
                tmp_path / "unrelated-after-controller-close.bin",
                os.O_CREAT | os.O_RDWR,
                0o600,
            )
            assert replacement_fd == target_fd
            raise OSError("injected ambiguous controller close")
        original_close(descriptor)

    monkeypatch.setattr(os, "close", close_then_reuse_and_fail)
    try:
        with pytest.raises(HardwareControlError, match="permanently closed"):
            harness.control.close()
        assert harness.control._closed is True
        assert harness.control.controller_instance._fd is None

        # A retry is a no-op and therefore cannot close the newly reused fd.
        harness.control.close()
        assert replacement_fd is not None
        os.fstat(replacement_fd)
        with pytest.raises(HardwareControlError, match="closed"):
            harness.control.status()

        contender = HardwareControllerInstanceLock.acquire(
            control_store_path=harness.store.path,
            lease_path=harness.control.leases.path,
        )
        contender.release()
        os.fstat(replacement_fd)
    finally:
        if replacement_fd is not None:
            original_close(replacement_fd)


@pytest.mark.parametrize("lease_kind", ["run", "controller"])
def test_exported_lease_release_transfers_fd_once_under_concurrency(
    tmp_path: Path, monkeypatch, lease_kind: str,
) -> None:
    if lease_kind == "run":
        subject = HardwareLeaseCoordinator(tmp_path / "concurrent-run.lease").acquire(
            owner="concurrent-release",
            plan_sha256="e" * 64,
            resources=("trap-controller",),
        )
    else:
        subject = HardwareControllerInstanceLock.acquire(
            control_store_path=tmp_path / "concurrent-control.sqlite3",
            lease_path=tmp_path / "concurrent-controller.lease",
        )
    target_fd = subject._fd
    assert target_fd is not None
    original_close = os.close
    close_entered = threading.Event()
    allow_close = threading.Event()
    close_calls = 0
    errors: list[Exception] = []

    def block_target_close(descriptor: int) -> None:
        nonlocal close_calls
        if descriptor == target_fd:
            close_calls += 1
            close_entered.set()
            assert allow_close.wait(timeout=5)
        original_close(descriptor)

    def release() -> None:
        try:
            subject.release()
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    monkeypatch.setattr(os, "close", block_target_close)
    first = threading.Thread(target=release)
    followers = [threading.Thread(target=release) for _ in range(16)]
    first.start()
    assert close_entered.wait(timeout=5)
    try:
        for follower in followers:
            follower.start()
        for follower in followers:
            follower.join(timeout=2)
            assert not follower.is_alive()
        assert close_calls == 1
        assert errors == []
    finally:
        allow_close.set()
    first.join(timeout=5)
    assert not first.is_alive()
    assert errors == []
    subject.release()
    assert close_calls == 1


def test_hardware_done_waits_for_lease_cleanup_across_repeated_runs(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    original_release = harness.control._release_run_lease

    for iteration in range(10):
        cleanup_entered = threading.Event()
        allow_cleanup = threading.Event()

        def delayed_release(lease):
            cleanup_entered.set()
            assert allow_cleanup.wait(timeout=5)
            original_release(lease)

        monkeypatch.setattr(
            harness.control, "_release_run_lease", delayed_release,
        )
        plan = prepare(harness)
        _status, started = request(
            harness,
            "POST",
            f"{API_PREFIX}/hardware/runs/start",
            start_body(
                plan,
                grant(harness, plan["plan_sha256"]),
                f"cleanup-visibility-{iteration}",
            ),
        )
        assert cleanup_entered.wait(timeout=5)

        _status, visible = request(
            harness,
            "GET",
            f"{API_PREFIX}/runs/{started['run_id']}",
            token=None,
        )
        assert visible["done"] is False
        durable = next(
            row for row in harness.store.load_run_rows()
            if row["run_id"] == started["run_id"]
        )
        assert durable["snapshot"]["done"] is True
        with pytest.raises(HardwareControlError, match="hardware runs are active"):
            harness.control.close()

        allow_cleanup.set()
        settled = wait_done(harness, started["run_id"])
        assert settled["done"] is True
        with harness.control._run_leases_lock:
            assert harness.control._open_run_leases == {}


def test_controller_ownership_is_retained_through_settlement_metadata_and_fanout(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    original_record_snapshot = harness.store.record_run_snapshot
    metadata_write_entered = threading.Event()
    allow_metadata_write = threading.Event()
    snapshot_calls = 0

    def block_second_snapshot(**kwargs):
        nonlocal snapshot_calls
        snapshot_calls += 1
        if snapshot_calls == 2:
            metadata_write_entered.set()
            assert allow_metadata_write.wait(timeout=5)
        return original_record_snapshot(**kwargs)

    monkeypatch.setattr(
        harness.store, "record_run_snapshot", block_second_snapshot,
    )
    plan = prepare(harness)
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "settlement-metadata-ownership",
        ),
    )
    assert metadata_write_entered.wait(timeout=5)
    try:
        handle = harness.manager.get(started["run_id"])
        assert handle is not None
        assert handle.to_dict()["done"] is False
        assert [run_id for run_id, _ in harness.manager.active_hardware()] == [
            started["run_id"]
        ]
        assert harness.control.status()["open_run_leases"] == 0
        with pytest.raises(HardwareControlError, match="hardware runs are active"):
            harness.control.close()
        blocked = control_plane_subprocess(
            harness.store.path,
            harness.control.leases.path.with_name("settlement-write-alternate.lease"),
        )
        assert blocked.returncode == 0, blocked.stdout + blocked.stderr
        assert blocked.stdout.splitlines() == ["ready", "blocked"]
    finally:
        allow_metadata_write.set()
    settled = wait_done(harness, started["run_id"])
    assert settled["done"] is True
    assert harness.manager.active_hardware() == []


def test_close_while_hardware_active_retains_cross_process_instance_lock(
    server_factory,
) -> None:
    harness = server_factory()
    harness.adapter.execute_release.clear()
    plan = prepare(harness)
    _status, started = request(
        harness,
        "POST",
        f"{API_PREFIX}/hardware/runs/start",
        start_body(
            plan,
            grant(harness, plan["plan_sha256"]),
            "active-controller-owner",
        ),
    )
    assert harness.adapter.execute_started.wait(timeout=5)
    rows_before = harness.store.load_run_rows()
    assert len(rows_before) == 1 and rows_before[0]["status"] == "active"
    with pytest.raises(HardwareControlError, match="ownership was retained"):
        harness.control.close()

    contender = control_plane_subprocess(
        harness.store.path, harness.control.leases.path,
    )
    assert contender.returncode == 0, contender.stdout + contender.stderr
    assert contender.stdout.splitlines() == ["ready", "blocked"]
    assert harness.store.load_run_rows() == rows_before
    assert harness.store.inhibit_status()["latched"] is False

    harness.control.software_inhibit(
        principal=OPERATOR,
        reason="settle active run before closing controller lifetime",
    )
    wait_done(harness, started["run_id"])
    harness.control.close()


def test_close_waits_for_inhibit_latch_and_stop_dispatch(
    server_factory, monkeypatch,
) -> None:
    harness = server_factory()
    latch_entered = threading.Event()
    allow_latch = threading.Event()
    original_latch = harness.store.latch_inhibit

    def delayed_latch(**kwargs):
        latch_entered.set()
        assert allow_latch.wait(timeout=5)
        return original_latch(**kwargs)

    monkeypatch.setattr(harness.store, "latch_inhibit", delayed_latch)
    inhibit_errors: list[Exception] = []
    close_errors: list[Exception] = []

    def inhibit() -> None:
        try:
            harness.control.software_inhibit(
                principal=OPERATOR,
                reason="serialize inhibit against controller close",
            )
        except Exception as exc:  # noqa: BLE001 - asserted below
            inhibit_errors.append(exc)

    def close() -> None:
        try:
            harness.control.close()
        except Exception as exc:  # noqa: BLE001 - asserted below
            close_errors.append(exc)

    inhibit_thread = threading.Thread(target=inhibit)
    inhibit_thread.start()
    assert latch_entered.wait(timeout=5)

    close_thread = threading.Thread(target=close)
    close_thread.start()
    close_thread.join(timeout=0.1)
    assert close_thread.is_alive(), "close released ownership before inhibit completed"
    blocked = control_plane_subprocess(harness.store.path, harness.control.leases.path)
    assert isinstance(blocked, subprocess.CompletedProcess)
    assert blocked.returncode == 0, blocked.stdout + blocked.stderr
    assert blocked.stdout.splitlines() == ["ready", "blocked"]

    allow_latch.set()
    inhibit_thread.join(timeout=5)
    close_thread.join(timeout=5)
    assert not inhibit_thread.is_alive() and not close_thread.is_alive()
    assert inhibit_errors == [] and close_errors == []
