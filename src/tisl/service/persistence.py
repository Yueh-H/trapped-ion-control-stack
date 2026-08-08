"""Durable single-controller state for the HTTP control boundary.

This module intentionally uses SQLite from the standard library.  The first
hardware bring-up needs crash-visible intent, idempotency and a latched
software inhibit; it does not need a distributed database.  SQLite also gives
us one transactional serialization point across threads and controller
processes on the same host.

Nothing in this store clears a software inhibit.  Clearing one requires an
out-of-band operator recovery flow that can verify a real safe state; an HTTP
request must not be able to manufacture that evidence.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any

from ..contracts import RunConfig, ScanAxis
from ..observability import ObservabilityHub


SCHEMA_VERSION = 1
GENESIS_SHA256 = "0" * 64
CONTROL_STORE_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS control_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at_s REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS prepared_plans (
    plan_sha256 TEXT PRIMARY KEY,
    adapter TEXT NOT NULL,
    config_sha256 TEXT NOT NULL,
    readiness_sha256 TEXT NOT NULL,
    readiness_revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    created_at_s REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
    principal TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('reserved', 'completed')),
    response_json TEXT,
    created_at_s REAL NOT NULL,
    updated_at_s REAL NOT NULL,
    PRIMARY KEY (principal, request_key)
);
CREATE TABLE IF NOT EXISTS audit_log (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at_s REAL NOT NULL,
    principal TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    previous_sha256 TEXT NOT NULL,
    entry_sha256 TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at_s REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS run_events (
    run_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    occurred_at_s REAL NOT NULL,
    PRIMARY KEY (run_id, sequence),
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);
"""
SCHEMA_MISMATCH_ERROR = "control-store schema does not match required definition"
INHIBIT_AUDIT_MISMATCH_ERROR = (
    "software inhibit state does not match latch audit"
)
INHIBIT_MALFORMED_ERROR = "software inhibit row is malformed"
APPLICATION_ROWS_MALFORMED_ERROR = (
    "control-store application rows are malformed or unbound"
)
COMPLETED_IDEMPOTENCY_MALFORMED_ERROR = (
    "completed idempotency response is malformed or unbound"
)
_SHA256_HEX = frozenset("0123456789abcdef")
_RUN_STATUSES = frozenset({"active", "completed", "interrupted", "failed", "error"})
_TERMINAL_RUN_STATUSES = frozenset({"completed", "interrupted", "failed"})
_COMPLETED_RESPONSE_FIELDS = frozenset(
    {"run_id", "plan_sha256", "idempotent_replay", "execution_timeout_s"}
)
_SQLITE_WRITE_OVERHEAD_BYTES = 64 * 1_024
_SQLITE_WRITE_EXPANSION_FACTOR = 3


class ControlStoreError(RuntimeError):
    """Persistent controller state is unavailable, corrupt, or conflicting."""


class ControlStoreConflict(ControlStoreError):
    """A durable compare-and-set or idempotency constraint was violated."""


def _observed(operation: str, *, record_success: bool = True):
    """Trace a store operation while preserving its fail-closed semantics."""

    def decorate(method):
        @wraps(method)
        def wrapped(self, *args, **kwargs):
            observability = self._observability
            if observability is None:
                return method(self, *args, **kwargs)
            with observability.span(
                operation,
                component="persistence",
                record_success=record_success,
            ):
                return method(self, *args, **kwargs)

        return wrapped

    return decorate


def _normalize_schema_sql(sql: str) -> str:
    return " ".join(sql.strip().rstrip(";").split())


def _schema_signature(connection: sqlite3.Connection) -> tuple[tuple[str, ...], ...]:
    rows = connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema"
    ).fetchall()
    return tuple(sorted(
        (
            str(row[0]),
            str(row[1]),
            str(row[2]),
            (
                "<implicit>"
                if row[3] is None
                else _normalize_schema_sql(str(row[3]))
            ),
        )
        for row in rows
        if (
            not str(row[1]).startswith("sqlite_")
            or str(row[1]).startswith("sqlite_autoindex_")
            or str(row[1]) == "sqlite_sequence"
        )
    ))


def _required_schema_signature() -> tuple[tuple[str, ...], ...]:
    with sqlite3.connect(":memory:") as connection:
        connection.executescript(CONTROL_STORE_SCHEMA_DDL)
        return _schema_signature(connection)


REQUIRED_CONTROL_STORE_SCHEMA_SIGNATURE = _required_schema_signature()
CONTROL_STORE_TABLES = tuple(
    item[1]
    for item in REQUIRED_CONTROL_STORE_SCHEMA_SIGNATURE
    if item[0] == "table" and not item[1].startswith("sqlite_")
)


def _verify_control_store_schema(connection: sqlite3.Connection) -> None:
    if _schema_signature(connection) != REQUIRED_CONTROL_STORE_SCHEMA_SIGNATURE:
        raise ControlStoreError(SCHEMA_MISMATCH_ERROR)


def _canonical_json(value: Any) -> str:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        encoded.encode("utf-8")
        return encoded
    except (TypeError, UnicodeError, ValueError) as exc:
        raise ControlStoreError(f"value is not finite JSON: {exc}") from exc


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


_TERMINAL_EVIDENCE_MUTABLE_FIELDS = frozenset({
    "cleanup_warning",
    "hardware_cleanup_complete",
    "settlement_stage",
    "terminal_evidence_sha256",
})
_SETTLED_AUDIT_ONLY_FIELDS = frozenset({
    "provisional",
    "settlement_stage_audit_succeeded",
    "terminal_event_count",
    "terminal_events_sha256",
    "terminal_lifecycle_committed",
    "terminal_state_rev",
})


def _terminal_evidence_sha256(snapshot: dict[str, Any]) -> str:
    """Hash the immutable terminal claim, excluding cleanup enrichment."""

    return _sha256({
        key: value
        for key, value in snapshot.items()
        if key not in _TERMINAL_EVIDENCE_MUTABLE_FIELDS
    })


def _decode_json_text(
    value: object, *, malformed_error: str,
) -> tuple[Any, str]:
    if type(value) is not str:
        raise ControlStoreError(malformed_error)

    def reject_nonfinite(_value: str) -> None:
        raise ValueError("non-finite JSON number")

    try:
        decoded = json.loads(value, parse_constant=reject_nonfinite)
        canonical = _canonical_json(decoded)
    except (ControlStoreError, TypeError, UnicodeError, ValueError) as exc:
        raise ControlStoreError(malformed_error) from exc
    if value != canonical:
        raise ControlStoreError(malformed_error)
    return decoded, canonical


def _is_sha256(value: object) -> bool:
    return (
        type(value) is str
        and len(value) == 64
        and all(character in _SHA256_HEX for character in value)
    )


def _is_hex_identifier(value: object, *, length: int) -> bool:
    return (
        type(value) is str
        and len(value) == length
        and all(character in _SHA256_HEX for character in value)
    )


def _is_finite_float(value: object) -> bool:
    return type(value) is float and math.isfinite(value)


def _application_error() -> ControlStoreError:
    return ControlStoreError(APPLICATION_ROWS_MALFORMED_ERROR)


def _decode_application_object(value: object) -> tuple[dict[str, Any], str]:
    decoded, canonical = _decode_json_text(
        value, malformed_error=APPLICATION_ROWS_MALFORMED_ERROR,
    )
    if type(decoded) is not dict:
        raise _application_error()
    return decoded, canonical


