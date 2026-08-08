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
from pathlib import Path
from typing import Any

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


class ControlStoreError(RuntimeError):
    """Persistent controller state is unavailable, corrupt, or conflicting."""


class ControlStoreConflict(ControlStoreError):
    """A durable compare-and-set or idempotency constraint was violated."""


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
    request_sha256 = snapshot.get("control_request_sha256")
    plan_sha256 = snapshot.get("control_plan_sha256")
    has_control_binding = request_sha256 is not None or plan_sha256 is not None
    if synthetic is True and has_control_binding:
        raise _application_error()
    if synthetic is False or has_control_binding:
        if not _is_sha256(request_sha256) or not _is_sha256(plan_sha256):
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


def _verify_event_rows(rows: list[sqlite3.Row], *, known_runs: set[str]) -> None:
    next_sequence: dict[str, int] = {}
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


class SqliteControlStore:
    """Append-oriented state for one physical-controller host.

    A new SQLite connection is used per operation.  This avoids sharing a
    connection between the HTTP server and run worker threads, while
    ``BEGIN IMMEDIATE`` provides process-wide compare-and-set behavior.
    """

    def __init__(self, path: str | Path, *, now: Callable[[], float] = time.time) -> None:
        self.path = Path(path).expanduser().resolve()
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

    # ------------------------------------------------------------------ inhibit

    def inhibit_status(self) -> dict[str, Any]:
        try:
            with self._connect() as connection:
                _verify_control_store_schema(connection)
                _audit, inhibit = _verify_audit_and_inhibit(connection)
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot read software inhibit: {exc}") from exc
        return {"latched": False} if inhibit is None else inhibit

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
                connection.execute(
                    "INSERT INTO control_state(key, value_json, updated_at_s) VALUES (?, ?, ?)",
                    ("software_inhibit", _canonical_json(value), occurred_at_s),
                )
                connection.commit()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot latch software inhibit: {exc}") from exc
        self.append_audit(
            principal=principal,
            action="hardware.software_inhibit.latched",
            target="controller",
            payload=value,
            occurred_at_s=occurred_at_s,
        )
        return value

    # -------------------------------------------------------------- preparation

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
                connection.execute(
                    """
                    INSERT OR IGNORE INTO prepared_plans(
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
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot persist prepared plan: {exc}") from exc
        if row is None or row["payload_json"] != encoded_payload:
            raise ControlStoreConflict("prepared plan hash collides with different content")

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

    def complete_idempotency(
        self, *, principal: str, request_key: str, request_sha256: str,
        response: dict[str, Any],
    ) -> None:
        encoded = _canonical_json(response)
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
                connection.execute(
                    """UPDATE idempotency SET status = 'completed', response_json = ?,
                           updated_at_s = ? WHERE principal = ? AND request_key = ?""",
                    (encoded, occurred_at_s, principal, request_key),
                )
                connection.commit()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot complete idempotency key: {exc}") from exc

    # ------------------------------------------------------------------- audit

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
                connection.commit()
                return entry_sha256
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot append audit entry: {exc}") from exc

    def verify_audit(self) -> dict[str, Any]:
        try:
            with self._connect() as connection:
                connection.execute("BEGIN")
                _verify_control_store_schema(connection)
                _verify_application_rows(connection)
                audit, _inhibit = _verify_audit_and_inhibit(connection)
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot verify audit log: {exc}") from exc
        return audit

    # ------------------------------------------------------------- run journal

    def record_run_intent(
        self, *, run_id: str, config: dict[str, Any], snapshot: dict[str, Any],
    ) -> None:
        occurred_at_s = float(self._now())
        encoded_config = _canonical_json(config)
        encoded_snapshot = _canonical_json(snapshot)
        _verify_run_values(
            run_id=run_id,
            config_json=encoded_config,
            snapshot_json=encoded_snapshot,
            status="active",
            updated_at_s=occurred_at_s,
        )
        try:
            with self._connect() as connection:
                connection.execute(
                    """INSERT INTO runs(
                           run_id, config_json, snapshot_json, status, updated_at_s
                       ) VALUES (?, ?, ?, 'active', ?)""",
                    (
                        run_id, encoded_config, encoded_snapshot,
                        occurred_at_s,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise ControlStoreConflict(f"duplicate durable run id {run_id!r}") from exc
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot record run intent: {exc}") from exc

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
                sequence = connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 AS next FROM run_events WHERE run_id = ?",
                    (run_id,),
                ).fetchone()["next"]
                connection.execute(
                    """INSERT INTO run_events(
                           run_id, sequence, event_type, payload_json, occurred_at_s
                       ) VALUES (?, ?, ?, ?, ?)""",
                    (run_id, sequence, event_type, encoded_payload, occurred_at_s),
                )
                connection.commit()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot record run event: {exc}") from exc

    def record_run_snapshot(
        self, *, run_id: str, snapshot: dict[str, Any], status: str,
    ) -> None:
        if type(status) is not str or status not in _RUN_STATUSES:
            raise ControlStoreError(f"unsupported run status {status!r}")
        occurred_at_s = float(self._now())
        encoded_snapshot = _canonical_json(snapshot)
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
                cursor = connection.execute(
                    """UPDATE runs SET snapshot_json = ?, status = ?, updated_at_s = ?
                       WHERE run_id = ?""",
                    (encoded_snapshot, status, occurred_at_s, run_id),
                )
                if cursor.rowcount != 1:
                    raise ControlStoreConflict(f"snapshot references unknown run {run_id!r}")
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot update run snapshot: {exc}") from exc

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
                    "SELECT run_id, snapshot_json FROM runs WHERE status = 'active'"
                ).fetchall()
                decoded: list[tuple[sqlite3.Row, dict[str, Any]]] = []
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

                if unsafe_run_ids and not controller_owned:
                    raise ControlStoreConflict(
                        "active physical runs require exclusive "
                        "HardwareControlPlane ownership before recovery"
                    )

                if unsafe_run_ids:
                    inhibit = connection.execute(
                        "SELECT value_json FROM control_state WHERE key = 'software_inhibit'"
                    ).fetchone()
                    if inhibit is None:
                        recovery_latch = {
                            "latched": True,
                            "latched_at_s": occurred_at_s,
                            "latched_by": "system:restart-recovery",
                            "reason": (
                                "controller restarted with active physical runs; "
                                "outcomes are indeterminate"
                            ),
                            "reports": [
                                {"run_id": run_id, "recovered_after_restart": True}
                                for run_id in unsafe_run_ids
                            ],
                            "reset": "out_of_band_only_after_verified_safe_state",
                            "is_physical_interlock": False,
                        }
                        connection.execute(
                            "INSERT INTO control_state(key, value_json, updated_at_s) "
                            "VALUES (?, ?, ?)",
                            (
                                "software_inhibit",
                                _canonical_json(recovery_latch),
                                occurred_at_s,
                            ),
                        )

                for row, snapshot in decoded:
                    snapshot.update(
                        done=True,
                        error=(
                            "controller restarted while the run was active; outcome is "
                            "indeterminate and the run was not resumed"
                        ),
                        recovered_after_restart=True,
                    )
                    connection.execute(
                        """UPDATE runs SET snapshot_json = ?, status = 'error', updated_at_s = ?
                           WHERE run_id = ?""",
                        (_canonical_json(snapshot), occurred_at_s, row["run_id"]),
                    )
                    recovered.append(snapshot)
                connection.commit()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot recover incomplete runs: {exc}") from exc
        if recovery_latch is not None:
            self.append_audit(
                principal="system:restart-recovery",
                action="hardware.software_inhibit.latched",
                target="controller",
                payload=recovery_latch,
                occurred_at_s=occurred_at_s,
            )
        return recovered

    def load_run_rows(self) -> list[dict[str, Any]]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT * FROM runs ORDER BY updated_at_s"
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

    def run_events(self, run_id: str) -> list[dict[str, Any]]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """SELECT run_id, sequence, event_type, payload_json, occurred_at_s
                       FROM run_events WHERE run_id = ? ORDER BY sequence""",
                    (run_id,),
                ).fetchall()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot load run events: {exc}") from exc
        _verify_event_rows(rows, known_runs={run_id})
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


__all__ = [
    "ControlStoreConflict",
    "ControlStoreError",
    "IdempotencyReservation",
    "SCHEMA_VERSION",
    "SqliteControlStore",
]
