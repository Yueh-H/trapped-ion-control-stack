"""Durable run journal, finalization, recovery, and read operations."""

from __future__ import annotations

import sqlite3
from typing import Any

from .control_store_backend import ControlStoreBackend, observed as _observed
from .control_store_recovery import recover_incomplete_runs as _recover_control_store_runs
from .control_store_validation import (
    APPLICATION_ROWS_MALFORMED_ERROR,
    _RUN_STATUSES,
    ControlStoreConflict,
    ControlStoreError,
    _canonical_json,
    _decode_application_object,
    _is_finite_float,
    _sha256,
    _terminal_evidence_sha256,
    _verify_application_rows,
    _verify_audit_and_inhibit,
    _verify_control_store_schema,
    _verify_event_rows,
    _verify_run_row,
    _verify_run_values,
    _verify_terminal_hardware_bindings_on_connection,
)


class RunJournalOperations(ControlStoreBackend):
    """Run-journal operations using the facade's connection ownership hook."""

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
            with self._connection() as connection:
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
            with self._connection() as connection:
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
            with self._connection() as connection:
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
            with self._connection() as connection:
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
            with self._connection() as connection:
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
        """Recover active/unclean rows with explicit controller ownership."""

        return _recover_control_store_runs(
            self, controller_owned=controller_owned,
        )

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
            with self._connection() as connection:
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
            with self._connection() as connection:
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
            with self._connection() as connection:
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


__all__ = ["RunJournalOperations"]
