"""Central editor for the one server-owned active parameter workspace."""

from __future__ import annotations

import copy
import math
from typing import Any

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..contracts.parameter_workspace import PARAMETER_WORKSPACE_SCHEMA
from ..contracts.workspace_keys import WorkspaceSelection as S, WorkspaceValue as V
from .structured_views import compact_value, human_label


class ParameterManagerTab(QWidget):
    """Edit a complete draft, then atomically replace the active API snapshot.

    Registries own schemas and defaults.  This widget owns neither: it projects
    the bootstrap catalogs into selectors and edits values from the active
    workspace.  Unknown future namespaced values remain visible and survive a
    round trip.
    """

    save_requested = pyqtSignal(object)
    reload_requested = pyqtSignal()

    _SELECTIONS = (
        (S.DEVICE_PROFILE, "Device profile"),
        (S.EXPERIMENT_PROFILE, "Experiment profile"),
        (S.AUTOMATION_PROFILE, "Automation profile"),
        (S.CONTROL_OPTIMIZER, "Control optimizer"),
        (S.AUTOCAL_RECIPE, "AutoCal recipe"),
    )

    def __init__(self) -> None:
        super().__init__()
        self.catalog: dict[str, Any] = {}
        self.snapshot: dict[str, Any] | None = None
        self._draft_values: dict[str, Any] = {}
        self._draft_selection: dict[str, Any] = {}
        self._loading = False
        self._dirty = False
        self._units: dict[tuple[str, tuple[object, ...]], str] = {}
        self._bounds: dict[tuple[str, tuple[object, ...]], tuple[float | None, float | None]] = {}
        self._build()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        heading = QHBoxLayout()
        title = QLabel("Central Parameter Workspace")
        title.setObjectName("appTitle")
        self.identity = QLabel("No active snapshot")
        self.identity.setObjectName("analysisNotice")
        heading.addWidget(title)
        heading.addWidget(self.identity, 1)
        root.addLayout(heading)

        notice = QLabel(
            "This is the single active input document used by Scan, Fullstack, "
            "Automation, and AutoCal. Registry schemas remain read-only providers; "
            "only namespaced active values are persisted here."
        )
        notice.setWordWrap(True)
        notice.setObjectName("analysisNotice")
        root.addWidget(notice)

        selectors = QGroupBox("Registered contexts")
        selector_form = QFormLayout(selectors)
        self.selectors: dict[str, QComboBox] = {}
        for key, label in self._SELECTIONS:
            combo = QComboBox()
            combo.setAccessibleName(label)
            combo.currentIndexChanged.connect(
                lambda _index, selection_key=key: self._selection_changed(selection_key)
            )
            selector_form.addRow(label, combo)
            self.selectors[key] = combo
        root.addWidget(selectors)

        values_group = QGroupBox("Active values")
        values_layout = QVBoxLayout(values_group)
        self.values_tree = QTreeWidget()
        self.values_tree.setColumnCount(5)
        self.values_tree.setHeaderLabels(["Namespace / parameter", "Value", "Type", "Unit", "Source"])
        self.values_tree.setAlternatingRowColors(True)
        self.values_tree.setAccessibleName("Central active parameter values")
        self.values_tree.itemChanged.connect(self._tree_item_changed)
        values_layout.addWidget(self.values_tree)
        root.addWidget(values_group, 1)

        actions = QHBoxLayout()
        self.status = QLabel("Waiting for API snapshot")
        self.status.setObjectName("analysisNotice")
        self.reload = QPushButton("Reload active snapshot")
        self.reload.setAccessibleName("Reload central Parameter Workspace")
        self.reload.clicked.connect(self.reload_requested.emit)
        self.save = QPushButton("Apply workspace")
        self.save.setObjectName("primaryButton")
        self.save.setAccessibleName("Apply central Parameter Workspace")
        self.save.setEnabled(False)
        self.save.clicked.connect(self._save)
        actions.addWidget(self.status, 1)
        actions.addWidget(self.reload)
        actions.addWidget(self.save)
        root.addLayout(actions)

    # ------------------------------------------------------------------ catalog/defaults

    def set_catalog(self, payload: dict[str, Any]) -> None:
        self.catalog = copy.deepcopy(payload)
        choices = {
            S.DEVICE_PROFILE: [
                (str(item["device_id"]), str(item["device_id"]))
                for item in payload.get("profiles", [])
            ],
            S.EXPERIMENT_PROFILE: [
                (str(item.get("title") or item["id"]), str(item["id"]))
                for item in payload.get("scans", [])
            ],
            S.AUTOMATION_PROFILE: [
                (str(item.get("label") or item["profile_id"]), str(item["profile_id"]))
                for item in payload.get("automation_profiles", [])
            ],
            S.CONTROL_OPTIMIZER: [
                (str(item.get("label") or item["optimizer_id"]), str(item["optimizer_id"]))
                for item in payload.get("control_optimizers", [])
            ],
            S.AUTOCAL_RECIPE: [
                (str(item["recipe_id"]).replace("_", " ").title(), str(item["recipe_id"]))
                for item in payload.get("autocalibration_recipes", [])
            ],
        }
        self._loading = True
        try:
            for key, combo in self.selectors.items():
                combo.clear()
                for label, value in choices[key]:
                    combo.addItem(label, value)
        finally:
            self._loading = False

    def default_document(self) -> dict[str, dict[str, Any]]:
        selection = {
            key: combo.itemData(0)
            for key, combo in self.selectors.items()
            if combo.count()
        }
        values: dict[str, Any] = {}
        self._draft_selection = copy.deepcopy(selection)
        self._draft_values = values
        for key, selected in selection.items():
            self._seed_selected(key, selected)
        return {
            "selection": copy.deepcopy(self._draft_selection),
            "values": copy.deepcopy(self._draft_values),
        }

    def _seed_selected(self, selection_key: str, selected: object) -> None:
        if not isinstance(selected, str) or not selected:
            return
        if selection_key == S.DEVICE_PROFILE:
            details = self.catalog.get("profile_details", {}).get(selected)
            if isinstance(details, dict):
                self._draft_values[V.DEVICE_PROFILE] = copy.deepcopy(details)
            return
        if selection_key == S.EXPERIMENT_PROFILE:
            profile = next(
                (item for item in self.catalog.get("scans", []) if item.get("id") == selected),
                None,
            )
            if not isinstance(profile, dict):
                return
            self._draft_values.update({
                V.EXPERIMENT_EXTRAS: copy.deepcopy(profile.get("extras", {})),
                V.SCAN_ADAPTER: profile.get("adapter", "sim"),
                V.SCAN_ANALYSIS: profile.get("analysis", "rabi"),
                V.SCAN_SHOTS: int(profile.get("shots", 100)),
                V.SCAN_SEED: int(profile.get("seed", 0)),
                V.SCAN_QUBITS: copy.deepcopy(profile.get("qubits", [0])),
                V.SCAN_AXES: copy.deepcopy(profile.get("axes", [])),
                V.SCAN_READOUT_SOURCE: str(profile.get("readout_source", "host_model")),
            })
            if isinstance(profile.get("sequence"), dict):
                self._draft_values[V.SEQUENCE_DOCUMENT] = copy.deepcopy(profile["sequence"])
            return
        if selection_key == S.AUTOMATION_PROFILE:
            profile = next(
                (
                    item for item in self.catalog.get("automation_profiles", [])
                    if item.get("profile_id") == selected
                ),
                None,
            )
            if isinstance(profile, dict):
                self._draft_values[V.AUTOMATION_PARAMETERS] = {
                    str(item["parameter_id"]): copy.deepcopy(item.get("default"))
                    for item in profile.get("parameters", [])
                }
            return
        if selection_key == S.CONTROL_OPTIMIZER:
            spec = next(
                (
                    item for item in self.catalog.get("control_optimizers", [])
                    if item.get("optimizer_id") == selected
                ),
                None,
            )
            if isinstance(spec, dict):
                self._draft_values[V.OPTIMIZATION_PARAMETERS] = {
                    str(item["parameter_id"]): copy.deepcopy(item.get("default"))
                    for item in spec.get("parameters", [])
                }
            return
        if selection_key == S.AUTOCAL_RECIPE:
            self._draft_values.setdefault(V.AUTOCAL_RUN_ID, "")

    # ------------------------------------------------------------------ snapshot/editing

    def set_snapshot(self, snapshot: dict[str, Any]) -> None:
        if snapshot.get("schema_version") != PARAMETER_WORKSPACE_SCHEMA:
            self.reject_snapshot(
                f"Unsupported workspace schema {snapshot.get('schema_version')!r}; upgrade the client."
            )
            return
        values, selection = snapshot.get("values"), snapshot.get("selection")
        if not isinstance(values, dict) or not isinstance(selection, dict):
            self.reject_snapshot(
                "Workspace payload is missing values or selection; inputs remain disabled."
            )
            return
        self.snapshot = copy.deepcopy(snapshot)
        self._draft_values = copy.deepcopy(values)
        self._draft_selection = copy.deepcopy(selection)
        self._dirty = False
        self._loading = True
        try:
            for key, combo in self.selectors.items():
                value = selection.get(key)
                index = combo.findData(value)
                combo.setCurrentIndex(index if index >= 0 else -1)
            self._refresh_metadata()
            self._rebuild_tree()
        finally:
            self._loading = False
        digest = str(snapshot.get("sha256", ""))
        self.identity.setText(
            f"schema {snapshot['schema_version']} · revision {snapshot['revision']} · "
            f"sha256 {digest[:16]}…"
        )
        self.status.setText("Active · all workspaces consume this revision")
        self.reload.setEnabled(True)
        self.save.setEnabled(False)

    def draft_document(self) -> dict[str, dict[str, Any]]:
        return {
            "values": copy.deepcopy(self._draft_values),
            "selection": copy.deepcopy(self._draft_selection),
        }

    def set_conflict_draft(
        self,
        active: dict[str, Any],
        *,
        values: dict[str, Any],
        selection: dict[str, Any],
    ) -> None:
        """Keep rejected edits visible without pretending they are server-active."""

        self.set_snapshot(active)
        if self.snapshot is None:
            return
        self._draft_values.update(copy.deepcopy(values))
        self._draft_selection.update(copy.deepcopy(selection))
        self._loading = True
        try:
            for key, combo in self.selectors.items():
                index = combo.findData(self._draft_selection.get(key))
                combo.setCurrentIndex(index if index >= 0 else -1)
            self._refresh_metadata()
            self._rebuild_tree()
        finally:
            self._loading = False
        self._dirty = True
        self.status.setText(
            "Conflict · server changed first; review this preserved draft, then Apply or Reload"
        )
        self.save.setEnabled(True)

    def _selection_changed(self, key: str) -> None:
        if self._loading:
            return
        selected = self.selectors[key].currentData()
        if selected is None:
            return
        self._draft_selection[key] = selected
        self._seed_selected(key, selected)
        self._refresh_metadata()
        self._rebuild_tree()
        self._mark_dirty(f"{human_label(key)} changed")

    def _refresh_metadata(self) -> None:
        self._units = {}
        self._bounds = {}
        experiment_id = self._draft_selection.get(S.EXPERIMENT_PROFILE)
        experiment = next(
            (item for item in self.catalog.get("scans", []) if item.get("id") == experiment_id),
            {},
        )
        model_id = (experiment.get("extras") or {}).get("experiment_model")
        models = (
            self.catalog.get("descriptor", {}).get("schemas", {})
            .get("run_request", {}).get("synthetic_models", [])
        )
        model = next((item for item in models if item.get("model_id") == model_id), {})
        self._register_metadata(V.EXPERIMENT_EXTRAS, ("model_parameters",), model.get("parameters", []))

        automation_id = self._draft_selection.get(S.AUTOMATION_PROFILE)
        automation = next(
            (
                item for item in self.catalog.get("automation_profiles", [])
                if item.get("profile_id") == automation_id
            ),
            {},
        )
        self._register_metadata(V.AUTOMATION_PARAMETERS, (), automation.get("parameters", []))

        optimizer_id = self._draft_selection.get(S.CONTROL_OPTIMIZER)
        optimizer = next(
            (
                item for item in self.catalog.get("control_optimizers", [])
                if item.get("optimizer_id") == optimizer_id
            ),
            {},
        )
        self._register_metadata(V.OPTIMIZATION_PARAMETERS, (), optimizer.get("parameters", []))

    def _register_metadata(
        self, root: str, prefix: tuple[object, ...], parameters: object,
    ) -> None:
        if not isinstance(parameters, list):
            return
        for item in parameters:
            if not isinstance(item, dict) or not item.get("parameter_id"):
                continue
            path = (*prefix, str(item["parameter_id"]))
            if item.get("unit"):
                self._units[(root, path)] = str(item["unit"])
            minimum = item.get("minimum")
            maximum = item.get("maximum")
            self._bounds[(root, path)] = (
                float(minimum) if isinstance(minimum, (int, float)) else None,
                float(maximum) if isinstance(maximum, (int, float)) else None,
            )

    def _rebuild_tree(self) -> None:
        self.values_tree.blockSignals(True)
        try:
            self.values_tree.clear()
            for key, value in sorted(self._draft_values.items()):
                root = QTreeWidgetItem([key, compact_value(value), type(value).__name__, "", "active workspace"])
                root.setFirstColumnSpanned(False)
                self.values_tree.addTopLevelItem(root)
                if isinstance(value, (dict, list)):
                    root.setText(1, f"{len(value)} entries")
                    self._append_children(root, key, (), value)
                else:
                    self._make_leaf(root, key, (), value)
                root.setExpanded(True)
            for column in range(5):
                self.values_tree.resizeColumnToContents(column)
        finally:
            self.values_tree.blockSignals(False)

    def _append_children(
        self,
        parent: QTreeWidgetItem,
        root_key: str,
        path: tuple[object, ...],
        value: object,
    ) -> None:
        entries = value.items() if isinstance(value, dict) else enumerate(value)
        for component, child_value in entries:
            child_path = (*path, component)
            child = QTreeWidgetItem([
                human_label(component), compact_value(child_value), type(child_value).__name__,
                self._units.get((root_key, child_path), ""), "registry value",
            ])
            parent.addChild(child)
            if isinstance(child_value, (dict, list)):
                child.setText(1, f"{len(child_value)} entries")
                self._append_children(child, root_key, child_path, child_value)
            else:
                self._make_leaf(child, root_key, child_path, child_value)

    def _make_leaf(
        self, item: QTreeWidgetItem, root_key: str, path: tuple[object, ...], value: object,
    ) -> None:
        if value is None:
            return
        item.setData(0, Qt.ItemDataRole.UserRole, (root_key, path, type(value).__name__))
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
        item.setToolTip(1, "Edit this scalar, then Apply workspace atomically.")

    def _tree_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._loading or column != 1:
            return
        metadata = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(metadata, tuple) or len(metadata) != 3:
            return
        root_key, path, kind = metadata
        try:
            value = self._parse_scalar(item.text(1), str(kind))
            lower, upper = self._bounds.get((str(root_key), tuple(path)), (None, None))
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if lower is not None and value < lower:
                    raise ValueError(f"value is below registered minimum {lower:g}")
                if upper is not None and value > upper:
                    raise ValueError(f"value is above registered maximum {upper:g}")
            self._set_nested(str(root_key), tuple(path), value)
        except ValueError as exc:
            self.set_error(f"Rejected draft value: {exc}")
            self._rebuild_tree()
            return
        self._mark_dirty(f"{root_key} changed")

    @staticmethod
    def _parse_scalar(text: str, kind: str) -> object:
        if kind == "bool":
            lowered = text.strip().casefold()
            if lowered in {"true", "yes", "1"}:
                return True
            if lowered in {"false", "no", "0"}:
                return False
            raise ValueError("boolean values must be true/false")
        if kind == "int":
            return int(text.strip())
        if kind == "float":
            value = float(text.strip())
            if not math.isfinite(value):
                raise ValueError("numeric values must be finite")
            return value
        if kind == "str":
            return text
        raise ValueError(f"unsupported scalar type {kind!r}")

    def _set_nested(self, root_key: str, path: tuple[object, ...], value: object) -> None:
        if not path:
            self._draft_values[root_key] = value
            return
        target = self._draft_values[root_key]
        for component in path[:-1]:
            target = target[component]
        target[path[-1]] = value

    def _mark_dirty(self, message: str) -> None:
        self._dirty = True
        self.status.setText(f"Draft · {message} · Apply to make it active")
        self.save.setEnabled(self.snapshot is not None)

    def _save(self) -> None:
        if self.snapshot is None or not self._dirty:
            return
        self.set_saving()
        self.save_requested.emit(self.draft_document())

    def set_saving(self) -> None:
        self.status.setText("Saving · compare-and-swap validation in progress")
        self.save.setEnabled(False)
        self.reload.setEnabled(False)

    def set_error(self, message: str) -> None:
        self.status.setText(f"Rejected · {message}")
        self.reload.setEnabled(True)
        self.save.setEnabled(self.snapshot is not None and self._dirty)

    def reject_snapshot(self, message: str) -> None:
        """Clear every formerly-active presentation when the API contract is invalid."""

        self.snapshot = None
        self._draft_values = {}
        self._draft_selection = {}
        self._dirty = False
        self.values_tree.clear()
        self.identity.setText("No supported active snapshot")
        self.set_error(message)


__all__ = ["PARAMETER_WORKSPACE_SCHEMA", "ParameterManagerTab"]
