"""Schema-driven control optimization state for Fullstack."""

from __future__ import annotations

from typing import Any

from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QLabel,
    QLineEdit,
    QMessageBox,
    QSpinBox,
    QWidget,
)

from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue


class FullstackControlMixin:
    """Own optimizer compatibility, typed parameters, and stale-result rejection."""
    def _invalidate_control_request(self, *_args: object) -> None:
        self._latest_control_result = None
        self._pending_control_fingerprint = None
        self._pending_control_request_id = None
        if hasattr(self, "apply_control_to_scan"):
            self.apply_control_to_scan.setEnabled(False)

    def _control_input_changed(self, *_args: object) -> None:
        self._invalidate_control_request()
        self._update_optimizer_compatibility()
        self._publish_active_parameters()

    def _optimizer_changed(self) -> None:
        self._invalidate_control_request()
        spec = self._selected_optimizer()
        if not spec:
            return
        self._clear_parameter_form()
        self.optimizer_description.setText(spec["description"])
        for parameter in spec["parameters"]:
            kind = parameter.get("kind")
            choices = parameter.get("choices")
            if choices:
                widget: QWidget = QComboBox()
                for choice in choices:
                    if isinstance(choice, dict):
                        widget.addItem(str(choice.get("label", choice.get("value"))), choice.get("value"))
                    else:
                        widget.addItem(str(choice), choice)
                default_index = widget.findData(parameter.get("default"))
                if default_index >= 0:
                    widget.setCurrentIndex(default_index)
            elif kind == "int":
                widget = QSpinBox()
                widget.setRange(
                    int(parameter.get("minimum", -2_147_483_648)),
                    int(parameter.get("maximum", 2_147_483_647)),
                )
                if parameter.get("default") is not None:
                    widget.setValue(int(parameter["default"]))
            elif kind == "float":
                widget = QDoubleSpinBox()
                widget.setDecimals(8)
                widget.setRange(
                    float(parameter.get("minimum", -1e100)),
                    float(parameter.get("maximum", 1e100)),
                )
                if parameter.get("default") is not None:
                    widget.setValue(float(parameter["default"]))
            elif kind == "bool":
                widget = QCheckBox()
                widget.setChecked(bool(parameter.get("default", False)))
            elif kind == "string":
                widget = QLineEdit(str(parameter.get("default", "")))
            else:
                widget = QLabel(f"Unsupported schema kind: {kind!r}")
                self.unsupported_parameters.append(parameter["parameter_id"])
            widget.setToolTip(parameter.get("description", ""))
            if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                widget.valueChanged.connect(self._control_input_changed)
            elif isinstance(widget, QCheckBox):
                widget.toggled.connect(self._control_input_changed)
            elif isinstance(widget, QComboBox):
                widget.currentIndexChanged.connect(self._control_input_changed)
            elif isinstance(widget, QLineEdit):
                widget.textChanged.connect(self._control_input_changed)
            self.parameter_widgets[parameter["parameter_id"]] = widget
            unit = f" · {parameter['unit']}" if parameter.get("unit") else ""
            self.parameters_layout.addRow(f"{parameter['label']}{unit}", widget)
        self.control_chart.set_series(None)
        self.control_result.setPlainText("Choose parameters and run the optimizer.")
        self._update_optimizer_compatibility()
        self._publish_active_parameters()

    def _update_optimizer_compatibility(self) -> None:
        self._update_profile_notice()
        spec, profile = self._selected_optimizer(), self._selected_profile()
        if not spec or not profile:
            return
        compatible = (
            profile["modality"] in spec["compatible_modalities"]
            and not self.unsupported_parameters
        )
        self.run_control.setEnabled(compatible)
        if self.unsupported_parameters:
            self.optimizer_state.setText("Unsupported schema")
            self.control_result.setPlainText(
                f"Unsupported optimizer parameters: {', '.join(self.unsupported_parameters)}"
            )
        else:
            self.optimizer_state.setText("Ready" if compatible else "Profile mismatch")
        if not compatible and not self.unsupported_parameters:
            self.control_result.setPlainText(
                f"{spec['label']} requires {', '.join(spec['compatible_modalities'])}; "
                f"the selected profile provides {profile['modality']}."
            )

    def _control_body(self) -> dict[str, Any] | None:
        spec = self._selected_optimizer()
        if not spec:
            return None
        parameters: dict[str, Any] = {}
        for name, widget in self.parameter_widgets.items():
            if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                parameters[name] = widget.value()
            elif isinstance(widget, QCheckBox):
                parameters[name] = widget.isChecked()
            elif isinstance(widget, QComboBox):
                parameters[name] = widget.currentData()
            elif isinstance(widget, QLineEdit):
                parameters[name] = widget.text()
            else:
                return None
        active_parameters = self._workspace_value(
            WorkspaceValue.OPTIMIZATION_PARAMETERS, parameters
        )
        return self._attach_workspace_identity({
            "optimizer_id": self._workspace_selection(
                WorkspaceSelection.CONTROL_OPTIMIZER, spec["optimizer_id"]
            ),
            "profile": self._active_profile_spec(),
            "parameters": active_parameters,
        })

    def _optimize_control(self) -> None:
        if self._parameter_workspace_saving:
            return
        body = self._control_body()
        if body is None:
            QMessageBox.warning(self, "Unsupported optimizer schema", "Check the declared parameters.")
            return
        self._invalidate_control_request()
        fingerprint = self._request_fingerprint(body)
        self._control_request_generation += 1
        request_id = self._control_request_generation
        self._pending_control_fingerprint = fingerprint
        self._pending_control_request_id = request_id
        self.optimizer_state.setText("Optimizing")
        self.control_result.setPlainText("Evaluating deterministic software model…")
        self.optimize_control_requested.emit(body, fingerprint, request_id)

    def show_control_result(
        self,
        result: dict[str, Any],
        *,
        request_fingerprint: str,
        request_id: int,
    ) -> None:
        if (
            request_id != self._pending_control_request_id
            or request_fingerprint != self._pending_control_fingerprint
        ):
            return
        current_body = self._control_body()
        current_fingerprint = (
            None if current_body is None else self._request_fingerprint(current_body)
        )
        spec, profile = self._selected_optimizer(), self._selected_profile()
        if (
            current_fingerprint != request_fingerprint
            or spec is None
            or profile is None
            or result.get("optimizer_id") != spec["optimizer_id"]
            or result.get("profile_id") != profile["device_id"]
            or result.get("profile_hash") != self._active_profile_hash()
        ):
            self._invalidate_control_request()
            self.optimizer_state.setText("Stale response discarded")
            self.control_result.setPlainText(
                "The optimizer input or registered profile changed while the request was running."
            )
            return
        self._pending_control_fingerprint = None
        self._pending_control_request_id = None
        self.optimizer_state.setText("Complete")
        self.control_chart.set_series({
            "initial": result["curves"].get("initial", []),
            "optimized": result["curves"].get("optimized", []),
        })
        self.control_result.set_payload({
            "objective": result["objective"],
            "best_parameters": result["best_parameters"],
            "scan_bindings": result.get("scan_bindings", []),
            "metrics": result["metrics"],
            "trace": result["trace"],
            "simulation_model": result["simulation_model"],
            "does_not_prove": result["does_not_prove"],
        })
        bindings = result.get("scan_bindings")
        current_profile = str(self.profile.currentData() or "")
        if (
            isinstance(bindings, list)
            and bindings
            and result.get("profile_id") == current_profile
            and all(isinstance(binding, dict) for binding in bindings)
        ):
            self._latest_control_result = dict(result)
            self.apply_control_to_scan.setEnabled(True)

    def _apply_control_result_to_scan(self) -> None:
        if self._latest_control_result is not None:
            self.apply_optimization_to_scan_requested.emit(dict(self._latest_control_result))

    def show_control_error(
        self,
        message: str,
        *,
        request_fingerprint: str,
        request_id: int,
    ) -> None:
        if (
            request_id != self._pending_control_request_id
            or request_fingerprint != self._pending_control_fingerprint
        ):
            return
        self._invalidate_control_request()
        self.optimizer_state.setText("Rejected")
        self.control_chart.set_series(None)
        self.control_result.setPlainText(f"Optimization rejected: {message}")


__all__ = ["FullstackControlMixin"]
