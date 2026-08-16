"""Run submission, streaming, and terminal presentation for Scan."""

from __future__ import annotations

from typing import Any

from PyQt6.QtWidgets import QMessageBox

from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue


class ScanRunMixin:
    """Own the GUI run lifecycle without owning catalog or sequence editing."""
    def build_run_request(
        self,
        *,
        shots_override: int | None = None,
        require_hardware: bool = False,
    ) -> dict[str, Any]:
        """Build the exact public or approval-gated request without submitting it.

        Circuit and Scan share one canonical request builder.  The caller must
        explicitly select the physical path; a non-synthetic lane can never fall
        through to ordinary ``POST /runs`` by accident.
        """

        if not self._parameter_workspace_valid:
            raise ValueError(
                "the central parameter workspace has invalid unsaved Scan inputs"
            )
        axes, qubits = self._active_axes(), self._active_qubits()
        lane = str(
            self._workspace_value(WorkspaceValue.SCAN_ADAPTER, self.lane.currentData())
        )
        program_lane = self._lane_accepts_program(lane)
        public_lane = self._lane_uses_public_run_path(lane)
        if require_hardware:
            if not program_lane or public_lane:
                raise ValueError(
                    "the selected backend is not an approval-gated physical QASM lane"
                )
        elif not public_lane:
            raise ValueError(
                "the selected backend requires PREPARE and one-shot approval; "
                "it cannot use the public run path"
            )
        if program_lane and not self._compiled_plan_is_current():
            raise ValueError(
                "the compiled sequence is stale; recompile the current profile, program, "
                "blocks, qubits, and scan axes before running a program lane"
            )
        shots = (
            self._workspace_value(WorkspaceValue.SCAN_SHOTS, self.shots.value())
            if shots_override is None
            else shots_override
        )
        if type(shots) is not int or not 1 <= shots <= 10_000_000:
            raise ValueError("shots must be an integer between 1 and 10000000")
        extras = self._workspace_value(
            WorkspaceValue.EXPERIMENT_EXTRAS, self._active_template_extras
        )
        if not isinstance(extras, dict):
            raise ValueError("active experiment extras must be an object")
        extras["readout_source"] = self._workspace_value(
            WorkspaceValue.SCAN_READOUT_SOURCE, self.readout.currentText()
        )
        if program_lane:
            extras.update(
                qasm=self.program_qasm,
                profile=self._active_profile_spec(),
                sequence=self._active_sequence_document(),
            )
        body = {
            "adapter": lane,
            "label": "pyqt",
            "profile_id": str(
                (self._parameter_workspace or {}).get("selection", {}).get(
                    WorkspaceSelection.EXPERIMENT_PROFILE,
                    self.template.currentData() or "adhoc",
                )
            ),
            "shots": shots,
            "seed": self._workspace_value(WorkspaceValue.SCAN_SEED, self.seed.value()),
            "analysis": self._workspace_value(
                WorkspaceValue.SCAN_ANALYSIS, self.analysis.currentText()
            ),
            "axes": axes,
            "qubits": qubits,
            "extras": extras,
        }
        return self._attach_workspace_identity(body)

    def request_run(self, *, shots_override: int | None = None) -> bool:
        """Emit one validated public run request and report whether it occurred."""

        if not self.run_button.isEnabled():
            return False
        try:
            body = self.build_run_request(shots_override=shots_override)
        except ValueError as exc:
            QMessageBox.warning(self, "Run rejected", str(exc))
            return False
        self.reset_run()
        self._submission_in_progress = True
        self.stop_button.setEnabled(False)
        self.run_state.setText("Submitting")
        self._refresh_run_button_state()
        self.submit_requested.emit(body)
        return True

    def submission_rejected(self, message: str) -> None:
        self._submission_in_progress = False
        self.stop_button.setEnabled(False)
        self.run_state.setText(f"Rejected · {message}")
        self._refresh_run_button_state()

    def run_submitted(self, run_id: str) -> None:
        self._submission_in_progress = False
        self.current_run_id = run_id
        self.run_id.setText(run_id)
        self.run_state.setText("Running")
        self.sections.setCurrentWidget(self.run_monitor_page)
        if self.analysis.currentText() == "parity_phase":
            self.livepoint.tabs.setCurrentWidget(self.livepoint.view("parity"))
        self.run_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self._refresh_run_button_state()
        total = 1
        for axis in self.read_axes():
            total *= max(1, axis["points"])
        self.progress.setRange(0, total)

    def request_stop(self) -> None:
        if self.current_run_id:
            self.terminate_requested.emit(self.current_run_id)
            self.run_state.setText("Stop requested")

    def handle_stream_event(self, run_id: str, event: str, payload: dict[str, Any]) -> None:
        if self.current_run_id != run_id:
            return
        self.events.append_event(event, payload)
        if event == "lifecycle":
            self._capture_fault(payload)
        if event == "point":
            raw_coordinates = payload.get("coordinates", {})
            coordinates = (
                {
                    str(address): float(value)
                    for address, value in raw_coordinates.items()
                }
                if isinstance(raw_coordinates, dict)
                else {}
            )
            self.points.append({
                "index": int(payload.get("index", len(self.points))),
                "x": float(payload["x"]),
                "y": float(payload["y"]),
                "coordinates": coordinates,
            })
            self.progress.setValue(len(self.points))
            self.livepoint.add_point(payload)
        elif event == "terminal":
            self.run_terminal.emit(run_id)

    def stream_failed(self, run_id: str, message: str) -> None:
        if self.current_run_id != run_id:
            return
        self.events.appendPlainText(f"stream error: {message}")
        self.run_terminal.emit(run_id)

    def _capture_fault(self, payload: dict[str, Any]) -> None:
        """Keep the server's own explanation; the GUI must not restate the rule."""
        detail = payload.get("detail")
        fault = detail.get("fault") if isinstance(detail, dict) else None
        if not isinstance(fault, dict):
            return
        message = str(fault.get("user_message") or "").strip()
        action = str(fault.get("suggested_action") or "").strip()
        self.last_fault = " ".join(part for part in (message, action) if part)

    def finish_run(self, info: dict[str, Any]) -> None:
        self._submission_in_progress = False
        self.current_run_id = None
        self.stop_button.setEnabled(False)
        state = info.get("terminal_state") or ("Rejected" if info.get("error") else "Done")
        self.run_state.setText(f"{state} · {self.last_fault}" if self.last_fault else state)
        self.progress.setMaximum(max(1, int(info.get("total_points", 1))))
        self.progress.setValue(int(info.get("completed_points", len(self.points))))
        fit = info.get("fit") or {}
        self.fit.setText(" · ".join(f"{name}={value:.6g}" for name, value in sorted(fit.items())) or "—")
        evidence = info.get("evidence")
        required = {"schema", "claim_level", "lane", "provenance", "terminal_state", "does_not_prove"}
        if not isinstance(evidence, dict) or not required.issubset(evidence):
            missing = sorted(required - set(evidence or {})) if isinstance(evidence, dict) else sorted(required)
            self.evidence.setPlainText(
                "Evidence unavailable — contract violation. "
                f"Missing required fields: {', '.join(missing)}. No hardware or physics claim is allowed."
            )
        else:
            self.evidence.set_payload(evidence)
        self._refresh_run_button_state()

    def reset_run(self) -> None:
        self.points = []
        self.last_fault = ""
        self.current_run_id = None
        self.run_id.setText("—")
        self.fit.setText("—")
        self.progress.setRange(0, 1); self.progress.setValue(0)
        self.livepoint.reset()
        self.evidence.setPlainText("Evidence will appear after a run settles.")
        self.events.setPlainText("Lifecycle and point events will appear here.")


__all__ = ["ScanRunMixin"]
