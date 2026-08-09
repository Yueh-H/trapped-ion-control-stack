import json
import sqlite3
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor

import pytest

from tisl.contracts import RunConfig, ScanAxis, sha256_of
from tisl.service import (
    DisabledAuthenticator,
    HardwareControlPlane,
    InMemoryOneShotApprovalProvider,
    RunManager,
)
from tisl.service.persistence import (
    ControlStoreConflict,
    ControlStoreError,
    SqliteControlStore,
    _sha256,
)


def store(tmp_path, *, now=1000.0):
    return SqliteControlStore(tmp_path / "control.sqlite3", now=lambda: now)


def _run_config(label: str, *, adapter: str = "sim") -> RunConfig:
    return RunConfig(
        profile_id="control-persistence",
        adapter=adapter,
        axes=(ScanAxis("raman", "time", 0.0, 1.0, 1),),
        shots=2,
        seed=1,
        analysis="rabi",
        label=label,
    )


def _prepared_plan(cfg: RunConfig, *, revision: int = 4) -> dict:
    readiness = {"adapter": cfg.adapter, "state_revision": revision}
    body = {
        "adapter": cfg.adapter,
        "config": cfg.to_dict(),
        "config_sha256": cfg.sha256(),
        "execution_timeout_s": 5.0,
        "readiness": readiness,
        "readiness_sha256": _sha256(readiness),
        "readiness_revision": revision,
    }
    return {**body, "plan_sha256": _sha256(body)}


def _run_snapshot(
    cfg: RunConfig,
    run_id: str,
    *,
    synthetic: bool | None,
    principal: str = "test-principal",
    request_sha256: str | None = None,
    plan_sha256: str | None = None,
) -> dict:
    snapshot = {
        "run_id": run_id,
        "profile_id": cfg.profile_id,
        "adapter": cfg.adapter,
        "total_points": cfg.total_points,
        "done": False,
        "principal": principal,
        "effective_config_sha256": cfg.sha256(),
    }
    if synthetic is not None:
        snapshot["synthetic"] = synthetic
    if request_sha256 is not None:
        snapshot["control_request_sha256"] = request_sha256
    if plan_sha256 is not None:
        snapshot["control_plan_sha256"] = plan_sha256
    return snapshot


def _completed_idempotency_fixture(subject: SqliteControlStore) -> dict:
    principal = "physical-operator"
    request_key = "bound-start"
    run_id = "20260808-120000-bound-start-cafe"
    cfg = _run_config("bound-start", adapter="physical-test")
    plan = _prepared_plan(cfg)
    request_sha256 = _sha256({
        "principal": principal,
        "plan_sha256": plan["plan_sha256"],
        "idempotency_key": request_key,
    })
    response = {
        "run_id": run_id,
        "plan_sha256": plan["plan_sha256"],
        "idempotent_replay": False,
        "execution_timeout_s": 5.0,
    }
    subject.save_prepared_plan(plan)
    subject.reserve_idempotency(
        principal=principal,
        request_key=request_key,
        request_sha256=request_sha256,
    )
    subject.record_run_intent(
        run_id=run_id,
        config=cfg.to_dict(),
        snapshot=_run_snapshot(
            cfg,
            run_id,
            synthetic=False,
            principal=principal,
            request_sha256=request_sha256,
            plan_sha256=plan["plan_sha256"],
        ),
    )
    subject.complete_idempotency(
        principal=principal,
        request_key=request_key,
        request_sha256=request_sha256,
        response=response,
    )
    return {
        "principal": principal,
        "request_key": request_key,
        "request_sha256": request_sha256,
        "run_id": run_id,
        "config": cfg,
        "plan": plan,
        "response": response,
    }


