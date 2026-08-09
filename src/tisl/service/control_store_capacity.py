"""Read-only capacity accounting for the SQLite control store."""

from __future__ import annotations

import sqlite3
from typing import Any

from .control_store_backend import ControlStoreBackend, observed as _observed
from .control_store_validation import SCHEMA_VERSION, ControlStoreError


class ControlStoreCapacityOperations(ControlStoreBackend):
    """Cross-table capacity reporting using a facade-owned connection."""

    @_observed("capacity.read")
    def capacity_status(self) -> dict[str, Any]:
        try:
            with self._connection() as connection:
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


__all__ = ["ControlStoreCapacityOperations"]
