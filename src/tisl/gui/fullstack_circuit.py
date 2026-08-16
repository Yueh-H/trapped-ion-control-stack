"""Circuit compilation and program-request freshness for Fullstack."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from PyQt6.QtWidgets import QTableWidget, QTableWidgetItem

from ..contracts import PARAMETER_WORKSPACE_REFERENCE_FIELD
from ..contracts.workspace_keys import WorkspaceValue
from .circuit_svg import CircuitDiagramError
from .defaults import CIRCUIT_PRESETS


_SOFTWARE_REFERENCE_8Q_PROFILE_ID = "software-reference-8q"


class FullstackCircuitMixin:
    """Own compile/program identities, stale-response rejection, and presentation."""

    @staticmethod
    def _request_fingerprint(body: dict[str, Any]) -> str:
        raw = json.dumps(
            body, ensure_ascii=False, allow_nan=False,
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _workspace_identity(self) -> dict[str, Any] | None:
        if self._parameter_workspace is None:
            return None
        return {
            "schema_version": self._parameter_workspace.get("schema_version"),
            "revision": self._parameter_workspace.get("revision"),
            "sha256": self._parameter_workspace.get("sha256"),
        }

    def _attach_workspace_identity(self, body: dict[str, Any]) -> dict[str, Any]:
        workspace = self._workspace_identity()
        if workspace is not None:
            body[PARAMETER_WORKSPACE_REFERENCE_FIELD] = workspace
        return body

    def _compile_body(self) -> dict[str, Any]:
        return self._attach_workspace_identity({
            "qasm": self.qasm.toPlainText(),
            "profile": self._active_profile_spec(),
        })

    def circuit_readout_qubits(self) -> list[int]:
        """Qubits the compiled circuit measures; empty until a compile succeeds."""
        return list(self._compiled_readout_qubits)

    def circuit_compile_is_current(self) -> bool:
        """Return whether the visible QASM/profile exactly matches an accepted compile."""

        if self._compiled_circuit_fingerprint is None:
            return False
        try:
            return (
                bool(self._compiled_readout_qubits)
                and self._compiled_circuit_fingerprint
                == self._request_fingerprint(self._compile_body())
            )
        except (TypeError, ValueError):
            return False

    def _load_circuit_preset(self, index: int) -> None:
        """Load one bounded example without pretending an RB sample is a campaign."""

        preset_id = self.circuit_preset.itemData(index)
        preset = next(
            (item for item in CIRCUIT_PRESETS if item.preset_id == preset_id),
            None,
        )
        if preset is None:
            self.circuit_preset_note.setText(
                "Custom QASM. State counts follow the circuit's measured qubits."
            )
            self._sync_parity_phase_scan_action()
            return
        if self.circuit_preset.currentIndex() != index:
            blocked = self.circuit_preset.blockSignals(True)
            self.circuit_preset.setCurrentIndex(index)
            self.circuit_preset.blockSignals(blocked)
        auto_selection_note = self._auto_select_catalog_profile(preset.n_qubits)
        self._loading_circuit_preset = True
        try:
            self.qasm.setPlainText(preset.qasm)
        finally:
            self._loading_circuit_preset = False
        self.circuit_preset_note.setText(
            " ".join(part for part in (preset.note, auto_selection_note) if part)
        )
        self._sync_parity_phase_scan_action()

    def _auto_select_catalog_profile(self, required_qubits: int) -> str:
        """Select the synthetic 8Q context only when the active profile is too small."""

        if required_qubits <= 0:
            return ""
        current = self._selected_profile()
        current_capacity = None if current is None else current.get("n_qubits")
        if type(current_capacity) is not int or current_capacity >= required_qubits:
            return ""

        target = next(
            (
                profile for profile in self.profiles
                if profile.get("device_id") == _SOFTWARE_REFERENCE_8Q_PROFILE_ID
            ),
            None,
        )
        target_capacity = None if target is None else target.get("n_qubits")
        if type(target_capacity) is not int or target_capacity < required_qubits:
            return ""

        previous_profile_id = str(current.get("device_id") or "")
        self.select_profile(_SOFTWARE_REFERENCE_8Q_PROFILE_ID)
        if self.profile.currentData() != _SOFTWARE_REFERENCE_8Q_PROFILE_ID:
            return ""
        return (
            "Synthetic auto-selection: "
            f"{required_qubits}-qubit catalog circuit exceeds "
            f"{previous_profile_id}'s {current_capacity}-qubit capacity, so "
            f"{_SOFTWARE_REFERENCE_8Q_PROFILE_ID} was selected for software "
            "compilation/simulation only; this does not claim hardware capacity."
        )

    def _sync_circuit_preset(self) -> None:
        if self._loading_circuit_preset or not hasattr(self, "circuit_preset"):
            return
        qasm = self.qasm.toPlainText()
        matching = next(
            (item for item in CIRCUIT_PRESETS if item.qasm == qasm),
            None,
        )
        index = self.circuit_preset.findData(
            matching.preset_id if matching is not None else None
        )
        blocked = self.circuit_preset.blockSignals(True)
        self.circuit_preset.setCurrentIndex(max(0, index))
        self.circuit_preset.blockSignals(blocked)
        self.circuit_preset_note.setText(
            matching.note
            if matching is not None
            else "Custom QASM. State counts follow the circuit's measured qubits."
        )
        self._sync_parity_phase_scan_action()

    def circuit_results_expanded(self) -> bool:
        """Return the explicit accessible state of the embedded result pane."""

        return bool(getattr(self, "_circuit_results_panel_expanded", False))

    def _current_circuit_experiment_kind(self) -> str:
        """Return the selected bounded example kind without inferring from QASM."""

        preset_id = self.circuit_preset.currentData()
        preset = next(
            (item for item in CIRCUIT_PRESETS if item.preset_id == preset_id),
            None,
        )
        return preset.experiment_kind if preset is not None else "circuit"

    def _sync_parity_phase_scan_action(self) -> None:
        """Offer the phase scan only for an explicitly registered parity profile."""

        if not hasattr(self, "parity_phase_scan_button"):
            return
        available = self._current_circuit_experiment_kind() == "parity_check"
        self.parity_phase_scan_button.setVisible(available)
        self.parity_phase_scan_button.setEnabled(available)

    def _sync_circuit_results_toggle(self) -> None:
        expanded = self.circuit_results_expanded()
        state = "expanded" if expanded else "collapsed"
        action = "Hide" if expanded else "Show"
        self.circuit_results_toggle.setChecked(expanded)
        self.circuit_results_toggle.setText(f"{action} Results")
        self.circuit_results_toggle.setAccessibleName(
            f"{action} circuit results panel; currently {state}"
        )
        self.circuit_results_toggle.setAccessibleDescription(
            f"Circuit results panel is {state}. Activate to "
            f"{'collapse' if expanded else 'expand'} it on the right."
        )
        self.circuit_results_toggle.setProperty("panelState", state)

    def _set_circuit_results_expanded(self, expanded: bool) -> None:
        """Expand or collapse Results without changing the active Fullstack page."""

        sizes = self.circuit_splitter.sizes()
        if len(sizes) != 2:
            sizes = [900, self._last_circuit_results_width if expanded else 0]
        if sizes[1] > 0:
            self._last_circuit_results_width = sizes[1]

        self._circuit_results_panel_expanded = bool(expanded)
        blocked = self.circuit_splitter.blockSignals(True)
        try:
            if expanded:
                self.circuit_results_panel.show()
                target = max(360, self._last_circuit_results_width)
                left = max(520, sizes[0])
                self.circuit_splitter.setSizes([left, target])
            else:
                total = max(900, sum(sizes))
                self.circuit_splitter.setSizes([total, 0])
                self.circuit_results_panel.hide()
        finally:
            self.circuit_splitter.blockSignals(blocked)
        self._sync_circuit_results_toggle()

    def _circuit_splitter_moved(self, _position: int, _index: int) -> None:
        """Reflect a manual splitter collapse in the button's accessible state."""

        sizes = self.circuit_splitter.sizes()
        if len(sizes) != 2:
            return
        if sizes[1] > 0:
            self._last_circuit_results_width = sizes[1]
        self._circuit_results_panel_expanded = sizes[1] > 0
        self._sync_circuit_results_toggle()

    def toggle_circuit_results_panel(self, _checked: bool = False) -> None:
        """Toggle the Circuit page's right-hand result pane."""

        self._set_circuit_results_expanded(not self.circuit_results_expanded())

    def prepare_circuit_result(self, *, hardware: bool = False) -> None:
        """Reset and reveal the result pane before a circuit submission begins."""

        # SUBMIT CIRCUIT is available from every Fullstack subpage.  Keep the
        # operator with the action they just started by taking them directly to
        # the circuit/result workspace instead of revealing a panel on a hidden
        # page and making a completed run look like it did nothing.
        self.sections.setCurrentWidget(self.circuit_page)
        self.circuit_livepoint.reset()
        self.circuit_result_run_id.setText("—")
        self.circuit_result_status.setText(
            "Starting the exact approved hardware plan through the protected "
            "control path…"
            if hardware
            else "Preparing a one-shot circuit run through the typed public run path…"
        )
        self.circuit_result_evidence.setPlainText(
            "Evidence will appear after the circuit run settles."
        )
        self._circuit_result_experiment_kind = (
            self._current_circuit_experiment_kind()
        )
        self.circuit_result_views.setCurrentWidget(self.circuit_livepoint)
        preferred_view = (
            "parity"
            if self._circuit_result_experiment_kind == "parity_check"
            else "state_counts"
        )
        self.circuit_livepoint.tabs.setCurrentWidget(
            self.circuit_livepoint.view(preferred_view)
        )
        self._set_circuit_results_expanded(True)

    def circuit_run_submitted(self, run_id: str) -> None:
        """Bind the public run identity to the visible Fullstack result pane."""

        self._set_circuit_results_expanded(True)
        self.circuit_result_run_id.setText(run_id)
        self.circuit_result_status.setText("Running · waiting for typed state counts")

    def handle_circuit_stream_event(
        self,
        event: str,
        payload: dict[str, Any],
    ) -> None:
        """Project the same validated stream used by Scan into Fullstack Results."""

        if event != "point":
            return
        self.circuit_livepoint.add_point(payload)
        point_count = len(self.circuit_livepoint.snapshot().state_counts)
        self.circuit_result_status.setText(
            f"Running · {point_count} typed result point"
            f"{'s' if point_count != 1 else ''} received"
        )

    def circuit_run_rejected(self, message: str) -> None:
        self.circuit_result_status.setText(f"Rejected · {message}")

    def finish_circuit_result(self, info: dict[str, Any]) -> None:
        """Show terminal state and the server's evidence without upgrading claims."""

        terminal = str(info.get("terminal_state") or "done").upper()
        evidence = info.get("evidence")
        claim = (
            str(evidence.get("claim_level"))
            if isinstance(evidence, dict) and evidence.get("claim_level")
            else "NO EVIDENCE"
        )
        snapshot = self.circuit_livepoint.snapshot()
        shots = sum(point.shots for point in snapshot.state_counts)
        status = f"{terminal} · {claim} · {shots} displayed shots"
        if (
            self._circuit_result_experiment_kind == "parity_check"
            and len(snapshot.parities) == 1
            and snapshot.parities[0].points
        ):
            parity = snapshot.parities[0].points[-1][1]
            status = f"{status} · parity {parity:+.6f}"
        self.circuit_result_status.setText(status)
        if isinstance(evidence, dict):
            self.circuit_result_evidence.set_payload(evidence)
        else:
            self.circuit_result_evidence.setPlainText(
                "Evidence unavailable — this result proves nothing."
            )

    def _invalidate_compile_preview(self, message: str) -> None:
        self._pending_compile_fingerprint = None
        self._pending_compile_request_id = None
        self._compiled_readout_qubits = []
        self._compiled_circuit_fingerprint = None
        self.circuit_compile_ready_changed.emit(False)
        if not hasattr(self, "compile_summary"):
            return
        self.compile_summary.setText(message)
        self.abstract_circuit.setRowCount(0)
        self.primitive_circuit.setRowCount(0)
        self.timing.setRowCount(0)
        self.abstract_svg_view.clear(message)
        self.primitive_svg_view.clear(message)
        self.compile_details.setPlainText("Compile the current circuit to inspect its three representations.")

    def _compile_input_changed(self) -> None:
        self._sync_circuit_preset()
        self.invalidate_hardware_plan(
            "Circuit changed; PREPARE a new exact hardware plan."
        )
        self._invalidate_compile_preview("Circuit changed; auto compile of current QASM queued.")
        self._schedule_auto_compile()
        self._invalidate_program_request()

    def _auto_compile_toggled(self, enabled: bool) -> None:
        if enabled:
            self._schedule_auto_compile()
        else:
            self._auto_compile_timer.stop()
            if self._pending_compile_fingerprint is None:
                self.compile_summary.setText("Auto compile disabled; use Compile now.")

    def _schedule_auto_compile(self) -> None:
        if (
            self._parameter_workspace_saving
            or not self._catalog_ready
            or not hasattr(self, "auto_compile")
            or not self.auto_compile.isChecked()
            or not self.profile.currentData()
            or not self.qasm.toPlainText().strip()
        ):
            return
        self._auto_compile_timer.start()
        self.compile_summary.setText("Auto compile queued…")

    def _auto_compile_current(self) -> None:
        if (
            self._parameter_workspace_saving
            or not self._catalog_ready
            or not self.auto_compile.isChecked()
        ):
            return
        body = self._compile_body()
        fingerprint = self._request_fingerprint(body)
        if fingerprint == self._pending_compile_fingerprint:
            return
        self._compile()

    def _compile(self) -> None:
        if self._parameter_workspace_saving:
            return
        self._auto_compile_timer.stop()
        body = self._compile_body()
        if not body["profile"] or not str(body["qasm"]).strip():
            self.compile_summary.setText("A registered profile and non-empty QASM are required.")
            return
        fingerprint = self._request_fingerprint(body)
        self._compile_request_generation += 1
        request_id = self._compile_request_generation
        self._pending_compile_fingerprint = fingerprint
        self._pending_compile_request_id = request_id
        self.compile_summary.setText("Compiling…")
        self.compile_requested.emit(body, fingerprint, request_id)

    @staticmethod
    def _populate_circuit_table(
        table: QTableWidget,
        operations: list[dict[str, Any]],
        fields: tuple[str, ...],
    ) -> None:
        table.setRowCount(len(operations))
        for row, operation in enumerate(operations):
            for column, field in enumerate(fields):
                value = operation.get(field, "")
                if isinstance(value, list):
                    value = ",".join(str(item) for item in value)
                elif isinstance(value, float):
                    value = f"{value:.8g}"
                table.setItem(row, column, QTableWidgetItem(str(value)))

    def show_compile_result(
        self,
        result: dict[str, Any],
        *,
        request_fingerprint: str,
        request_id: int,
    ) -> None:
        if (
            request_id != self._pending_compile_request_id
            or request_fingerprint != self._pending_compile_fingerprint
        ):
            return
        current_fingerprint = self._request_fingerprint(self._compile_body())
        if current_fingerprint != request_fingerprint:
            self._invalidate_compile_preview("Circuit changed while compiling; response discarded.")
            return
        if result.get("device_id") != self.profile.currentData():
            self._invalidate_compile_preview("Profile changed while compiling; response discarded.")
            return
        self._pending_compile_fingerprint = None
        self._pending_compile_request_id = None
        self._compiled_readout_qubits = [
            int(qubit) for qubit in result.get("readout_qubits", []) or []
        ]
        self._compiled_circuit_fingerprint = request_fingerprint
        self.circuit_compile_ready_changed.emit(self.circuit_compile_is_current())
        abstract = result.get("abstract_circuit", {})
        primitive = result.get("primitive_circuit", {})
        self.compile_summary.setText(
            f"{abstract.get('operation_count', 0)} abstract/source operations → "
            f"{primitive.get('operation_count', result['native_ops'])} primitive operations → "
            f"{result['pulses']} pulses · "
            f"{result['duration_us']:.3f} µs · {result['addresses_total']} scan-safe addresses"
        )
        if str(self.profile.currentData() or "") in self._dirty_profile_drafts:
            self.profile_input_status.setText(
                "Session override · API compile validated · not persisted"
            )
        self._populate_circuit_table(
            self.abstract_circuit,
            list(abstract.get("operations", [])),
            ("index", "kind", "gate_class", "qubits", "angle"),
        )
        self._populate_circuit_table(
            self.primitive_circuit,
            list(primitive.get("operations", [])),
            ("index", "kind", "gate_class", "qubits", "angle", "gate_code"),
        )
        try:
            self.abstract_svg_view.set_circuit(abstract)
        except CircuitDiagramError as exc:
            self.abstract_svg_view.clear(f"Abstract SVG rejected: {exc}")
        try:
            self.primitive_svg_view.set_circuit(primitive)
        except CircuitDiagramError as exc:
            self.primitive_svg_view.clear(f"Primitive SVG rejected: {exc}")
        fields = (
            "index", "origin_kind", "qubits", "channel", "start_us", "duration_us", "freq_mhz",
            "amplitude", "phase_turns", "pm_depth", "detuning_mhz",
        )
        timing = result.get("timing", [])
        self.timing.setRowCount(len(timing))
        for row, pulse in enumerate(timing):
            for column, field in enumerate(fields):
                value = pulse.get(field, "")
                if isinstance(value, list):
                    value = ",".join(str(item) for item in value)
                elif isinstance(value, float):
                    value = f"{value:.6g}"
                self.timing.setItem(row, column, QTableWidgetItem(str(value)))
        self.compile_details.set_payload({
            "device_id": result["device_id"], "modality": result["modality"],
            "abstract_circuit": {
                "class": abstract.get("circuit_class"),
                "operation_count": abstract.get("operation_count"),
            },
            "primitive_circuit": {
                "target_gate_set": primitive.get("target_gate_set", []),
                "operation_counts": primitive.get("operation_counts", {}),
                "kernel_event_table": primitive.get("kernel_event_table", {}),
            },
            "channels": result["channels"], "readout_qubits": result["readout_qubits"],
            "notes": result["notes"],
        })

    def show_compile_error(
        self,
        message: str,
        *,
        request_fingerprint: str,
        request_id: int,
    ) -> None:
        if (
            request_id != self._pending_compile_request_id
            or request_fingerprint != self._pending_compile_fingerprint
        ):
            return
        self._pending_compile_fingerprint = None
        self._pending_compile_request_id = None
        self._compiled_readout_qubits = []
        self._compiled_circuit_fingerprint = None
        self.circuit_compile_ready_changed.emit(False)
        self.compile_summary.setText(f"Rejected · {message}")
        self.abstract_circuit.setRowCount(0)
        self.primitive_circuit.setRowCount(0)
        self.timing.setRowCount(0)
        self.abstract_svg_view.clear(f"Compile rejected: {message}")
        self.primitive_svg_view.clear(f"Compile rejected: {message}")

    def _program_body(self) -> dict[str, Any]:
        selected = self._workspace_value(
            WorkspaceValue.PROGRAM_PASSES,
            [str(check.property("pass_id")) for check in self.pass_checks if check.isChecked()],
        )
        return self._attach_workspace_identity({
            "qasm": self.qasm.toPlainText(), "profile": self._active_profile_spec(),
            "passes": selected, "seed": 20260806,
        })

    def _invalidate_program_request(self, *_args: object) -> None:
        self._pending_program_fingerprint = None
        self._pending_program_request_id = None
        if hasattr(self, "program_result"):
            self.program_result.setPlainText("Program inputs changed; run optimization again.")

    def _optimize_program(self) -> None:
        if self._parameter_workspace_saving:
            return
        body = self._program_body()
        fingerprint = self._request_fingerprint(body)
        self._program_request_generation += 1
        request_id = self._program_request_generation
        self._pending_program_fingerprint = fingerprint
        self._pending_program_request_id = request_id
        self.program_result.setPlainText("Compile → optimize → simulate…")
        self.optimize_program_requested.emit(body, fingerprint, request_id)

    def show_program_result(
        self, result: dict[str, Any], *, request_fingerprint: str, request_id: int,
    ) -> None:
        if (
            request_id != self._pending_program_request_id
            or request_fingerprint != self._pending_program_fingerprint
            or self._request_fingerprint(self._program_body()) != request_fingerprint
        ):
            return
        self._pending_program_fingerprint = None
        self._pending_program_request_id = None
        self.program_result.set_payload(result)

    def show_program_error(
        self, message: str, *, request_fingerprint: str, request_id: int,
    ) -> None:
        if (
            request_id != self._pending_program_request_id
            or request_fingerprint != self._pending_program_fingerprint
        ):
            return
        self._pending_program_fingerprint = None
        self._pending_program_request_id = None
        self.program_result.setPlainText(f"Rejected: {message}")


__all__ = ["FullstackCircuitMixin"]
