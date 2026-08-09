"""Software-inhibit, plan, idempotency, and audit CRUD operations."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .control_store_backend import (
    ControlStoreBackend,
    IdempotencyReservation,
    observed as _observed,
)
from .control_store_validation import (
    APPLICATION_ROWS_MALFORMED_ERROR,
    GENESIS_SHA256,
    INHIBIT_MALFORMED_ERROR,
    ControlStoreConflict,
    ControlStoreError,
    _canonical_json,
    _decode_completed_idempotency_response,
    _decode_json_text,
    _is_sha256,
    _sha256,
    _verify_application_rows,
    _verify_audit_and_inhibit,
    _verify_control_store_schema,
    _verify_prepared_plan_row,
    _verify_prepared_plan_values,
    _verify_terminal_hardware_bindings_on_connection,
)


class ControlRecordOperations(ControlStoreBackend):
    """Cohesive controller-record operations using facade-owned transactions."""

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

    @_observed("inhibit.read")
    def inhibit_status(self) -> dict[str, Any]:
        try:
            with self._connection() as connection:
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
            with self._connection() as connection:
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
            with self._connection() as connection:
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
            with self._connection() as connection:
                row = connection.execute(
                    "SELECT * FROM prepared_plans WHERE plan_sha256 = ?",
                    (plan_sha256,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot load prepared plan: {exc}") from exc
        return None if row is None else _verify_prepared_plan_row(row)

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
            with self._connection() as connection:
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
            with self._connection() as connection:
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
            with self._connection() as connection:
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
            with self._connection() as connection:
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
            with self._connection() as connection:
                connection.execute("BEGIN")
                _verify_control_store_schema(connection)
                _verify_application_rows(connection)
                audit, _inhibit = _verify_audit_and_inhibit(connection)
                _verify_terminal_hardware_bindings_on_connection(connection)
        except sqlite3.Error as exc:
            raise ControlStoreError(f"cannot verify audit log: {exc}") from exc
        return audit


__all__ = ["ControlRecordOperations"]