def test_hardware_finalization_reconciles_commit_success_with_lost_ack(
    tmp_path, monkeypatch,
) -> None:
    subject = store(tmp_path)
    cfg = _run_config("ambiguous-commit", adapter="physical-test")
    run_id = "20260808-000000-ambiguous-commit-0001"
    active = _run_snapshot(
        cfg,
        run_id,
        synthetic=False,
        principal="physical-operator",
        request_sha256="d" * 64,
        plan_sha256="e" * 64,
    )
    subject.record_run_intent(
        run_id=run_id, config=cfg.to_dict(), snapshot=active,
    )
    final_snapshot = {
        **active,
        "done": True,
        "durable_finalized": True,
        "unsafe": False,
        "terminal_snapshot_staged": True,
        "terminal_audit_complete": True,
        "hardware_cleanup_complete": False,
        "settlement_stage": "terminal_committed",
        "terminal_state": "completed",
        "completed_points": 1,
        "is_partial": False,
        "fit": None,
        "evidence": {"schema_version": "test-evidence/v1"},
    }
    audit_payload = {
        **final_snapshot,
        "provisional": False,
        "terminal_lifecycle_committed": True,
        "settlement_stage_audit_succeeded": True,
    }
    terminal_events = [{
        "type": "lifecycle",
        "run_id": run_id,
        "phase": "finalized",
        "outcome": "completed",
        "state_rev": 1,
        "detail": {"durable_lifecycle_complete": True},
    }]
    original_connect = subject._connect
    connection_count = 0

    class CommitThenRaise:
        def __init__(self, connection):
            self._connection = connection

        def __enter__(self):
            self._connection.__enter__()
            return self

        def __exit__(self, exc_type, exc, traceback):
            return self._connection.__exit__(exc_type, exc, traceback)

        def __getattr__(self, name):
            return getattr(self._connection, name)

        def commit(self):
            self._connection.commit()
            raise sqlite3.OperationalError("injected lost commit acknowledgement")

    def connect_with_one_ambiguous_commit():
        nonlocal connection_count
        connection_count += 1
        connection = original_connect()
        if connection_count == 1:
            return CommitThenRaise(connection)
        return connection

    monkeypatch.setattr(subject, "_connect", connect_with_one_ambiguous_commit)
    digest = subject.finalize_hardware_run(
        run_id=run_id,
        snapshot=final_snapshot,
        status="completed",
        principal="physical-operator",
        audit_payload=audit_payload,
        terminal_events=terminal_events,
    )

    durable = subject.load_run_row(run_id)
    assert durable is not None and durable["status"] == "completed"
    assert durable["snapshot"]["terminal_evidence_sha256"] == digest
    assert subject.verify_audit()["valid"] is True
    lifecycle = [
        event["payload"]
        for event in subject.run_events(run_id)
        if event["event_type"] == "lifecycle"
    ]
    assert [(event["state_rev"], event["outcome"]) for event in lifecycle] == [
        (1, "completed")
    ]

    recovered_manager = RunManager(
        source_commit="ambiguous-commit-recovery",
        store=subject,
        recover_incomplete=False,
    )
    recovered_control = HardwareControlPlane(
        recovered_manager,
        store=subject,
        authenticator=DisabledAuthenticator(),
        approvals=InMemoryOneShotApprovalProvider(),
        lease_path=tmp_path / "ambiguous-commit-recovery.lease",
    )
    recovery_status = recovered_control.status()
    assert recovery_status["restart_recovery_required"] is True
    assert recovery_status["degraded"] is True
    assert recovery_status["software_inhibit"]["latched_by"] == (
        "system:restart-recovery"
    )
    recovered = subject.load_run_row(run_id)
    assert recovered is not None
    assert recovered["status"] == "completed"
    assert recovered["snapshot"]["hardware_cleanup_complete"] is False
    assert "operator verification" in recovered["snapshot"]["cleanup_warning"]
    recovered_control.close()

    with pytest.raises(ControlStoreConflict, match="settlement warnings"):
        subject.record_run_event(
            run_id=run_id,
            event_type="point",
            payload={"type": "point", "run_id": run_id, "index": 99},
        )

    forged_event = dict(terminal_events[0])
    forged_event["detail"] = {"durable_lifecycle_complete": False}
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        connection.execute(
            "UPDATE run_events SET payload_json = ? WHERE run_id = ? AND sequence = 1",
            (
                json.dumps(
                    forged_event,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                run_id,
            ),
        )
    with pytest.raises(ControlStoreError):
        subject.verify_audit()


def test_software_inhibit_is_persistent_and_idempotent(tmp_path):
    first = store(tmp_path).latch_inhibit(
        principal="operator-1", reason="operator requested stop",
    )
    second = store(tmp_path, now=2000.0).latch_inhibit(
        principal="operator-2", reason="a later duplicate",
    )

    assert first == second
    assert second["latched"] is True
    assert second["latched_by"] == "operator-1"
    assert second["is_physical_interlock"] is False
    assert second["reset"] == "out_of_band_only_after_verified_safe_state"


def test_deleted_or_modified_inhibit_row_cannot_disagree_with_latch_audit(tmp_path):
    deleted = store(tmp_path / "deleted")
    deleted.latch_inhibit(principal="operator", reason="must remain latched")
    with closing(sqlite3.connect(deleted.path)) as connection, connection:
        connection.execute(
            "DELETE FROM control_state WHERE key = 'software_inhibit'"
        )
        connection.commit()
    with pytest.raises(ControlStoreError, match="does not match latch audit"):
        deleted.verify_audit()
    with pytest.raises(ControlStoreError, match="does not match latch audit"):
        deleted.inhibit_status()

    modified = store(tmp_path / "modified")
    latch = modified.latch_inhibit(principal="operator", reason="original")
    forged = {**latch, "reason": "forged-safe-state"}
    with closing(sqlite3.connect(modified.path)) as connection, connection:
        connection.execute(
            "UPDATE control_state SET value_json = ? "
            "WHERE key = 'software_inhibit'",
            (json.dumps(forged, sort_keys=True, separators=(",", ":")),),
        )
        connection.commit()
    with pytest.raises(ControlStoreError, match="does not match latch audit"):
        modified.verify_audit()


def test_inhibit_audit_binding_rejects_missing_or_extra_latch_entry(tmp_path):
    missing = store(tmp_path / "missing-audit")
    latch = {
        "latched": True,
        "latched_at_s": 1000.0,
        "latched_by": "operator",
        "reason": "crash between state and audit",
        "reports": [],
        "reset": "out_of_band_only_after_verified_safe_state",
        "is_physical_interlock": False,
    }
    with closing(sqlite3.connect(missing.path)) as connection, connection:
        connection.execute(
            "INSERT INTO control_state(key, value_json, updated_at_s) VALUES (?, ?, ?)",
            (
                "software_inhibit",
                json.dumps(latch, sort_keys=True, separators=(",", ":")),
                1000.0,
            ),
        )
        connection.commit()
    with pytest.raises(ControlStoreError, match="does not match latch audit"):
        missing.verify_audit()

    extra = store(tmp_path / "extra-audit")
    persisted = extra.latch_inhibit(principal="operator", reason="latched once")
    extra.append_audit(
        principal="operator",
        action="hardware.software_inhibit.latched",
        target="controller",
        payload=persisted,
    )
    with pytest.raises(ControlStoreError, match="does not match latch audit"):
        extra.verify_audit()


@pytest.mark.parametrize(
    ("field", "replacement"),
    [("latched_at_s", True), ("is_physical_interlock", 0)],
)
def test_inhibit_binding_uses_exact_json_types(tmp_path, field, replacement):
    subject = store(tmp_path)
    subject.latch_inhibit(principal="operator", reason="exact binding")
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT * FROM audit_log WHERE sequence = 1"
        ).fetchone()
        payload = json.loads(row["payload_json"])
        payload[field] = replacement
        body = {
            "occurred_at_s": row["occurred_at_s"],
            "principal": row["principal"],
            "action": row["action"],
            "target": row["target"],
            "payload": payload,
            "previous_sha256": row["previous_sha256"],
        }
        connection.execute(
            "UPDATE audit_log SET payload_json = ?, entry_sha256 = ? "
            "WHERE sequence = 1",
            (
                json.dumps(payload, sort_keys=True, separators=(",", ":")),
                _sha256(body),
            ),
        )
        connection.commit()

    with pytest.raises(ControlStoreError, match="does not match latch audit"):
        subject.verify_audit()


