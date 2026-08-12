"""Circuit compilation and program-request freshness for Fullstack."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from PyQt6.QtWidgets import QTableWidget, QTableWidgetItem

from ..contracts import PARAMETER_WORKSPACE_REFERENCE_FIELD
from ..contracts.workspace_keys import WorkspaceValue
from .circuit_svg import CircuitDiagramError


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

    def _invalidate_compile_preview(self, message: str) -> None:
        self._pending_compile_fingerprint = None
        self._pending_compile_request_id = None
        self._compiled_readout_qubits = []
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
