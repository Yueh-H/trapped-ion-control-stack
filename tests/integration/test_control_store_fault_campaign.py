"""Device-free storage and lease fault campaign for physical control."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from tisl.contracts import (
    AdapterCapability,
    ClaimLevel,
    DeviceCapabilities,
    HardwareNotReadyError,
    HardwareReadiness,
    HardwareSafetyDocuments,
    HardwareStopReport,
    RunConfig,
    ScanAxis,
)
from tisl.service import DisabledAuthenticator, RunManager
from tisl.service.control_store_ops import ControlStoreUnreadable, verify_control_store
from tisl.service.hardware import HardwareControlPlane, HardwareLeaseCoordinator
from tisl.service.persistence import ControlStoreError, SqliteControlStore
from tisl.service.security import (
    ApprovalError,
    InMemoryOneShotApprovalProvider,
    Principal,
)


class MutableClock:
    def __init__(self, value: float = 1_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class DeviceFreePhysicalAdapter:
    """Small physical-shaped adapter whose execute boundary is observable."""

    name = "fault-campaign-physical"
    resource_ids = ("device-free-controller",)

    def __init__(self, clock: MutableClock) -> None:
        self.clock = clock
        self.execute_calls = 0

    @property
    def capability(self) -> AdapterCapability:
        return AdapterCapability(
            adapter=self.name,
            max_claim_level=ClaimLevel.ELECTRICALLY_VERIFIED,
            requires_human_approval=True,
            synthetic=False,
        )

    @property
    def device_capabilities(self) -> DeviceCapabilities:
        return DeviceCapabilities(
            device_id="device-free-controller",
            addressable_qubits=frozenset({0}),
            measurable_qubits=frozenset({0}),
        )

    def hardware_safety_documents(self, cfg: RunConfig) -> HardwareSafetyDocuments:
        return HardwareSafetyDocuments(
            device_id="device-free-controller",
            config_sha256=cfg.sha256(),
            limits={"max_amplitude": 0.0},
            calibration={"source": "device-free-test"},
            command_manifest={"commands": []},
        )

    def hardware_preflight(self, cfg: RunConfig) -> HardwareReadiness:
        documents = self.hardware_safety_documents(cfg)
        return HardwareReadiness(
            adapter=self.name,
            device_id="device-free-controller",
            device_serial="NO-DEVICE",
            firmware_version="none",
            state_revision=1,
            acquired_at_s=self.clock(),
            max_age_s=30.0,
            capability_sha256=self.device_capabilities.sha256(),
            limits_sha256=documents.limits_sha256,
            calibration_sha256=documents.calibration_sha256,
            command_manifest_sha256=documents.command_manifest_sha256,
            interlock_ok=True,
            safe_state_ok=True,
            readback_ok=True,
        )

    def execution_timeout_s(self, _cfg: RunConfig) -> float:
        return 5.0

    def execute(self, _cfg, _run_id, _sink) -> None:
        self.execute_calls += 1

    def safe_state(self, _reason: str) -> HardwareStopReport:
        return self._stop_report()

    def emergency_stop(self, _reason: str) -> HardwareStopReport:
        return self._stop_report()

    def _stop_report(self) -> HardwareStopReport:
        return HardwareStopReport(
            adapter=self.name,
            device_id="device-free-controller",
            inhibited=True,
            safe_state_confirmed=True,
            completed_at_s=self.clock(),
            detail="device-free test safe state",
        )


class CountingApprovals(InMemoryOneShotApprovalProvider):
    def __init__(self, *, clock: MutableClock) -> None:
        super().__init__(clock=clock)
        self.consume_calls = 0

    def consume(self, *args, **kwargs):
        self.consume_calls += 1
        return super().consume(*args, **kwargs)


def _config(adapter: str) -> RunConfig:
    return RunConfig(
        profile_id="device-free-fault-campaign",
        adapter=adapter,
        axes=(ScanAxis("raman", "time", 0.0, 1.0, 1),),
        shots=2,
        qubits=(0,),
        seed=1,
        analysis="linear",
        label="storage-fault",
    )


def test_sqlite_full_rolls_back_store_write_without_fabricating_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqliteControlStore(tmp_path / "control.sqlite3", now=lambda: 1_000.0)
    store.latch_inhibit(principal="operator", reason="pre-existing latch")
    audit_before = store.verify_audit()
    inhibit_before = store.inhibit_status()
    original_connect = store._connect

    def capacity_limited_connection():
        connection = original_connect()
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        configured = int(
            connection.execute(f"PRAGMA max_page_count = {page_count}").fetchone()[0]
        )
        assert configured == page_count
        return connection

    monkeypatch.setattr(store, "_connect", capacity_limited_connection)
    with pytest.raises(ControlStoreError, match="database or disk is full") as rejected:
        store.append_audit(
            principal="operator",
            action="fault-campaign.large-transaction",
            target="control-store",
            payload={"blob": "x" * (8 * 1024 * 1024)},
        )
    assert isinstance(rejected.value.__cause__, sqlite3.OperationalError)
    assert rejected.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_FULL

    monkeypatch.setattr(store, "_connect", original_connect)
    assert store.verify_audit() == audit_before
    assert store.inhibit_status() == inhibit_before
    assert verify_control_store(store.path).valid is True


def test_lease_fsync_failure_precedes_approval_intent_and_execute(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = MutableClock()
    adapter = DeviceFreePhysicalAdapter(clock)
    store = SqliteControlStore(tmp_path / "control.sqlite3", now=clock)
    manager = RunManager(
        source_commit="device-free-fault-campaign",
        adapter_resolver=lambda adapter_id: adapter
        if adapter_id == adapter.name
        else None,
        store=store,
        wall_clock=clock,
        recover_incomplete=False,
    )
    approvals = CountingApprovals(clock=clock)
    lease_path = tmp_path / "hardware.lease"
    control = HardwareControlPlane(
        manager,
        store=store,
        authenticator=DisabledAuthenticator(),
        approvals=approvals,
        lease_path=lease_path,
        clock=clock,
    )
    operator = Principal("operator", {"physical_operator"})
    try:
        plan = control.prepare(_config(adapter.name), principal=operator)
        approval_id = approvals.grant(
            plan_sha256=plan["plan_sha256"],
            principal=operator,
            expires_at=clock() + 30.0,
        )
        audit_before = store.verify_audit()

        with monkeypatch.context() as fault:
            fault.setattr(
                os,
                "fsync",
                lambda _descriptor: (_ for _ in ()).throw(OSError("injected fsync failure")),
            )
            with pytest.raises(OSError, match="injected fsync failure"):
                control.start(
                    plan_sha256=plan["plan_sha256"],
                    approval_id=approval_id,
                    idempotency_key="fsync-failure",
                    principal=operator,
                    now="20260808-120000",
                )

        assert approvals.consume_calls == 0
        assert adapter.execute_calls == 0
        assert store.verify_audit() == audit_before
        assert verify_control_store(store.path).row_counts["idempotency"] == 0
        with control._run_leases_lock:
            assert control._open_run_leases == {}
        assert control.controller_instance._fd is not None
        assert lease_path.exists()

        probe = HardwareLeaseCoordinator(lease_path).acquire(
            owner="post-fsync-failure-probe",
            plan_sha256="e" * 64,
            resources=("device-free-controller",),
        )
        probe.release()
    finally:
        control.close()
    assert control.controller_instance._fd is None


def test_truncated_copy_is_rejected_without_modification(tmp_path: Path) -> None:
    store = SqliteControlStore(tmp_path / "source" / "control.sqlite3")
    store.append_audit(
        principal="operator",
        action="fault-campaign.seed",
        target="control-store",
        payload={"seeded": True},
    )
    corrupt_directory = tmp_path / "corrupt-copy"
    corrupt_directory.mkdir()
    corrupt = corrupt_directory / "control.sqlite3"
    shutil.copyfile(store.path, corrupt)
    original = corrupt.read_bytes()
    corrupt.write_bytes(original[: max(100, len(original) // 2)])
    before = {path.name: path.read_bytes() for path in corrupt_directory.iterdir()}

    try:
        report = verify_control_store(corrupt)
    except ControlStoreUnreadable:
        rejected = True
    else:
        rejected = not report.valid

    assert rejected is True
    after = {path.name: path.read_bytes() for path in corrupt_directory.iterdir()}
    assert after == before


def test_live_wal_verify_uses_private_snapshot_without_source_sidecars(
    tmp_path: Path,
) -> None:
    source = SqliteControlStore(tmp_path / "source" / "control.sqlite3")
    writer = sqlite3.connect(source.path)
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        cfg = _config("fault-campaign-physical")
        run_id = "wal-only-run"
        snapshot = {
            "run_id": run_id,
            "profile_id": cfg.profile_id,
            "adapter": cfg.adapter,
            "total_points": cfg.total_points,
            "done": False,
            "synthetic": True,
            "principal": "fault-campaign",
            "effective_config_sha256": cfg.sha256(),
        }
        options = {
            "ensure_ascii": False,
            "sort_keys": True,
            "separators": (",", ":"),
        }
        writer.execute(
            """INSERT INTO runs(run_id, config_json, snapshot_json, status, updated_at_s)
               VALUES (?, ?, ?, 'active', 1000.0)""",
            (
                run_id,
                json.dumps(cfg.to_dict(), **options),
                json.dumps(snapshot, **options),
            ),
        )
        writer.commit()

        candidate_directory = tmp_path / "wal-without-shm"
        candidate_directory.mkdir()
        candidate = candidate_directory / "control.sqlite3"
        shutil.copyfile(source.path, candidate)
        shutil.copyfile(
            Path(f"{source.path}-wal"),
            Path(f"{candidate}-wal"),
        )
        before = {
            path.name: path.read_bytes() for path in candidate_directory.iterdir()
        }

        report = verify_control_store(candidate)

        assert report.valid is True
        assert report.active_runs == 1
        assert report.wal_bytes > 0
        after = {
            path.name: path.read_bytes() for path in candidate_directory.iterdir()
        }
        assert after == before
        assert not Path(f"{candidate}-shm").exists()
    finally:
        writer.close()


def test_campaign_keeps_clock_and_expired_approval_guards() -> None:
    clock = MutableClock()
    adapter = DeviceFreePhysicalAdapter(clock)
    cfg = _config(adapter.name)
    readiness = adapter.hardware_preflight(cfg)

    with pytest.raises(HardwareNotReadyError, match="stale"):
        readiness.assert_ready(clock() + readiness.max_age_s + 1.0)
    with pytest.raises(HardwareNotReadyError, match="future-dated"):
        readiness.assert_ready(clock() - 1.0)

    operator = Principal("operator", {"physical_operator"})
    approvals = InMemoryOneShotApprovalProvider(clock=clock)
    approval_id = approvals.grant(
        plan_sha256="a" * 64,
        principal=operator,
        expires_at=clock() + 1.0,
    )
    clock.value += 1.0
    with pytest.raises(ApprovalError, match="expired"):
        approvals.consume(
            approval_id,
            plan_sha256="a" * 64,
            principal=operator,
        )