def test_prepared_plan_hash_cannot_alias_different_content(tmp_path):
    subject = store(tmp_path)
    plan = _prepared_plan(_run_config("prepared", adapter="physical-test"))
    subject.save_prepared_plan(plan)
    subject.save_prepared_plan(plan)
    assert subject.load_prepared_plan(plan["plan_sha256"]) == json.loads(json.dumps(plan))

    with pytest.raises(ControlStoreError, match="application rows"):
        subject.save_prepared_plan({**plan, "readiness_revision": 5})


def test_idempotency_is_principal_scoped_and_response_is_immutable(tmp_path):
    subject = store(tmp_path)
    principal = "op"
    request_key = "start-1"
    cfg = _run_config("bound-response", adapter="physical-test")
    plan = _prepared_plan(cfg)
    subject.save_prepared_plan(plan)
    digest = _sha256({
        "principal": principal,
        "plan_sha256": plan["plan_sha256"],
        "idempotency_key": request_key,
    })
    assert subject.reserve_idempotency(
        principal=principal, request_key=request_key, request_sha256=digest,
    ).reserved
    with pytest.raises(ControlStoreConflict, match="indeterminate"):
        subject.reserve_idempotency(
            principal=principal, request_key=request_key, request_sha256=digest,
        )

    run_id = "run-1"
    subject.record_run_intent(
        run_id=run_id,
        config=cfg.to_dict(),
        snapshot=_run_snapshot(
            cfg,
            run_id,
            synthetic=False,
            principal=principal,
            request_sha256=digest,
            plan_sha256=plan["plan_sha256"],
        ),
    )
    response = {
        "run_id": run_id,
        "plan_sha256": plan["plan_sha256"],
        "idempotent_replay": False,
        "execution_timeout_s": 5.0,
    }
    subject.complete_idempotency(
        principal=principal, request_key=request_key, request_sha256=digest,
        response=response,
    )
    replay = subject.reserve_idempotency(
        principal=principal, request_key=request_key, request_sha256=digest,
    )
    assert replay.reserved is False and replay.response == response
    assert subject.lookup_idempotency(
        principal=principal, request_key=request_key, request_sha256=digest,
    ).response == response
    with pytest.raises(ControlStoreConflict, match="different request"):
        subject.reserve_idempotency(
            principal=principal, request_key=request_key, request_sha256="e" * 64,
        )
    another_digest = _sha256({
        "principal": "another-op",
        "plan_sha256": plan["plan_sha256"],
        "idempotency_key": request_key,
    })
    assert subject.reserve_idempotency(
        principal="another-op", request_key=request_key,
        request_sha256=another_digest,
    ).reserved