def _validate_run_config(
    payload: dict[str, Any], *, canonical: str,
) -> RunConfig:
    try:
        axes_payload = payload["axes"]
        if type(axes_payload) is not list:
            raise TypeError("axes must be a list")
        axes = tuple(
            ScanAxis(**axis) if type(axis) is dict else (_ for _ in ()).throw(
                TypeError("axis must be an object")
            )
            for axis in axes_payload
        )
        config = RunConfig(
            profile_id=payload["profile_id"],
            adapter=payload["adapter"],
            axes=axes,
            shots=payload["shots"],
            qubits=tuple(payload["qubits"]),
            seed=payload["seed"],
            analysis=payload["analysis"],
            label=payload["label"],
            extras=payload["extras"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise _application_error() from exc
    if _canonical_json(config.to_dict()) != canonical:
        raise _application_error()
    return config


def _verify_prepared_plan_values(
    *,
    plan_sha256: object,
    adapter: object,
    config_sha256: object,
    readiness_sha256: object,
    readiness_revision: object,
    payload_json: object,
    created_at_s: object,
) -> dict[str, Any]:
    payload, _canonical = _decode_application_object(payload_json)
    if (
        not _is_sha256(plan_sha256)
        or type(adapter) is not str
        or not adapter.strip()
        or not _is_sha256(config_sha256)
        or not _is_sha256(readiness_sha256)
        or type(readiness_revision) is not int
        or readiness_revision < 0
        or not _is_finite_float(created_at_s)
    ):
        raise _application_error()
    required = {
        "plan_sha256",
        "adapter",
        "config",
        "config_sha256",
        "execution_timeout_s",
        "readiness",
        "readiness_sha256",
        "readiness_revision",
    }
    if not required.issubset(payload):
        raise _application_error()
    body = dict(payload)
    if body.pop("plan_sha256", None) != plan_sha256 or _sha256(body) != plan_sha256:
        raise _application_error()
    if (
        payload["adapter"] != adapter
        or payload["config_sha256"] != config_sha256
        or payload["readiness_sha256"] != readiness_sha256
        or payload["readiness_revision"] != readiness_revision
    ):
        raise _application_error()
    config_payload = payload["config"]
    if type(config_payload) is not dict:
        raise _application_error()
    config_canonical = _canonical_json(config_payload)
    config = _validate_run_config(config_payload, canonical=config_canonical)
    readiness = payload["readiness"]
    execution_timeout_s = payload["execution_timeout_s"]
    if (
        _sha256(config_payload) != config_sha256
        or config.adapter != adapter
        or type(readiness) is not dict
        or _sha256(readiness) != readiness_sha256
        or readiness.get("adapter") != adapter
        or readiness.get("state_revision") != readiness_revision
        or not _is_finite_float(execution_timeout_s)
        or execution_timeout_s <= 0.0
        or execution_timeout_s > 86_400.0
    ):
        raise _application_error()
    if "safety_documents" in payload or "safety_documents_sha256" in payload:
        safety_documents = payload.get("safety_documents")
        safety_sha256 = payload.get("safety_documents_sha256")
        if (
            type(safety_documents) is not dict
            or not _is_sha256(safety_sha256)
            or _sha256(safety_documents) != safety_sha256
        ):
            raise _application_error()
    return payload


def _verify_prepared_plan_row(row: sqlite3.Row) -> dict[str, Any]:
    return _verify_prepared_plan_values(
        plan_sha256=row["plan_sha256"],
        adapter=row["adapter"],
        config_sha256=row["config_sha256"],
        readiness_sha256=row["readiness_sha256"],
        readiness_revision=row["readiness_revision"],
        payload_json=row["payload_json"],
        created_at_s=row["created_at_s"],
    )


def _verify_run_values(
    *,
    run_id: object,
    config_json: object,
    snapshot_json: object,
    status: object,
    updated_at_s: object,
) -> tuple[dict[str, Any], dict[str, Any]]:
    config_payload, config_canonical = _decode_application_object(config_json)
    snapshot, _snapshot_canonical = _decode_application_object(snapshot_json)
    config = _validate_run_config(config_payload, canonical=config_canonical)
    if (
        type(run_id) is not str
        or not run_id.strip()
        or status not in _RUN_STATUSES
        or type(status) is not str
        or not _is_finite_float(updated_at_s)
        or snapshot.get("run_id") != run_id
        or snapshot.get("profile_id") != config.profile_id
        or snapshot.get("adapter") != config.adapter
        or type(snapshot.get("total_points")) is not int
        or snapshot["total_points"] != config.total_points
        or type(snapshot.get("done")) is not bool
        or (status == "active" and snapshot["done"] is not False)
        or (status != "active" and snapshot["done"] is not True)
    ):
        raise _application_error()
    if status in _TERMINAL_RUN_STATUSES:
        if snapshot.get("terminal_state") != status:
            raise _application_error()
    elif status == "active" and "terminal_state" in snapshot:
        raise _application_error()
    synthetic = snapshot.get("synthetic")
    principal = snapshot.get("principal")
    effective_config_sha256 = snapshot.get("effective_config_sha256")
    if (
        type(synthetic) is not bool
        or type(principal) is not str
        or not principal.strip()
        or effective_config_sha256 != _sha256(config_payload)
    ):
        raise _application_error()
    request_id = snapshot.get("request_id")
    trace_id = snapshot.get("trace_id")
    has_observation_identity = request_id is not None or trace_id is not None
    if has_observation_identity and (
        not _is_hex_identifier(request_id, length=16)
        or not _is_hex_identifier(trace_id, length=32)
    ):
        raise _application_error()
    request_sha256 = snapshot.get("control_request_sha256")
    plan_sha256 = snapshot.get("control_plan_sha256")
    has_control_binding = request_sha256 is not None or plan_sha256 is not None
    if synthetic is True and has_control_binding:
        raise _application_error()
    if synthetic is False or has_control_binding:
        if not _is_sha256(request_sha256) or not _is_sha256(plan_sha256):
            raise _application_error()
    terminal_evidence_sha256 = snapshot.get("terminal_evidence_sha256")
    terminal_audit_complete = snapshot.get("terminal_audit_complete")
    if terminal_evidence_sha256 is not None and (
        not _is_sha256(terminal_evidence_sha256)
        or terminal_evidence_sha256 != _terminal_evidence_sha256(snapshot)
    ):
        raise _application_error()
    if (
        synthetic is False
        and status != "active"
        and terminal_audit_complete is True
        and terminal_evidence_sha256 is None
    ):
        raise _application_error()
    return config_payload, snapshot


def _verify_run_row(row: sqlite3.Row) -> tuple[dict[str, Any], dict[str, Any]]:
    return _verify_run_values(
        run_id=row["run_id"],
        config_json=row["config_json"],
        snapshot_json=row["snapshot_json"],
        status=row["status"],
        updated_at_s=row["updated_at_s"],
    )


def _verify_event_rows(
    rows: list[sqlite3.Row],
    *,
    known_runs: set[str],
    initial_sequences: dict[str, int] | None = None,
) -> None:
    next_sequence: dict[str, int] = dict(initial_sequences or {})
    for row in rows:
        run_id = row["run_id"]
        payload, _canonical = _decode_application_object(row["payload_json"])
        expected_sequence = next_sequence.get(run_id, 1)
        if (
            type(run_id) is not str
            or run_id not in known_runs
            or type(row["sequence"]) is not int
            or row["sequence"] != expected_sequence
            or type(row["event_type"]) is not str
            or not row["event_type"].strip()
            or not _is_finite_float(row["occurred_at_s"])
            or ("run_id" in payload and payload["run_id"] != run_id)
        ):
            raise _application_error()
        next_sequence[run_id] = expected_sequence + 1


def _verify_terminal_hardware_bindings(
    connection: sqlite3.Connection,
    *,
    runs: dict[str, tuple[dict[str, Any], dict[str, Any]]],
    statuses: dict[str, str],
    event_rows: list[sqlite3.Row],
) -> None:
    """Cross-check every physical terminal claim across row, audit, and journal."""

    audit_rows = connection.execute(
        "SELECT * FROM audit_log ORDER BY sequence"
    ).fetchall()
    _verify_audit_rows(audit_rows)
    settled_by_run: dict[str, tuple[sqlite3.Row, dict[str, Any]]] = {}
    for row in audit_rows:
        if row["action"] != "hardware.run.settled":
            continue
        payload, _canonical = _decode_application_object(row["payload_json"])
        run_id = row["target"]
        if (
            type(run_id) is not str
            or not run_id.strip()
            or run_id in settled_by_run
            or payload.get("run_id") != run_id
        ):
            raise _application_error()
        settled_by_run[run_id] = (row, payload)

    decoded_events: dict[str, list[tuple[sqlite3.Row, dict[str, Any]]]] = {}
    for row in event_rows:
        payload, _canonical = _decode_application_object(row["payload_json"])
        decoded_events.setdefault(row["run_id"], []).append((row, payload))

    for run_id, (_config, snapshot) in runs.items():
        if snapshot.get("synthetic") is not False:
            if run_id in settled_by_run:
                raise _application_error()
            continue
        status = statuses[run_id]
        terminal_audit_complete = snapshot.get("terminal_audit_complete") is True
        binding = settled_by_run.pop(run_id, None)
        if not terminal_audit_complete:
            if binding is not None:
                raise _application_error()
            if status != "active" and not (
                snapshot.get("recovered_after_restart") is True
                and snapshot.get("unsafe") is True
                and snapshot.get("durable_finalized") is False
            ):
                raise _application_error()
            continue
        if status == "active" or binding is None:
            raise _application_error()
        audit_row, audit_payload = binding
        terminal_evidence_sha256 = snapshot.get("terminal_evidence_sha256")
        audit_snapshot_projection = {
            key: value
            for key, value in audit_payload.items()
            if key not in _SETTLED_AUDIT_ONLY_FIELDS
        }
        if (
            audit_row["principal"] != snapshot.get("principal")
            or audit_payload.get("terminal_evidence_sha256")
            != terminal_evidence_sha256
            or audit_payload.get("control_request_sha256")
            != snapshot.get("control_request_sha256")
            or audit_payload.get("control_plan_sha256")
            != snapshot.get("control_plan_sha256")
            or audit_payload.get("terminal_state") != snapshot.get("terminal_state")
            or audit_payload.get("error") != snapshot.get("error")
            or audit_payload.get("unsafe") != snapshot.get("unsafe")
            or audit_payload.get("done") is not True
            or audit_payload.get("durable_finalized") is not True
            or audit_payload.get("terminal_audit_complete") is not True
            or audit_payload.get("provisional") is not False
            or audit_payload.get("terminal_lifecycle_committed") is not True
            or _terminal_evidence_sha256(audit_snapshot_projection)
            != terminal_evidence_sha256
        ):
            raise _application_error()
        terminal_event_count = audit_payload.get("terminal_event_count")
        terminal_state_rev = audit_payload.get("terminal_state_rev")
        if (
            type(terminal_event_count) is not int
            or terminal_event_count <= 0
            or type(terminal_state_rev) is not int
            or terminal_state_rev <= 0
        ):
            raise _application_error()
        run_events = decoded_events.get(run_id, [])
        lifecycle_revisions = [
            payload.get("state_rev")
            for event_row, payload in run_events
            if event_row["event_type"] == "lifecycle"
        ]
        if any(type(revision) is not int for revision in lifecycle_revisions) or any(
            current <= previous
            for previous, current in zip(
                lifecycle_revisions, lifecycle_revisions[1:], strict=False,
            )
        ):
            raise _application_error()
        matching_positions = [
            index
            for index, (event_row, payload) in enumerate(run_events)
            if event_row["event_type"] == "lifecycle"
            and payload.get("state_rev") == terminal_state_rev
        ]
        if len(matching_positions) != 1:
            raise _application_error()
        terminal_index = matching_positions[0]
        batch_start = terminal_index - terminal_event_count + 1
        if batch_start < 0:
            raise _application_error()
        terminal_batch = run_events[batch_start:terminal_index + 1]
        if len(terminal_batch) != terminal_event_count or any(
            event_row["event_type"] != "lifecycle"
            for event_row, _payload in terminal_batch
        ):
            raise _application_error()
        terminal_batch_payloads = [payload for _event_row, payload in terminal_batch]
        if (
            not _is_sha256(audit_payload.get("terminal_events_sha256"))
            or audit_payload["terminal_events_sha256"]
            != _sha256(terminal_batch_payloads)
        ):
            raise _application_error()
        terminal_payload = terminal_batch[-1][1]
        if any(
            event_row["event_type"] != "settlement_warning"
            for event_row, _payload in run_events[terminal_index + 1:]
        ):
            raise _application_error()
        expected_outcome = "failed" if status == "error" else status
        if (
            terminal_payload.get("phase") != "finalized"
            or terminal_payload.get("outcome") != expected_outcome
        ):
            raise _application_error()
    if settled_by_run:
        raise _application_error()


def _verify_terminal_hardware_bindings_on_connection(
    connection: sqlite3.Connection,
) -> None:
    run_rows = connection.execute("SELECT * FROM runs ORDER BY run_id").fetchall()
    runs: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    statuses: dict[str, str] = {}
    for row in run_rows:
        runs[row["run_id"]] = _verify_run_row(row)
        statuses[row["run_id"]] = row["status"]
    event_rows = connection.execute(
        "SELECT * FROM run_events ORDER BY run_id, sequence"
    ).fetchall()
    _verify_event_rows(event_rows, known_runs=set(runs))
    _verify_terminal_hardware_bindings(
        connection,
        runs=runs,
        statuses=statuses,
        event_rows=event_rows,
    )


def _decode_completed_idempotency_response(
    connection: sqlite3.Connection,
    *,
    principal: object,
    request_key: object,
    request_sha256: object,
    response_json: object,
    prepared_plans: dict[str, dict[str, Any]] | None = None,
    runs: dict[str, tuple[dict[str, Any], dict[str, Any]]] | None = None,
    control_request_owners: dict[str, str] | None = None,
) -> dict[str, Any]:
    try:
        response, _canonical = _decode_application_object(response_json)
        if (
            type(principal) is not str
            or not principal.strip()
            or type(request_key) is not str
            or not request_key.strip()
            or len(request_key) > 200
            or not _is_sha256(request_sha256)
            or set(response) != _COMPLETED_RESPONSE_FIELDS
            or type(response["run_id"]) is not str
            or not response["run_id"].strip()
            or not _is_sha256(response["plan_sha256"])
            or response["idempotent_replay"] is not False
            or not _is_finite_float(response["execution_timeout_s"])
            or response["execution_timeout_s"] <= 0.0
        ):
            raise _application_error()
        expected_request_sha256 = _sha256({
            "principal": principal,
            "plan_sha256": response["plan_sha256"],
            "idempotency_key": request_key,
        })
        if request_sha256 != expected_request_sha256:
            raise _application_error()
        if prepared_plans is None or runs is None or control_request_owners is None:
            plan_row = connection.execute(
                "SELECT * FROM prepared_plans WHERE plan_sha256 = ?",
                (response["plan_sha256"],),
            ).fetchone()
            run_row = connection.execute(
                "SELECT * FROM runs WHERE run_id = ?", (response["run_id"],),
            ).fetchone()
            if plan_row is None or run_row is None:
                raise _application_error()
            plan = _verify_prepared_plan_row(plan_row)
            run_config, snapshot = _verify_run_row(run_row)
            for candidate in connection.execute(
                "SELECT run_id, snapshot_json FROM runs WHERE run_id != ?",
                (response["run_id"],),
            ).fetchall():
                candidate_snapshot, _canonical = _decode_application_object(
                    candidate["snapshot_json"]
                )
                if (
                    candidate_snapshot.get("control_request_sha256")
                    == request_sha256
                ):
                    raise _application_error()
        else:
            plan = prepared_plans.get(response["plan_sha256"])
            run = runs.get(response["run_id"])
            if plan is None or run is None:
                raise _application_error()
            run_config, snapshot = run
            if control_request_owners.get(request_sha256) != response["run_id"]:
                raise _application_error()
        if (
            plan["execution_timeout_s"] != response["execution_timeout_s"]
            or plan["config_sha256"] != _sha256(run_config)
            or snapshot.get("principal") != principal
            or snapshot.get("control_request_sha256") != request_sha256
            or snapshot.get("control_plan_sha256") != response["plan_sha256"]
        ):
            raise _application_error()
        return response
    except (ControlStoreError, KeyError, sqlite3.Error) as exc:
        raise ControlStoreError(COMPLETED_IDEMPOTENCY_MALFORMED_ERROR) from exc


def _verify_application_rows(connection: sqlite3.Connection) -> None:
    """Verify canonical application records and their durable cross-bindings."""

    try:
        metadata_rows = connection.execute(
            "SELECT key, value FROM metadata ORDER BY key"
        ).fetchall()
        if len(metadata_rows) != 1 or (
            type(metadata_rows[0]["key"]) is not str
            or metadata_rows[0]["key"] != "schema_version"
            or type(metadata_rows[0]["value"]) is not str
            or metadata_rows[0]["value"] != str(SCHEMA_VERSION)
        ):
            raise _application_error()

        control_rows = connection.execute(
            "SELECT key, value_json, updated_at_s FROM control_state ORDER BY key"
        ).fetchall()
        for row in control_rows:
            if row["key"] != "software_inhibit":
                raise _application_error()
            _decode_inhibit_row(row)

        plan_rows = connection.execute(
            "SELECT * FROM prepared_plans ORDER BY plan_sha256"
        ).fetchall()
        prepared_plans: dict[str, dict[str, Any]] = {}
        for row in plan_rows:
            prepared_plans[row["plan_sha256"]] = _verify_prepared_plan_row(row)

        run_rows = connection.execute("SELECT * FROM runs ORDER BY run_id").fetchall()
        known_runs: set[str] = set()
        runs: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        control_request_owners: dict[str, str] = {}
        for row in run_rows:
            config, snapshot = _verify_run_row(row)
            known_runs.add(row["run_id"])
            runs[row["run_id"]] = (config, snapshot)
            control_request_sha256 = snapshot.get("control_request_sha256")
            if control_request_sha256 is not None:
                if control_request_sha256 in control_request_owners:
                    raise _application_error()
                control_request_owners[control_request_sha256] = row["run_id"]

        event_rows = connection.execute(
            "SELECT * FROM run_events ORDER BY run_id, sequence"
        ).fetchall()
        _verify_event_rows(event_rows, known_runs=known_runs)

        idempotency_rows = connection.execute(
            "SELECT * FROM idempotency ORDER BY principal, request_key"
        ).fetchall()
        for row in idempotency_rows:
            if (
                type(row["principal"]) is not str
                or not row["principal"].strip()
                or type(row["request_key"]) is not str
                or not row["request_key"].strip()
                or len(row["request_key"]) > 200
                or not _is_sha256(row["request_sha256"])
                or row["status"] not in {"reserved", "completed"}
                or type(row["status"]) is not str
                or not _is_finite_float(row["created_at_s"])
                or not _is_finite_float(row["updated_at_s"])
                or row["updated_at_s"] < row["created_at_s"]
            ):
                raise _application_error()
            if row["status"] == "reserved":
                if row["response_json"] is not None:
                    raise _application_error()
            else:
                _decode_completed_idempotency_response(
                    connection,
                    principal=row["principal"],
                    request_key=row["request_key"],
                    request_sha256=row["request_sha256"],
                    response_json=row["response_json"],
                    prepared_plans=prepared_plans,
                    runs=runs,
                    control_request_owners=control_request_owners,
                )
    except ControlStoreError as exc:
        if str(exc) in {INHIBIT_MALFORMED_ERROR, INHIBIT_AUDIT_MISMATCH_ERROR}:
            raise
        raise _application_error() from exc


def _verify_audit_rows_with_latches(
    rows: list[sqlite3.Row],
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], float, str, str]]]:
    previous_sha256 = GENESIS_SHA256
    latch_entries: list[tuple[dict[str, Any], float, str, str]] = []
    for row in rows:
        payload, _canonical = _decode_json_text(
            row["payload_json"],
            malformed_error=f"audit payload is malformed at sequence {row['sequence']}",
        )
        body = {
            "occurred_at_s": row["occurred_at_s"],
            "principal": row["principal"],
            "action": row["action"],
            "target": row["target"],
            "payload": payload,
            "previous_sha256": previous_sha256,
        }
        if row["previous_sha256"] != previous_sha256 or row["entry_sha256"] != _sha256(body):
            raise ControlStoreError(f"audit hash chain failed at sequence {row['sequence']}")
        if row["action"] == "hardware.software_inhibit.latched":
            if (
                not isinstance(payload, dict)
                or row["payload_json"] != _canonical
                or type(row["occurred_at_s"]) is not float
                or type(row["principal"]) is not str
                or type(row["target"]) is not str
            ):
                raise ControlStoreError(INHIBIT_AUDIT_MISMATCH_ERROR)
            latch_entry = (
                payload,
                row["occurred_at_s"],
                row["principal"],
                row["target"],
            )
            latch_entries.append(latch_entry)
        previous_sha256 = row["entry_sha256"]
    return (
        {
            "valid": True,
            "entries": len(rows),
            "head_sha256": previous_sha256,
        },
        latch_entries,
    )


