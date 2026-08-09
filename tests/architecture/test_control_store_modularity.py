"""Architecture guards for the decomposed SQLite control store."""

from __future__ import annotations

import ast
import inspect
import os
import subprocess
import sys
from pathlib import Path

import tisl.service as service
from tisl.service import control_store_backend as backend
from tisl.service import control_store_capacity as capacity
from tisl.service import control_store_records as records
from tisl.service import control_store_recovery as recovery
from tisl.service import control_store_run_journal as run_journal
from tisl.service import control_store_validation as validation
from tisl.service import control_store_ops, persistence


ROOT = Path(__file__).resolve().parents[2]
CONTROL_STORE_MODULES = (
    "tisl.service.control_store_backend",
    "tisl.service.control_store_validation",
    "tisl.service.control_store_records",
    "tisl.service.control_store_recovery",
    "tisl.service.control_store_run_journal",
    "tisl.service.control_store_capacity",
    "tisl.service.persistence",
)
OPERATION_OWNERS = {
    records.ControlRecordOperations: {
        "_append_audit_on_connection",
        "inhibit_status",
        "latch_inhibit",
        "save_prepared_plan",
        "load_prepared_plan",
        "lookup_idempotency",
        "reserve_idempotency",
        "complete_idempotency",
        "append_audit",
        "verify_audit",
    },
    run_journal.RunJournalOperations: {
        "record_run_intent",
        "record_run_event",
        "record_run_snapshot",
        "finalize_hardware_run",
        "reconcile_hardware_finalization",
        "recover_incomplete_runs",
        "_recover_incomplete_runs_after_controller_lock",
        "_recover_incomplete_runs",
        "load_run_rows",
        "load_run_row",
        "run_events",
    },
    capacity.ControlStoreCapacityOperations: {"capacity_status"},
}
CONTROL_STORE_OPS_IDENTITY_EXPORTS = (
    "ControlStoreError",
    "CONTROL_STORE_TABLES",
    "_decode_inhibit_row",
    "_verify_audit_and_inhibit",
    "_verify_application_rows",
    "_verify_control_store_schema",
)
CONTROL_STORE_OPS_VALUE_EXPORTS = (
    "APPLICATION_ROWS_MALFORMED_ERROR",
    "GENESIS_SHA256",
    "INHIBIT_AUDIT_MISMATCH_ERROR",
    "INHIBIT_MALFORMED_ERROR",
    "SCHEMA_MISMATCH_ERROR",
    "SCHEMA_VERSION",
)
PERSISTENCE_PUBLIC_EXPORTS = frozenset(
    {
        "ControlStoreConflict",
        "ControlStoreError",
        "IdempotencyReservation",
        "SCHEMA_VERSION",
        "SqliteCapacityLimits",
        "SqliteControlStore",
    }
)


def test_persistence_facade_preserves_control_store_ops_dependencies() -> None:
    for name in CONTROL_STORE_OPS_IDENTITY_EXPORTS:
        assert getattr(persistence, name) is getattr(validation, name)
        assert getattr(control_store_ops, name) is getattr(persistence, name)
    for name in CONTROL_STORE_OPS_VALUE_EXPORTS:
        assert getattr(persistence, name) == getattr(validation, name)
        assert getattr(control_store_ops, name) == getattr(persistence, name)


def test_persistence_facade_preserves_public_service_contract() -> None:
    assert persistence.ControlStoreError is validation.ControlStoreError
    assert persistence.ControlStoreConflict is validation.ControlStoreConflict
    assert service.ControlStoreError is persistence.ControlStoreError
    assert service.SqliteCapacityLimits is persistence.SqliteCapacityLimits
    assert service.SqliteControlStore is persistence.SqliteControlStore
    assert frozenset(persistence.__all__) == PERSISTENCE_PUBLIC_EXPORTS


def test_operation_methods_are_inherited_from_their_real_owner_modules() -> None:
    for owner, method_names in OPERATION_OWNERS.items():
        for method_name in method_names:
            assert method_name not in persistence.SqliteControlStore.__dict__
            assert getattr(persistence.SqliteControlStore, method_name) is getattr(
                owner, method_name,
            )


def test_facade_alone_owns_connection_creation_and_stays_bounded() -> None:
    facade_source = inspect.getsource(persistence)
    assert len(facade_source.splitlines()) <= 375
    assert "def _connect(" in facade_source
    assert "def _connection(" in facade_source
    for module in (backend, records, recovery, run_journal, capacity):
        source = inspect.getsource(module)
        assert "sqlite3.connect(" not in source
    for sql_fragment in (
        "INSERT INTO prepared_plans",
        "INSERT INTO idempotency",
        "INSERT INTO audit_log",
        "INSERT INTO runs",
        "INSERT INTO run_events",
    ):
        assert sql_fragment not in facade_source


def test_operation_modules_have_no_import_back_edge_to_the_facade() -> None:
    for module in (backend, records, recovery, run_journal, capacity):
        tree = ast.parse(inspect.getsource(module))
        imported_modules = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module is not None
        }
        assert "persistence" not in imported_modules
        assert "tisl.service.persistence" not in imported_modules


def test_control_store_modules_import_with_every_module_first_without_a_cycle() -> None:
    environment = dict(os.environ)
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(ROOT / "src"), environment.get("PYTHONPATH", "")) if part
    )
    import_orders = [
        (module, *(item for item in CONTROL_STORE_MODULES if item != module))
        for module in CONTROL_STORE_MODULES
    ]
    import_orders.append(tuple(reversed(CONTROL_STORE_MODULES)))
    for import_order in import_orders:
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "; ".join(f"import {module}" for module in import_order),
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
        )

        assert completed.returncode == 0, (
            f"import order {import_order!r} failed:\n"
            f"{completed.stdout}{completed.stderr}"
        )
