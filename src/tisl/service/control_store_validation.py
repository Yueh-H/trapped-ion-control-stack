"""Canonical SQLite schema and fail-closed control-store verification.

This internal module owns structural and application-level validation for the
control store.  It deliberately has no dependency on the mutable store class,
so read-only verification and transactional writes use the same rules without
creating a circular import.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from contextlib import closing
from typing import Any, cast

from ..contracts import RunConfig, ScanAxis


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
INHIBIT_AUDIT_MISMATCH_ERROR = "software inhibit state does not match latch audit"
INHIBIT_MALFORMED_ERROR = "software inhibit row is malformed"
APPLICATION_ROWS_MALFORMED_ERROR = "control-store application rows are malformed or unbound"
COMPLETED_IDEMPOTENCY_MALFORMED_ERROR = "completed idempotency response is malformed or unbound"
_SHA256_HEX = frozenset("0123456789abcdef")
_RUN_STATUSES = frozenset({"active", "completed", "interrupted", "failed", "error"})
_TERMINAL_RUN_STATUSES = frozenset({"completed", "interrupted", "failed"})
_COMPLETED_RESPONSE_FIELDS = frozenset(
    {"run_id", "plan_sha256", "idempotent_replay", "execution_timeout_s"}
)


class ControlStoreError(RuntimeError):
    """Persistent controller state is unavailable, corrupt, or conflicting."""


class ControlStoreConflict(ControlStoreError):
    """A durable compare-and-set or idempotency constraint was violated."""


def _normalize_schema_sql(sql: str) -> str:
    return " ".join(sql.strip().rstrip(";").split())


def _schema_signature(connection: sqlite3.Connection) -> tuple[tuple[str, ...], ...]:
    rows = connection.execute("SELECT type, name, tbl_name, sql FROM sqlite_schema").fetchall()
    return tuple(
        sorted(
            (
                str(row[0]),
                str(row[1]),
                str(row[2]),
                ("<implicit>" if row[3] is None else _normalize_schema_sql(str(row[3]))),
            )
            for row in rows
            if (
                not str(row[1]).startswith("sqlite_")
                or str(row[1]).startswith("sqlite_autoindex_")
                or str(row[1]) == "sqlite_sequence"
            )
        )
    )


def _required_schema_signature() -> tuple[tuple[str, ...], ...]:
    with closing(sqlite3.connect(":memory:")) as connection, connection:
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


_TERMINAL_EVIDENCE_MUTABLE_FIELDS = frozenset(
    {
        "cleanup_warning",
        "hardware_cleanup_complete",
        "settlement_stage",
        "terminal_evidence_sha256",
    }
)
_SETTLED_AUDIT_ONLY_FIELDS = frozenset(
    {
        "provisional",
        "settlement_stage_audit_succeeded",
        "terminal_event_count",
        "terminal_events_sha256",
        "terminal_lifecycle_committed",
        "terminal_state_rev",
    }
)


def _terminal_evidence_sha256(snapshot: dict[str, Any]) -> str:
    """Hash the immutable terminal claim, excluding cleanup enrichment."""

    return _sha256(
        {
            key: value
            for key, value in snapshot.items()
            if key not in _TERMINAL_EVIDENCE_MUTABLE_FIELDS
        }
    )


def _decode_json_text(
    value: object,
    *,
    malformed_error: str,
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
        value,
        malformed_error=APPLICATION_ROWS_MALFORMED_ERROR,
    )
    if type(decoded) is not dict:
        raise _application_error()
    return decoded, canonical


def _validate_run_config(
    payload: dict[str, Any],
    *,
    canonical: str,
) -> RunConfig:
    try:
        axes_payload = payload["axes"]
        if type(axes_payload) is not list:
            raise TypeError("axes must be a list")
        axes = tuple(
            ScanAxis.from_dict(axis)
            if type(axis) is dict
            else (_ for _ in ()).throw(TypeError("axis must be an object"))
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
        not _is_hex_identifier(request_id, length=16) or not _is_hex_identifier(trace_id, length=32)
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

    audit_rows = connection.execute("SELECT * FROM audit_log ORDER BY sequence").fetchall()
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
            or audit_payload.get("terminal_evidence_sha256") != terminal_evidence_sha256
            or audit_payload.get("control_request_sha256") != snapshot.get("control_request_sha256")
            or audit_payload.get("control_plan_sha256") != snapshot.get("control_plan_sha256")
            or audit_payload.get("terminal_state") != snapshot.get("terminal_state")
            or audit_payload.get("error") != snapshot.get("error")
            or audit_payload.get("unsafe") != snapshot.get("unsafe")
            or audit_payload.get("done") is not True
            or audit_payload.get("durable_finalized") is not True
            or audit_payload.get("terminal_audit_complete") is not True
            or audit_payload.get("provisional") is not False
            or audit_payload.get("terminal_lifecycle_committed") is not True
            or _terminal_evidence_sha256(audit_snapshot_projection) != terminal_evidence_sha256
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
        if any(type(revision) is not int for revision in lifecycle_revisions):
            raise _application_error()
        typed_revisions = cast(list[int], lifecycle_revisions)
        if any(
            current <= previous
            for previous, current in zip(
                typed_revisions,
                typed_revisions[1:],
                strict=False,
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
        terminal_batch = run_events[batch_start : terminal_index + 1]
        if len(terminal_batch) != terminal_event_count or any(
            event_row["event_type"] != "lifecycle" for event_row, _payload in terminal_batch
        ):
            raise _application_error()
        terminal_batch_payloads = [payload for _event_row, payload in terminal_batch]
        if not _is_sha256(audit_payload.get("terminal_events_sha256")) or audit_payload[
            "terminal_events_sha256"
        ] != _sha256(terminal_batch_payloads):
            raise _application_error()
        terminal_payload = terminal_batch[-1][1]
        if any(
            event_row["event_type"] != "settlement_warning"
            for event_row, _payload in run_events[terminal_index + 1 :]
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
    event_rows = connection.execute("SELECT * FROM run_events ORDER BY run_id, sequence").fetchall()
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
        expected_request_sha256 = _sha256(
            {
                "principal": principal,
                "plan_sha256": response["plan_sha256"],
                "idempotency_key": request_key,
            }
        )
        if request_sha256 != expected_request_sha256:
            raise _application_error()
        if prepared_plans is None or runs is None or control_request_owners is None:
            plan_row = connection.execute(
                "SELECT * FROM prepared_plans WHERE plan_sha256 = ?",
                (response["plan_sha256"],),
            ).fetchone()
            run_row = connection.execute(
                "SELECT * FROM runs WHERE run_id = ?",
                (response["run_id"],),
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
                if candidate_snapshot.get("control_request_sha256") == request_sha256:
                    raise _application_error()
        else:
            candidate_plan = prepared_plans.get(response["plan_sha256"])
            run = runs.get(response["run_id"])
            if candidate_plan is None or run is None:
                raise _application_error()
            plan = candidate_plan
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
        row["value_json"],
        malformed_error=INHIBIT_MALFORMED_ERROR,
    )
    if not isinstance(value, dict) or value.get("latched") is not True:
        raise ControlStoreError(INHIBIT_MALFORMED_ERROR)
    if type(row["updated_at_s"]) is not float or type(value.get("latched_at_s")) is not float:
        raise ControlStoreError(INHIBIT_MALFORMED_ERROR)
    if row["updated_at_s"] != value["latched_at_s"]:
        raise ControlStoreError(INHIBIT_AUDIT_MISMATCH_ERROR)
    return value


def _verify_audit_and_inhibit(
    connection: sqlite3.Connection,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    audit_rows = connection.execute("SELECT * FROM audit_log ORDER BY sequence").fetchall()
    audit, latch_entries = _verify_audit_rows_with_latches(audit_rows)
    inhibit_rows = connection.execute(
        "SELECT value_json, updated_at_s FROM control_state WHERE key = 'software_inhibit'"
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
