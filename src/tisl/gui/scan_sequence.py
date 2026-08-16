"""Sequence editing, compilation freshness, and scan draft projection."""

from __future__ import annotations

import copy
import json
import math
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QInputDialog,
    QLabel,
    QMessageBox,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..contracts.workspace_keys import WorkspaceValue
from .structured_views import SchemaParameterForm, compact_value

def _item(value: object, *, editable: bool = True) -> QTableWidgetItem:
    result = QTableWidgetItem(str(value))
    if not editable:
        result.setFlags(result.flags() & ~Qt.ItemFlag.ItemIsEditable)
    return result


class _BlockParameterDialog(QDialog):
    """Schema-generated editor for one registered sequence block."""

    def __init__(
        self, block: dict[str, Any], current: dict[str, Any], parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"{block.get('label', block.get('block_id', 'Block'))} parameters")
        self.resize(520, 420)
        root = QVBoxLayout(self)
        description = QLabel(str(block.get("description", "")))
        description.setWordWrap(True)
        description.setObjectName("analysisNotice")
        root.addWidget(description)
        self.form = SchemaParameterForm(accessible_name="Sequence block input parameters")
        parameters = copy.deepcopy(list(block.get("parameters", [])))
        for parameter in parameters:
            parameter["kind"] = "float"
            parameter["required"] = False
        self.form.set_parameters(parameters, current)
        root.addWidget(self.form, 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept_if_valid)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _accept_if_valid(self) -> None:
        try:
            self.form.values()
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "Invalid block parameters", str(exc))
            return
        self.accept()

    def values(self) -> dict[str, Any]:
        return self.form.values()