def test_concurrent_idempotency_reservation_has_one_winner(tmp_path):
    subject = store(tmp_path)

    def reserve():
        try:
            return subject.reserve_idempotency(
                principal="op", request_key="race", request_sha256="f" * 64,
            ).reserved
        except ControlStoreConflict:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda _index: reserve(), range(8)))
    assert outcomes.count(True) == 1


@pytest.mark.parametrize(
    "mutation",
    ["malformed", "noncanonical", "missing", "extra", "forged", "other-run"],
)
def test_completed_idempotency_replay_rejects_mutated_or_unbound_response(
    tmp_path, mutation,
):
    subject = store(tmp_path)
    seeded = _completed_idempotency_fixture(subject)
    response = dict(seeded["response"])
    if mutation == "malformed":
        encoded = "{"
    elif mutation == "noncanonical":
        encoded = json.dumps(response, indent=2)
    elif mutation == "missing":
        response.pop("execution_timeout_s")
        encoded = json.dumps(response, sort_keys=True, separators=(",", ":"))
    elif mutation == "extra":
        response["unexpected"] = "sensitive-forgery"
        encoded = json.dumps(response, sort_keys=True, separators=(",", ":"))
    elif mutation == "forged":
        response["run_id"] = "forged-physical-run"
        encoded = json.dumps(response, sort_keys=True, separators=(",", ":"))
    else:
        other_run_id = "20260808-120001-other-run-cafe"
        subject.record_run_intent(
            run_id=other_run_id,
            config=seeded["config"].to_dict(),
            snapshot=_run_snapshot(
                seeded["config"],
                other_run_id,
                synthetic=False,
                principal=seeded["principal"],
                request_sha256="f" * 64,
                plan_sha256=seeded["plan"]["plan_sha256"],
            ),
        )
        response["run_id"] = other_run_id
        encoded = json.dumps(response, sort_keys=True, separators=(",", ":"))
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        connection.execute(
            "UPDATE idempotency SET response_json = ?",
            (encoded,),
        )
        connection.commit()

    parameters = {
        "principal": seeded["principal"],
        "request_key": seeded["request_key"],
        "request_sha256": seeded["request_sha256"],
    }
    with pytest.raises(ControlStoreError, match="malformed or unbound"):
        subject.lookup_idempotency(**parameters)
    with pytest.raises(ControlStoreError, match="malformed or unbound"):
        subject.reserve_idempotency(**parameters)


