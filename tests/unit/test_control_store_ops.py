from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing

import pytest

from tisl.cli import main
from tisl.contracts import RunConfig, ScanAxis
from tisl.service.control_store_ops import (
    ControlStoreInvalid,
    ControlStoreOperationsError,
    ControlStoreUnreadable,
    ControlStoreUsageError,
    _public_error,
    backup_control_store,
    verify_control_store,
)
from tisl.service.persistence import ControlStoreError, SqliteControlStore, _sha256


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def _store(tmp_path):
    return SqliteControlStore(tmp_path / "control.sqlite3", now=lambda: 1000.0)


def _wal_run_payloads(run_id: str) -> tuple[str, str]:
    cfg = RunConfig(
        profile_id="control-store-ops",
        adapter="sim",
        axes=(ScanAxis("raman", "time", 0.0, 1.0, 1),),
        shots=2,
        seed=1,
        analysis="rabi",
        label="wal-run",
    )
    snapshot = {
        "run_id": run_id,
        "profile_id": cfg.profile_id,
        "adapter": cfg.adapter,
        "total_points": cfg.total_points,
        "done": False,
        "synthetic": True,
        "principal": "wal-test",
        "effective_config_sha256": cfg.sha256(),
    }
    options = {"ensure_ascii": False, "sort_keys": True, "separators": (",", ":")}
    return json.dumps(cfg.to_dict(), **options), json.dumps(snapshot, **options)


def _seed_bound_application_rows(subject: SqliteControlStore) -> dict:
    principal = "sensitive-principal"
    request_key = "sensitive-idempotency-key"
    run_id = "20260808-120000-bound-run-cafe"
    cfg = RunConfig(
        profile_id="control-store-integrity",
        adapter="physical-test",
        axes=(ScanAxis("raman", "time", 0.0, 1.0, 1),),
        shots=2,
        seed=1,
        analysis="rabi",
        label="bound-run",
    )
    readiness = {"adapter": cfg.adapter, "state_revision": 7}
    plan_body = {
        "adapter": cfg.adapter,
        "config": cfg.to_dict(),
        "config_sha256": cfg.sha256(),
        "execution_timeout_s": 5.0,
        "readiness": readiness,
        "readiness_sha256": _sha256(readiness),
        "readiness_revision": 7,
    }
    plan = {**plan_body, "plan_sha256": _sha256(plan_body)}
    request_sha256 = _sha256({
        "principal": principal,
        "plan_sha256": plan["plan_sha256"],
        "idempotency_key": request_key,
    })
    snapshot = {
        "run_id": run_id,
        "profile_id": cfg.profile_id,
        "adapter": cfg.adapter,
        "total_points": cfg.total_points,
        "done": False,
        "synthetic": False,
        "principal": principal,
        "effective_config_sha256": cfg.sha256(),
        "control_request_sha256": request_sha256,
        "control_plan_sha256": plan["plan_sha256"],
    }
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
        run_id=run_id, config=cfg.to_dict(), snapshot=snapshot,
    )
    subject.record_run_event(
        run_id=run_id,
        event_type="lifecycle",
        payload={"run_id": run_id, "phase": "created"},
    )
    subject.complete_idempotency(
        principal=principal,
        request_key=request_key,
        request_sha256=request_sha256,
        response=response,
    )
    subject.latch_inhibit(
        principal=principal, reason="sensitive integrity fixture",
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


def _weaken_idempotency_schema(path):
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
        connection.commit()


def test_new_store_is_private_without_changing_existing_modes(tmp_path):
    parent = tmp_path / "private-control"
    path = parent / "control.sqlite3"
    previous_umask = os.umask(0o777)
    try:
        SqliteControlStore(path)
    finally:
        os.umask(previous_umask)

    assert _mode(parent) == 0o700
    assert _mode(path) == 0o600

    path.chmod(0o640)
    parent.chmod(0o750)
    SqliteControlStore(path)
    assert _mode(parent) == 0o750
    assert _mode(path) == 0o640


def test_unknown_schema_fails_closed_before_any_database_write(tmp_path):
    subject = _store(tmp_path)
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        connection.execute(
            "UPDATE metadata SET value = '99' WHERE key = 'schema_version'"
        )
        connection.commit()
    before = subject.path.read_bytes()

    with pytest.raises(ControlStoreError, match="unsupported control-store schema"):
        SqliteControlStore(subject.path)

    assert subject.path.read_bytes() == before
    report = verify_control_store(subject.path)
    assert report.valid is False
    assert report.schema_version == 99
    public = report.to_public_dict()
    assert public["reachable"] is True
    assert public["degraded"] is True
    assert public["errors"] == [
        {
            "code": "unsupported_schema_version",
            "message": "unsupported control-store schema version",
        }
    ]
    assert subject.path.read_bytes() == before


def test_mutated_v1_schema_is_rejected_before_existing_open_can_repair_it(tmp_path):
    subject = _store(tmp_path)
    _weaken_idempotency_schema(subject.path)
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        before_inventory = connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY 1, 2"
        ).fetchall()
    before_database = subject.path.read_bytes()

    with pytest.raises(ControlStoreError, match="schema does not match"):
        SqliteControlStore(subject.path)

    with closing(sqlite3.connect(subject.path)) as connection, connection:
        after_inventory = connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY 1, 2"
        ).fetchall()
        assert connection.execute(
            "PRAGMA index_list('idempotency')"
        ).fetchall() == []
        weakened_sql = connection.execute(
            "SELECT sql FROM sqlite_schema "
            "WHERE type = 'table' AND name = 'idempotency'"
        ).fetchone()[0]
        assert "PRIMARY KEY" not in weakened_sql
        assert "CHECK" not in weakened_sql
    assert after_inventory == before_inventory
    assert subject.path.read_bytes() == before_database

    report = verify_control_store(subject.path)
    assert report.valid is False
    assert report.row_counts == {}
    assert report.to_public_dict()["errors"] == [{
        "code": "schema_definition_mismatch",
        "message": "control-store schema does not match required definition",
    }]