class ScanSequenceMixin:
    """Own editable sequence/axis state and compile-plan freshness."""
    def add_sequence_block(
        self, block_id: str, instance_id: str, parameters: dict[str, Any], enabled: bool,
    ) -> None:
        row = self.sequence_table.rowCount()
        self.sequence_table.insertRow(row)
        active = _item("")
        active.setFlags(active.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        active.setCheckState(Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked)
        self.sequence_table.setItem(row, 0, active)
        self.sequence_table.setItem(row, 1, _item(block_id, editable=False))
        self.sequence_table.setItem(row, 2, _item(instance_id))
        parameter_item = _item(self._parameter_summary(parameters), editable=False)
        parameter_item.setData(Qt.ItemDataRole.UserRole, copy.deepcopy(parameters))
        parameter_item.setToolTip("Double-click or use Edit Parameters to open the typed editor.")
        self.sequence_table.setItem(row, 3, parameter_item)

    @staticmethod
    def _parameter_summary(parameters: dict[str, Any]) -> str:
        if not parameters:
            return "Registered defaults"
        return " · ".join(
            f"{name}={compact_value(value)}" for name, value in sorted(parameters.items())
        )

    def _sequence_parameters(self, row: int) -> dict[str, Any]:
        item = self.sequence_table.item(row, 3)
        value = None if item is None else item.data(Qt.ItemDataRole.UserRole)
        if value is None and item is not None and item.text().lstrip().startswith("{"):
            # Compatibility for older local drafts/tests.  The raw form is
            # immediately normalised into the typed model and is never primary UI.
            try:
                value = json.loads(item.text())
            except json.JSONDecodeError as exc:
                raise ValueError(f"block row {row + 1}: invalid legacy parameters: {exc}") from exc
        if not isinstance(value, dict):
            return {}
        return copy.deepcopy(value)

    def _set_sequence_parameters(self, row: int, parameters: dict[str, Any]) -> None:
        item = self.sequence_table.item(row, 3)
        if item is None:
            item = _item("", editable=False)
            self.sequence_table.setItem(row, 3, item)
        item.setData(Qt.ItemDataRole.UserRole, copy.deepcopy(parameters))
        item.setText(self._parameter_summary(parameters))
        item.setToolTip("Double-click or use Edit Parameters to open the typed editor.")

    def _sequence_cell_double_clicked(self, row: int, column: int) -> None:
        if column == 3:
            self._edit_block_parameters(row)

    def _edit_selected_block_parameters(self) -> None:
        row = self.sequence_table.currentRow()
        if row >= 0:
            self._edit_block_parameters(row)

    def _edit_block_parameters(self, row: int) -> None:
        block_id = self.sequence_table.item(row, 1).text()
        block = next((item for item in self.blocks if item.get("block_id") == block_id), None)
        if block is None:
            QMessageBox.warning(self, "Unknown block", f"No registered schema for {block_id!r}.")
            return
        dialog = _BlockParameterDialog(block, self._sequence_parameters(row), self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._set_sequence_parameters(row, dialog.values())

    def _add_block_dialog(self) -> None:
        labels = [f"{block['label']} [{block['block_id']}]" for block in self.blocks]
        selected, ok = QInputDialog.getItem(self, "Add registered block", "Block", labels, editable=False)
        if not ok:
            return
        index = labels.index(selected)
        block_id = self.blocks[index]["block_id"]
        existing = {self.sequence_table.item(row, 2).text() for row in range(self.sequence_table.rowCount())}
        instance, suffix = block_id, 2
        while instance in existing:
            instance, suffix = f"{block_id}_{suffix}", suffix + 1
        self.add_sequence_block(block_id, instance, {}, True)

    def _remove_selected_block(self) -> None:
        row = self.sequence_table.currentRow()
        if row >= 0:
            self.sequence_table.removeRow(row)

    def sequence_document(self) -> dict[str, Any]:
        blocks = []
        for row in range(self.sequence_table.rowCount()):
            cells = [self.sequence_table.item(row, column) for column in range(3)]
            if any(cell is None for cell in cells):
                # rowsInserted fires between insertRow() and the last setItem(), so a
                # row is briefly present with empty cells. Reading it here would raise
                # inside a Qt slot; the itemChanged that completes the row publishes
                # the finished document a moment later.
                continue
            active, block_id, instance_id = cells
            assert active is not None and block_id is not None and instance_id is not None
            blocks.append({
                "block_id": block_id.text(),
                "instance_id": instance_id.text(),
                "enabled": active.checkState() == Qt.CheckState.Checked,
                "parameters": self._sequence_parameters(row),
            })
        return {"qasm": self.program_qasm, "qubits": self.read_qubits(), "blocks": blocks}

    def apply_optimization_bindings(self, result: dict[str, Any]) -> str:
        """Atomically apply API-declared optimizer setpoints and axes to this draft."""
        if not isinstance(result, dict):
            raise ValueError("optimization result must be a JSON object")
        profile_id = result.get("profile_id")
        if not isinstance(profile_id, str) or self.profile.findData(profile_id) < 0:
            raise ValueError(f"optimization result references unknown profile {profile_id!r}")
        current_profile_id = str(self.profile.currentData() or "")
        if profile_id != current_profile_id:
            raise ValueError(
                f"optimization result belongs to profile {profile_id!r}, but Scan uses "
                f"{current_profile_id!r}"
            )
        profile_hash = result.get("profile_hash")
        if (
            not isinstance(profile_hash, str)
            or profile_hash != self._active_profile_hash()
        ):
            raise ValueError("optimization result profile hash is stale or does not match Scan")
        bindings = result.get("scan_bindings")
        if not isinstance(bindings, list) or not bindings:
            raise ValueError("optimization result declares no Scan bindings")

        catalog_parameters = {
            str(block.get("block_id")): {
                str(parameter.get("parameter_id"))
                for parameter in block.get("parameters", [])
                if isinstance(parameter, dict)
            }
            for block in self.blocks
            if isinstance(block, dict)
        }
        pending_parameters: dict[int, dict[str, Any]] = {}
        pending_axes: list[dict[str, Any]] = []
        applied_targets: set[tuple[int, str]] = set()

        for index, binding in enumerate(bindings):
            if not isinstance(binding, dict):
                raise ValueError(f"Scan binding {index + 1} must be a JSON object")
            block_id = binding.get("block_id")
            parameter = binding.get("parameter")
            role = binding.get("role")
            value = binding.get("value")
            if not isinstance(block_id, str) or block_id not in catalog_parameters:
                raise ValueError(f"Scan binding {index + 1} references unknown block {block_id!r}")
            if not isinstance(parameter, str) or parameter not in catalog_parameters[block_id]:
                raise ValueError(
                    f"Scan binding {index + 1} references unknown {block_id} parameter {parameter!r}"
                )
            if role not in {"axis", "setpoint"}:
                raise ValueError(f"Scan binding {index + 1} has unsupported role {role!r}")
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"Scan binding {index + 1} value must be finite")

            matching_rows = [
                row for row in range(self.sequence_table.rowCount())
                if self.sequence_table.item(row, 1).text() == block_id
                and self.sequence_table.item(row, 0).checkState() == Qt.CheckState.Checked
            ]
            if len(matching_rows) != 1:
                raise ValueError(
                    f"Scan binding {block_id}.{parameter} needs exactly one enabled {block_id} "
                    f"block, found {len(matching_rows)}"
                )
            row = matching_rows[0]
            target = (row, parameter)
            if target in applied_targets:
                raise ValueError(f"duplicate Scan binding for {block_id}.{parameter}")
            applied_targets.add(target)
            if row not in pending_parameters:
                pending_parameters[row] = self._sequence_parameters(row)
            pending_parameters[row][parameter] = float(value)

            if role == "axis":
                start, stop, points = binding.get("start"), binding.get("stop"), binding.get("points")
                if (
                    isinstance(start, bool) or not isinstance(start, (int, float))
                    or isinstance(stop, bool) or not isinstance(stop, (int, float))
                    or not math.isfinite(start) or not math.isfinite(stop) or not start < stop
                ):
                    raise ValueError(f"Scan binding {index + 1} axis range must be finite and increasing")
                if isinstance(points, bool) or not isinstance(points, int) or not 2 <= points <= 1_000_000:
                    raise ValueError(f"Scan binding {index + 1} points must be an integer in [2, 1000000]")
                instance_id = self.sequence_table.item(row, 2).text().strip()
                if not instance_id:
                    raise ValueError(f"block row {row + 1}: instance id cannot be empty")
                pending_axes.append({
                    "block": f"block:{instance_id}",
                    "param": parameter,
                    "start": float(start),
                    "stop": float(stop),
                    "points": points,
                })

        if not pending_axes:
            raise ValueError("optimization result has no axis binding")

        self.sequence_table.blockSignals(True)
        try:
            for row, parameters in pending_parameters.items():
                self._set_sequence_parameters(row, parameters)
        finally:
            self.sequence_table.blockSignals(False)

        axes_model = self.axes_table.model()
        self.axes_table.blockSignals(True); axes_model.blockSignals(True)
        try:
            self.axes_table.setRowCount(0)
            for axis in pending_axes:
                self.add_axis(axis)
        finally:
            axes_model.blockSignals(False); self.axes_table.blockSignals(False)

        optimizer_id = str(result.get("optimizer_id") or "optimizer")
        message = (
            f"Applied {optimizer_id}: {len(applied_targets)} sequence setpoints and "
            f"{len(pending_axes)} Scan axes. Recompile before running."
        )
        self._invalidate_compiled_plan(message)
        self._publish_active_parameters()
        return message

    def set_program_qasm(self, qasm: str) -> None:
        """Receive the single program document owned by Quantum Fullstack."""
        if qasm == self.program_qasm:
            return
        self.program_qasm = qasm
        self._invalidate_compiled_plan(
            "Quantum program changed in Fullstack; recompile this sequence."
        )

    def request_sequence_compile(self) -> bool:
        """Return whether a compile is now on its way; False means no response will come."""
        if self._pending_compile_fingerprint is not None:
            return True
        if self._parameter_workspace_saving:
            return False
        try:
            document = self._active_sequence_document()
            fingerprint = self._compile_input_fingerprint(document)
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "Invalid sequence", str(exc))
            return False
        self.compiled_sequence = None
        self._compiled_fingerprint = None
        self._compiled_revision = None
        self._pending_compile_fingerprint = fingerprint
        self._pending_compile_revision = self._draft_revision
        self.sequence_status.setText("Compiling…")
        self.compile_sequence.setEnabled(False)
        self._refresh_run_button_state()
        body = {
            "profile": self._active_profile_spec(),
            "sequence": document,
        }
        self.compile_sequence_requested.emit(self._attach_workspace_identity(body))
        return True

    def sequence_compiled(self, result: dict[str, Any]) -> None:
        pending_fingerprint = self._pending_compile_fingerprint
        pending_revision = self._pending_compile_revision
        self._pending_compile_fingerprint = None
        self._pending_compile_revision = None
        self.compile_sequence.setEnabled(True)
        try:
            current_fingerprint = self._current_compile_fingerprint()
        except (TypeError, ValueError):
            current_fingerprint = None
        if (
            pending_fingerprint is None
            or pending_revision != self._draft_revision
            or pending_fingerprint != current_fingerprint
        ):
            self.compiled_sequence = None
            self._compiled_fingerprint = None
            self._compiled_revision = None
            self._compiled_addresses = ()
            self.sequence_status.setText("Draft changed while compiling; response discarded. Recompile.")
            self._refresh_run_button_state()
            return
        self.compiled_sequence = result
        self._compiled_fingerprint = pending_fingerprint
        self._compiled_revision = self._draft_revision
        self._compiled_addresses = tuple(
            address for address in result.get("addresses", ())
            if isinstance(address, str) and "." in address
        )
        enabled = sum(1 for block in result.get("blocks", []) if block.get("enabled"))
        self.sequence_status.setText(
            f"Ready · {enabled} blocks · {result['pulses']} pulses · "
            f"{result['duration_us']:.3f} µs · {result['addresses_total']} addresses"
        )
        self._refresh_run_button_state()

    def sequence_rejected(self, message: str) -> None:
        pending_fingerprint = self._pending_compile_fingerprint
        pending_revision = self._pending_compile_revision
        self._pending_compile_fingerprint = None
        self._pending_compile_revision = None
        self.compile_sequence.setEnabled(True)
        self.compiled_sequence = None
        self._compiled_fingerprint = None
        self._compiled_revision = None
        stale = pending_fingerprint is not None and pending_revision != self._draft_revision
        if pending_fingerprint is not None and not stale:
            try:
                stale = pending_fingerprint != self._current_compile_fingerprint()
            except (TypeError, ValueError):
                stale = True
        self.sequence_status.setText(
            "Draft changed while compiling; rejection belongs to the previous draft. Recompile."
            if stale else f"Rejected · {message}"
        )
        self._refresh_run_button_state()

    def _preferred_compiled_address(self) -> str | None:
        for prefix in ("block:", "gate:", "op:", "qubit:", "channel:", "global."):
            found = next((address for address in self._compiled_addresses if address.startswith(prefix)), None)
            if found:
                return found
        return self._compiled_addresses[0] if self._compiled_addresses else None

    def _add_axis_dialog(self) -> None:
        if not self._compiled_addresses:
            self.add_axis()
            return
        selected, ok = QInputDialog.getItem(
            self,
            "Add compiled scan address",
            "Address",
            list(self._compiled_addresses),
            editable=False,
        )
        if not ok:
            return
        self.add_axis(address=str(selected))

    def add_axis(
        self, axis: dict[str, Any] | None = None, *, address: str | None = None,
    ) -> None:
        if axis is None:
            chosen = address or self._preferred_compiled_address()
            if chosen:
                block, separator, parameter = chosen.rpartition(".")
                if separator and block and parameter:
                    axis = {
                        "block": block,
                        "param": parameter,
                        "start": 0,
                        "stop": 1,
                        "points": 21,
                    }
            if axis is None:
                # Legacy host lanes do not compile a schedule and still use this
                # semantic axis.  Program lanes replace it with a compiled address.
                axis = {"block": "raman", "param": "time", "start": 0, "stop": 12, "points": 21}
        row = self.axes_table.rowCount()
        self.axes_table.insertRow(row)
        for column, key in enumerate(("block", "param", "start", "stop", "points")):
            self.axes_table.setItem(row, column, _item(axis.get(key, "")))

    def _remove_selected_axis(self) -> None:
        row = self.axes_table.currentRow()
        if row >= 0:
            self.axes_table.removeRow(row)

    def prepare_circuit_one_shot(self, readout_qubits: list[int]) -> None:
        """Project a compiled circuit's readout into a genuine one-point run.

        The Fullstack compiler is the authority for which qubits are measured.
        This method only projects that validated result into Scan-owned inputs; it
        deliberately does not parse QASM or invent a dummy sweep coordinate.
        """

        if (
            not isinstance(readout_qubits, list)
            or not readout_qubits
            or any(type(qubit) is not int or qubit < 0 for qubit in readout_qubits)
            or len(set(readout_qubits)) != len(readout_qubits)
        ):
            raise ValueError(
                "a circuit one-shot requires unique, non-negative measured qubits"
            )
        snapshot_index = self.analysis.findText("snapshot")
        if snapshot_index < 0:
            raise ValueError("the active catalog does not provide snapshot analysis")

        axes_model = self.axes_table.model()
        previous_qubit_block = self.qubits.blockSignals(True)
        previous_analysis_block = self.analysis.blockSignals(True)
        previous_table_block = self.axes_table.blockSignals(True)
        previous_model_block = axes_model.blockSignals(True)
        try:
            self.qubits.setText(",".join(str(qubit) for qubit in readout_qubits))
            self.analysis.setCurrentIndex(snapshot_index)
            self.axes_table.setRowCount(0)
        finally:
            axes_model.blockSignals(previous_model_block)
            self.axes_table.blockSignals(previous_table_block)
            self.analysis.blockSignals(previous_analysis_block)
            self.qubits.blockSignals(previous_qubit_block)

        self._invalidate_compiled_plan(
            "Circuit one-shot prepared; compile before submitting."
        )
        self._publish_active_parameters()

    def read_axes(self) -> list[dict[str, Any]]:
        axes = []
        for row in range(self.axes_table.rowCount()):
            try:
                axes.append({
                    "block": self.axes_table.item(row, 0).text().strip(),
                    "param": self.axes_table.item(row, 1).text().strip(),
                    "start": float(self.axes_table.item(row, 2).text()),
                    "stop": float(self.axes_table.item(row, 3).text()),
                    "points": int(self.axes_table.item(row, 4).text()),
                })
            except (AttributeError, ValueError) as exc:
                raise ValueError(f"axis row {row + 1} contains an invalid value") from exc
        return axes

    def read_qubits(self) -> list[int]:
        try:
            values = [int(value.strip()) for value in self.qubits.text().split(",") if value.strip()]
        except ValueError as exc:
            raise ValueError("qubits must be comma-separated integers") from exc
        if not values:
            raise ValueError("at least one qubit is required")
        return values

    def _active_axes(self) -> list[dict[str, Any]]:
        value = self._workspace_value(WorkspaceValue.SCAN_AXES, self.read_axes())
        if not isinstance(value, list):
            raise ValueError("active parameter workspace has invalid scan axes")
        if not value and not self._is_program_lane():
            raise ValueError(
                "a normal Scan requires at least one axis; zero axes are reserved "
                "for a compiled QASM circuit one-shot"
            )
        return copy.deepcopy(value)

    def _active_qubits(self) -> list[int]:
        value = self._workspace_value(WorkspaceValue.SCAN_QUBITS, self.read_qubits())
        if not isinstance(value, list) or not value or any(type(item) is not int for item in value):
            raise ValueError("active parameter workspace has invalid scan qubits")
        return list(value)

    def _active_sequence_document(self) -> dict[str, Any]:
        current = self.sequence_document()
        value = self._workspace_value(WorkspaceValue.SEQUENCE_DOCUMENT, current)
        if not isinstance(value, dict):
            raise ValueError("active parameter workspace has invalid sequence document")
        document = copy.deepcopy(value)
        document["qasm"] = self.program_qasm
        document.setdefault("qubits", self._active_qubits())
        document.setdefault("blocks", current["blocks"])
        return document

    def current_scan_document(self, scan_id: str) -> dict[str, Any]:
        document: dict[str, Any] = {
            "id": scan_id,
            "title": scan_id,
            "adapter": self._workspace_value(WorkspaceValue.SCAN_ADAPTER, self.lane.currentData()),
            "analysis": self._workspace_value(
                WorkspaceValue.SCAN_ANALYSIS, self.analysis.currentText()
            ),
            "shots": self._workspace_value(WorkspaceValue.SCAN_SHOTS, self.shots.value()),
            "seed": self._workspace_value(WorkspaceValue.SCAN_SEED, self.seed.value()),
            "axes": self._active_axes(),
        }
        extras = self._workspace_value(
            WorkspaceValue.EXPERIMENT_EXTRAS, self._active_template_extras
        )
        if extras:
            document["extras"] = extras
        if "program" in str(document["adapter"]):
            document.update(
                profile=self._active_profile_spec(), qasm=self.program_qasm,
                sequence=self._active_sequence_document(),
            )
        return document

    def save_local_draft(self) -> None:
        name, ok = QInputDialog.getText(self, "Save scan draft", "Draft name")
        if not ok or not name.strip():
            return
        scan_id = name.strip()
        if any(scan["id"] == scan_id for scan in self.remote_scans):
            QMessageBox.warning(self, "Reserved name", "A server template already uses that ID.")
            return
        try:
            document = self.current_scan_document(scan_id)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid scan", str(exc)); return
        drafts = [scan for scan in self._local_scans() if scan.get("id") != scan_id]
        drafts.append(document)
        self._write_local_scans(drafts)
        self._refresh_templates(scan_id)

    def delete_local_draft(self) -> None:
        selected = next((scan for scan in self.scans if scan["id"] == self.template.currentData()), None)
        if not selected or selected.get("origin") != "local":
            QMessageBox.information(self, "Read-only", "Server templates are read-only.")
            return
        self._write_local_scans([scan for scan in self._local_scans() if scan.get("id") != selected["id"]])
        self._refresh_templates()

    def export_scan(self) -> None:
        try:
            document = self.current_scan_document(str(self.template.currentData() or "scan"))
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid scan", str(exc)); return
        target, _ = QFileDialog.getSaveFileName(self, "Export scan", f"{document['id']}.json", "JSON (*.json)")
        if not target:
            return
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, allow_nan=False, indent=2)


__all__ = ["ScanSequenceMixin"]