def test_valid_completed_replay_does_not_depend_on_audit_gate(tmp_path):
    subject = store(tmp_path)
    seeded = _completed_idempotency_fixture(subject)
    subject.append_audit(
        principal="operator",
        action="sensitive-audit",
        target="controller",
        payload={"valid_before_tamper": True},
    )
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        connection.execute(
            "UPDATE audit_log SET payload_json = '{' WHERE sequence = 1"
        )
        connection.commit()

    with pytest.raises(ControlStoreError, match="audit payload is malformed"):
        subject.verify_audit()
    replay = subject.lookup_idempotency(
        principal=seeded["principal"],
        request_key=seeded["request_key"],
        request_sha256=seeded["request_sha256"],
    )
    assert replay is not None
    assert replay.response == seeded["response"]


def test_idempotency_completion_requires_exact_bound_response(tmp_path):
    subject = store(tmp_path)
    principal = "physical-operator"
    request_key = "invalid-completion"
    cfg = _run_config("invalid-completion", adapter="physical-test")
    plan = _prepared_plan(cfg)
    request_sha256 = _sha256({
        "principal": principal,
        "plan_sha256": plan["plan_sha256"],
        "idempotency_key": request_key,
    })
    subject.save_prepared_plan(plan)
    subject.reserve_idempotency(
        principal=principal,
        request_key=request_key,
        request_sha256=request_sha256,
    )
    run_id = "20260808-120002-invalid-completion-cafe"
    subject.record_run_intent(
        run_id=run_id,
        config=cfg.to_dict(),
        snapshot=_run_snapshot(
            cfg,
            run_id,
            synthetic=False,
            principal=principal,
            request_sha256=request_sha256,
            plan_sha256=plan["plan_sha256"],
        ),
    )

    with pytest.raises(ControlStoreError, match="malformed or unbound"):
        subject.complete_idempotency(
            principal=principal,
            request_key=request_key,
            request_sha256=request_sha256,
            response={"run_id": run_id},
        )
    with pytest.raises(ControlStoreConflict, match="indeterminate"):
        subject.lookup_idempotency(
            principal=principal,
            request_key=request_key,
            request_sha256=request_sha256,
        )


