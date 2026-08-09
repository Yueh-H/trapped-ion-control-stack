"""Crash-recovery transaction for durable control-store run state.

The store facade owns connection creation, capacity policy, and audit appends.
This module owns only the cohesive restart-recovery algorithm so its atomic
transaction remains reviewable without enlarging the public store API.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .control_store_backend import ControlStoreBackend
from .control_store_validation import (
    ControlStoreConflict,
    ControlStoreError,
    _canonical_json,
    _decode_application_object,
    _verify_application_rows,
    _verify_run_values,
)


def recover_incomplete_runs(
    store: ControlStoreBackend,
    *,
    controller_owned: bool,
) -> list[dict[str, Any]]:
    """Recover active/unclean rows under one BEGIN IMMEDIATE transaction."""
    occurred_at_s = float(store._now())
    recovered: list[dict[str, Any]] = []
    recovery_latch: dict[str, Any] | None = None
    try:
        with store._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _verify_application_rows(connection)
            rows = connection.execute(
                "SELECT run_id, config_json, snapshot_json FROM runs WHERE status = 'active'"
            ).fetchall()
            terminal_rows = connection.execute(
                "SELECT run_id, config_json, snapshot_json, status "
                "FROM runs WHERE status != 'active'"
            ).fetchall()
            decoded: list[tuple[sqlite3.Row, dict[str, Any]]] = []
            unclean_terminal: list[tuple[sqlite3.Row, dict[str, Any]]] = []
            unsafe_run_ids: list[str] = []
            for row in rows:
                snapshot, _canonical = _decode_application_object(row["snapshot_json"])
                decoded.append((row, snapshot))
                # Application-row verification above rejects missing or
                # malformed provenance.  The remaining non-synthetic rows
                # are therefore valid physical intents whose outcome is
                # indeterminate after a controller restart.
                if snapshot.get("synthetic") is not True:
                    unsafe_run_ids.append(str(row["run_id"]))
            for row in terminal_rows:
                snapshot, _canonical = _decode_application_object(row["snapshot_json"])
                if (
                    snapshot.get("synthetic") is False
                    and snapshot.get("terminal_audit_complete") is True
                    and snapshot.get("hardware_cleanup_complete") is not True
                ):
                    unclean_terminal.append((row, snapshot))
            unclean_run_ids = [str(row["run_id"]) for row, _snapshot in unclean_terminal]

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
                        ]
                        + [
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
                    store._assert_control_record_size(
                        encoded_latch,
                        resource="restart recovery inhibit",
                    )
            encoded_recoveries: list[tuple[sqlite3.Row, dict[str, Any], str, int, str]] = []
            total_additional_bytes = 0
            if encoded_latch is not None:
                # The same payload is stored in control_state and the audit
                # row; reserve the whole multi-write transaction up front.
                total_additional_bytes += len(encoded_latch.encode("utf-8")) * 2 + 512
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
                if snapshot_bytes > store._capacity.max_snapshot_bytes:
                    raise ControlStoreError("recovered run snapshot exceeds the record-size limit")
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
                if next_sequence > store._capacity.max_events_per_run:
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
                if event_bytes > store._capacity.max_event_bytes:
                    raise ControlStoreError("crash recovery event exceeds the record-size limit")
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
            encoded_cleanup_recoveries: list[tuple[sqlite3.Row, dict[str, Any], str, int, str]] = []
            for row, snapshot in unclean_terminal:
                if (
                    snapshot.get("cleanup_warning") == cleanup_recovery_warning
                    and snapshot.get("settlement_stage") == "cleanup_recovery_required"
                ):
                    continue
                snapshot.update(
                    cleanup_warning=cleanup_recovery_warning,
                    hardware_cleanup_complete=False,
                    settlement_stage="cleanup_recovery_required",
                )
                encoded_snapshot = _canonical_json(snapshot)
                snapshot_bytes = len(encoded_snapshot.encode("utf-8"))
                if snapshot_bytes > store._capacity.max_snapshot_bytes:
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
                if next_sequence > store._capacity.max_events_per_run:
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
                if event_bytes > store._capacity.max_event_bytes:
                    raise ControlStoreError("cleanup recovery event exceeds the record-size limit")
                total_additional_bytes += snapshot_bytes + event_bytes
                encoded_cleanup_recoveries.append(
                    (
                        row,
                        snapshot,
                        encoded_snapshot,
                        next_sequence,
                        encoded_cleanup_event,
                    )
                )

            if total_additional_bytes:
                store._assert_storage_capacity(
                    additional_bytes=total_additional_bytes,
                )
            if encoded_latch is not None:
                connection.execute(
                    "INSERT INTO control_state(key, value_json, updated_at_s) VALUES (?, ?, ?)",
                    ("software_inhibit", encoded_latch, occurred_at_s),
                )
                store._append_audit_on_connection(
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