def _verify_audit_rows(rows: list[sqlite3.Row]) -> dict[str, Any]:
    report, _latch_entries = _verify_audit_rows_with_latches(rows)
    return report


def _decode_inhibit_row(row: sqlite3.Row) -> dict[str, Any]:
    value, _canonical = _decode_json_text(
        row["value_json"], malformed_error=INHIBIT_MALFORMED_ERROR,
    )
    if not isinstance(value, dict) or value.get("latched") is not True:
        raise ControlStoreError(INHIBIT_MALFORMED_ERROR)
    if (
        type(row["updated_at_s"]) is not float
        or type(value.get("latched_at_s")) is not float
    ):
        raise ControlStoreError(INHIBIT_MALFORMED_ERROR)
    if row["updated_at_s"] != value["latched_at_s"]:
        raise ControlStoreError(INHIBIT_AUDIT_MISMATCH_ERROR)
    return value


def _verify_audit_and_inhibit(
    connection: sqlite3.Connection,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    audit_rows = connection.execute(
        "SELECT * FROM audit_log ORDER BY sequence"
    ).fetchall()
    audit, latch_entries = _verify_audit_rows_with_latches(audit_rows)
    inhibit_rows = connection.execute(
        "SELECT value_json, updated_at_s FROM control_state "
        "WHERE key = 'software_inhibit'"
    ).fetchall()
    if len(inhibit_rows) > 1:
        raise ControlStoreError(INHIBIT_AUDIT_MISMATCH_ERROR)
    inhibit = None if not inhibit_rows else _decode_inhibit_row(inhibit_rows[0])
    if inhibit is None and not latch_entries:
        return audit, None
    if inhibit is None or len(latch_entries) != 1:
        raise ControlStoreError(INHIBIT_AUDIT_MISMATCH_ERROR)
    payload, occurred_at_s, principal, target = latch_entries[0]
    if (
        _canonical_json(payload) != _canonical_json(inhibit)
        or target != "controller"
        or principal != inhibit.get("latched_by")
        or occurred_at_s != inhibit["latched_at_s"]
    ):
        raise ControlStoreError(INHIBIT_AUDIT_MISMATCH_ERROR)
    return audit, inhibit


@dataclass(frozen=True, slots=True)
class IdempotencyReservation:
    """Result of atomically reserving a principal-scoped request key."""

    reserved: bool
    response: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class SqliteCapacityLimits:
    """Fail-closed logical and admission bounds for every growing table."""

    max_run_rows: int = 100_000
    max_events_per_run: int = 100_000
    max_prepared_plan_rows: int = 100_000
    max_idempotency_rows: int = 100_000
    max_audit_rows: int = 1_000_000
    max_event_bytes: int = 1_048_576
    max_snapshot_bytes: int = 16_777_216
    max_control_record_bytes: int = 16_777_216
    max_storage_bytes: int = 8 * 1_024 * 1_024 * 1_024

    def __post_init__(self) -> None:
        for name, value in (
            ("max_run_rows", self.max_run_rows),
            ("max_events_per_run", self.max_events_per_run),
            ("max_prepared_plan_rows", self.max_prepared_plan_rows),
            ("max_idempotency_rows", self.max_idempotency_rows),
            ("max_audit_rows", self.max_audit_rows),
            ("max_event_bytes", self.max_event_bytes),
            ("max_snapshot_bytes", self.max_snapshot_bytes),
            ("max_control_record_bytes", self.max_control_record_bytes),
            ("max_storage_bytes", self.max_storage_bytes),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


class SqliteControlStore:
    """Append-oriented state for one physical-controller host.

    A new SQLite connection is used per operation.  This avoids sharing a
    connection between the HTTP server and run worker threads, while
    ``BEGIN IMMEDIATE`` provides process-wide compare-and-set behavior.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        now: Callable[[], float] = time.time,
        observability: ObservabilityHub | None = None,
        capacity: SqliteCapacityLimits = SqliteCapacityLimits(),
    ) -> None:
        self.path = Path(path).expanduser().resolve()
        self._observability = observability
        self._capacity = capacity
        path_existed = self.path.exists()
        if path_existed:
            self._verify_existing_schema_before_ddl()
        parent_existed = self.path.parent.exists()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not parent_existed:
            os.chmod(self.path.parent, 0o700)
        created = False
        if not path_existed:
            try:
                descriptor = os.open(
                    self.path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
            except FileExistsError:
                self._verify_existing_schema_before_ddl()
            else:
                try:
                    os.fchmod(descriptor, 0o600)
                finally:
                    os.close(descriptor)
                created = True
        self._now = now
        if created:
            self._initialize_new()
            os.chmod(self.path, 0o600)
        # Reject a configured ceiling that is already below the initialized or
        # pre-existing store.  No later write may pretend this deployment has a
        # usable capacity budget.
        self._assert_storage_capacity()

    def bind_observability(self, observability: ObservabilityHub | None) -> None:
        """Attach the service composition's operational telemetry hub."""

        self._observability = observability

    def _storage_bytes(self) -> tuple[int, int]:
        database_bytes = self.path.stat().st_size if self.path.exists() else 0
        wal_path = Path(f"{self.path}-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        return database_bytes, wal_bytes

    def _assert_storage_capacity(self, *, additional_bytes: int = 0) -> None:
        database_bytes, wal_bytes = self._storage_bytes()
        estimate = max(0, additional_bytes)
        if estimate:
            # SQLite may temporarily retain old pages in the main file while
            # writing new/index pages to WAL.  This is a conservative admission
            # estimate, not a substitute for a deployment filesystem quota.
            estimate = (
                estimate * _SQLITE_WRITE_EXPANSION_FACTOR
                + _SQLITE_WRITE_OVERHEAD_BYTES
            )
        if database_bytes + wal_bytes + estimate > self._capacity.max_storage_bytes:
            raise ControlStoreError(
                "control-store storage capacity is exhausted; archive verified run "
                "history before admitting more durable data"
            )

    @staticmethod
    def _row_count(connection: sqlite3.Connection, table: str) -> int:
        # Callers pass constants from this module; never pass request data here.
        return int(connection.execute(
            f"SELECT COUNT(*) AS count FROM {table}",  # noqa: S608
        ).fetchone()["count"])

    def _assert_new_row_capacity(
        self,
        connection: sqlite3.Connection,
        *,
        table: str,
        maximum: int,
        resource: str,
    ) -> None:
        if self._row_count(connection, table) >= maximum:
            raise ControlStoreError(
                f"{resource} capacity is exhausted; archive verified history "
                "before admitting new durable data"
            )

    def _assert_control_record_size(self, encoded: str, *, resource: str) -> int:
        encoded_bytes = len(encoded.encode("utf-8"))
        if encoded_bytes > self._capacity.max_control_record_bytes:
            raise ControlStoreError(f"{resource} exceeds the durable record-size limit")
        return encoded_bytes

    def validate_run_capacity(self, *, total_points: int) -> None:
        """Reject a run before execution if its journal cannot fit by contract."""

        if type(total_points) is not int or total_points < 0:
            raise ValueError("total_points must be a non-negative integer")
        # Lifecycle, control, and terminal records use a fixed safety margin in
        # addition to one durable event per LivePoint.
        required_events = total_points + 32
        if required_events > self._capacity.max_events_per_run:
            if self._observability is not None:
                self._observability.event(
                    "persistence.capacity",
                    component="persistence",
                    operation="capacity.admission",
                    outcome="capacity",
                    severity="error",
                    attributes={
                        "required_events": required_events,
                        "max_events_per_run": self._capacity.max_events_per_run,
                    },
                )
            raise ControlStoreError(
                "run exceeds durable per-run event capacity before admission"
            )

    def _verify_existing_schema_before_ddl(self) -> None:
        """Reject an unknown existing schema before opening it read-write."""

        try:
            uri = f"{self.path.as_uri()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("BEGIN")
                _verify_control_store_schema(connection)
                row = connection.execute(
                    "SELECT value FROM metadata WHERE key = 'schema_version'"
                ).fetchone()
                if row is None:
                    raise ControlStoreError(
                        "existing control store has no schema_version metadata"
                    )
                if row["value"] != str(SCHEMA_VERSION):
                    raise ControlStoreError(
                        f"unsupported control-store schema {row['value']!r}; "
                        f"expected {SCHEMA_VERSION}"
                    )
                _verify_application_rows(connection)
        except sqlite3.Error as exc:
            raise ControlStoreError(
                f"cannot inspect existing control-store schema {self.path}: {exc}"
            ) from exc

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    def _initialize_new(self) -> None:
        try:
            with self._connect() as connection:
                connection.executescript(CONTROL_STORE_SCHEMA_DDL)
                _verify_control_store_schema(connection)
                row = connection.execute(
                    "SELECT value FROM metadata WHERE key = 'schema_version'"
                ).fetchone()
                if row is None:
                    connection.execute(
                        "INSERT INTO metadata(key, value) VALUES ('schema_version', ?)",
                        (str(SCHEMA_VERSION),),
                    )
                elif row["value"] != str(SCHEMA_VERSION):
                    raise ControlStoreError(
                        f"unsupported control-store schema {row['value']!r}; "
                        f"expected {SCHEMA_VERSION}"
                    )
                _verify_application_rows(connection)
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot initialize control store {self.path}: {exc}") from exc

    def _append_audit_on_connection(
        self,
        connection: sqlite3.Connection,
        *,
        principal: str,
        action: str,
        target: str,
        encoded_payload: str,
        timestamp: float,
    ) -> str:
        """Append one hash-linked audit row inside the caller's transaction."""

        payload_bytes = self._assert_control_record_size(
            encoded_payload, resource="audit payload",
        )
        self._assert_new_row_capacity(
            connection,
            table="audit_log",
            maximum=self._capacity.max_audit_rows,
            resource="audit log",
        )
        self._assert_storage_capacity(
            additional_bytes=(
                payload_bytes
                + len(principal.encode("utf-8"))
                + len(action.encode("utf-8"))
                + len(target.encode("utf-8"))
                + 256
            ),
        )
        previous = connection.execute(
            "SELECT entry_sha256 FROM audit_log ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        previous_sha256 = GENESIS_SHA256 if previous is None else previous["entry_sha256"]
        body = {
            "occurred_at_s": timestamp,
            "principal": principal,
            "action": action,
            "target": target,
            "payload": json.loads(encoded_payload),
            "previous_sha256": previous_sha256,
        }
        entry_sha256 = _sha256(body)
        connection.execute(
            """INSERT INTO audit_log(
                   occurred_at_s, principal, action, target, payload_json,
                   previous_sha256, entry_sha256
               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                timestamp, principal, action, target, encoded_payload,
                previous_sha256, entry_sha256,
            ),
        )
        return entry_sha256

    # ------------------------------------------------------------------ inhibit

    @_observed("inhibit.read")
    def inhibit_status(self) -> dict[str, Any]:
        try:
            with self._connect() as connection:
                _verify_control_store_schema(connection)
                _audit, inhibit = _verify_audit_and_inhibit(connection)
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot read software inhibit: {exc}") from exc
        return {"latched": False} if inhibit is None else inhibit

    @_observed("inhibit.latch")
    def latch_inhibit(
        self,
        *,
        principal: str,
        reason: str,
        reports: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Latch once and persist before returning.

        Repeated requests return the original latch record.  This makes the
        stop operation idempotent without hiding who first latched it.
        """

        if not principal.strip() or not reason.strip():
            raise ControlStoreError("software inhibit needs principal and reason")
        occurred_at_s = float(self._now())
        value = {
            "latched": True,
            "latched_at_s": occurred_at_s,
            "latched_by": principal,
            "reason": reason,
            "reports": list(reports or ()),
            "reset": "out_of_band_only_after_verified_safe_state",
            "is_physical_interlock": False,
        }
        encoded_value = _canonical_json(value)
        value_bytes = self._assert_control_record_size(
            encoded_value, resource="software inhibit",
        )
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT value_json FROM control_state WHERE key = 'software_inhibit'"
                ).fetchone()
                if row is not None:
                    connection.commit()
                    value, _canonical = _decode_json_text(
                        row["value_json"], malformed_error=INHIBIT_MALFORMED_ERROR,
                    )
                    if not isinstance(value, dict) or value.get("latched") is not True:
                        raise ControlStoreError(INHIBIT_MALFORMED_ERROR)
                    return value
                self._assert_storage_capacity(additional_bytes=(
                    value_bytes * 2
                    + len(principal.encode("utf-8"))
                    + len("hardware.software_inhibit.latched")
                    + len("controller")
                    + 256
                ))
                connection.execute(
                    "INSERT INTO control_state(key, value_json, updated_at_s) VALUES (?, ?, ?)",
                    ("software_inhibit", encoded_value, occurred_at_s),
                )
                self._append_audit_on_connection(
                    connection,
                    principal=principal,
                    action="hardware.software_inhibit.latched",
                    target="controller",
                    encoded_payload=encoded_value,
                    timestamp=occurred_at_s,
                )
                connection.commit()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot latch software inhibit: {exc}") from exc
        return value

    # -------------------------------------------------------------- preparation

    @_observed("plan.write")
    def save_prepared_plan(self, payload: dict[str, Any]) -> None:
        required = {
            "plan_sha256", "adapter", "config_sha256", "readiness_sha256",
            "readiness_revision",
        }
        missing = sorted(required - set(payload))
        if missing:
            raise ControlStoreError(f"prepared plan is missing {missing}")
        occurred_at_s = float(self._now())
        encoded_payload = _canonical_json(payload)
        payload_bytes = self._assert_control_record_size(
            encoded_payload, resource="prepared plan",
        )
        _verify_prepared_plan_values(
            plan_sha256=payload["plan_sha256"],
            adapter=payload["adapter"],
            config_sha256=payload["config_sha256"],
            readiness_sha256=payload["readiness_sha256"],
            readiness_revision=payload["readiness_revision"],
            payload_json=encoded_payload,
            created_at_s=occurred_at_s,
        )
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT payload_json FROM prepared_plans WHERE plan_sha256 = ?",
                    (payload["plan_sha256"],),
                ).fetchone()
                if row is None:
                    self._assert_new_row_capacity(
                        connection,
                        table="prepared_plans",
                        maximum=self._capacity.max_prepared_plan_rows,
                        resource="prepared plan",
                    )
                    self._assert_storage_capacity(additional_bytes=payload_bytes + 512)
                    connection.execute(
                        """
                        INSERT INTO prepared_plans(
                            plan_sha256, adapter, config_sha256, readiness_sha256,
                            readiness_revision, payload_json, created_at_s
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            payload["plan_sha256"], payload["adapter"],
                            payload["config_sha256"], payload["readiness_sha256"],
                            payload["readiness_revision"], encoded_payload, occurred_at_s,
                        ),
                    )
                    row = connection.execute(
                        "SELECT payload_json FROM prepared_plans WHERE plan_sha256 = ?",
                        (payload["plan_sha256"],),
                    ).fetchone()
                connection.commit()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot persist prepared plan: {exc}") from exc
        if row is None or row["payload_json"] != encoded_payload:
            raise ControlStoreConflict("prepared plan hash collides with different content")

    @_observed("plan.read")
    def load_prepared_plan(self, plan_sha256: str) -> dict[str, Any] | None:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT * FROM prepared_plans WHERE plan_sha256 = ?",
                    (plan_sha256,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot load prepared plan: {exc}") from exc
        return None if row is None else _verify_prepared_plan_row(row)

    # --------------------------------------------------------------- idempotency

    @_observed("idempotency.read")
    def lookup_idempotency(
        self, *, principal: str, request_key: str, request_sha256: str,
    ) -> IdempotencyReservation | None:
        """Read a prior reservation without creating one.

        Hardware START uses this before consuming a new one-shot approval, so a
        retry after a lost HTTP response can return the committed run id.
        """

        if (
            type(principal) is not str
            or not principal.strip()
            or type(request_key) is not str
            or not request_key.strip()
            or len(request_key) > 200
            or not _is_sha256(request_sha256)
        ):
            raise ControlStoreError("idempotency lookup parameters are malformed")
        try:
            with self._connect() as connection:
                row = connection.execute(
                    """SELECT request_sha256, status, response_json FROM idempotency
                       WHERE principal = ? AND request_key = ?""",
                    (principal, request_key),
                ).fetchone()
                if row is None:
                    return None
                if row["request_sha256"] != request_sha256:
                    raise ControlStoreConflict(
                        "idempotency key was already used for a different request"
                    )
                if row["status"] == "completed":
                    response = _decode_completed_idempotency_response(
                        connection,
                        principal=principal,
                        request_key=request_key,
                        request_sha256=request_sha256,
                        response_json=row["response_json"],
                    )
                    return IdempotencyReservation(reserved=False, response=response)
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot read idempotency key: {exc}") from exc
        if row["status"] != "reserved" or row["response_json"] is not None:
            raise ControlStoreError(APPLICATION_ROWS_MALFORMED_ERROR)
        raise ControlStoreConflict(
            "idempotent request is already reserved but has no committed response; "
            "treat the outcome as indeterminate and perform operator recovery"
        )

    @_observed("idempotency.reserve")
    def reserve_idempotency(
        self, *, principal: str, request_key: str, request_sha256: str,
    ) -> IdempotencyReservation:
        if (
            type(principal) is not str
            or not principal.strip()
            or type(request_key) is not str
            or not request_key.strip()
        ):
            raise ControlStoreError("idempotency reservation needs principal and key")
        if len(request_key) > 200:
            raise ControlStoreError("idempotency key exceeds 200 characters")
        if not _is_sha256(request_sha256):
            raise ControlStoreError("request_sha256 must be a SHA-256 hex digest")
        occurred_at_s = float(self._now())
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """SELECT request_sha256, status, response_json FROM idempotency
                       WHERE principal = ? AND request_key = ?""",
                    (principal, request_key),
                ).fetchone()
                if row is None:
                    self._assert_new_row_capacity(
                        connection,
                        table="idempotency",
                        maximum=self._capacity.max_idempotency_rows,
                        resource="idempotency reservation",
                    )
                    self._assert_storage_capacity(additional_bytes=(
                        len(principal.encode("utf-8"))
                        + len(request_key.encode("utf-8"))
                        + len(request_sha256)
                        + 256
                    ))
                    connection.execute(
                        """INSERT INTO idempotency(
                               principal, request_key, request_sha256, status,
                               response_json, created_at_s, updated_at_s
                           ) VALUES (?, ?, ?, 'reserved', NULL, ?, ?)""",
                        (principal, request_key, request_sha256, occurred_at_s, occurred_at_s),
                    )
                    connection.commit()
                    return IdempotencyReservation(reserved=True)
                if row["request_sha256"] != request_sha256:
                    raise ControlStoreConflict(
                        "idempotency key was already used for a different request"
                    )
                if row["status"] == "completed":
                    response = _decode_completed_idempotency_response(
                        connection,
                        principal=principal,
                        request_key=request_key,
                        request_sha256=request_sha256,
                        response_json=row["response_json"],
                    )
                    connection.commit()
                    return IdempotencyReservation(reserved=False, response=response)
                if row["status"] != "reserved" or row["response_json"] is not None:
                    raise ControlStoreError(APPLICATION_ROWS_MALFORMED_ERROR)
                connection.commit()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot reserve idempotency key: {exc}") from exc
        raise ControlStoreConflict(
            "idempotent request is already reserved but has no committed response; "
            "treat the outcome as indeterminate and perform operator recovery"
        )

    @_observed("idempotency.complete")
    def complete_idempotency(
        self, *, principal: str, request_key: str, request_sha256: str,
        response: dict[str, Any],
    ) -> None:
        encoded = _canonical_json(response)
        response_bytes = self._assert_control_record_size(
            encoded, resource="idempotency response",
        )
        occurred_at_s = float(self._now())
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """SELECT request_sha256, status, response_json FROM idempotency
                       WHERE principal = ? AND request_key = ?""",
                    (principal, request_key),
                ).fetchone()
                if row is None or row["request_sha256"] != request_sha256:
                    raise ControlStoreConflict("idempotency completion has no matching reservation")
                if row["status"] == "completed":
                    persisted_response = _decode_completed_idempotency_response(
                        connection,
                        principal=principal,
                        request_key=request_key,
                        request_sha256=request_sha256,
                        response_json=row["response_json"],
                    )
                    if row["response_json"] != encoded:
                        raise ControlStoreConflict("idempotency response changed after commit")
                    if persisted_response != response:
                        raise ControlStoreConflict("idempotency response changed after commit")
                    connection.commit()
                    return
                if row["status"] != "reserved" or row["response_json"] is not None:
                    raise ControlStoreError(APPLICATION_ROWS_MALFORMED_ERROR)
                _decode_completed_idempotency_response(
                    connection,
                    principal=principal,
                    request_key=request_key,
                    request_sha256=request_sha256,
                    response_json=encoded,
                )
                self._assert_storage_capacity(additional_bytes=response_bytes)
                connection.execute(
                    """UPDATE idempotency SET status = 'completed', response_json = ?,
                           updated_at_s = ? WHERE principal = ? AND request_key = ?""",
                    (encoded, occurred_at_s, principal, request_key),
                )
                connection.commit()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot complete idempotency key: {exc}") from exc

    # ------------------------------------------------------------------- audit

    @_observed("audit.append")
    def append_audit(
        self, *, principal: str, action: str, target: str, payload: dict[str, Any],
        occurred_at_s: float | None = None,
    ) -> str:
        if not all(item.strip() for item in (principal, action, target)):
            raise ControlStoreError("audit entries need principal, action, and target")
        timestamp = float(self._now() if occurred_at_s is None else occurred_at_s)
        encoded_payload = _canonical_json(payload)
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                entry_sha256 = self._append_audit_on_connection(
                    connection,
                    principal=principal,
                    action=action,
                    target=target,
                    encoded_payload=encoded_payload,
                    timestamp=timestamp,
                )
                connection.commit()
                return entry_sha256
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot append audit entry: {exc}") from exc

    @_observed("audit.verify")
    def verify_audit(self) -> dict[str, Any]:
        try:
            with self._connect() as connection:
                connection.execute("BEGIN")
                _verify_control_store_schema(connection)
                _verify_application_rows(connection)
                audit, _inhibit = _verify_audit_and_inhibit(connection)
                _verify_terminal_hardware_bindings_on_connection(connection)
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot verify audit log: {exc}") from exc
        return audit

    # ------------------------------------------------------------- run journal

    @_observed("run.intent.write")
    def record_run_intent(
        self, *, run_id: str, config: dict[str, Any], snapshot: dict[str, Any],
    ) -> None:
        occurred_at_s = float(self._now())
        encoded_config = _canonical_json(config)
        encoded_snapshot = _canonical_json(snapshot)
        config_bytes = len(encoded_config.encode("utf-8"))
        snapshot_bytes = len(encoded_snapshot.encode("utf-8"))
        if max(config_bytes, snapshot_bytes) > self._capacity.max_snapshot_bytes:
            raise ControlStoreError("durable run intent exceeds the record-size limit")
        _verify_run_values(
            run_id=run_id,
            config_json=encoded_config,
            snapshot_json=encoded_snapshot,
            status="active",
            updated_at_s=occurred_at_s,
        )
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                retained_runs = connection.execute(
                    "SELECT COUNT(*) AS count FROM runs"
                ).fetchone()["count"]
                if retained_runs >= self._capacity.max_run_rows:
                    raise ControlStoreError(
                        "durable run-history capacity is exhausted; archive verified "
                        "history before admitting a new run"
                    )
                self._assert_storage_capacity(
                    additional_bytes=config_bytes + snapshot_bytes,
                )
                connection.execute(
                    """INSERT INTO runs(
                           run_id, config_json, snapshot_json, status, updated_at_s
                       ) VALUES (?, ?, ?, 'active', ?)""",
                    (
                        run_id, encoded_config, encoded_snapshot,
                        occurred_at_s,
                    ),
                )
                connection.commit()
        except sqlite3.IntegrityError as exc:
            raise ControlStoreConflict(f"duplicate durable run id {run_id!r}") from exc
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot record run intent: {exc}") from exc

    @_observed("run.event.write", record_success=False)
    def record_run_event(
        self, *, run_id: str, event_type: str, payload: dict[str, Any],
    ) -> None:
        if (
            type(run_id) is not str
            or not run_id.strip()
            or type(event_type) is not str
            or not event_type.strip()
        ):
            raise ControlStoreError("run event type must be non-empty")
        occurred_at_s = float(self._now())
        encoded_payload = _canonical_json(payload)
        payload_bytes = len(encoded_payload.encode("utf-8"))
        if payload_bytes > self._capacity.max_event_bytes:
            raise ControlStoreError("durable run event exceeds the record-size limit")
        decoded_payload, _canonical = _decode_application_object(encoded_payload)
        if (
            not _is_finite_float(occurred_at_s)
            or (
                "run_id" in decoded_payload
                and decoded_payload["run_id"] != run_id
            )
        ):
            raise ControlStoreError(APPLICATION_ROWS_MALFORMED_ERROR)
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                run_row = connection.execute(
                    "SELECT * FROM runs WHERE run_id = ?", (run_id,),
                ).fetchone()
                if run_row is None:
                    raise ControlStoreConflict(f"run event references unknown run {run_id!r}")
                _verify_run_row(run_row)
                if (
                    run_row["status"] != "active"
                    and event_type != "settlement_warning"
                ):
                    raise ControlStoreConflict(
                        "terminal run journal accepts only settlement warnings"
                    )
                sequence = connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 AS next FROM run_events WHERE run_id = ?",
                    (run_id,),
                ).fetchone()["next"]
                if sequence > self._capacity.max_events_per_run:
                    raise ControlStoreError(
                        "durable event capacity for this run is exhausted"
                    )
                self._assert_storage_capacity(additional_bytes=payload_bytes)
                connection.execute(
                    """INSERT INTO run_events(
                           run_id, sequence, event_type, payload_json, occurred_at_s
                       ) VALUES (?, ?, ?, ?, ?)""",
                    (run_id, sequence, event_type, encoded_payload, occurred_at_s),
                )
                connection.commit()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot record run event: {exc}") from exc

    @_observed("run.snapshot.write")
    def record_run_snapshot(
        self, *, run_id: str, snapshot: dict[str, Any], status: str,
    ) -> None:
        if type(status) is not str or status not in _RUN_STATUSES:
            raise ControlStoreError(f"unsupported run status {status!r}")
        occurred_at_s = float(self._now())
        encoded_snapshot = _canonical_json(snapshot)
        snapshot_bytes = len(encoded_snapshot.encode("utf-8"))
        if snapshot_bytes > self._capacity.max_snapshot_bytes:
            raise ControlStoreError("durable run snapshot exceeds the record-size limit")
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT config_json FROM runs WHERE run_id = ?", (run_id,),
                ).fetchone()
                if row is None:
                    raise ControlStoreConflict(f"snapshot references unknown run {run_id!r}")
                _verify_run_values(
                    run_id=run_id,
                    config_json=row["config_json"],
                    snapshot_json=encoded_snapshot,
                    status=status,
                    updated_at_s=occurred_at_s,
                )
                self._assert_storage_capacity(additional_bytes=snapshot_bytes)
                cursor = connection.execute(
                    """UPDATE runs SET snapshot_json = ?, status = ?, updated_at_s = ?
                       WHERE run_id = ?""",
                    (encoded_snapshot, status, occurred_at_s, run_id),
                )
                if cursor.rowcount != 1:
                    raise ControlStoreConflict(f"snapshot references unknown run {run_id!r}")
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot update run snapshot: {exc}") from exc

    @_observed("run.hardware_finalize")
    def finalize_hardware_run(
        self,
        *,
        run_id: str,
        snapshot: dict[str, Any],
        status: str,
        principal: str,
        audit_payload: dict[str, Any],
        terminal_events: list[dict[str, Any]],
    ) -> str:
        """Atomically publish terminal lifecycle, snapshot, and final audit.

        A process crash can therefore leave either the prior active/staged row
        or the fully cross-bound terminal evidence, but never only one fragment
        of the final claim.
        """

        if (
            type(run_id) is not str
            or not run_id.strip()
            or type(principal) is not str
            or not principal.strip()
            or type(status) is not str
            or status == "active"
            or status not in _RUN_STATUSES
            or type(snapshot) is not dict
            or type(audit_payload) is not dict
            or type(terminal_events) is not list
            or not terminal_events
        ):
            raise ControlStoreError("hardware run finalization parameters are malformed")
        if (
            snapshot.get("run_id") != run_id
            or snapshot.get("synthetic") is not False
            or snapshot.get("done") is not True
            or snapshot.get("durable_finalized") is not True
            or snapshot.get("terminal_snapshot_staged") is not True
            or snapshot.get("terminal_audit_complete") is not True
            or snapshot.get("settlement_stage") != "terminal_committed"
            or audit_payload.get("run_id") != run_id
            or audit_payload.get("done") is not True
            or audit_payload.get("provisional") is not False
            or audit_payload.get("terminal_lifecycle_committed") is not True
        ):
            raise ControlStoreError("hardware terminal evidence is malformed or unbound")
        settlement_stage_audit_succeeded = audit_payload.get(
            "settlement_stage_audit_succeeded"
        )
        expected_audit_payload = dict(snapshot)
        expected_audit_payload.update(
            provisional=False,
            terminal_lifecycle_committed=True,
            settlement_stage_audit_succeeded=(
                settlement_stage_audit_succeeded
            ),
        )
        if (
            type(settlement_stage_audit_succeeded) is not bool
            or audit_payload != expected_audit_payload
        ):
            raise ControlStoreError("hardware terminal evidence is malformed or unbound")

        occurred_at_s = float(self._now())
        encoded_terminal_events: list[str] = []
        prior_state_rev = -1
        for event in terminal_events:
            if (
                type(event) is not dict
                or event.get("type") != "lifecycle"
                or event.get("run_id") != run_id
                or type(event.get("state_rev")) is not int
                or event["state_rev"] <= prior_state_rev
            ):
                raise ControlStoreError(
                    "hardware terminal lifecycle is malformed or unbound"
                )
            prior_state_rev = event["state_rev"]
            encoded_event = _canonical_json(event)
            if len(encoded_event.encode("utf-8")) > self._capacity.max_event_bytes:
                raise ControlStoreError(
                    "hardware terminal lifecycle exceeds the record-size limit"
                )
            encoded_terminal_events.append(encoded_event)
        final_event = terminal_events[-1]
        expected_outcome = "failed" if status == "error" else status
        if (
            final_event.get("phase") != "finalized"
            or final_event.get("outcome") != expected_outcome
        ):
            raise ControlStoreError(
                "hardware terminal lifecycle does not match final status"
            )

        bound_snapshot = dict(snapshot)
        terminal_evidence_sha256 = _terminal_evidence_sha256(bound_snapshot)
        bound_snapshot["terminal_evidence_sha256"] = terminal_evidence_sha256
        encoded_snapshot = _canonical_json(bound_snapshot)
        snapshot_bytes = len(encoded_snapshot.encode("utf-8"))
        if snapshot_bytes > self._capacity.max_snapshot_bytes:
            raise ControlStoreError("durable run snapshot exceeds the record-size limit")
        bound_audit_payload = dict(audit_payload)
        bound_audit_payload.update(
            terminal_evidence_sha256=terminal_evidence_sha256,
            terminal_events_sha256=_sha256(terminal_events),
            terminal_event_count=len(terminal_events),
            terminal_state_rev=final_event["state_rev"],
        )
        encoded_audit = _canonical_json(bound_audit_payload)
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                _verify_application_rows(connection)
                row = connection.execute(
                    "SELECT config_json, status FROM runs WHERE run_id = ?", (run_id,),
                ).fetchone()
                if row is None:
                    raise ControlStoreConflict(
                        f"hardware finalization references unknown run {run_id!r}"
                    )
                if row["status"] != "active":
                    raise ControlStoreConflict(
                        f"hardware run {run_id!r} is no longer active"
                    )
                _verify_run_values(
                    run_id=run_id,
                    config_json=row["config_json"],
                    snapshot_json=encoded_snapshot,
                    status=status,
                    updated_at_s=occurred_at_s,
                )
                existing_sequence = connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) AS last "
                    "FROM run_events WHERE run_id = ?",
                    (run_id,),
                ).fetchone()["last"]
                if (
                    existing_sequence + len(encoded_terminal_events)
                    > self._capacity.max_events_per_run
                ):
                    raise ControlStoreError(
                        "durable event capacity prevents hardware finalization"
                    )
                self._assert_storage_capacity(
                    additional_bytes=(
                        snapshot_bytes
                        + sum(len(event.encode("utf-8")) for event in encoded_terminal_events)
                    )
                )
                for offset, encoded_event in enumerate(
                    encoded_terminal_events, start=1,
                ):
                    connection.execute(
                        """INSERT INTO run_events(
                               run_id, sequence, event_type, payload_json, occurred_at_s
                           ) VALUES (?, ?, 'lifecycle', ?, ?)""",
                        (
                            run_id,
                            existing_sequence + offset,
                            encoded_event,
                            occurred_at_s,
                        ),
                    )
                self._append_audit_on_connection(
                    connection,
                    principal=principal,
                    action="hardware.run.settled",
                    target=run_id,
                    encoded_payload=encoded_audit,
                    timestamp=occurred_at_s,
                )
                cursor = connection.execute(
                    """UPDATE runs SET snapshot_json = ?, status = ?, updated_at_s = ?
                       WHERE run_id = ? AND status = 'active'""",
                    (encoded_snapshot, status, occurred_at_s, run_id),
                )
                if cursor.rowcount != 1:
                    raise ControlStoreConflict(
                        f"hardware run {run_id!r} is no longer active"
                    )
                connection.commit()
                return terminal_evidence_sha256
        except sqlite3.Error as exc:
            # SQLite commit acknowledgement can be ambiguous: the transaction
            # may be durable even though commit() raised. Reconcile against the
            # exact immutable evidence before reporting failure to the caller.
            if self.reconcile_hardware_finalization(
                run_id=run_id,
                snapshot=snapshot,
                status=status,
            ) is not None:
                return terminal_evidence_sha256
            raise ControlStoreError(f"cannot finalize hardware run: {exc}") from exc

    @_observed("run.hardware_finalize_reconcile")
    def reconcile_hardware_finalization(
        self,
        *,
        run_id: str,
        snapshot: dict[str, Any],
        status: str,
    ) -> str | None:
        """Return the attempted evidence digest only if all durable parts match."""

        if (
            type(run_id) is not str
            or not run_id.strip()
            or type(snapshot) is not dict
            or type(status) is not str
            or status == "active"
            or status not in _RUN_STATUSES
        ):
            return None
        expected_digest = _terminal_evidence_sha256(snapshot)
        try:
            with self._connect() as connection:
                connection.execute("BEGIN")
                _verify_control_store_schema(connection)
                _verify_application_rows(connection)
                _verify_audit_and_inhibit(connection)
                _verify_terminal_hardware_bindings_on_connection(connection)
                row = connection.execute(
                    "SELECT status, snapshot_json FROM runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if row is None or row["status"] != status:
                    return None
                durable_snapshot, _canonical = _decode_application_object(
                    row["snapshot_json"]
                )
                if (
                    durable_snapshot.get("terminal_audit_complete") is not True
                    or durable_snapshot.get("durable_finalized") is not True
                    or durable_snapshot.get("terminal_evidence_sha256")
                    != expected_digest
                ):
                    return None
        except (ControlStoreError, sqlite3.Error):
            return None
        return expected_digest

    @_observed("run.recovery")
    def recover_incomplete_runs(self) -> list[dict[str, Any]]:
        """Recover synthetic rows, or atomically refuse valid physical ownership."""

        return self._recover_incomplete_runs(controller_owned=False)

    def _recover_incomplete_runs_after_controller_lock(self) -> list[dict[str, Any]]:
        """Recover all rows after HardwareControlPlane owns the controller lock."""

        return self._recover_incomplete_runs(controller_owned=True)

    def _recover_incomplete_runs(
        self, *, controller_owned: bool,
    ) -> list[dict[str, Any]]:
        """Transactional recovery implementation with an explicit ownership mode."""

        occurred_at_s = float(self._now())
        recovered: list[dict[str, Any]] = []
        recovery_latch: dict[str, Any] | None = None
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                _verify_application_rows(connection)
                rows = connection.execute(
                    "SELECT run_id, config_json, snapshot_json "
                    "FROM runs WHERE status = 'active'"
                ).fetchall()
                terminal_rows = connection.execute(
                    "SELECT run_id, config_json, snapshot_json, status "
                    "FROM runs WHERE status != 'active'"
                ).fetchall()
                decoded: list[tuple[sqlite3.Row, dict[str, Any]]] = []
                unclean_terminal: list[tuple[sqlite3.Row, dict[str, Any]]] = []
                unsafe_run_ids: list[str] = []
                for row in rows:
                    snapshot, _canonical = _decode_application_object(
                        row["snapshot_json"]
                    )
                    decoded.append((row, snapshot))
                    # Application-row verification above rejects missing or
                    # malformed provenance.  The remaining non-synthetic rows
                    # are therefore valid physical intents whose outcome is
                    # indeterminate after a controller restart.
                    if snapshot.get("synthetic") is not True:
                        unsafe_run_ids.append(str(row["run_id"]))
                for row in terminal_rows:
                    snapshot, _canonical = _decode_application_object(
                        row["snapshot_json"]
                    )
                    if (
                        snapshot.get("synthetic") is False
                        and snapshot.get("terminal_audit_complete") is True
                        and snapshot.get("hardware_cleanup_complete") is not True
                    ):
                        unclean_terminal.append((row, snapshot))
                unclean_run_ids = [
                    str(row["run_id"]) for row, _snapshot in unclean_terminal
                ]

                if (unsafe_run_ids or unclean_run_ids) and not controller_owned:
                    raise ControlStoreConflict(
                        "physical run recovery requires exclusive "
                        "HardwareControlPlane ownership before recovery"
                    )

                encoded_latch: str | None = None
                if unsafe_run_ids or unclean_run_ids:
                    inhibit = connection.execute(
                        "SELECT value_json FROM control_state WHERE key = 'software_inhibit'"
                    ).fetchone()
                    if inhibit is None:
                        recovery_latch = {
                            "latched": True,
                            "latched_at_s": occurred_at_s,
                            "latched_by": "system:restart-recovery",
                            "reason": (
                                "controller restarted with incomplete physical run "
                                "outcome or cleanup evidence; operator verification "
                                "is required"
                            ),
                            "reports": [
                                {"run_id": run_id, "recovered_after_restart": True}
                                for run_id in unsafe_run_ids
                            ] + [
                                {
                                    "run_id": run_id,
                                    "cleanup_unconfirmed_after_restart": True,
                                }
                                for run_id in unclean_run_ids
                            ],
                            "reset": "out_of_band_only_after_verified_safe_state",
                            "is_physical_interlock": False,
                        }
                        encoded_latch = _canonical_json(recovery_latch)
                        self._assert_control_record_size(
                            encoded_latch, resource="restart recovery inhibit",
                        )
                encoded_recoveries: list[
                    tuple[sqlite3.Row, dict[str, Any], str, int, str]
                ] = []
                total_additional_bytes = 0
                if encoded_latch is not None:
                    # The same payload is stored in control_state and the audit
                    # row; reserve the whole multi-write transaction up front.
                    total_additional_bytes += (
                        len(encoded_latch.encode("utf-8")) * 2 + 512
                    )
                for row, snapshot in decoded:
                    # Storage-only settlement candidates are deliberately not
                    # promoted during restart.  Without the atomic terminal
                    # snapshot + final audit commit, the physical outcome is
                    # indeterminate regardless of what the prior process held
                    # in memory or wrote as a provisional audit.
                    for field in (
                        "terminal_state",
                        "completed_points",
                        "is_partial",
                        "fit",
                        "evidence",
                        "settlement_stage",
                        "cleanup_warning",
                    ):
                        snapshot.pop(field, None)
                    recovery_error = (
                        "controller restarted while the run was active; outcome is "
                        "indeterminate and the run was not resumed"
                    )
                    snapshot.update(
                        done=True,
                        durable_finalized=False,
                        terminal_snapshot_staged=False,
                        terminal_audit_complete=False,
                        error=recovery_error,
                        recovered_after_restart=True,
                    )
                    if snapshot.get("synthetic") is not True:
                        snapshot.update(
                            unsafe=True,
                            unsafe_reason=snapshot["error"],
                            hardware_cleanup_complete=False,
                        )
                    encoded_snapshot = _canonical_json(snapshot)
                    snapshot_bytes = len(encoded_snapshot.encode("utf-8"))
                    if snapshot_bytes > self._capacity.max_snapshot_bytes:
                        raise ControlStoreError(
                            "recovered run snapshot exceeds the record-size limit"
                        )
                    total_additional_bytes += snapshot_bytes
                    _verify_run_values(
                        run_id=row["run_id"],
                        config_json=row["config_json"],
                        snapshot_json=encoded_snapshot,
                        status="error",
                        updated_at_s=occurred_at_s,
                    )
                    latest_lifecycle = connection.execute(
                        """SELECT payload_json FROM run_events
                           WHERE run_id = ? AND event_type = 'lifecycle'
                           ORDER BY sequence DESC LIMIT 1""",
                        (row["run_id"],),
                    ).fetchone()
                    last_state_rev = 0
                    if latest_lifecycle is not None:
                        latest_payload, _canonical = _decode_application_object(
                            latest_lifecycle["payload_json"]
                        )
                        candidate_rev = latest_payload.get("state_rev")
                        if type(candidate_rev) is int and candidate_rev >= 0:
                            last_state_rev = candidate_rev
                    next_sequence = connection.execute(
                        """SELECT COALESCE(MAX(sequence), 0) + 1 AS next
                           FROM run_events WHERE run_id = ?""",
                        (row["run_id"],),
                    ).fetchone()["next"]
                    if next_sequence > self._capacity.max_events_per_run:
                        raise ControlStoreError(
                            "durable event capacity prevents crash recovery evidence"
                        )
                    recovery_event = {
                        "type": "lifecycle",
                        "run_id": str(row["run_id"]),
                        "phase": "finalized",
                        "outcome": "failed",
                        "state_rev": last_state_rev + 1,
                        "detail": {
                            "error": recovery_error,
                            "recovered_after_restart": True,
                            "supersedes_uncommitted_terminal": True,
                        },
                    }
                    encoded_recovery_event = _canonical_json(recovery_event)
                    event_bytes = len(encoded_recovery_event.encode("utf-8"))
                    if event_bytes > self._capacity.max_event_bytes:
                        raise ControlStoreError(
                            "crash recovery event exceeds the record-size limit"
                        )
                    total_additional_bytes += event_bytes
                    encoded_recoveries.append(
                        (
                            row,
                            snapshot,
                            encoded_snapshot,
                            next_sequence,
                            encoded_recovery_event,
                        )
                    )

                cleanup_recovery_warning = (
                    "controller restarted after terminal commit but before hardware "
                    "cleanup completion was durably recorded; out-of-band operator "
                    "verification is required"
                )
                encoded_cleanup_recoveries: list[
                    tuple[sqlite3.Row, dict[str, Any], str, int, str]
                ] = []
                for row, snapshot in unclean_terminal:
                    if (
                        snapshot.get("cleanup_warning")
                        == cleanup_recovery_warning
                        and snapshot.get("settlement_stage")
                        == "cleanup_recovery_required"
                    ):
                        continue
                    snapshot.update(
                        cleanup_warning=cleanup_recovery_warning,
                        hardware_cleanup_complete=False,
                        settlement_stage="cleanup_recovery_required",
                    )
                    encoded_snapshot = _canonical_json(snapshot)
                    snapshot_bytes = len(encoded_snapshot.encode("utf-8"))
                    if snapshot_bytes > self._capacity.max_snapshot_bytes:
                        raise ControlStoreError(
                            "cleanup recovery snapshot exceeds the record-size limit"
                        )
                    _verify_run_values(
                        run_id=row["run_id"],
                        config_json=row["config_json"],
                        snapshot_json=encoded_snapshot,
                        status=row["status"],
                        updated_at_s=occurred_at_s,
                    )
                    next_sequence = connection.execute(
                        """SELECT COALESCE(MAX(sequence), 0) + 1 AS next
                           FROM run_events WHERE run_id = ?""",
                        (row["run_id"],),
                    ).fetchone()["next"]
                    if next_sequence > self._capacity.max_events_per_run:
                        raise ControlStoreError(
                            "durable event capacity prevents cleanup recovery evidence"
                        )
                    cleanup_event = {
                        "type": "settlement_warning",
                        "run_id": str(row["run_id"]),
                        "warning": cleanup_recovery_warning,
                        "recovered_after_restart": True,
                    }
                    encoded_cleanup_event = _canonical_json(cleanup_event)
                    event_bytes = len(encoded_cleanup_event.encode("utf-8"))
                    if event_bytes > self._capacity.max_event_bytes:
                        raise ControlStoreError(
                            "cleanup recovery event exceeds the record-size limit"
                        )
                    total_additional_bytes += snapshot_bytes + event_bytes
                    encoded_cleanup_recoveries.append((
                        row,
                        snapshot,
                        encoded_snapshot,
                        next_sequence,
                        encoded_cleanup_event,
                    ))

                if total_additional_bytes:
                    self._assert_storage_capacity(
                        additional_bytes=total_additional_bytes,
                    )
                if encoded_latch is not None:
                    connection.execute(
                        "INSERT INTO control_state(key, value_json, updated_at_s) "
                        "VALUES (?, ?, ?)",
                        ("software_inhibit", encoded_latch, occurred_at_s),
                    )
                    self._append_audit_on_connection(
                        connection,
                        principal="system:restart-recovery",
                        action="hardware.software_inhibit.latched",
                        target="controller",
                        encoded_payload=encoded_latch,
                        timestamp=occurred_at_s,
                    )
                for (
                    row,
                    snapshot,
                    encoded_snapshot,
                    next_sequence,
                    encoded_recovery_event,
                ) in encoded_recoveries:
                    connection.execute(
                        """UPDATE runs SET snapshot_json = ?, status = 'error', updated_at_s = ?
                           WHERE run_id = ?""",
                        (encoded_snapshot, occurred_at_s, row["run_id"]),
                    )
                    connection.execute(
                        """INSERT INTO run_events(
                               run_id, sequence, event_type, payload_json, occurred_at_s
                           ) VALUES (?, ?, 'lifecycle', ?, ?)""",
                        (
                            row["run_id"],
                            next_sequence,
                            encoded_recovery_event,
                            occurred_at_s,
                        ),
                    )
                    recovered.append(snapshot)
                for (
                    row,
                    snapshot,
                    encoded_snapshot,
                    next_sequence,
                    encoded_cleanup_event,
                ) in encoded_cleanup_recoveries:
                    connection.execute(
                        """UPDATE runs SET snapshot_json = ?, updated_at_s = ?
                           WHERE run_id = ?""",
                        (encoded_snapshot, occurred_at_s, row["run_id"]),
                    )
                    connection.execute(
                        """INSERT INTO run_events(
                               run_id, sequence, event_type, payload_json, occurred_at_s
                           ) VALUES (?, ?, 'settlement_warning', ?, ?)""",
                        (
                            row["run_id"],
                            next_sequence,
                            encoded_cleanup_event,
                            occurred_at_s,
                        ),
                    )
                    recovered.append(snapshot)
                connection.commit()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot recover incomplete runs: {exc}") from exc
        return recovered

    @_observed("run.list")
    def load_run_rows(
        self,
        *,
        limit: int | None = None,
        offset: int = 0,
        newest: bool = True,
    ) -> list[dict[str, Any]]:
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("limit must be a positive integer")
        if (
            type(offset) is not int
            or not 0 <= offset <= 9_223_372_036_854_775_807
        ):
            raise ValueError("offset must fit a non-negative signed 64-bit integer")
        if type(newest) is not bool:
            raise TypeError("newest must be bool")
        try:
            with self._connect() as connection:
                if limit is None and offset == 0:
                    rows = connection.execute(
                        "SELECT * FROM runs ORDER BY run_id"
                    ).fetchall()
                else:
                    effective_limit = (
                        self._capacity.max_run_rows if limit is None else limit
                    )
                    if newest:
                        rows = list(reversed(connection.execute(
                            """SELECT * FROM runs
                               ORDER BY run_id DESC
                               LIMIT ? OFFSET ?""",
                            (effective_limit, offset),
                        ).fetchall()))
                    else:
                        rows = connection.execute(
                            """SELECT * FROM runs
                               ORDER BY run_id
                               LIMIT ? OFFSET ?""",
                            (effective_limit, offset),
                        ).fetchall()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot load durable runs: {exc}") from exc
        decoded = []
        for row in rows:
            config, snapshot = _verify_run_row(row)
            decoded.append({
                "run_id": row["run_id"],
                "config": config,
                "snapshot": snapshot,
                "status": row["status"],
            })
        return decoded

    @_observed("run.read")
    def load_run_row(self, run_id: str) -> dict[str, Any] | None:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT * FROM runs WHERE run_id = ?", (run_id,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot load durable run: {exc}") from exc
        if row is None:
            return None
        config, snapshot = _verify_run_row(row)
        return {
            "run_id": row["run_id"],
            "config": config,
            "snapshot": snapshot,
            "status": row["status"],
        }

    @_observed("run.events.read")
    def run_events(
        self,
        run_id: str,
        *,
        after_sequence: int = 0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if (
            type(after_sequence) is not int
            or not 0 <= after_sequence <= 9_223_372_036_854_775_807
        ):
            raise ValueError(
                "after_sequence must fit a non-negative signed 64-bit integer"
            )
        if limit is not None and (
            type(limit) is not int or not 1 <= limit <= 10_000
        ):
            raise ValueError("limit must be an integer between 1 and 10000")
        try:
            with self._connect() as connection:
                known = connection.execute(
                    "SELECT 1 FROM runs WHERE run_id = ?", (run_id,),
                ).fetchone()
                if known is None:
                    return []
                query = (
                    "SELECT run_id, sequence, event_type, payload_json, occurred_at_s "
                    "FROM run_events WHERE run_id = ? AND sequence > ? "
                    "ORDER BY sequence"
                )
                parameters: tuple[object, ...] = (run_id, after_sequence)
                if limit is not None:
                    query += " LIMIT ?"
                    parameters += (limit,)
                rows = connection.execute(query, parameters).fetchall()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot load run events: {exc}") from exc
        _verify_event_rows(
            rows,
            known_runs={run_id},
            initial_sequences={run_id: after_sequence + 1},
        )
        decoded = []
        for row in rows:
            payload, _canonical = _decode_application_object(row["payload_json"])
            decoded.append({
                "sequence": row["sequence"],
                "event_type": row["event_type"],
                "payload": payload,
                "occurred_at_s": row["occurred_at_s"],
            })
        return decoded

    @_observed("capacity.read")
    def capacity_status(self) -> dict[str, Any]:
        try:
            with self._connect() as connection:
                counts = {
                    "runs": connection.execute(
                        "SELECT COUNT(*) AS count FROM runs"
                    ).fetchone()["count"],
                    "run_events": connection.execute(
                        "SELECT COUNT(*) AS count FROM run_events"
                    ).fetchone()["count"],
                    "audit_entries": connection.execute(
                        "SELECT COUNT(*) AS count FROM audit_log"
                    ).fetchone()["count"],
                    "prepared_plans": connection.execute(
                        "SELECT COUNT(*) AS count FROM prepared_plans"
                    ).fetchone()["count"],
                    "idempotency_keys": connection.execute(
                        "SELECT COUNT(*) AS count FROM idempotency"
                    ).fetchone()["count"],
                    "max_events_in_run": connection.execute(
                        """SELECT COALESCE(MAX(event_count), 0) AS count FROM (
                               SELECT COUNT(*) AS event_count
                               FROM run_events GROUP BY run_id
                           )"""
                    ).fetchone()["count"],
                }
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot inspect control-store capacity: {exc}") from exc
        database_bytes, wal_bytes = self._storage_bytes()
        if self._observability is not None:
            self._observability.set_gauge(
                "tisl_persistence_database_bytes", float(database_bytes),
            )
            self._observability.set_gauge(
                "tisl_persistence_wal_bytes", float(wal_bytes),
            )
            self._observability.set_gauge(
                "tisl_persistence_runs", float(counts["runs"]),
            )
            self._observability.set_gauge(
                "tisl_persistence_events", float(counts["run_events"]),
            )
            self._observability.set_gauge(
                "tisl_persistence_audit_entries", float(counts["audit_entries"]),
            )
            utilization = max(
                counts["runs"] / self._capacity.max_run_rows,
                counts["max_events_in_run"] / self._capacity.max_events_per_run,
                counts["audit_entries"] / self._capacity.max_audit_rows,
                counts["prepared_plans"] / self._capacity.max_prepared_plan_rows,
                counts["idempotency_keys"] / self._capacity.max_idempotency_rows,
                (database_bytes + wal_bytes) / self._capacity.max_storage_bytes,
            )
            if utilization >= 0.8:
                self._observability.event(
                    "persistence.capacity",
                    component="persistence",
                    operation="capacity",
                    outcome="capacity",
                    severity="warning",
                    attributes={"utilization": utilization},
                )
        return {
            "schema_version": SCHEMA_VERSION,
            "database_bytes": database_bytes,
            "wal_bytes": wal_bytes,
            "storage_bytes": database_bytes + wal_bytes,
            "counts": counts,
            "limits": {
                "max_run_rows": self._capacity.max_run_rows,
                "max_events_per_run": self._capacity.max_events_per_run,
                "max_prepared_plan_rows": self._capacity.max_prepared_plan_rows,
                "max_idempotency_rows": self._capacity.max_idempotency_rows,
                "max_audit_rows": self._capacity.max_audit_rows,
                "max_event_bytes": self._capacity.max_event_bytes,
                "max_snapshot_bytes": self._capacity.max_snapshot_bytes,
                "max_control_record_bytes": self._capacity.max_control_record_bytes,
                "max_storage_bytes": self._capacity.max_storage_bytes,
            },
            "retention": (
                "fail_closed_at_capacity; verified run and audit history is never "
                "silently deleted"
            ),
        }


__all__ = [
    "ControlStoreConflict",
    "ControlStoreError",
    "IdempotencyReservation",
    "SCHEMA_VERSION",
    "SqliteCapacityLimits",
    "SqliteControlStore",
]
