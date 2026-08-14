"""Header START ownership: workspace dispatch and the circuit submission chain.

`ControlStudio` is the composition root and API orchestrator; the rule that keeps
`scan_tab.py` and `fullstack_tab.py` thin applies to it too. Everything the header
START button owns — which workspace it acts on, whether it may act, and the bounded
lane/compile/submit chain behind SUBMIT CIRCUIT — lives here instead.
"""

from __future__ import annotations

from typing import Any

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
        if spec.requires_scan_run_gate:
            return ready and self._scan_can_start
        return ready

    def _apply_start_action(self) -> None:
        spec = WORKSPACE_START_ACTIONS[self._active_workspace()]
        self.start_button.setText(spec.label)
        self.start_button.setAccessibleName(spec.accessible_name)
        self.start_button.setToolTip(spec.tooltip)
        self.start_button.setEnabled(
            bool(spec.action) and self._start_action_allowed(spec)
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

    def _start_circuit_submission(self) -> None:
        """Prepare the Scan program lane, then submit through the single run path."""
        if self._circuit_submit_pending:
            self.statusBar().showMessage(
                "SUBMIT CIRCUIT: the previous submission is still being prepared.", 8000,
            )
            return
        if not self._select_circuit_backend():
            self.statusBar().showMessage(
                "SUBMIT CIRCUIT rejected: no execution backend accepts a QASM program "
                "on the public run path.",
                12000,
            )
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
        if not self.scan.program_lane_ready() or not lane_matches_choice:
            if self._circuit_lane_fixes >= CIRCUIT_LANE_FIXES:
                self._cancel_circuit_submission(
                    "the Scan lane kept moving off a QASM-capable backend"
                )
                return
            self._circuit_lane_fixes += 1
            if not self._select_circuit_backend():
                self._cancel_circuit_submission(
                    "no configured lane accepts a QASM program on the public run path"
                )
            return
        self._circuit_submit_pending = False
        self.control_status.setText("SUBMITTING")
        self.scan.request_run()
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

