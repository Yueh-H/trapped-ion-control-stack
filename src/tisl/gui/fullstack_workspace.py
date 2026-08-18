"""Catalog, workspace, profile, and device projection for Fullstack."""

from __future__ import annotations

import copy
from typing import Any

from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QLineEdit,
    QMessageBox,
    QSpinBox,
    QTableWidgetItem,
)

from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue


class FullstackWorkspaceMixin:
    """Own server-catalog projection and editable profile/workspace state."""
    def _profile_changed(self) -> None:
        self._load_profile_inputs()
        self.invalidate_hardware_plan(
            "Device profile changed; PREPARE a new exact hardware plan."
        )
        self._invalidate_compile_preview("Profile changed; auto compile queued.")
        self._schedule_auto_compile()
        self._invalidate_control_request()
        self._invalidate_program_request()
        self._update_optimizer_compatibility()
        profile_id = self.profile.currentData()
        if profile_id:
            self.profile_changed.emit(str(profile_id))
        self._publish_active_parameters()

    def _set_backend_catalog(self, lanes: list[dict[str, Any]]) -> None:
        """List every QASM lane the server declares; never invent or hide one."""
        self.backend_lanes = [
            lane for lane in lanes
            if isinstance(lane, dict)
            and "qasm" in (lane.get("accepted_program_kinds") or [])
        ]
        previous = self.selected_backend() if self.backend.count() else ""
        self.backend.blockSignals(True)
        self.backend.clear()
        for index, lane in enumerate(self.backend_lanes):
            backend_id = str(lane.get("backend_id"))
            claim = str(lane.get("max_claim_level") or "unknown")
            reason = self._backend_unavailable_reason(lane)
            label = f"{backend_id} · {claim}"
            self.backend.addItem(f"{label} · {reason}" if reason else label, backend_id)
            if reason:
                # Keep it visible so the operator can see the lane exists and why it
                # is unavailable, instead of silently shortening the list.
                item = self.backend.model().item(index)
                if item is not None:
                    item.setEnabled(False)
                    item.setToolTip(f"Unavailable from this workspace: {reason}")
        usable = [
            str(lane.get("backend_id"))
            for lane in self.backend_lanes
            if self._backend_is_selectable(lane)
        ]
        # An explicit operator choice survives a registry refresh.
        keep = previous if previous in usable else (usable[0] if usable else "")
        self.backend.setCurrentIndex(self.backend.findData(keep) if keep else -1)
        self.backend.blockSignals(False)
        self._backend_changed()

    @staticmethod
    def _backend_unavailable_reason(lane: dict[str, Any]) -> str:
        """Why neither supported circuit submission path can accept this lane."""

        submission = str(lane.get("submission_path") or "")
        public = bool(lane.get("synthetic")) and not lane.get(
            "requires_human_approval"
        ) and (not submission or submission.endswith("/runs"))
        physical = submission.endswith("/hardware/runs/prepare") and (
            not lane.get("synthetic") or bool(lane.get("requires_human_approval"))
        )
        if public or physical:
            return ""
        if lane.get("requires_human_approval"):
            return "requires human approval but exposes no supported PREPARE path"
        return "unsupported submission policy"

    @classmethod
    def _backend_is_selectable(cls, lane: dict[str, Any]) -> bool:
        return not cls._backend_unavailable_reason(lane)

    def selected_backend(self) -> str:
        return str(self.backend.currentData() or "")

    def _backend_changed(self, *_args: object) -> None:
        if not hasattr(self, "backend_notice"):
            return
        backend_id = self.selected_backend()
        lane = next(
            (
                item for item in self.backend_lanes
                if str(item.get("backend_id")) == backend_id
            ),
            None,
        )
        if lane is None:
            self.backend_notice.setText(
                "No execution backend accepts a QASM program on the public run path."
            )
            self._hardware_backend_changed()
            return
        physical = self.backend_uses_hardware_control()
        self.backend_notice.setText(
            f"{lane.get('summary', '')} · highest claim: "
            f"{lane.get('max_claim_level', 'unknown')} · "
            f"{'PREPARE + one-time approval' if physical else 'synthetic public run'}"
        )
        self._hardware_backend_changed()

    def set_catalog(self, payload: dict[str, Any]) -> None:
        self._catalog_ready = False
        self._auto_compile_timer.stop()
        self._set_backend_catalog(list(payload.get("lanes") or []))
        previous_hashes = {
            str(profile.get("device_id")): profile.get("sha256") for profile in self.profiles
        }
        previous_drafts = copy.deepcopy(self.profile_drafts)
        previous_dirty = set(self._dirty_profile_drafts)
        self.profiles = list(payload["profiles"])
        raw_profile_definitions = payload.get("profile_details", {})
        self.profile_definitions = {
            str(profile_id): copy.deepcopy(definition)
            for profile_id, definition in raw_profile_definitions.items()
            if isinstance(definition, dict)
        }
        self.profile_drafts = copy.deepcopy(self.profile_definitions)
        self._dirty_profile_drafts.clear()
        current_hashes = {
            str(profile.get("device_id")): profile.get("sha256") for profile in self.profiles
        }
        for profile_id in previous_dirty:
            if (
                profile_id in self.profile_drafts
                and profile_id in previous_drafts
                and current_hashes.get(profile_id) == previous_hashes.get(profile_id)
            ):
                self.profile_drafts[profile_id] = previous_drafts[profile_id]
                self._dirty_profile_drafts.add(profile_id)
        self.devices = list(payload["devices"].get("devices", []))
        self.optimizers = list(payload["control_optimizers"])
        self.automation_blocks = list(payload.get("automation_blocks", []))
        self.automation_profiles = list(payload.get("automation_profiles", []))
        self.autocalibration_recipes = list(payload.get("autocalibration_recipes", []))

        self.profile.clear()
        for profile in self.profiles:
            self.profile.addItem(profile["device_id"].replace("-", " ").title(), profile["device_id"])

        self.device.blockSignals(True)
        self.device.clear()
        for device in self.devices:
            self.device.addItem(device["device_id"].replace("_", " ").title(), device["device_id"])
        self.device.blockSignals(False)

        self.optimizer.clear()
        for optimizer in self.optimizers:
            self.optimizer.addItem(optimizer["label"], optimizer["optimizer_id"])

        self.automation_profile.clear()
        for profile in self.automation_profiles:
            self.automation_profile.addItem(profile["label"], profile["profile_id"])
        self.autocal_recipe.clear()
        for recipe in self.autocalibration_recipes:
            self.autocal_recipe.addItem(
                recipe["recipe_id"].replace("_", " ").title(), recipe["recipe_id"]
            )
        graph = payload.get("autocalibration_graph", {})
        self.autocal_result.set_graph({
            "graph": graph,
            "writeback": "disabled without server-side trusted-real evidence",
        })
        self.set_autocalibration_targets(
            list(graph.get("nodes", [])) if isinstance(graph, dict) else []
        )
        # Best-effort status for the current selectors through the same guarded request
        # path as the button (a failure lands in the summary label, never in bootstrap),
        # without stealing focus from the input page.
        self._request_autocalibration_status(focus=False)

        pass_ids = payload["descriptor"].get("schemas", {}).get("optimization_request", {}).get("passes", [])
        for checkbox in self.pass_checks:
            checkbox.deleteLater()
        self.pass_checks = []
        for pass_id in pass_ids:
            checkbox = QCheckBox(pass_id.replace("_", " ").title())
            checkbox.setChecked(True); checkbox.setProperty("pass_id", pass_id)
            checkbox.toggled.connect(self._invalidate_program_request)
            self.passes_layout.addWidget(checkbox); self.pass_checks.append(checkbox)
        self.passes_layout.addStretch()
        self._optimizer_changed()
        self._request_device_detail()
        self._update_profile_notice()
        self._load_profile_inputs()
        self._automation_profile_changed()
        for profile_id in sorted(self._dirty_profile_drafts):
            self.profile_inputs_changed.emit(
                profile_id, copy.deepcopy(self.profile_drafts[profile_id]),
            )
        # Catalog population can focus an editor or result child while these
        # workspaces are hidden. Make the first operator visit deterministic.
        self.automation_sections.setCurrentWidget(self.automation_input_page)
        self.autocal_sections.setCurrentWidget(self.autocal_input_page)
        self._catalog_ready = True
        self._schedule_auto_compile()

    def parameter_workspace_patch(self) -> dict[str, dict[str, Any]]:
        """Return the complete valid Fullstack-owned active input namespace."""

        profile_id = str(self.profile.currentData() or "")
        profile_spec = self.profile_drafts.get(profile_id)
        if profile_spec is None:
            profile_spec = self.profile_definitions.get(profile_id)
        if not isinstance(profile_spec, dict):
            raise ValueError("selected device profile has no complete registered definition")

        automation_parameters = self.automation_parameter_form.values()
        optimizer_parameters: dict[str, Any] = {}
        for name, widget in self.parameter_widgets.items():
            if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                optimizer_parameters[name] = widget.value()
            elif isinstance(widget, QCheckBox):
                optimizer_parameters[name] = widget.isChecked()
            elif isinstance(widget, QComboBox):
                optimizer_parameters[name] = widget.currentData()
            elif isinstance(widget, QLineEdit):
                optimizer_parameters[name] = widget.text()
            else:
                raise ValueError(f"unsupported optimizer parameter widget for {name}")
        return {
            "selection": {
                WorkspaceSelection.DEVICE_PROFILE: profile_id,
                WorkspaceSelection.AUTOMATION_PROFILE: str(
                    self.automation_profile.currentData() or ""
                ),
                WorkspaceSelection.CONTROL_OPTIMIZER: str(self.optimizer.currentData() or ""),
                WorkspaceSelection.AUTOCAL_RECIPE: str(self.autocal_recipe.currentData() or ""),
            },
            "values": {
                WorkspaceValue.CIRCUIT_SHOTS: self.circuit_shots.value(),
                WorkspaceValue.DEVICE_PROFILE: copy.deepcopy(profile_spec),
                WorkspaceValue.AUTOMATION_PARAMETERS: automation_parameters,
                WorkspaceValue.OPTIMIZATION_PARAMETERS: optimizer_parameters,
                WorkspaceValue.AUTOCAL_RUN_ID: self.autocal_run_id.text().strip(),
                WorkspaceValue.PROGRAM_PASSES: [
                    str(check.property("pass_id"))
                    for check in self.pass_checks if check.isChecked()
                ],
            },
        }

    def _publish_active_parameters(self, *_args: object) -> None:
        if self._applying_parameter_workspace or not self._catalog_ready:
            return
        try:
            patch = self.parameter_workspace_patch()
        except (TypeError, ValueError) as exc:
            self.parameter_workspace_valid_changed.emit(False, str(exc))
            return
        self.parameter_workspace_valid_changed.emit(True, "")
        self.active_parameters_changed.emit(patch)

    def apply_parameter_workspace(self, snapshot: dict[str, Any]) -> None:
        """Project one server-owned active snapshot into every Fullstack input form."""

        values = snapshot.get("values", {})
        selection = snapshot.get("selection", {})
        if not isinstance(values, dict) or not isinstance(selection, dict):
            raise ValueError("parameter workspace requires values and selection objects")
        self._parameter_workspace = copy.deepcopy(snapshot)
        self._applying_parameter_workspace = True
        try:
            profile_id = selection.get(WorkspaceSelection.DEVICE_PROFILE)
            if isinstance(profile_id, str):
                index = self.profile.findData(profile_id)
                if index >= 0:
                    self.profile.setCurrentIndex(index)
                profile_spec = values.get(WorkspaceValue.DEVICE_PROFILE)
                if isinstance(profile_spec, dict) and profile_spec.get("device_id") == profile_id:
                    self.profile_drafts[profile_id] = copy.deepcopy(profile_spec)
                    self._dirty_profile_drafts.add(profile_id)
                    self._load_profile_inputs()

            automation_id = selection.get(WorkspaceSelection.AUTOMATION_PROFILE)
            if isinstance(automation_id, str):
                index = self.automation_profile.findData(automation_id)
                if index >= 0:
                    self.automation_profile.setCurrentIndex(index)
                    self._automation_profile_changed()
                    profile = self._selected_automation_profile()
                    if isinstance(profile, dict) and isinstance(
                        values.get(WorkspaceValue.AUTOMATION_PARAMETERS), dict
                    ):
                        parameters = copy.deepcopy(list(profile.get("parameters", [])))
                        for parameter in parameters:
                            if parameter.get("kind") == "json" and not isinstance(parameter.get("schema"), dict):
                                parameter["schema"] = self._automation_nested_schema(
                                    profile, str(parameter.get("parameter_id", ""))
                                )
                        self.automation_parameter_form.set_parameters(
                            parameters, values[WorkspaceValue.AUTOMATION_PARAMETERS]
                        )
                        self.automation_parameter_widgets = dict(
                            self.automation_parameter_form.editors
                        )

            optimizer_id = selection.get(WorkspaceSelection.CONTROL_OPTIMIZER)
            if isinstance(optimizer_id, str):
                index = self.optimizer.findData(optimizer_id)
                if index >= 0:
                    self.optimizer.setCurrentIndex(index)
                    self._optimizer_changed()
                    optimizer_values = values.get(WorkspaceValue.OPTIMIZATION_PARAMETERS, {})
                    if isinstance(optimizer_values, dict):
                        for name, value in optimizer_values.items():
                            widget = self.parameter_widgets.get(str(name))
                            if isinstance(widget, (QSpinBox, QDoubleSpinBox)):
                                widget.setValue(value)
                            elif isinstance(widget, QCheckBox):
                                widget.setChecked(bool(value))
                            elif isinstance(widget, QComboBox):
                                value_index = widget.findData(value)
                                if value_index >= 0:
                                    widget.setCurrentIndex(value_index)
                            elif isinstance(widget, QLineEdit):
                                widget.setText(str(value))

            recipe_id = selection.get(WorkspaceSelection.AUTOCAL_RECIPE)
            if isinstance(recipe_id, str):
                index = self.autocal_recipe.findData(recipe_id)
                if index >= 0:
                    self.autocal_recipe.setCurrentIndex(index)
                else:
                    # The stored recipe is not in the current catalog: show *no* selection
                    # rather than silently pointing at the first item while a stale id
                    # would be sent.
                    self.autocal_recipe.setCurrentIndex(-1)
            if isinstance(values.get(WorkspaceValue.AUTOCAL_RUN_ID), str):
                self.autocal_run_id.setText(values[WorkspaceValue.AUTOCAL_RUN_ID])

            passes = values.get(WorkspaceValue.PROGRAM_PASSES)
            if isinstance(passes, list) and all(isinstance(item, str) for item in passes):
                selected_passes = set(passes)
                for checkbox in self.pass_checks:
                    checkbox.setChecked(str(checkbox.property("pass_id")) in selected_passes)
            circuit_shots = values.get(
                WorkspaceValue.CIRCUIT_SHOTS,
                values.get(WorkspaceValue.SCAN_SHOTS),
            )
            if type(circuit_shots) is int and 1 <= circuit_shots <= 10_000_000:
                self.circuit_shots.setValue(circuit_shots)
        finally:
            self._applying_parameter_workspace = False

        self.profile_input_status.setText(
            f"Central workspace revision {snapshot.get('revision')} · active snapshot"
        )
        self._invalidate_compile_preview("Central parameters changed; auto compile queued.")
        self._invalidate_program_request()
        self._invalidate_control_request()
        self._invalidate_automation_plan()
        self.invalidate_hardware_plan(
            "Central parameters changed; PREPARE a new exact hardware plan."
        )
        self.autocal_result.candidate.setPlainText(
            "Central parameters changed; preview this candidate again."
        )
        self._schedule_auto_compile()

    def set_parameter_workspace_saving(self, saving: bool) -> None:
        """Prevent actions from racing an editor change into the active snapshot."""

        self._parameter_workspace_saving = saving
        if saving:
            self._auto_compile_timer.stop()
        for button in (
            self.compile_button,
            self.optimize_program,
            self.compile_automation,
            self.preview_autocalibration,
        ):
            button.setEnabled(not saving)
        if saving:
            self.run_control.setEnabled(False)
            self.execute_automation.setEnabled(False)
            self.profile_input_status.setText(
                "Saving editor changes to the central Parameter Workspace…"
            )
        else:
            self._update_optimizer_compatibility()
            self._schedule_auto_compile()

    def _workspace_value(self, key: str, fallback: Any) -> Any:
        if self._parameter_workspace is None:
            return fallback
        values = self._parameter_workspace.get("values", {})
        return copy.deepcopy(values.get(key, fallback)) if isinstance(values, dict) else fallback

    def _workspace_selection(self, key: str, fallback: Any) -> Any:
        if self._parameter_workspace is None:
            return fallback
        selection = self._parameter_workspace.get("selection", {})
        return copy.deepcopy(selection.get(key, fallback)) if isinstance(selection, dict) else fallback

    def select_profile(self, profile_id: str) -> None:
        index = self.profile.findData(profile_id)
        if index >= 0 and index != self.profile.currentIndex():
            self.profile.setCurrentIndex(index)

    def _selected_profile(self) -> dict[str, Any] | None:
        return next((profile for profile in self.profiles if profile["device_id"] == self.profile.currentData()), None)

    def _active_profile_spec(self) -> str | dict[str, Any]:
        workspace_profile = self._workspace_value(WorkspaceValue.DEVICE_PROFILE, None)
        if isinstance(workspace_profile, dict):
            return workspace_profile
        profile_id = str(self.profile.currentData() or "")
        draft = self.profile_drafts.get(profile_id)
        return (
            copy.deepcopy(draft)
            if draft is not None and profile_id in self._dirty_profile_drafts
            else profile_id
        )

    def _active_profile_hash(self) -> str | None:
        spec = self._active_profile_spec()
        if isinstance(spec, dict):
            return self._request_fingerprint(spec)
        profile = self._selected_profile()
        return None if profile is None else str(profile.get("sha256") or "")

    @staticmethod
    def _parameter_unit(name: str) -> str:
        lowered = name.lower()
        if lowered.endswith("_t_per_m"):
            return "T/m"
        for suffix, unit in (
            ("_khz", "kHz"), ("_mhz", "MHz"), ("_hz", "Hz"), ("_us", "µs"),
        ):
            if lowered.endswith(suffix):
                return unit
        if "amplitude" in lowered or lowered == "pm_depth":
            return "normalized"
        return "—"

    def _add_profile_parameter(
        self,
        scope: str,
        name: str,
        value: object,
        *,
        path: tuple[object, ...] | None = None,
    ) -> None:
        row = self.profile_parameter_table.rowCount()
        self.profile_parameter_table.insertRow(row)
        self.profile_parameter_table.setItem(row, 0, QTableWidgetItem(scope))
        self.profile_parameter_table.setItem(row, 1, QTableWidgetItem(name))
        self.profile_parameter_table.setItem(row, 3, QTableWidgetItem(self._parameter_unit(name)))
        if path is None:
            self.profile_parameter_table.setItem(row, 2, QTableWidgetItem(str(value or "—")))
            return
        editor = QDoubleSpinBox()
        editor.setDecimals(9)
        editor.setRange(-1e100, 1e100)
        editor.setStepType(QAbstractSpinBox.StepType.AdaptiveDecimalStepType)
        editor.setKeyboardTracking(False)
        editor.setValue(float(value))
        editor.setAccessibleName(f"{scope} {name}")
        editor.valueChanged.connect(
            lambda updated, parameter_path=path: self._profile_parameter_changed(
                parameter_path, updated,
            )
        )
        self.profile_parameter_widgets[path] = editor
        self.profile_parameter_table.setCellWidget(row, 2, editor)

    def _load_profile_inputs(self) -> None:
        if not hasattr(self, "profile_parameter_table"):
            return
        self._loading_profile_inputs = True
        self.profile_parameter_table.setRowCount(0)
        self.profile_parameter_widgets = {}
        profile_id = str(self.profile.currentData() or "")
        summary = self._selected_profile()
        draft = self.profile_drafts.get(profile_id)
        self.input_device_id.setText(profile_id or "—")
        self.input_modality.setText(str((draft or summary or {}).get("modality", "—")))
        self.input_addressing.setText(str((draft or summary or {}).get("addressing", "—")))
        self.input_scope.setText(str((draft or summary or {}).get("laser_free_scope", "—")))
        if draft is None:
            for name, value in sorted((summary or {}).get("globals", {}).items()):
                self._add_profile_parameter("Global", str(name), value)
            for channel in (summary or {}).get("channels", []):
                self._add_profile_parameter(
                    f"Channel · {channel.get('name', 'unnamed')}",
                    "carrier_hz", channel.get("carrier_hz", 0.0),
                )
            self.profile_notes.setText("\n".join((summary or {}).get("notes", [])) or "No scope notes.")
            self.profile_input_status.setText(
                "Registered summary only · full input contract unavailable"
            )
            self.reset_profile_inputs.setEnabled(False)
            self._loading_profile_inputs = False
            return

        for name, value in sorted(draft.get("globals", {}).items()):
            self._add_profile_parameter(
                "Global", str(name), value, path=("globals", str(name)),
            )
        for index, channel in enumerate(draft.get("channels", [])):
            scope = f"Channel · {channel.get('name', index)}"
            self._add_profile_parameter(scope, "role", channel.get("role"))
            self._add_profile_parameter(scope, "device", channel.get("device"))
            for name in ("carrier_hz", "max_amplitude"):
                self._add_profile_parameter(
                    scope, name, channel.get(name, 0.0),
                    path=("channels", index, name),
                )
        for index, qubit in enumerate(draft.get("qubits", [])):
            scope = f"Qubit · q{qubit.get('qubit', index)}"
            for name, value in sorted(qubit.get("values", {}).items()):
                self._add_profile_parameter(
                    scope, str(name), value,
                    path=("qubits", index, "values", str(name)),
                )
        self.profile_notes.setText("\n".join(draft.get("notes", [])) or "No scope notes.")
        dirty = profile_id in self._dirty_profile_drafts
        self.profile_input_status.setText(
            "Session override · not persisted · included in Fullstack and Scan requests"
            if dirty else "Registered baseline · editable session override ready"
        )
        self.reset_profile_inputs.setEnabled(dirty)
        self._loading_profile_inputs = False

    def _profile_parameter_changed(self, path: tuple[object, ...], value: float) -> None:
        if self._loading_profile_inputs:
            return
        profile_id = str(self.profile.currentData() or "")
        draft = self.profile_drafts.get(profile_id)
        if draft is None:
            return
        target: Any = draft
        for component in path[:-1]:
            target = target[component]
        target[path[-1]] = float(value)
        self._dirty_profile_drafts.add(profile_id)
        self.profile_inputs_changed.emit(profile_id, copy.deepcopy(draft))
        self.profile_input_status.setText(
            "Session override · not persisted · API validation queued"
        )
        self.reset_profile_inputs.setEnabled(True)
        self._update_profile_notice()
        self.invalidate_hardware_plan(
            "Profile input changed; PREPARE a new exact hardware plan."
        )
        self._invalidate_compile_preview("Input parameters changed; auto compile queued.")
        self._schedule_auto_compile()
        self._invalidate_control_request()
        self._invalidate_program_request()
        self._publish_active_parameters()

    def _reset_profile_inputs(self) -> None:
        profile_id = str(self.profile.currentData() or "")
        registered = self.profile_definitions.get(profile_id)
        if registered is None:
            return
        self.profile_drafts[profile_id] = copy.deepcopy(registered)
        self._dirty_profile_drafts.discard(profile_id)
        self.profile_inputs_changed.emit(profile_id, None)
        self._load_profile_inputs()
        self._update_profile_notice()
        self.invalidate_hardware_plan(
            "Registered profile inputs restored; PREPARE a new exact hardware plan."
        )
        self._invalidate_compile_preview("Registered input parameters restored; auto compile queued.")
        self._schedule_auto_compile()
        self._invalidate_control_request()
        self._invalidate_program_request()
        self._publish_active_parameters()

    def _update_profile_notice(self) -> None:
        profile = self._selected_profile()
        if profile:
            draft_status = (
                " · Fullstack input draft active"
                if str(profile["device_id"]) in self._dirty_profile_drafts else ""
            )
            self.profile_notice.setText(
                f"{profile['modality']} · {profile['addressing']} addressing · "
                f"laser-free scope: {profile['laser_free_scope']}{draft_status}"
            )

    def _request_device_detail(self) -> None:
        name = self.device.currentData()
        if name:
            self.device_detail = None
            self.method.clear()
            self.device_args.set_parameters([])
            self.device_parameter_widgets = {}
            self.device_schema.setPlainText(f"Loading schema for {name}…")
            self.resolve_device_requested.emit(str(name))

    def show_device_detail(
        self, detail: dict[str, Any], *, requested_name: str | None = None,
    ) -> None:
        if requested_name is not None and requested_name != str(self.device.currentData()):
            return
        self.device_detail = detail
        self.device_schema.set_payload(detail)
        self.method.blockSignals(True)
        self.method.clear()
        for method in detail["spec"]["methods"]:
            self.method.addItem(method["name"].replace("_", " ").title(), method["name"])
        self.method.blockSignals(False)
        self._method_changed()

    def _method_changed(self) -> None:
        if not self.device_detail:
            return
        method = next(
            (item for item in self.device_detail["spec"]["methods"] if item["name"] == self.method.currentData()),
            None,
        )
        if not method:
            return
        self.device_args.set_parameters(list(method.get("parameters", [])))
        self.device_parameter_widgets = dict(self.device_args.editors)
        self.invoke_device_button.setEnabled(not self.device_args.unsupported)

    def _invoke_device(self) -> None:
        if self.device_detail is None or not self.method.currentData():
            QMessageBox.warning(
                self, "Device schema pending", "Wait for the selected endpoint schema to load."
            )
            return
        try:
            kwargs = self.device_args.values()
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "Invalid arguments", str(exc)); return
        self.invoke_device_requested.emit(str(self.device.currentData()), str(self.method.currentData()), kwargs)

    def show_device_result(self, result: dict[str, Any]) -> None:
        self.device_result.set_payload(result)


__all__ = ["FullstackWorkspaceMixin"]