def test_schema_signature_includes_required_implicit_indexes(tmp_path):
    subject = _store(tmp_path)
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        required_sql = connection.execute(
            "SELECT sql FROM sqlite_schema "
            "WHERE type = 'table' AND name = 'idempotency'"
        ).fetchone()[0]
    _weaken_idempotency_schema(subject.path)
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        connection.execute("PRAGMA writable_schema = ON")
        connection.execute(
            "UPDATE sqlite_schema SET sql = ? "
            "WHERE type = 'table' AND name = 'idempotency'",
            (required_sql,),
        )
        connection.commit()
        connection.execute("PRAGMA writable_schema = OFF")

    with pytest.raises(ControlStoreError, match="schema does not match"):
        SqliteControlStore(subject.path)


def test_verify_missing_path_is_read_only_and_does_not_create_it(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(ControlStoreUnreadable, match="does not exist"):
        verify_control_store(path)
    assert not path.exists()


def test_online_backup_includes_live_wal_inhibit_and_valid_manifest(tmp_path):
    subject = _store(tmp_path)
    subject.latch_inhibit(principal="operator", reason="maintenance")
    writer = sqlite3.connect(subject.path)
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        config_json, snapshot_json = _wal_run_payloads("wal-run")
        writer.execute(
            """INSERT INTO runs(run_id, config_json, snapshot_json, status, updated_at_s)
               VALUES ('wal-run', ?, ?, 'active', 1000.0)""",
            (config_json, snapshot_json),
        )
        writer.commit()
        wal = subject.path.with_name(f"{subject.path.name}-wal")
        assert wal.stat().st_size > 0

        output = tmp_path / "backup-001"
        result = backup_control_store(subject.path, output)
    finally:
        writer.close()

    report = verify_control_store(output, full=True)
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    database = output / "control.sqlite3"
    expected_hash = hashlib.sha256(database.read_bytes()).hexdigest()

    assert report.valid is True
    assert report.active_runs == 1
    assert report.software_inhibit_latched is True
    assert report.row_counts["runs"] == 1
    assert result.database_sha256 == expected_hash
    assert manifest["database_sha256"] == expected_hash
    assert manifest["control_store_schema_version"] == 1
    assert manifest["audit_head_sha256"] == report.audit_head_sha256
    assert manifest["volatile_state_included"] is False
    assert manifest["backup_is_not_hardware_permission"] is True
    assert _mode(database) == 0o600
    assert _mode(output / "manifest.json") == 0o600


def test_verify_detects_manifest_and_audit_tampering(tmp_path):
    subject = _store(tmp_path)
    subject.append_audit(
        principal="operator", action="prepare", target="plan", payload={"x": 1}
    )
    output = tmp_path / "backup-tamper"
    backup_control_store(subject.path, output)

    manifest_path = output / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["database_sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert verify_control_store(output).valid is False

    database = output / "control.sqlite3"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "UPDATE audit_log SET payload_json = '{\"x\":999}' WHERE sequence = 1"
        )
        connection.commit()
    report = verify_control_store(database)
    assert report.valid is False
    assert report.audit_valid is False


@pytest.mark.parametrize(
    "mutation", ["deleted", "modified", "timestamp", "missing-audit", "extra-audit"],
)
def test_verify_reports_inhibit_audit_mismatch_without_payload(tmp_path, mutation):
    subject = _store(tmp_path)
    if mutation == "missing-audit":
        latch = {
            "latched": True,
            "latched_at_s": 1000.0,
            "latched_by": "sensitive-principal",
            "reason": "sensitive crash payload",
            "reports": [],
            "reset": "out_of_band_only_after_verified_safe_state",
            "is_physical_interlock": False,
        }
        with closing(sqlite3.connect(subject.path)) as connection, connection:
            connection.execute(
                "INSERT INTO control_state(key, value_json, updated_at_s) VALUES (?, ?, ?)",
                (
                    "software_inhibit",
                    json.dumps(latch, sort_keys=True, separators=(",", ":")),
                    1000.0,
                ),
            )
            connection.commit()
    else:
        latch = subject.latch_inhibit(
            principal="sensitive-principal", reason="sensitive latch payload",
        )
        with closing(sqlite3.connect(subject.path)) as connection, connection:
            if mutation == "deleted":
                connection.execute(
                    "DELETE FROM control_state WHERE key = 'software_inhibit'"
                )
            elif mutation == "modified":
                connection.execute(
                    "UPDATE control_state SET value_json = ? "
                    "WHERE key = 'software_inhibit'",
                    (
                        json.dumps(
                            {**latch, "reason": "sensitive forged payload"},
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    ),
                )
            elif mutation == "timestamp":
                connection.execute(
                    "UPDATE control_state SET updated_at_s = 2000.0 "
                    "WHERE key = 'software_inhibit'"
                )
            connection.commit()
        if mutation == "extra-audit":
            subject.append_audit(
                principal="sensitive-principal",
                action="hardware.software_inhibit.latched",
                target="controller",
                payload=latch,
            )

    report = verify_control_store(subject.path)
    public = report.to_public_dict()

    assert report.valid is False
    assert report.software_inhibit_latched is (mutation != "deleted")
    assert public["errors"] == [{
        "code": "durable_inhibit_audit_mismatch",
        "message": "software inhibit state does not match latch audit",
    }]
    assert "sensitive" not in json.dumps(public)


@pytest.mark.parametrize(
    ("target", "corrupt_value"),
    [
        ("control_state", sqlite3.Binary(b'{"latched":true}')),
        ("control_state", sqlite3.Binary(b"\x80")),
        ("control_state", '{"latched":'),
        ("control_state", '{"latched":true,"latched_at_s":NaN}'),
        ("control_state_timestamp", sqlite3.Binary(b"1000.0")),
        ("audit_log", sqlite3.Binary(b"{}")),
        ("audit_log", sqlite3.Binary(b"\x80")),
        ("audit_log", "{"),
        ("audit_log", '{"value":NaN}'),
        ("audit_log", '{"value":"\\ud800"}'),
    ],
)
def test_readable_invalid_json_is_sanitized_invalid_and_cli_exit_one(
    tmp_path, capsys, target, corrupt_value,
):
    subject = _store(tmp_path)
    subject.latch_inhibit(
        principal="sensitive-principal", reason="sensitive payload",
    )
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        if target == "control_state":
            connection.execute(
                "UPDATE control_state SET value_json = ? "
                "WHERE key = 'software_inhibit'",
                (corrupt_value,),
            )
        elif target == "control_state_timestamp":
            connection.execute(
                "UPDATE control_state SET updated_at_s = ? "
                "WHERE key = 'software_inhibit'",
                (corrupt_value,),
            )
        else:
            connection.execute(
                "UPDATE audit_log SET payload_json = ? WHERE sequence = 1",
                (corrupt_value,),
            )
        connection.commit()

    report = verify_control_store(subject.path)
    assert report.valid is False
    assert main(["control-store", "verify", "--store", str(subject.path)]) == 1
    public = json.loads(capsys.readouterr().out)
    assert public["valid"] is False
    assert public["verified"] is True
    assert "sensitive" not in json.dumps(public)
    assert public["errors"][0]["code"] in {
        "durable_inhibit_malformed",
        "audit_hash_chain_failed",
    }


@pytest.mark.parametrize(
    ("table", "column", "existing_open_rejects", "expected_code"),
    [
        (
            "prepared_plans",
            "payload_json",
            True,
            "application_row_integrity_failed",
        ),
        (
            "idempotency",
            "response_json",
            True,
            "application_row_integrity_failed",
        ),
        ("runs", "config_json", True, "application_row_integrity_failed"),
        ("runs", "snapshot_json", True, "application_row_integrity_failed"),
        (
            "run_events",
            "payload_json",
            True,
            "application_row_integrity_failed",
        ),
        ("control_state", "value_json", True, "durable_inhibit_malformed"),
        ("audit_log", "payload_json", False, "audit_hash_chain_failed"),
    ],
)
def test_every_json_column_corruption_rejects_verify_open_and_backup_safely(
    tmp_path,
    table,
    column,
    existing_open_rejects,
    expected_code,
):
    subject = _store(tmp_path)
    _seed_bound_application_rows(subject)
    with closing(sqlite3.connect(subject.path)) as connection, connection:
        connection.execute(
            f'UPDATE "{table}" SET "{column}" = ?',
            ('{"sensitive-corruption":',),
        )
        connection.commit()

    before = {
        path.name: path.read_bytes()
        for path in subject.path.parent.iterdir()
        if path.name.startswith(subject.path.name) and not path.name.endswith("-shm")
    }
    if existing_open_rejects:
        with pytest.raises(ControlStoreError):
            SqliteControlStore(subject.path)
    else:
        SqliteControlStore(subject.path)
    after = {
        path.name: path.read_bytes()
        for path in subject.path.parent.iterdir()
        if path.name.startswith(subject.path.name) and not path.name.endswith("-shm")
    }
    assert after == before

    report = verify_control_store(subject.path, full=True)
    public = report.to_public_dict()
    assert report.valid is False
    assert expected_code in {error["code"] for error in public["errors"]}
    encoded_public = json.dumps(public)
    assert "sensitive-corruption" not in encoded_public
    assert str(subject.path) not in encoded_public

    output = tmp_path / f"rejected-{table}-{column}"
    with pytest.raises(ControlStoreInvalid):
        backup_control_store(subject.path, output)
    assert not output.exists()


def test_public_error_mapping_has_a_sanitized_unknown_fallback():
    assert _public_error("secret future verifier payload") == {
        "code": "control_store_invalid",
        "message": "control store verification failed",
    }


def test_backup_refuses_existing_and_same_targets(tmp_path):
    subject = _store(tmp_path)
    existing = tmp_path / "already-there"
    existing.mkdir()
    marker = existing / "must-not-change"
    marker.write_text("existing destination", encoding="utf-8")

    with pytest.raises(ControlStoreUsageError, match="new directory"):
        backup_control_store(subject.path, existing)
    assert marker.read_text(encoding="utf-8") == "existing destination"
    with pytest.raises(ControlStoreUsageError, match="new directory"):
        backup_control_store(subject.path, subject.path)


def test_backup_publication_reservation_never_replaces_racing_empty_destination(
    tmp_path, monkeypatch,
):
    subject = _store(tmp_path)
    output = tmp_path / "racing-output"
    original_mkdir = os.mkdir

    def competitor_reserves(path, mode=0o777, *, dir_fd=None):
        if os.fspath(path) == os.fspath(output):
            original_mkdir(path, mode, dir_fd=dir_fd)
            raise FileExistsError(os.fspath(path))
        return original_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr("tisl.service.control_store_ops.os.mkdir", competitor_reserves)

    with pytest.raises(ControlStoreUsageError, match="new directory"):
        backup_control_store(subject.path, output)
    assert output.is_dir()
    assert list(output.iterdir()) == []


def test_incomplete_or_sidecar_backup_is_never_accepted(tmp_path, monkeypatch):
    subject = _store(tmp_path)
    output = tmp_path / "interrupted-output"
    published = []

    from tisl.service import control_store_ops

    original_publish = control_store_ops._publish_file_exclusive

    def fail_after_database(source, destination):
        original_publish(source, destination)
        published.append(destination.name)
        if destination.name == "control.sqlite3":
            raise OSError("injected publish failure")

    monkeypatch.setattr(control_store_ops, "_publish_file_exclusive", fail_after_database)
    with pytest.raises(ControlStoreOperationsError, match="cannot create"):
        backup_control_store(subject.path, output)
    assert published == ["control.sqlite3"]
    assert (output / "control.sqlite3").is_file()
    assert not (output / "manifest.json").exists()
    with pytest.raises(ControlStoreUnreadable, match="artifacts"):
        verify_control_store(output)


def test_post_publish_verify_refuses_a_corrupted_copy(tmp_path, monkeypatch):
    subject = _store(tmp_path)
    output = tmp_path / "corrupted-output"

    from tisl.service import control_store_ops

    original_publish = control_store_ops._publish_file_exclusive

    def publish_then_corrupt(source, destination):
        original_publish(source, destination)
        if destination.name == "control.sqlite3":
            with destination.open("r+b") as stream:
                stream.seek(-1, 2)
                byte = stream.read(1)
                stream.seek(-1, 2)
                stream.write(bytes([byte[0] ^ 1]))

    monkeypatch.setattr(control_store_ops, "_publish_file_exclusive", publish_then_corrupt)
    with pytest.raises(ControlStoreInvalid):
        backup_control_store(subject.path, output)
    assert {path.name for path in output.iterdir()} == {"control.sqlite3", "manifest.json"}
    assert verify_control_store(output).valid is False


@pytest.mark.parametrize("mutation", ["missing", "malformed", "extra"])
def test_backup_manifest_requires_exact_fields_and_utc_timestamp(tmp_path, mutation):
    subject = _store(tmp_path)
    output = tmp_path / "strict-manifest"
    backup_control_store(subject.path, output)
    manifest_path = output / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if mutation == "missing":
        del manifest["created_at_utc"]
    elif mutation == "malformed":
        manifest["created_at_utc"] = "2026-08-08T12:00:00"
    else:
        manifest["unexpected"] = True
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    report = verify_control_store(output)
    assert report.valid is False
    assert report.manifest_valid is False


def test_successful_backup_has_only_the_two_committed_artifacts(tmp_path):
    subject = _store(tmp_path)
    output = tmp_path / "exact-artifacts"
    backup_control_store(subject.path, output)

    assert {path.name for path in output.iterdir()} == {"control.sqlite3", "manifest.json"}
    (output / "control.sqlite3-wal").write_bytes(b"sidecar")
    with pytest.raises(ControlStoreUnreadable, match="artifacts"):
        verify_control_store(output / "manifest.json")

    (output / "control.sqlite3-wal").unlink()
    (output / "unexpected.txt").write_text("not a backup artifact", encoding="utf-8")
    with pytest.raises(ControlStoreUnreadable, match="artifacts"):
        verify_control_store(output)


def test_control_store_cli_json_and_exit_codes(tmp_path, capsys):
    subject = _store(tmp_path)
    assert main(["control-store", "verify", "--store", str(subject.path)]) == 0
    valid_payload = json.loads(capsys.readouterr().out)
    assert valid_payload["valid"] is True
    assert valid_payload["verified"] is True
    assert valid_payload["durable_inhibit"] == {
        "available": True,
        "latched": False,
    }
    assert valid_payload["runs"]["active"] == 0

    output = tmp_path / "cli-backup"
    assert main(
        [
            "control-store",
            "backup",
            "--store",
            str(subject.path),
            "--output",
            str(output),
        ]
    ) == 0
    backup_payload = json.loads(capsys.readouterr().out)
    assert backup_payload["valid"] is True
    assert verify_control_store(output).valid is True

    with closing(sqlite3.connect(subject.path)) as connection, connection:
        connection.execute(
            "UPDATE metadata SET value = '99' WHERE key = 'schema_version'"
        )
        connection.commit()
    assert main(["control-store", "verify", "--store", str(subject.path)]) == 1
    assert json.loads(capsys.readouterr().out)["valid"] is False

    missing = tmp_path / "missing.sqlite3"
    assert main(["control-store", "verify", "--store", str(missing)]) == 2
    unreadable = json.loads(capsys.readouterr().out)
    assert unreadable == {
        "error": "control-store path does not exist",
        "valid": False,
        "verified": False,
    }
    assert not missing.exists()
