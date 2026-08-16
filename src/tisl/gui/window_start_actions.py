"""Header START ownership: workspace dispatch and the circuit submission chain.

`ControlStudio` is the composition root and API orchestrator; the rule that keeps
`scan_tab.py` and `fullstack_tab.py` thin applies to it too. Everything the header
START button owns — which workspace it acts on, whether it may act, and the bounded
lane/compile/submit chain behind SUBMIT CIRCUIT — lives here instead.
"""

from __future__ import annotations

from typing import Any

from PyQt6.QtWidgets import QMessageBox

from ..contracts.circuit import CircuitError, parse_qasm
from ..scan_store import PARITY_PHASE_SCAN_ID
from .defaults import (
    AUTOCAL_WORKSPACE,
    AUTOMATION_WORKSPACE,
    FULLSTACK_WORKSPACE,
    PARAMETERS_WORKSPACE,
    SCAN_WORKSPACE,
    WORKSPACE_START_ACTIONS,
    WorkspaceStartAction,
)

CIRCUIT_COMPILE_ATTEMPTS = 3
CIRCUIT_LANE_FIXES = 2


class WindowStartActionMixin:
    """Own the header action while the window keeps composition and API wiring."""

    def _active_workspace(self) -> str:
        current = self.tabs.currentWidget()
        if current is self.scan:
            return SCAN_WORKSPACE
        if current is self.automation:
            return AUTOMATION_WORKSPACE
        if current is self.autocal:
            return AUTOCAL_WORKSPACE
        if current is self.fullstack:
            return FULLSTACK_WORKSPACE
        return PARAMETERS_WORKSPACE

    def _start_action_allowed(self, spec: WorkspaceStartAction) -> bool:
        """Gate START on the shared workspace contract, not on the visible tab."""
        ready = (
            self.api_status.text() == "Connected"
            and self._parameter_workspace is not None
            and not self._workspace_actions_locked
            and not self._workspace_save_in_flight
            and not self._workspace_pending_values
            and not self._workspace_pending_selection
            and all(self._workspace_inputs_valid.values())
            and not self._stop_run_latched
        )
        if spec.requires_automation_idle and self._automation_executing:
            return False
        if spec.requires_run_idle and (self._scan_active or self._circuit_submit_pending):
            return False
        if spec.action == "circuit" and not self.fullstack.circuit_compile_is_current():
            return False
        if (
            spec.action == "circuit"
            and self.fullstack.backend_uses_hardware_control()
            and not self.fullstack.hardware_can_prepare()
        ):
            return False
        if spec.requires_scan_run_gate:
            return ready and self._scan_can_start
        return ready

    def _apply_start_action(self) -> None:
        spec = WORKSPACE_START_ACTIONS[self._active_workspace()]
        hardware = (
            spec.action == "circuit"
            and self.fullstack.backend_uses_hardware_control()
        )
        self.start_button.setText("PREPARE HARDWARE" if hardware else spec.label)
        self.start_button.setAccessibleName(
            "Prepare the exact physical circuit plan without starting output"
            if hardware else spec.accessible_name
        )
        self.start_button.setToolTip(
            "Capture and review an immutable physical execution plan. START remains "
            "separate and requires an externally issued one-time approval."
            if hardware else spec.tooltip
        )
        self.start_button.setEnabled(
            bool(spec.action) and self._start_action_allowed(spec)
        )
        # The Circuit page exposes the same action beside its editor so
        # "Compile preview" cannot be mistaken for execution.  Both entry
        # points share this single readiness gate and submission handler.
        circuit_spec = WORKSPACE_START_ACTIONS[FULLSTACK_WORKSPACE]
        self.fullstack.circuit_run_button.setEnabled(
            self._start_action_allowed(circuit_spec)
        )
        self.fullstack.circuit_run_button.setText(
            "Prepare exact hardware plan"
            if self.fullstack.backend_uses_hardware_control()
            else "Run circuit → show results"
        )
        self.fullstack.circuit_run_button.setToolTip(
            "PREPARE performs no physical output. Review the returned plan and use "
            "the separately gated START control only after external approval."
            if self.fullstack.backend_uses_hardware_control()
            else "Submit one software-simulated circuit run and automatically expand Results."
        )

    def _start_current_workspace(self) -> None:
        spec = WORKSPACE_START_ACTIONS[self._active_workspace()]
        handlers = {
            "scan": self._start_current_scan,
            "automation": self._start_automation_workspace,
            "autocal": self._start_autocal_workspace,
            "circuit": self._start_circuit_submission,
        }
        handler = handlers.get(spec.action)
        if handler is None:
            self.statusBar().showMessage(
                "This workspace has no startable action.", 8000,
            )
            return
        handler()

    def _start_current_scan(self) -> None:
        if not self.scan.run_button.isEnabled():
            self.statusBar().showMessage(
                "START SCAN rejected: the current Scan is locked or requires compilation.",
                8000,
            )
            return
        self.control_status.setText("SUBMITTING")
        self.scan.request_run()

    def _open_parity_phase_scan(self) -> None:
        """Load the registered parity workflow; running remains an explicit action."""

        if not self.scan.select_experiment_profile(PARITY_PHASE_SCAN_ID):
            message = "The registered 2Q parity phase Scan profile is unavailable."
            self.statusBar().showMessage(message, 12000)
            QMessageBox.warning(self, "Parity phase scan unavailable", message)
            return
        self.tabs.setCurrentWidget(self.scan)
        self.scan.sections.setCurrentWidget(self.scan.input_parameters_page)
        self.statusBar().showMessage(
            "Loaded 2Q parity phase scan: 33 displayed points over one closed turn; "
            "compile the sequence, then run explicitly.",
            12000,
        )

    def _start_circuit_submission(self) -> None:
        """Prepare the Scan program lane, then submit through the single run path."""
        if self._circuit_submit_pending:
            self.statusBar().showMessage(
                "SUBMIT CIRCUIT: the previous submission is still being prepared.", 8000,
            )
            return
        hardware = self.fullstack.backend_uses_hardware_control()
        if hardware and not self.fullstack.hardware_can_prepare():
            self.fullstack._request_hardware_status()
            self.statusBar().showMessage(
                "PREPARE HARDWARE rejected: authenticated status must be healthy, "
                "uninhibited, audit-verified, and idle.",
                12000,
            )
            return
        self._circuit_submission_mode = "hardware" if hardware else "synthetic"
        readout_qubits = self.fullstack.circuit_readout_qubits()
        if not readout_qubits:
            try:
                readout_qubits = list(
                    parse_qasm(self.fullstack.qasm.toPlainText()).lower().measured_qubits
                )
            except CircuitError as exc:
                self.statusBar().showMessage(
                    f"SUBMIT CIRCUIT rejected: the current QASM is invalid — {exc}",
                    12000,
                )
                self._circuit_submission_mode = None
                return
        if not readout_qubits:
            self.statusBar().showMessage(
                "SUBMIT CIRCUIT rejected: the current QASM must include at least one "
                "measure instruction.",
                12000,
            )
            self._circuit_submission_mode = None
            return
        if not self._select_circuit_backend():
            self.statusBar().showMessage(
                "SUBMIT CIRCUIT rejected: the selected execution backend cannot use "
                "the required circuit submission path.",
                12000,
            )
            self._circuit_submission_mode = None
            return
        try:
            self.scan.prepare_circuit_one_shot(readout_qubits)
        except ValueError as exc:
            self.statusBar().showMessage(
                f"SUBMIT CIRCUIT rejected: {exc}", 12000,
            )
            self._circuit_submission_mode = None
            return
        self._circuit_submit_pending = True
        self._circuit_compile_attempts = 0
        self._circuit_lane_fixes = 0
        self._apply_start_action()
        self.statusBar().showMessage(
            "SUBMIT CIRCUIT: preparing the Scan program lane…", 8000,
        )
        self._advance_circuit_submission()

    def _select_circuit_backend(self) -> bool:
        """Honour the operator's Fullstack backend choice; fall back to any usable one."""
        chosen = self.fullstack.selected_backend()
        if getattr(self, "_circuit_submission_mode", None) == "hardware":
            return bool(chosen) and self.scan.select_hardware_program_lane(chosen)
        if chosen and self.scan.select_lane(chosen):
            return True
        return self.scan.select_program_lane()

    def _advance_circuit_submission(self) -> None:
        """Drive lane change -> sequence compile -> submit as each step settles."""
        if not self._circuit_submit_pending or self._circuit_advancing:
            return
        # Each step emits control_state_changed synchronously, which lands back here;
        # without this guard one transition would spend the whole retry budget.
        self._circuit_advancing = True
        try:
            self._advance_circuit_step()
        finally:
            self._circuit_advancing = False

    def _advance_circuit_step(self) -> None:
        if (
            self._workspace_actions_locked
            or self._workspace_save_in_flight
            or self._workspace_pending_values
            or self._workspace_pending_selection
        ):
            # Scan refuses compile and run requests while the workspace latch is held;
            # the next _sync_global_controls after it clears resumes the chain.
            return
        if not self.scan.compiled_plan_is_current():
            if self.scan.sequence_compile_in_flight():
                return
            # Applying a new workspace revision can invalidate the plan again, so allow
            # a bounded number of retries instead of giving up after the first compile.
            if self._circuit_compile_attempts >= CIRCUIT_COMPILE_ATTEMPTS:
                self._cancel_circuit_submission(
                    "the sequence kept going stale before it could be submitted"
                )
                return
            self._circuit_compile_attempts += 1
            self.statusBar().showMessage(
                "SUBMIT CIRCUIT: compiling the sequence…", 8000,
            )
            if not self.scan.request_sequence_compile():
                # No compile is on its way, so no later signal would resume the chain.
                self._cancel_circuit_submission(
                    "the sequence could not be compiled from the current inputs"
                )
            return
        # Scan stays editable while the chain waits, so the lane it will actually
        # submit is only known now.
        # The selector stays editable while the chain waits, so the lane about to be
        # submitted must still be the one the operator can see selected.
        chosen = self.fullstack.selected_backend()
        lane_matches_choice = not chosen or self.scan.active_lane_id() == chosen
        hardware = getattr(self, "_circuit_submission_mode", None) == "hardware"
        lane_ready = (
            self.scan.hardware_program_lane_ready()
            if hardware else self.scan.program_lane_ready()
        )
        if not lane_ready or not lane_matches_choice:
            if self._circuit_lane_fixes >= CIRCUIT_LANE_FIXES:
                self._cancel_circuit_submission(
                    "the Scan lane kept moving off a QASM-capable backend"
                )
                return
            self._circuit_lane_fixes += 1
            if not self._select_circuit_backend():
                self._cancel_circuit_submission(
                    "no configured lane accepts QASM through the hardware PREPARE path"
                    if hardware
                    else "no configured lane accepts QASM on the public run path"
                )
            return
        if hardware:
            try:
                body = self.scan.build_run_request(
                    shots_override=self.fullstack.circuit_shots_value(),
                    require_hardware=True,
                )
                fingerprint = self.fullstack._request_fingerprint(body)
                request_id = self.fullstack.begin_hardware_prepare(fingerprint)
            except ValueError as exc:
                self._cancel_circuit_submission(str(exc))
                return
            self._circuit_submit_pending = False
            self._circuit_submission_mode = None
            self.control_status.setText("PREPARING HARDWARE")
            self._request(
                lambda: self.client.prepare_hardware_run(body),
                lambda plan, token=fingerprint, rid=request_id: self._hardware_plan_prepared(
                    plan, request_fingerprint=token, request_id=rid,
                ),
                lambda message, token=fingerprint, rid=request_id: self._hardware_plan_rejected(
                    message, request_fingerprint=token, request_id=rid,
                ),
            )
            self._apply_start_action()
            return
        self._circuit_submit_pending = False
        self._circuit_submission_mode = None
        self.control_status.setText("SUBMITTING")
        self._next_submission_origin = "circuit"
        self.fullstack.prepare_circuit_result()
        emitted = self.scan.request_run(
            shots_override=self.fullstack.circuit_shots_value()
        )
        # The direct Qt connection consumes this marker synchronously. If the Scan
        # gate changed between the checks above and request_run(), do not let a stale
        # marker misclassify the operator's next ordinary Scan submission.
        if self._next_submission_origin == "circuit":
            self._next_submission_origin = None
        if not emitted:
            self.fullstack.circuit_run_rejected(
                "the prepared one-shot became stale before submission"
            )
            self.control_status.setText("READY")
            self.statusBar().showMessage(
                "SUBMIT CIRCUIT cancelled: the prepared one-shot became stale "
                "before submission.",
                12000,
            )
        self._apply_start_action()

    def _hardware_plan_prepared(
        self,
        plan: dict[str, Any],
        *,
        request_fingerprint: str,
        request_id: int,
    ) -> None:
        if self.fullstack.show_hardware_plan(
            plan,
            request_fingerprint=request_fingerprint,
            request_id=request_id,
        ):
            self.control_status.setText("READY · HARDWARE PLAN PREPARED")
            self.statusBar().showMessage(
                "Physical plan prepared without output. Review the exact plan and "
                "obtain one external approval bound to its SHA-256 before START.",
                16000,
            )
        self._apply_start_action()

    def _hardware_plan_rejected(
        self,
        message: str,
        *,
        request_fingerprint: str,
        request_id: int,
    ) -> None:
        if (
            request_id == self.fullstack._pending_hardware_prepare_id
            and request_fingerprint == self.fullstack._pending_hardware_fingerprint
        ):
            self.fullstack.hardware_plan_rejected(message)
            self.control_status.setText("READY · PREPARE REJECTED")
            self.statusBar().showMessage(
                f"PREPARE HARDWARE rejected: {message}", 16000,
            )
        self._apply_start_action()

    def _refresh_hardware_status(self) -> None:
        self._request(
            self.client.hardware_status,
            self.fullstack.show_hardware_status,
            self.fullstack.show_hardware_status_error,
        )

    def _start_hardware_circuit(self, request: dict[str, Any]) -> None:
        """Submit only the already prepared, reviewed, externally approved plan."""

        if self._circuit_submit_pending or self._scan_active:
            self.fullstack.hardware_start_rejected(
                "another submission or run is already active"
            )
            return
        plan_sha = request.get("plan_sha256")
        approval_id = request.get("approval_id")
        idempotency_key = request.get("idempotency_key")
        if type(plan_sha) is not str or not plan_sha:
            self.fullstack.hardware_start_rejected(
                "START request is missing its exact plan SHA-256"
            )
            return
        if type(approval_id) is not str or not approval_id:
            self.fullstack.hardware_start_rejected(
                "START request is missing its one-time approval"
            )
            return
        if type(idempotency_key) is not str or not idempotency_key:
            self.fullstack.hardware_start_rejected(
                "START request is missing its idempotency key"
            )
            return
        self._circuit_submit_pending = True
        self.fullstack.hardware_starting()
        self.fullstack.prepare_circuit_result(hardware=True)
        self.control_status.setText("STARTING HARDWARE")
        self._apply_start_action()
        self._request(
            lambda: self.client.start_hardware_run(
                plan_sha256=plan_sha,
                approval_id=approval_id,
                idempotency_key=idempotency_key,
            ),
            lambda response, expected=plan_sha: self._hardware_run_started(
                response, expected_plan_sha=expected,
            ),
            self._hardware_start_rejected,
        )

    def _hardware_run_started(
        self,
        response: dict[str, Any],
        *,
        expected_plan_sha: str,
    ) -> None:
        run_id = response.get("run_id") if isinstance(response, dict) else None
        if (
            type(run_id) is not str
            or not run_id
            or response.get("plan_sha256") != expected_plan_sha
        ):
            self._hardware_start_rejected(
                "START returned an invalid or mismatched run identity"
            )
            return
        self._circuit_submit_pending = False
        self.fullstack.hardware_run_started(response)
        self._run_submitted(run_id, origin="circuit")
        self.statusBar().showMessage(
            "Approved hardware run accepted. LivePoint remains server evidence; "
            "the GUI does not upgrade its physical claim.",
            12000,
        )
        self._apply_start_action()

    def _hardware_start_rejected(self, message: str) -> None:
        self._circuit_submit_pending = False
        self.fullstack.hardware_start_rejected(message)
        self.fullstack.circuit_run_rejected(message)
        self.control_status.setText("READY · HARDWARE START REJECTED")
        self.statusBar().showMessage(f"Hardware START rejected: {message}", 16000)
        self._apply_start_action()

    def _sequence_rejected(self, message: str) -> None:
        # Cancel first: sequence_rejected() emits control_state_changed synchronously,
        # which would otherwise re-enter the chain and start another compile.
        self._cancel_circuit_submission(f"the sequence was rejected — {message}")
        self.scan.sequence_rejected(message)

    def _cancel_circuit_submission(self, reason: str) -> None:
        if not self._circuit_submit_pending:
            return
        self._circuit_submit_pending = False
        self._circuit_compile_attempts = 0
        self._circuit_lane_fixes = 0
        self._circuit_submission_mode = None
        self._apply_start_action()
        self.statusBar().showMessage(f"SUBMIT CIRCUIT cancelled: {reason}", 12000)

    def _automation_busy_changed(self, executing: bool) -> None:
        self._automation_executing = executing
        self._apply_start_action()

    def _start_automation_workspace(self) -> None:
        started, message = self.fullstack.start_automation()
        prefix = "START AUTOMATION" if started else "START AUTOMATION rejected"
        self.statusBar().showMessage(f"{prefix}: {message}", 8000)

    def _start_autocal_workspace(self) -> None:
        started, message = self.fullstack.start_autocalibration()
        prefix = "START AUTOCAL" if started else "START AUTOCAL rejected"
        self.statusBar().showMessage(f"{prefix}: {message}", 8000)
    @staticmethod
    def _graded_evidence(info: dict[str, Any]) -> dict[str, Any] | None:
        """A claim without its limitations is not evidence; require both together."""
        evidence = info.get("evidence")
        if not isinstance(evidence, dict) or not evidence.get("claim_level"):
            return None
        limits = evidence.get("does_not_prove")
        if not isinstance(limits, list) or not limits:
            return None
        return evidence

    @staticmethod
    def _claim_badge(info: dict[str, Any]) -> str:
        evidence = WindowStartActionMixin._graded_evidence(info)
        return str(evidence["claim_level"]) if evidence else "NO EVIDENCE"

    @staticmethod
    def _claim_summary(info: dict[str, Any]) -> str:
        """Quote the server's own claim level and first limitation; never soften them."""
        evidence = WindowStartActionMixin._graded_evidence(info)
        if evidence is None:
            return (
                "evidence contract violation: the run did not state a claim level "
                "with its limitations, so this result proves nothing"
            )
        first = str(evidence["does_not_prove"][0])
        return f"claim: {evidence['claim_level']} · does not prove {first}"
