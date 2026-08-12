"""Run submission, streaming, and terminal presentation for Scan."""

from __future__ import annotations

from typing import Any

from PyQt6.QtWidgets import QMessageBox

from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue


class ScanRunMixin:
    """Own the GUI run lifecycle without owning catalog or sequence editing."""
    def request_run(self) -> None:
        if not self.run_button.isEnabled():
            return
        try:
            if not self._parameter_workspace_valid:
                raise ValueError("the central parameter workspace has invalid unsaved Scan inputs")
            axes, qubits = self._active_axes(), self._active_qubits()
            lane = str(
                self._workspace_value(WorkspaceValue.SCAN_ADAPTER, self.lane.currentData())
            )
            program_lane = self._lane_accepts_program(lane)
            if program_lane and not self._compiled_plan_is_current():
                raise ValueError(
                    "the compiled sequence is stale; recompile the current profile, program, "
                    "blocks, qubits, and scan axes before running a program lane"
                )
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
                    qasm=self.program_qasm, profile=self._active_profile_spec(),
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
                "shots": self._workspace_value(WorkspaceValue.SCAN_SHOTS, self.shots.value()),
                "seed": self._workspace_value(WorkspaceValue.SCAN_SEED, self.seed.value()),
                "analysis": self._workspace_value(
                    WorkspaceValue.SCAN_ANALYSIS, self.analysis.currentText()
                ),
                "axes": axes,
                "qubits": qubits,
                "extras": extras,
            }
            body = self._attach_workspace_identity(body)
        except ValueError as exc:
            QMessageBox.warning(self, "Run rejected", str(exc)); return
        self.reset_run()
        self._submission_in_progress = True
        self.stop_button.setEnabled(False)
        self.run_state.setText("Submitting")
        self._refresh_run_button_state()
        self.submit_requested.emit(body)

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
