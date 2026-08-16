"""Catalog, profile, template, and parameter-workspace projection for Scan."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from PyQt6.QtCore import Qt

from ..contracts import PARAMETER_WORKSPACE_REFERENCE_FIELD, PLUGIN_PARAMETERS_KEY
from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue


class ScanWorkspaceMixin:
    """Own Scan input state while leaving widget composition to the layout mixin."""
    def _lane_record(self, backend_id: str) -> dict[str, Any] | None:
        for lane in self.lanes:
            if isinstance(lane, dict) and str(lane.get("backend_id")) == backend_id:
                return lane
        return None

    def select_experiment_profile(self, profile_id: str) -> bool:
        """Select one server-owned profile even when Quick Open is filtering it."""

        if type(profile_id) is not str or not profile_id.strip():
            return False
        if self.profile_search.text():
            blocked = self.profile_search.blockSignals(True)
            self.profile_search.clear()
            self.profile_search.blockSignals(blocked)
        self._refresh_templates(select_id=profile_id)
        return self.template.currentData() == profile_id

    def _lane_accepts_program(self, backend_id: str) -> bool:
        """Read the catalog's declared program kinds; never guess from the id.

        Only ``qasm`` counts: ``installed_script`` and ``backend_ref`` lanes take a
        different program document and must not receive the Fullstack QASM.
        """
        lane = self._lane_record(backend_id)
        if lane is None:
            return False
        kinds = lane.get("accepted_program_kinds")
        # AdapterCapability defaults to ("none",); an undeclared lane is not one.
        return isinstance(kinds, list) and any(str(kind) == "qasm" for kind in kinds)

    def _lane_uses_public_run_path(self, backend_id: str) -> bool:
        """Public RunManager.submit rejects approval-gated and non-synthetic lanes."""
        lane = self._lane_record(backend_id)
        if lane is None:
            return False
        return bool(lane.get("synthetic")) and not lane.get("requires_human_approval")

    def _lane_uses_hardware_control(self, backend_id: str) -> bool:
        """Return whether the catalog routes this lane through PREPARE/START."""

        lane = self._lane_record(backend_id)
        if lane is None:
            return False
        submission = str(lane.get("submission_path") or "")
        return submission.endswith("/hardware/runs/prepare") and (
            not lane.get("synthetic")
            or bool(lane.get("requires_human_approval"))
        )

    def active_lane_id(self) -> str:
        """The backend id a run submitted right now would carry."""
        return self._active_lane_id()

    def _active_lane_id(self) -> str:
        return str(
            self._workspace_value(WorkspaceValue.SCAN_ADAPTER, self.lane.currentData() or "")
        )

    def _is_program_lane(self) -> bool:
        return self._lane_accepts_program(self._active_lane_id())

    def program_lane_selected(self) -> bool:
        """Report whether the active lane carries the Fullstack program document."""
        return self._is_program_lane()

    def program_lane_ready(self) -> bool:
        """Accept the lane only if it takes QASM *and* the public run path allows it."""
        lane = self._active_lane_id()
        return self._lane_accepts_program(lane) and self._lane_uses_public_run_path(lane)

    def hardware_program_lane_ready(self) -> bool:
        """Accept a QASM lane only through the approval-gated hardware boundary."""

        lane = self._active_lane_id()
        return self._lane_accepts_program(lane) and self._lane_uses_hardware_control(lane)

    def select_lane(self, backend_id: str) -> bool:
        """Move Scan onto a named backend; refuse ids the public run path cannot use."""
        if not self._lane_accepts_program(backend_id):
            return False
        if not self._lane_uses_public_run_path(backend_id):
            return False
        if self._active_lane_id() == backend_id:
            return True
        index = self.lane.findData(backend_id)
        if index < 0:
            return False
        self.lane.setCurrentIndex(index)
        return True

    def select_program_lane(self) -> bool:
        """Move the Scan lane onto a program-accepting backend; report whether one exists."""
        if self._is_program_lane() and self._lane_uses_public_run_path(
            self._active_lane_id()
        ):
            return True
        for lane in self.lanes:
            backend_id = str(lane.get("backend_id"))
            if not self._lane_accepts_program(backend_id):
                continue
            if not self._lane_uses_public_run_path(backend_id):
                continue
            index = self.lane.findData(backend_id)
            if index >= 0:
                self.lane.setCurrentIndex(index)
                return True
        return False

    def select_hardware_program_lane(self, backend_id: str) -> bool:
        """Select one explicit physical QASM lane without enabling public submit."""

        if not self._lane_accepts_program(backend_id):
            return False
        if not self._lane_uses_hardware_control(backend_id):
            return False
        if self._active_lane_id() == backend_id:
            return True
        index = self.lane.findData(backend_id)
        if index < 0:
            return False
        self.lane.setCurrentIndex(index)
        return True

    def compiled_plan_is_current(self) -> bool:
        """Report whether the compiled sequence still matches the active inputs."""
        return self._compiled_plan_is_current()

    def sequence_compile_in_flight(self) -> bool:
        return self._pending_compile_fingerprint is not None

    def _compile_input_fingerprint(self, document: dict[str, Any]) -> str:
        """Hash the exact profile + sequence inputs sent to the compile endpoint."""
        canonical: dict[str, Any] = {
            "profile": self._active_profile_spec(),
            "qasm": str(document["qasm"]),
            "qubits": list(document["qubits"]),
            "blocks": list(document["blocks"]),
        }
        workspace = self._workspace_identity()
        if workspace is not None:
            canonical[PARAMETER_WORKSPACE_REFERENCE_FIELD] = workspace
        encoded = json.dumps(
            canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _current_compile_fingerprint(self) -> str:
        return self._compile_input_fingerprint(self._active_sequence_document())

    def _compiled_plan_is_current(self) -> bool:
        if (
            self.compiled_sequence is None
            or self._compiled_fingerprint is None
            or self._compiled_revision != self._draft_revision
        ):
            return False
        try:
            return self._compiled_fingerprint == self._current_compile_fingerprint()
        except (TypeError, ValueError):
            return False

    def _refresh_run_button_state(self) -> None:
        if not hasattr(self, "run_button"):
            return
        locked = self._submission_in_progress or self.stop_button.isEnabled()
        enabled = (
            self._parameter_workspace_valid
            and not locked
            and self._lane_uses_public_run_path(self._active_lane_id())
            and (not self._is_program_lane() or self._compiled_plan_is_current())
        )
        self.run_button.setEnabled(enabled)
        self.control_state_changed.emit(enabled, locked)

    def request_emergency_stop(self) -> str:
        """Request software termination without pretending to be a hardware interlock."""
        if self.current_run_id:
            self.request_stop()
            self.run_state.setText("EMERGENCY STOP requested · awaiting point boundary")
            return "requested"
        if self._submission_in_progress:
            self.run_state.setText("EMERGENCY STOP armed · awaiting run ID")
            return "awaiting_run_id"
        return "idle"

    def _invalidate_compiled_plan(self, message: str, *, clear_addresses: bool = True) -> None:
        self._draft_revision += 1
        self.compiled_sequence = None
        self._compiled_fingerprint = None
        self._compiled_revision = None
        if clear_addresses:
            self._compiled_addresses = ()
        if hasattr(self, "sequence_status"):
            self.sequence_status.setText(message)
        self._refresh_run_button_state()

    def _axis_draft_changed(self) -> None:
        # Axes are not compiler inputs, but editing them invalidates the operator's
        # acknowledgement of the preview.  Keep the address catalog so another axis
        # can still be selected from the same schedule before recompiling.
        self._invalidate_compiled_plan(
            "Scan axes changed; recompile before running.", clear_addresses=False,
        )
        self._publish_active_parameters()

    def _profile_selection_changed(self, _index: int) -> None:
        self._update_profile_details()
        self._invalidate_compiled_plan("Profile changed; recompile this sequence.")
        profile_id = str(self.profile.currentData() or "")
        if profile_id:
            self.profile_changed.emit(profile_id)
        self._publish_active_parameters()

    def _lane_selection_changed(self, _index: int) -> None:
        # A plugin lane whose schema has an unfilled required parameter raises here.
        # This runs inside a Qt slot, so it must fail closed rather than escape.
        try:
            self._refresh_plugin_arguments()
        except ValueError as exc:
            self._update_lane_notice()
            self._parameter_workspace_valid = False
            self.parameter_workspace_valid_changed.emit(False, str(exc))
            self._refresh_run_button_state()
            return
        self._update_lane_notice()
        self._refresh_run_button_state()
        self._publish_active_parameters()

    def select_profile(self, profile_id: str) -> bool:
        """Select a registered profile by stable id; return whether it exists."""
        index = self.profile.findData(profile_id)
        if index < 0:
            return False
        self.profile.setCurrentIndex(index)
        return True

    def _active_profile_spec(self) -> str | dict[str, Any]:
        profile_id = str(self.profile.currentData() or "")
        draft = self.profile_drafts.get(profile_id)
        return copy.deepcopy(draft) if draft is not None else profile_id

    def _active_profile_hash(self) -> str | None:
        spec = self._active_profile_spec()
        if isinstance(spec, dict):
            encoded = json.dumps(
                spec, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            return hashlib.sha256(encoded).hexdigest()
        profile = next(
            (item for item in self.profiles if item.get("device_id") == spec), None,
        )
        return None if profile is None else str(profile.get("sha256") or "")

    def set_profile_draft(self, profile_id: str, draft: object) -> None:
        if draft is None:
            self.profile_drafts.pop(profile_id, None)
        elif isinstance(draft, dict) and draft.get("device_id") == profile_id:
            self.profile_drafts[profile_id] = copy.deepcopy(draft)
        else:
            raise ValueError("profile draft must be None or match its registered device_id")
        if str(self.profile.currentData() or "") == profile_id:
            self._update_profile_details()
            self._invalidate_compiled_plan(
                "Fullstack input parameters changed; recompile this sequence."
            )

    def set_catalog(self, payload: dict[str, Any]) -> None:
        self.lanes = list(payload["lanes"])
        plugin_items = payload.get("plugins", {}).get("plugins", [])
        self.plugins = {
            str(item["plugin_id"]): copy.deepcopy(item)
            for item in plugin_items
            if isinstance(item, dict) and item.get("plugin_id")
        }
        self.profiles = list(payload["profiles"])
        self.profile_drafts.clear()
        self.remote_scans = list(payload["scans"])
        self.blocks = list(payload["blocks"])

        registered_analyses = (
            payload.get("descriptor", {}).get("schemas", {})
            .get("run_request", {}).get("registered_analyses", [])
        )
        if isinstance(registered_analyses, list) and registered_analyses:
            current_analysis = self.analysis.currentText()
            self.analysis.clear()
            self.analysis.addItems(str(name) for name in registered_analyses)
            if current_analysis in registered_analyses:
                self.analysis.setCurrentText(current_analysis)
        registered_models = (
            payload.get("descriptor", {}).get("schemas", {})
            .get("run_request", {}).get("synthetic_models", [])
        )
        self.synthetic_models = {
            str(model["model_id"]): copy.deepcopy(model)
            for model in registered_models
            if isinstance(model, dict) and model.get("model_id")
        }

        self.lane.clear()
        for lane in self.lanes:
            self.lane.addItem(lane["backend_id"].replace("_", " ").title(), lane["backend_id"])
        preferred = self.lane.findData("artiq_program")
        self.lane.setCurrentIndex(preferred if preferred >= 0 else 0)

        self.profile.clear()
        for profile in self.profiles:
            self.profile.addItem(profile["device_id"].replace("-", " ").title(), profile["device_id"])
        self._update_profile_details()

        if not self.sequence_table.rowCount():
            defaults = sorted(
                (block for block in self.blocks if block.get("include_in_default")),
                key=lambda block: block.get("default_order", 0),
            )
            for block in defaults:
                self.add_sequence_block(block["block_id"], block["block_id"], {}, True)
        if not self.axes_table.rowCount():
            self.add_axis()
        self._refresh_templates()
        self._refresh_plugin_arguments(
            self._active_template_extras.get(PLUGIN_PARAMETERS_KEY)
        )
        self._update_lane_notice()
        self._refresh_run_button_state()

    def parameter_workspace_patch(self) -> dict[str, dict[str, Any]]:
        """Return the complete valid Scan-owned namespace from current editors."""

        self._capture_plugin_arguments()
        axes = self.read_axes()
        draft_lane = str(self.lane.currentData() or "")
        if not axes and not self._lane_accepts_program(draft_lane):
            raise ValueError(
                "a normal Scan requires at least one axis; zero axes are reserved "
                "for a compiled QASM circuit one-shot"
            )
        qubits = self.read_qubits()
        sequence = self.sequence_document()
        sequence.pop("qasm", None)  # Quantum Fullstack remains the program-document owner.
        return {
            "selection": {
                WorkspaceSelection.EXPERIMENT_PROFILE: str(self.template.currentData() or ""),
                WorkspaceSelection.DEVICE_PROFILE: str(self.profile.currentData() or ""),
            },
            "values": {
                WorkspaceValue.EXPERIMENT_EXTRAS: copy.deepcopy(self._active_template_extras),
                WorkspaceValue.SCAN_ADAPTER: str(self.lane.currentData() or ""),
                WorkspaceValue.SCAN_ANALYSIS: self.analysis.currentText(),
                WorkspaceValue.SCAN_SHOTS: self.shots.value(),
                WorkspaceValue.SCAN_SEED: self.seed.value(),
                WorkspaceValue.SCAN_QUBITS: qubits,
                WorkspaceValue.SCAN_READOUT_SOURCE: self.readout.currentText(),
                WorkspaceValue.SCAN_AXES: axes,
                WorkspaceValue.SEQUENCE_DOCUMENT: sequence,
            },
        }

    def _publish_active_parameters(self) -> None:
        if self._applying_parameter_workspace:
            return
        try:
            patch = self.parameter_workspace_patch()
        except (TypeError, ValueError) as exc:
            self._parameter_workspace_valid = False
            self.parameter_workspace_valid_changed.emit(False, str(exc))
            self._refresh_run_button_state()
            return
        self._parameter_workspace_valid = True
        self.parameter_workspace_valid_changed.emit(True, "")
        self._refresh_run_button_state()
        if not self.remote_scans:
            return
        self.active_parameters_changed.emit(patch)

    def apply_parameter_workspace(self, snapshot: dict[str, Any]) -> None:
        """Project the server-owned active snapshot into Scan editor widgets."""

        values = snapshot.get("values", {})
        selection = snapshot.get("selection", {})
        if not isinstance(values, dict) or not isinstance(selection, dict):
            raise ValueError("parameter workspace requires values and selection objects")
        self._parameter_workspace = copy.deepcopy(snapshot)
        self._applying_parameter_workspace = True
        try:
            experiment_id = selection.get(WorkspaceSelection.EXPERIMENT_PROFILE)
            if isinstance(experiment_id, str):
                index = self.template.findData(experiment_id)
                if index >= 0:
                    self.template.setCurrentIndex(index)
                    self.load_selected_template()
            profile_id = selection.get(WorkspaceSelection.DEVICE_PROFILE)
            if isinstance(profile_id, str):
                index = self.profile.findData(profile_id)
                if index >= 0:
                    self.profile.setCurrentIndex(index)
            profile_spec = values.get(WorkspaceValue.DEVICE_PROFILE)
            if isinstance(profile_id, str) and isinstance(profile_spec, dict):
                self.set_profile_draft(profile_id, profile_spec)

            extras = values.get(WorkspaceValue.EXPERIMENT_EXTRAS)
            if isinstance(extras, dict):
                self._active_template_extras = copy.deepcopy(extras)
                model_id = extras.get("experiment_model")
                model = self.synthetic_models.get(str(model_id))
                if model is not None:
                    self.model_arguments.set_parameters(
                        list(model.get("parameters", [])),
                        extras.get("model_parameters", {}),
                    )
                    self.model_arguments_group.setVisible(True)
            for key, combo in (
                (WorkspaceValue.SCAN_ADAPTER, self.lane),
                (WorkspaceValue.SCAN_ANALYSIS, self.analysis),
                (WorkspaceValue.SCAN_READOUT_SOURCE, self.readout),
            ):
                if key in values:
                    index = combo.findData(values[key])
                    if index < 0:
                        index = combo.findText(str(values[key]))
                    if index >= 0:
                        combo.setCurrentIndex(index)
            self._refresh_plugin_arguments(
                self._active_template_extras.get(PLUGIN_PARAMETERS_KEY)
            )
            if isinstance(values.get(WorkspaceValue.SCAN_SHOTS), int):
                self.shots.setValue(values[WorkspaceValue.SCAN_SHOTS])
            if isinstance(values.get(WorkspaceValue.SCAN_SEED), int):
                self.seed.setValue(values[WorkspaceValue.SCAN_SEED])
            qubits = values.get(WorkspaceValue.SCAN_QUBITS)
            if isinstance(qubits, list) and all(type(item) is int for item in qubits):
                self.qubits.setText(",".join(str(item) for item in qubits))

            sequence = values.get(WorkspaceValue.SEQUENCE_DOCUMENT)
            if isinstance(sequence, dict) and isinstance(sequence.get("blocks"), list):
                self.sequence_table.setRowCount(0)
                for block in sequence["blocks"]:
                    if isinstance(block, dict):
                        self.add_sequence_block(
                            str(block["block_id"]),
                            str(block.get("instance_id", block["block_id"])),
                            copy.deepcopy(block.get("parameters", {})),
                            bool(block.get("enabled", True)),
                        )
            axes = values.get(WorkspaceValue.SCAN_AXES)
            if isinstance(axes, list):
                self.axes_table.setRowCount(0)
                for axis in axes:
                    if isinstance(axis, dict):
                        self.add_axis(axis)
        finally:
            self._applying_parameter_workspace = False
        self._parameter_workspace_valid = True
        self._invalidate_compiled_plan(
            f"Parameter workspace revision {snapshot.get('revision')} active; recompile before running."
        )
        self._update_profile_details()

    def set_parameter_workspace_saving(self, saving: bool) -> None:
        """Block compile/run until editor changes have a server revision and hash."""

        self._parameter_workspace_saving = saving
        if saving:
            self.compile_sequence.setEnabled(False)
            self.run_button.setEnabled(False)
            self.control_state_changed.emit(
                False, self._submission_in_progress or self.stop_button.isEnabled()
            )
            return
        self.compile_sequence.setEnabled(self._pending_compile_fingerprint is None)
        self._refresh_run_button_state()

    def _workspace_value(self, key: str, fallback: Any) -> Any:
        if self._parameter_workspace is None:
            return fallback
        values = self._parameter_workspace.get("values", {})
        return copy.deepcopy(values.get(key, fallback)) if isinstance(values, dict) else fallback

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

    def _local_scans(self) -> list[dict[str, Any]]:
        raw = self.settings.value("scan_drafts", "[]")
        try:
            values = json.loads(str(raw))
        except json.JSONDecodeError:
            return []
        return values if isinstance(values, list) else []

    def _write_local_scans(self, values: list[dict[str, Any]]) -> None:
        self.settings.setValue("scan_drafts", json.dumps(values, allow_nan=False))

    def _refresh_templates(self, select_id: str | None = None) -> None:
        current = select_id or self.template.currentData()
        self.scans = [dict(scan, origin="server") for scan in self.remote_scans]
        self.scans.extend(dict(scan, origin="local") for scan in self._local_scans())
        query = self.profile_search.text().strip().casefold()
        visible = [scan for scan in self.scans if self._profile_matches(scan, query)]
        self.template.blockSignals(True)
        self.template.clear()
        for scan in visible:
            title = scan.get("title") or scan["id"].replace("_", " ").title()
            suffix = " · draft" if scan.get("origin") == "local" else ""
            category = str(scan.get("category") or (
                "Local" if scan.get("origin") == "local" else "Other"
            ))
            self.template.addItem(f"[{category}] {title}{suffix}", scan["id"])
        index = self.template.findData(current)
        self.template.setCurrentIndex(index if index >= 0 else 0)
        self.template.blockSignals(False)
        if self.template.count():
            self.load_selected_template()
        else:
            self._active_template_extras = {}
            self.model_arguments.clear()
            self.model_arguments_group.setVisible(False)
            self.template_summary.setText("No experiment profile matches this filter.")

    @staticmethod
    def _profile_matches(scan: dict[str, Any], query: str) -> bool:
        if not query:
            return True
        searchable = " ".join((
            str(scan.get("id", "")),
            str(scan.get("title", "")),
            str(scan.get("category", "")),
            str(scan.get("note", "")),
            " ".join(str(tag) for tag in scan.get("tags", [])),
        )).casefold()
        return query in searchable

    def _focus_profile_search(self) -> None:
        self.profile_search.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.profile_search.selectAll()

    def load_selected_template(self) -> None:
        selected = next((scan for scan in self.scans if scan["id"] == self.template.currentData()), None)
        if not selected:
            return
        raw_extras = selected.get("extras", {})
        self._active_template_extras = copy.deepcopy(raw_extras) if isinstance(raw_extras, dict) else {}
        category = str(selected.get("category") or "Other")
        model = str(self._active_template_extras.get("experiment_model") or "lane-defined")
        tags = ", ".join(str(tag) for tag in selected.get("tags", [])) or "—"
        self.template_summary.setText(
            f"{category} · model: {model} · analysis: {selected.get('analysis', 'rabi')}\n"
            f"Tags: {tags}\n{selected.get('note', 'No profile note.')}"
        )
        model_spec = self.synthetic_models.get(model)
        if model_spec is None:
            self.model_arguments.clear()
            self.model_arguments_group.setVisible(False)
        else:
            self.model_arguments.set_parameters(
                list(model_spec.get("parameters", [])),
                self._active_template_extras.get("model_parameters", {}),
            )
            self._active_template_extras["model_parameters"] = self.model_arguments.values()
            self.model_arguments_group.setVisible(True)
        if selected.get("adapter"):
            index = self.lane.findData(selected["adapter"])
            if index >= 0:
                self.lane.setCurrentIndex(index)
        self._refresh_plugin_arguments(
            self._active_template_extras.get(PLUGIN_PARAMETERS_KEY)
        )
        profile_id = selected.get("profile")
        if isinstance(profile_id, dict):
            selected_profile_id = str(profile_id.get("device_id") or "")
            if selected_profile_id and self.select_profile(selected_profile_id):
                self.set_profile_draft(selected_profile_id, profile_id)
        elif profile_id:
            self.select_profile(str(profile_id))
        if selected.get("qasm"):
            self.program_requested.emit(str(selected["qasm"]))
        if selected.get("analysis"):
            self.analysis.setCurrentText(selected["analysis"])
            if selected["analysis"] == "parity_phase":
                self.livepoint.tabs.setCurrentWidget(
                    self.livepoint.view("parity")
                )
        if selected.get("shots"):
            self.shots.setValue(int(selected["shots"]))
        if selected.get("seed") is not None:
            self.seed.setValue(int(selected["seed"]))
        if selected.get("qubits"):
            self.qubits.setText(",".join(str(qubit) for qubit in selected["qubits"]))
        sequence = selected.get("sequence", {})
        if sequence.get("blocks"):
            self.sequence_table.setRowCount(0)
            for block in sequence["blocks"]:
                self.add_sequence_block(
                    block["block_id"], block.get("instance_id", block["block_id"]),
                    block.get("parameters", {}), block.get("enabled", True),
                )
        self.axes_table.setRowCount(0)
        for axis in selected.get("axes", []):
            self.add_axis(axis)
        self._invalidate_compiled_plan(
            "Template loaded; compile before a program-lane run.",
            clear_addresses=True,
        )
        self._publish_active_parameters()

    def _model_arguments_changed(self) -> None:
        model_id = self._active_template_extras.get("experiment_model")
        if not model_id or model_id not in self.synthetic_models:
            return
        try:
            values = self.model_arguments.values()
        except ValueError:
            return
        self._active_template_extras["model_parameters"] = values
        self._publish_active_parameters()

    def _refresh_plugin_arguments(self, values: object = None) -> None:
        plugin_id = str(self.lane.currentData() or "")
        plugin = self.plugins.get(plugin_id)
        schema = plugin.get("config_schema", {}) if plugin else {}
        parameters = schema.get("parameters", []) if isinstance(schema, dict) else []
        if not isinstance(parameters, list) or not parameters:
            self.plugin_arguments.clear()
            self.plugin_arguments_group.setVisible(False)
            self._active_template_extras.pop(PLUGIN_PARAMETERS_KEY, None)
            self._plugin_form_adapter = plugin_id or None
            return
        initial = values if isinstance(values, dict) else {}
        self.plugin_arguments.blockSignals(True)
        try:
            self.plugin_arguments.set_parameters(parameters, initial)
        finally:
            self.plugin_arguments.blockSignals(False)
        self._plugin_form_adapter = plugin_id
        self.plugin_arguments_group.setVisible(True)
        self._capture_plugin_arguments()

    def _capture_plugin_arguments(self) -> None:
        plugin_id = str(self.lane.currentData() or "")
        if not plugin_id or plugin_id != self._plugin_form_adapter:
            return
        plugin = self.plugins.get(plugin_id)
        schema = plugin.get("config_schema", {}) if plugin else {}
        parameters = schema.get("parameters", []) if isinstance(schema, dict) else []
        if not parameters:
            return
        self._active_template_extras[PLUGIN_PARAMETERS_KEY] = (
            self.plugin_arguments.values()
        )

    def _plugin_arguments_changed(self) -> None:
        try:
            self._capture_plugin_arguments()
        except ValueError as exc:
            self._parameter_workspace_valid = False
            self.parameter_workspace_valid_changed.emit(False, str(exc))
            self._refresh_run_button_state()
            return
        self._parameter_workspace_valid = True
        self.parameter_workspace_valid_changed.emit(True, "")
        self._publish_active_parameters()

    def _update_lane_notice(self) -> None:
        lane = next((item for item in self.lanes if item["backend_id"] == self.lane.currentData()), None)
        if lane:
            self.claim_ceiling.setText(
                f"{lane['max_claim_level']} · synthetic={lane['synthetic']} · {lane['summary']}"
            )

    def _update_profile_details(self) -> None:
        profile = next(
            (item for item in self.profiles if item["device_id"] == self.profile.currentData()),
            None,
        )
        if profile is None:
            self.profile_details.clear_profile("No registered profile selected.")
            return
        draft = self.profile_drafts.get(str(profile["device_id"]))
        if draft is None:
            self.profile_details.set_profile(profile)
            return
        self.profile_details.set_profile({
            "device_id": draft["device_id"],
            "modality": draft.get("modality"),
            "addressing": draft.get("addressing"),
            "n_qubits": len(draft.get("qubits", [])),
            "channels": draft.get("channels", []),
            "globals": draft.get("globals", {}),
            "notes": ["Fullstack input draft active", *draft.get("notes", [])],
            "sha256": self._active_profile_hash(),
        })


__all__ = ["ScanWorkspaceMixin"]