def test_audit_hash_chain_detects_database_tampering(tmp_path):
    subject = store(tmp_path)
    subject.append_audit(
        principal="op", action="prepare", target="plan", payload={"x": 1},
    )
    subject.append_audit(
        principal="op", action="start", target="run", payload={"x": 2},
    )
    assert subject.verify_audit()["entries"] == 2

    connection = sqlite3.connect(subject.path)
    try:
        connection.execute(
            "UPDATE audit_log SET payload_json = ? WHERE sequence = 1",
            (json.dumps({"x": 999}, separators=(",", ":")),),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(ControlStoreError, match="hash chain"):
        subject.verify_audit()


@pytest.mark.parametrize(
    "corrupt_payload",
    [sqlite3.Binary(b"\x80"), '{"value":"\\ud800"}', '{"value":NaN}'],
)
def test_invalid_audit_json_is_a_control_store_error(tmp_path, corrupt_payload):
    subject = store(tmp_path)
    subject.append_audit(
        principal="operator", action="test", target="controller", payload={"ok": True},
    )
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        connection.execute(
            "UPDATE audit_log SET payload_json = ? WHERE sequence = 1",
            (corrupt_payload,),
        )
        connection.commit()

    with pytest.raises(ControlStoreError, match="audit payload is malformed"):
        subject.verify_audit()
    with pytest.raises(ControlStoreError, match="audit payload is malformed"):
        subject.inhibit_status()


def test_generic_recovery_atomically_refuses_mixed_active_ownership(tmp_path):
    subject = store(tmp_path)
    synthetic_cfg = _run_config("synthetic-active")
    physical_cfg = _run_config("physical-active")
    subject.record_run_intent(
        run_id="synthetic-run",
        config=synthetic_cfg.to_dict(),
        snapshot=_run_snapshot(
            synthetic_cfg, "synthetic-run", synthetic=True,
        ),
    )
    subject.record_run_intent(
        run_id="physical-run",
        config=physical_cfg.to_dict(),
        snapshot=_run_snapshot(
            physical_cfg,
            "physical-run",
            synthetic=False,
            request_sha256="d" * 64,
            plan_sha256="e" * 64,
        ),
    )
    before = subject.load_run_rows()

    with pytest.raises(ControlStoreConflict, match="exclusive HardwareControlPlane"):
        subject.recover_incomplete_runs()

    assert subject.load_run_rows() == before
    assert subject.inhibit_status() == {"latched": False}
    assert subject.verify_audit()["entries"] == 0


def test_controller_owned_physical_run_recovery_atomically_latches_inhibit(tmp_path):
    subject = store(tmp_path)
    run_id = "20260808-000000-unknown-active-0001"
    cfg = _run_config("controller-owned-unknown")
    snapshot = _run_snapshot(
        cfg,
        run_id,
        synthetic=False,
        request_sha256="d" * 64,
        plan_sha256="e" * 64,
    )
    subject.record_run_intent(
        run_id=run_id, config=cfg.to_dict(), snapshot=snapshot,
    )
    subject.record_run_event(
        run_id=run_id, event_type="lifecycle", payload={"phase": "running"},
    )

    owner_store = store(tmp_path, now=2000.0)
    manager = RunManager(
        source_commit="controller-owner",
        store=owner_store,
        recover_incomplete=False,
    )
    control = HardwareControlPlane(
        manager,
        store=owner_store,
        authenticator=DisabledAuthenticator(),
        approvals=InMemoryOneShotApprovalProvider(),
        lease_path=tmp_path / "physical-run.lease",
    )
    try:
        recovered = manager.list_runs()[0]
        assert recovered["done"] is True
        assert recovered["recovered_after_restart"] is True
    finally:
        control.close()
    rows = subject.load_run_rows()
    assert rows[0]["status"] == "error"
    assert "indeterminate" in rows[0]["snapshot"]["error"]
    assert subject.run_events(run_id)[0]["event_type"] == "lifecycle"
    inhibit = subject.inhibit_status()
    assert inhibit["latched"] is True
    assert inhibit["latched_by"] == "system:restart-recovery"
    assert inhibit["reports"] == [
        {"run_id": run_id, "recovered_after_restart": True}
    ]
    assert subject.verify_audit()["entries"] == 1


def test_direct_run_events_default_preserves_complete_bounded_history(tmp_path):
    subject = store(tmp_path)
    cfg = _run_config("direct-history")
    run_id = "20260808-000000-direct-history-0001"
    subject.record_run_intent(
        run_id=run_id,
        config=cfg.to_dict(),
        snapshot=_run_snapshot(cfg, run_id, synthetic=True),
    )
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        connection.executemany(
            """INSERT INTO run_events(
                   run_id, sequence, event_type, payload_json, occurred_at_s
               ) VALUES (?, ?, 'point', ?, 1000.0)""",
            [
                (
                    run_id,
                    sequence,
                    json.dumps(
                        {"index": sequence - 1},
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                )
                for sequence in range(1, 1_002)
            ],
        )

    complete = subject.run_events(run_id)
    assert len(complete) == 1_001
    assert complete[-1]["sequence"] == 1_001
    assert len(subject.run_events(run_id, limit=1_000)) == 1_000


def test_the_persistence_hash_matches_the_contracts_canonical_hash():
    """`_sha256` 與 `contracts.sha256_of` 必須 byte-for-byte 一致。

    admission 的 `config_sha256` 由 contracts 端計算，完整性驗證由
    persistence 端重算；兩份實作是刻意分開的（persistence 另外拒絕
    non-finite JSON），但只要任一邊改了編碼參數，硬體 plan 的
    exact-match 驗證就會靜默失效。這條測試讓那種漂移當場現形。
    """
    payloads = [
        {"b": 1, "a": [1, 2.5, True, None, "文"], "nested": {"y": {}, "x": []}},
        {"empty": {}, "zero": 0, "neg": -1.25, "text": "ascii"},
        _run_config("hash-parity").to_dict(),
    ]
    for payload in payloads:
        assert _sha256(payload) == sha256_of(payload)
