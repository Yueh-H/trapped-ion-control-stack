"""Approval-gated physical-circuit state for the Fullstack workspace.

This controller deliberately owns no network transport and cannot grant an
approval.  It only projects the server's status/plan documents and emits one
START request after the operator has matched the complete immutable plan hash.
"""

from __future__ import annotations

import copy
import re
import uuid
from typing import Any

from ..contracts import sha256_of


_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class FullstackHardwareMixin:
    """Own the fail-closed PREPARE/review/approval/START presentation state."""

    def _init_hardware_state(self) -> None:
        self._hardware_status: dict[str, Any] | None = None
        self._hardware_status_rejection = "hardware status has not been checked"
        self._hardware_status_in_flight = False
        self._hardware_prepare_in_flight = False
        self._hardware_start_in_flight = False
        self._hardware_prepare_generation = 0
        self._pending_hardware_prepare_id: int | None = None
        self._pending_hardware_fingerprint: str | None = None
        self._prepared_hardware_plan: dict[str, Any] | None = None
        self._prepared_hardware_fingerprint: str | None = None

    def selected_backend_lane(self) -> dict[str, Any] | None:
        backend_id = self.selected_backend()
        return next(
            (
                copy.deepcopy(lane)
                for lane in self.backend_lanes
                if str(lane.get("backend_id")) == backend_id
            ),
            None,
        )

    def backend_uses_hardware_control(self) -> bool:
        lane = self.selected_backend_lane()
        if lane is None:
            return False
        submission = str(lane.get("submission_path") or "")
        return submission.endswith("/hardware/runs/prepare") and (
            not bool(lane.get("synthetic"))
            or bool(lane.get("requires_human_approval"))
        )

    def circuit_shots_value(self) -> int:
        return int(self.circuit_shots.value())

    def _circuit_shots_changed(self, _value: int) -> None:
        if self._applying_parameter_workspace:
            return
        self.invalidate_hardware_plan("Circuit shots changed; PREPARE a new exact plan.")
        self._publish_active_parameters()
        self.hardware_state_changed.emit()

    def _hardware_backend_changed(self) -> None:
        physical = self.backend_uses_hardware_control()
        self.hardware_execution_panel.setVisible(physical)
        self.invalidate_hardware_plan(
            "Execution backend changed; PREPARE a new exact plan.",
            clear_status=not physical,
        )
        if physical:
            self._request_hardware_status()
        self.hardware_state_changed.emit()

    def _request_hardware_status(self) -> None:
        if not self.backend_uses_hardware_control():
            return
        self._hardware_status_in_flight = True
        self.hardware_status_summary.setText(
            "Checking authenticated hardware-control status…"
        )
        self.hardware_status_refresh.setEnabled(False)
        self._update_hardware_start_button()
        self.hardware_status_requested.emit()
        self.hardware_state_changed.emit()

    @staticmethod
    def _status_rejection(status: dict[str, Any]) -> str:
        inhibit = status.get("software_inhibit")
        if not isinstance(inhibit, dict):
            return "status omitted the durable software-inhibit document"
        if inhibit.get("latched") is True:
            return "the durable software inhibit is latched"
        if status.get("degraded") is True:
            return "the hardware control plane reports degraded state"
        audit = status.get("audit")
        if not isinstance(audit, dict) or audit.get("verified") is not True:
            return "the control audit is not verified"
        active = status.get("active_hardware_runs")
        if not isinstance(active, list):
            return "status omitted the active hardware run list"
        if active:
            return "another hardware run is active"
        return ""

    def show_hardware_status(self, status: dict[str, Any]) -> None:
        self._hardware_status_in_flight = False
        self.hardware_status_refresh.setEnabled(True)
        if not isinstance(status, dict):
            self.show_hardware_status_error("backend returned a non-object status")
            return
        rejection = self._status_rejection(status)
        self._hardware_status = copy.deepcopy(status)
        self._hardware_status_rejection = rejection
        if rejection:
            self.hardware_status_summary.setText(f"NO-GO · {rejection}")
        else:
            self.hardware_status_summary.setText(
                "PREPARE available · audit verified · no software inhibit · "
                "no active hardware run. Status alone does not authorize output."
            )
        self._update_hardware_start_button()
        self.hardware_state_changed.emit()

    def show_hardware_status_error(self, message: str) -> None:
        self._hardware_status_in_flight = False
        self._hardware_status = None
        self._hardware_status_rejection = str(message)
        self.hardware_status_refresh.setEnabled(True)
        self.hardware_status_summary.setText(
            f"Hardware control unavailable · {message}"
        )
        self._update_hardware_start_button()
        self.hardware_state_changed.emit()

    def hardware_can_prepare(self) -> bool:
        return bool(
            self.backend_uses_hardware_control()
            and self._hardware_status is not None
            and not self._hardware_status_rejection
            and not self._hardware_status_in_flight
            and not self._hardware_prepare_in_flight
            and not self._hardware_start_in_flight
        )

    def invalidate_hardware_plan(
        self,
        message: str,
        *,
        clear_status: bool = False,
    ) -> None:
        self._hardware_prepare_generation += 1
        self._pending_hardware_prepare_id = None
        self._pending_hardware_fingerprint = None
        self._hardware_prepare_in_flight = False
        self._prepared_hardware_plan = None
        self._prepared_hardware_fingerprint = None
        if hasattr(self, "hardware_plan_sha"):
            self.hardware_plan_sha.setText("—")
            self.hardware_plan_state.setText(message)
            self.hardware_plan_view.setPlainText(message)
            self.hardware_plan_reviewed.setChecked(False)
            self.hardware_plan_confirmation.clear()
            self.hardware_approval_id.clear()
            self.hardware_idempotency_key.clear()
        if clear_status:
            self._hardware_status = None
            self._hardware_status_rejection = "hardware status has not been checked"
            self._hardware_status_in_flight = False
        if hasattr(self, "hardware_start_button"):
            self._update_hardware_start_button()

    def begin_hardware_prepare(self, request_fingerprint: str) -> int:
        if not self.hardware_can_prepare():
            raise ValueError(
                self._hardware_status_rejection
                or "hardware status is not ready for PREPARE"
            )
        self.invalidate_hardware_plan("Preparing the exact hardware plan…")
        self._hardware_prepare_in_flight = True
        self._hardware_prepare_generation += 1
        request_id = self._hardware_prepare_generation
        self._pending_hardware_prepare_id = request_id
        self._pending_hardware_fingerprint = request_fingerprint
        self.hardware_plan_state.setText(
            "PREPARING · no physical output is authorized by this step"
        )
        self.hardware_state_changed.emit()
        return request_id

    def show_hardware_plan(
        self,
        plan: dict[str, Any],
        *,
        request_fingerprint: str,
        request_id: int,
    ) -> bool:
        if (
            request_id != self._pending_hardware_prepare_id
            or request_fingerprint != self._pending_hardware_fingerprint
        ):
            return False
        self._hardware_prepare_in_flight = False
        self._pending_hardware_prepare_id = None
        self._pending_hardware_fingerprint = None
        try:
            self._validate_hardware_plan(plan)
        except ValueError as exc:
            self.hardware_plan_rejected(str(exc))
            return False
        self._prepared_hardware_plan = copy.deepcopy(plan)
        self._prepared_hardware_fingerprint = request_fingerprint
        plan_sha = str(plan["plan_sha256"])
        self.hardware_plan_sha.setText(plan_sha)
        self.hardware_plan_state.setText(
            "PREPARED · review every server-owned document before requesting approval"
        )
        self.hardware_plan_view.set_payload(plan)
        self.hardware_plan_reviewed.setChecked(False)
        self.hardware_plan_confirmation.clear()
        self.hardware_approval_id.clear()
        self.hardware_idempotency_key.setText(f"circuit-hw-{uuid.uuid4().hex}")
        self._update_hardware_start_button()
        self.hardware_state_changed.emit()
        return True

    def _validate_hardware_plan(self, plan: object) -> None:
        if not isinstance(plan, dict):
            raise ValueError("backend returned a non-object hardware plan")
        plan_sha = plan.get("plan_sha256")
        if type(plan_sha) is not str or not _SHA256.fullmatch(plan_sha):
            raise ValueError("hardware plan omitted a valid lowercase SHA-256")
        plan_body = {
            key: copy.deepcopy(value)
            for key, value in plan.items()
            if key != "plan_sha256"
        }
        if sha256_of(plan_body) != plan_sha:
            raise ValueError("hardware plan SHA-256 does not match its complete content")
        if plan.get("schema") != "tisl.hardware-plan/v1":
            raise ValueError("hardware plan uses an unsupported schema")
        config = plan.get("config")
        if not isinstance(config, dict):
            raise ValueError("hardware plan omitted its canonical config")
        if config.get("adapter") != self.selected_backend():
            raise ValueError("hardware plan belongs to another execution backend")
        if config.get("shots") != self.circuit_shots_value():
            raise ValueError("hardware plan shots do not match the Circuit editor")
        if config.get("axes") not in ([], ()) or config.get("analysis") != "snapshot":
            raise ValueError("hardware circuit plan is not a zero-axis snapshot")
        extras = config.get("extras")
        if not isinstance(extras, dict) or extras.get("qasm") != self.qasm.toPlainText():
            raise ValueError("hardware plan QASM does not match the Circuit editor")
        readiness = plan.get("readiness")
        if not isinstance(readiness, dict) or readiness.get("ready") is not True:
            raise ValueError("hardware plan readiness is absent or not affirmative")
        documents = plan.get("safety_documents")
        if not isinstance(documents, dict) or not all(
            isinstance(documents.get(name), dict)
            for name in ("limits", "calibration", "command_manifest")
        ):
            raise ValueError("hardware plan omitted required safety documents")
        capability = plan.get("adapter_capability")
        if not isinstance(capability, dict) or (
            capability.get("synthetic") is not False
            or capability.get("requires_human_approval") is not True
        ):
            raise ValueError("hardware plan is not approval-gated physical execution")

    def hardware_plan_rejected(self, message: str) -> None:
        self._hardware_prepare_in_flight = False
        self._pending_hardware_prepare_id = None
        self._pending_hardware_fingerprint = None
        self._prepared_hardware_plan = None
        self._prepared_hardware_fingerprint = None
        self.hardware_plan_sha.setText("—")
        self.hardware_plan_state.setText(f"PREPARE rejected · {message}")
        self.hardware_plan_view.setPlainText(f"PREPARE rejected: {message}")
        self._update_hardware_start_button()
        self.hardware_state_changed.emit()

    def _hardware_start_fields_changed(self, *_args: object) -> None:
        self._update_hardware_start_button()

    def _update_hardware_start_button(self) -> None:
        if not hasattr(self, "hardware_start_button"):
            return
        plan = self._prepared_hardware_plan
        plan_sha = str(plan.get("plan_sha256")) if isinstance(plan, dict) else ""
        approval = self.hardware_approval_id.text()
        valid_approval = bool(
            approval
            and approval == approval.strip()
            and not any(ord(character) < 32 or ord(character) == 127 for character in approval)
        )
        self.hardware_start_button.setEnabled(bool(
            self.hardware_can_prepare()
            and plan is not None
            and self.hardware_plan_reviewed.isChecked()
            and self.hardware_plan_confirmation.text() == plan_sha
            and valid_approval
            and self.hardware_idempotency_key.text()
        ))

    def _request_hardware_start(self) -> None:
        if not self.hardware_start_button.isEnabled():
            return
        plan = self._prepared_hardware_plan
        if not isinstance(plan, dict):
            return
        self.hardware_start_requested.emit({
            "plan_sha256": str(plan["plan_sha256"]),
            "approval_id": self.hardware_approval_id.text(),
            "idempotency_key": self.hardware_idempotency_key.text(),
            "request_fingerprint": str(self._prepared_hardware_fingerprint or ""),
        })

    def hardware_starting(self) -> None:
        self._hardware_start_in_flight = True
        self.hardware_plan_state.setText(
            "STARTING · server is rechecking readiness, lease, audit, and approval"
        )
        self._update_hardware_start_button()
        self.hardware_state_changed.emit()

    def hardware_start_rejected(self, message: str) -> None:
        self._hardware_start_in_flight = False
        self.hardware_plan_state.setText(
            f"START rejected or transport outcome uncertain · {message} · "
            "verify durable run status before retrying the same idempotency key"
        )
        self._update_hardware_start_button()
        self.hardware_state_changed.emit()

    def hardware_run_started(self, response: dict[str, Any]) -> None:
        self._hardware_start_in_flight = False
        replay = bool(response.get("idempotent_replay"))
        self.hardware_plan_state.setText(
            "START accepted" + (" · idempotent replay" if replay else "")
        )
        # An accepted approval is single-use.  Do not retain it in an editable
        # widget after the server has returned a bound run identity.
        self.hardware_approval_id.clear()
        self.hardware_plan_reviewed.setChecked(False)
        self.hardware_plan_confirmation.clear()
        self._update_hardware_start_button()
        self.hardware_state_changed.emit()


__all__ = ["FullstackHardwareMixin"]
