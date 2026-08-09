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

import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from ..observability import ObservabilityHub
from .control_store_backend import IdempotencyReservation, SqliteCapacityLimits
from .control_store_capacity import ControlStoreCapacityOperations
from .control_store_records import ControlRecordOperations
from .control_store_run_journal import RunJournalOperations
from .control_store_validation import (
    APPLICATION_ROWS_MALFORMED_ERROR as APPLICATION_ROWS_MALFORMED_ERROR,
    CONTROL_STORE_SCHEMA_DDL,
    CONTROL_STORE_TABLES as CONTROL_STORE_TABLES,
    GENESIS_SHA256 as GENESIS_SHA256,
    INHIBIT_AUDIT_MISMATCH_ERROR as INHIBIT_AUDIT_MISMATCH_ERROR,
    INHIBIT_MALFORMED_ERROR as INHIBIT_MALFORMED_ERROR,
    SCHEMA_MISMATCH_ERROR as SCHEMA_MISMATCH_ERROR,
    SCHEMA_VERSION,
    ControlStoreConflict,
    ControlStoreError,
    _canonical_json as _canonical_json,
    _decode_inhibit_row as _decode_inhibit_row,
    _sha256 as _sha256,
    _validate_run_config as _validate_run_config,
    _verify_application_rows,
    _verify_audit_and_inhibit as _verify_audit_and_inhibit,
    _verify_control_store_schema,
)


_SQLITE_WRITE_OVERHEAD_BYTES = 64 * 1_024
_SQLITE_WRITE_EXPANSION_FACTOR = 3


class SqliteControlStore(
    ControlRecordOperations, RunJournalOperations, ControlStoreCapacityOperations,
):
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
            wal_path = Path(f"{self.path}-wal")
            # When no live WAL content exists, immutable read-only inspection
            # avoids creating empty -wal/-shm sidecars while validating a
            # store that may ultimately be rejected. A non-empty WAL must stay
            # visible, so that case uses ordinary read-only mode.
            query = (
                "mode=ro"
                if wal_path.exists() and wal_path.stat().st_size > 0
                else "mode=ro&immutable=1"
            )
            uri = f"{self.path.as_uri()}?{query}"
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

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        """Own one per-operation connection through transaction and close.

        ``sqlite3.Connection`` commits or rolls back in ``__exit__`` but does
        not close itself.  Keep the raw ``_connect`` factory as the fault-
        injection seam while making production operations close synchronously.
        """

        with closing(self._connect()) as connection, connection:
            yield connection

    def _initialize_new(self) -> None:
        try:
            with self._connection() as connection:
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



    # -------------------------------------------------------------- preparation



    # --------------------------------------------------------------- idempotency




    # ------------------------------------------------------------------- audit



    # ------------------------------------------------------------- run journal














__all__ = [
    "ControlStoreConflict",
    "ControlStoreError",
    "IdempotencyReservation",
    "SCHEMA_VERSION",
    "SqliteCapacityLimits",
    "SqliteControlStore",
]
