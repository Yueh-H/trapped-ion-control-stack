"""Schema-backed inputs and structured contract presentation for the PyQt UI.

API payloads remain the single source of truth.  These widgets only project a
payload into readable sections or build editors directly from a declared
schema; no device defaults or validation bounds are duplicated here.
"""

from __future__ import annotations

import copy
import json
import math
from typing import Any

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QDoubleValidator, QIntValidator
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)


def human_label(value: object) -> str:
    text = str(value).replace("_", " ").strip()
    return text[:1].upper() + text[1:] if text else "Value"


def compact_value(value: object) -> str:
    """Format nested contract values without exposing JSON punctuation."""

    if value is None:
        return "—"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        return f"{value:.12g}"
    if isinstance(value, dict):
        if set(value) == {"$parameter"}:
            return f"← {value['$parameter']}"
        if not value:
            return "None"
        return " · ".join(
            f"{human_label(key)}={compact_value(item)}" for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        if not value:
            return "None"
        return " · ".join(compact_value(item) for item in value)
    return str(value)


def _flatten(payload: object, path: str = "") -> list[str]:
    lines: list[str] = []
    if isinstance(payload, dict):
        for key, value in payload.items():
            child = f"{path}.{key}" if path else str(key)
            lines.extend(_flatten(value, child))
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            lines.extend(_flatten(value, f"{path}[{index}]"))
        if not payload:
            lines.append(f"{path}: None")
    else:
        lines.append(f"{path or 'value'}: {compact_value(payload)}")
    return lines


def _scalar(value: object) -> bool:
    return value is None or isinstance(value, (str, bool, int, float))


class StructuredContractView(QWidget):
    """Render one immutable API payload as scrollable, labelled sections."""

    def __init__(self, placeholder: str = "—", *, accessible_name: str = "Structured result") -> None:
        super().__init__()
        self._payload: object | None = None
        self._message = placeholder
        self._sections: list[str] = []
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.status = QLabel(placeholder)
        self.status.setWordWrap(True)
        self.status.setObjectName("analysisNotice")
        root.addWidget(self.status)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.content = QWidget()
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self.content_layout.addStretch()
        self.scroll.setWidget(self.content)
        self.scroll.hide()
        root.addWidget(self.scroll, 1)
        self.setMinimumHeight(130)
        self.setAccessibleName(accessible_name)

    @property
    def payload(self) -> object | None:
        return copy.deepcopy(self._payload)

    @property
    def section_names(self) -> tuple[str, ...]:
        return tuple(self._sections)

    def _clear(self) -> None:
        while self.content_layout.count():
            item = self.content_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._sections = []

    def setPlainText(self, message: str) -> None:  # noqa: N802 - Qt compatibility
        self._payload = None
        self._message = str(message)
        self._clear()
        self.status.setText(self._message)
        self.status.show()
        self.scroll.hide()

    def appendPlainText(self, message: str) -> None:  # noqa: N802 - Qt compatibility
        current = "" if self._payload is not None else self._message
        self.setPlainText(f"{current}\n{message}".strip())

    def toPlainText(self) -> str:  # noqa: N802 - compatibility for tests/export
        if self._payload is None:
            return self._message
        return "\n".join(_flatten(self._payload))

    def set_payload(self, payload: object) -> None:
        self._payload = copy.deepcopy(payload)
        self._message = ""
        self._clear()
        self.status.hide()
        self.scroll.show()
        if isinstance(payload, dict):
            summary = {key: value for key, value in payload.items() if _scalar(value)}
            if summary:
                self._add_section("Summary", summary)
            for key, value in payload.items():
                if not _scalar(value):
                    self._add_section(human_label(key), value)
        else:
            self._add_section("Result", payload)
        if not self._sections:
            self._add_section("Result", {})
        self.content_layout.addStretch()

    def _add_section(self, title: str, value: object) -> None:
        group = QGroupBox(title)
        group.setAccessibleName(title)
        layout = QVBoxLayout(group)
        layout.addWidget(self._value_widget(value))
        self.content_layout.addWidget(group)
        self._sections.append(title)

    def _value_widget(self, value: object) -> QWidget:
        if isinstance(value, dict) and all(_scalar(item) for item in value.values()):
            table = QTableWidget(len(value), 2)
            table.setHorizontalHeaderLabels(["Parameter", "Value"])
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            table.setAlternatingRowColors(True)
            for row, (key, item) in enumerate(value.items()):
                table.setItem(row, 0, QTableWidgetItem(human_label(key)))
                table.setItem(row, 1, QTableWidgetItem(compact_value(item)))
            table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
            table.setMinimumHeight(min(300, 62 + max(1, len(value)) * 27))
            return table
        if isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
            keys: list[str] = []
            for record in value:
                assert isinstance(record, dict)
                for key in record:
                    if key not in keys:
                        keys.append(key)
            table = QTableWidget(len(value), len(keys))
            table.setHorizontalHeaderLabels([human_label(key) for key in keys])
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            table.setAlternatingRowColors(True)
            for row, record in enumerate(value):
                assert isinstance(record, dict)
                for column, key in enumerate(keys):
                    table.setItem(row, column, QTableWidgetItem(compact_value(record.get(key))))
            table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            if keys:
                table.horizontalHeader().setSectionResizeMode(len(keys) - 1, QHeaderView.ResizeMode.Stretch)
            table.setMinimumHeight(min(380, 62 + len(value) * 27))
            return table
        if isinstance(value, list) and all(_scalar(item) for item in value):
            listing = QListWidget()
            listing.addItems([compact_value(item) for item in value] or ["None"])
            listing.setMinimumHeight(min(300, 42 + max(1, len(value)) * 25))
            return listing
        tree = QTreeWidget()
        tree.setColumnCount(2)
        tree.setHeaderLabels(["Parameter", "Value"])
        tree.setAlternatingRowColors(True)

        def add(parent: QTreeWidgetItem | QTreeWidget, key: str, item: object) -> None:
            if isinstance(item, dict):
                node = QTreeWidgetItem([human_label(key), f"{len(item)} fields"])
                parent.addChild(node) if isinstance(parent, QTreeWidgetItem) else parent.addTopLevelItem(node)
                for child_key, child in item.items():
                    add(node, str(child_key), child)
            elif isinstance(item, list):
                node = QTreeWidgetItem([human_label(key), f"{len(item)} items"])
                parent.addChild(node) if isinstance(parent, QTreeWidgetItem) else parent.addTopLevelItem(node)
                for index, child in enumerate(item, start=1):
                    add(node, f"Item {index}", child)
            else:
                node = QTreeWidgetItem([human_label(key), compact_value(item)])
                parent.addChild(node) if isinstance(parent, QTreeWidgetItem) else parent.addTopLevelItem(node)

        if isinstance(value, dict):
            for key, item in value.items():
                add(tree, str(key), item)
        elif isinstance(value, list):
            for index, item in enumerate(value, start=1):
                add(tree, f"Item {index}", item)
        else:
            add(tree, "Value", value)
        tree.expandToDepth(1)
        tree.resizeColumnToContents(0)
        tree.setMinimumHeight(190)
        return tree


class AutomationContractView(QWidget):
    """Keep profile, compiled plan, and execution trace visible as separate snapshots."""

    def __init__(self) -> None:
        super().__init__()
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.profile = StructuredContractView("Choose a registered profile.", accessible_name="Automation profile")
        self.plan = StructuredContractView("Compile a profile to inspect its plan.", accessible_name="Automation plan")
        self.execution = StructuredContractView("No execution yet.", accessible_name="Automation execution trace")
        self.tabs.addTab(self.profile, "Profile")
        self.tabs.addTab(self.plan, "Compiled Plan")
        self.tabs.addTab(self.execution, "Execution Trace")
        root.addWidget(self.tabs)

    def set_profile(self, payload: dict[str, Any]) -> None:
        self.profile.set_payload(payload)

    def set_result(self, payload: dict[str, Any]) -> None:
        if payload.get("executed") is False:
            self.plan.set_payload(payload)
            self.tabs.setCurrentWidget(self.plan)
        else:
            self.execution.set_payload(payload)
            self.tabs.setCurrentWidget(self.execution)

    def setPlainText(self, message: str) -> None:  # noqa: N802
        target = self.execution if self.tabs.currentWidget() is self.execution else self.plan
        target.setPlainText(message)

    def toPlainText(self) -> str:  # noqa: N802
        return "\n".join((self.profile.toPlainText(), self.plan.toPlainText(), self.execution.toPlainText()))


class AutoCalibrationContractView(QWidget):
    """Keep the dependency graph persistent while status, plans, values, and candidates are read.

    Every tab projects one read-only API payload; the maintain plan is derived by
    the server and never executed from here (execution stays on the CLI).
    """

    def __init__(self, placeholder: str) -> None:
        super().__init__()
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.graph = StructuredContractView("Dependency graph is loading…", accessible_name="Calibration dependency graph")
        self.status = StructuredContractView(
            "Refresh status to evaluate node freshness for the chosen view and scope.",
            accessible_name="Calibration graph status",
        )
        self.plan = StructuredContractView(
            "Derive a maintain plan for a target node; the plan is read-only here and "
            "runs only via `tisl autocal maintain`.",
            accessible_name="Calibration maintain plan",
        )
        self.values = StructuredContractView(
            "Load the latest record or history for one calibration key.",
            accessible_name="Calibration value history",
        )
        self.candidate = StructuredContractView(placeholder, accessible_name="Calibration candidate")
        self.tabs.addTab(self.graph, "Dependency Graph")
        self.tabs.addTab(self.status, "Graph Status")
        self.tabs.addTab(self.plan, "Maintain Plan")
        self.tabs.addTab(self.values, "Value History")
        self.tabs.addTab(self.candidate, "Candidate Preview")
        root.addWidget(self.tabs)

    def set_graph(self, payload: dict[str, Any]) -> None:
        self.graph.set_payload(payload)

    def set_status(self, payload: dict[str, Any], *, focus: bool = True) -> None:
        self.status.set_payload(payload)
        if focus:
            self.tabs.setCurrentWidget(self.status)

    def set_plan(self, payload: dict[str, Any]) -> None:
        self.plan.set_payload(payload)
        self.tabs.setCurrentWidget(self.plan)

    def set_values(self, payload: dict[str, Any]) -> None:
        self.values.set_payload(payload)
        self.tabs.setCurrentWidget(self.values)

    def set_candidate(self, payload: dict[str, Any]) -> None:
        self.candidate.set_payload(payload)
        self.tabs.setCurrentWidget(self.candidate)

    def setPlainText(self, message: str) -> None:  # noqa: N802
        self.candidate.setPlainText(message)
        self.tabs.setCurrentWidget(self.candidate)

    def toPlainText(self) -> str:  # noqa: N802
        return "\n".join(
            view.toPlainText()
            for view in (self.graph, self.status, self.plan, self.values, self.candidate)
        )


class EventTimelineView(QWidget):
    """Bounded-cost, table-backed lifecycle and point event presentation."""

    def __init__(self, placeholder: str) -> None:
        super().__init__()
        self._placeholder = placeholder
        self._events: list[tuple[str, dict[str, Any]]] = []
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.notice = QLabel(placeholder)
        self.notice.setWordWrap(True)
        root.addWidget(self.notice)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["#", "Type", "Revision", "State / phase", "X", "Y", "Details"])
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.table.setAccessibleName("Run lifecycle and point timeline")
        self.table.hide()
        root.addWidget(self.table)

    def setPlainText(self, message: str) -> None:  # noqa: N802
        self._events = []
        self.table.setRowCount(0)
        self.table.hide()
        self.notice.setText(message)
        self.notice.show()

    def append_event(self, event: str, payload: dict[str, Any]) -> None:
        record = copy.deepcopy(payload)
        self._events.append((event, record))
        row = self.table.rowCount()
        self.table.insertRow(row)
        revision = record.get("state_rev", record.get("revision", record.get("index", "—")))
        state = record.get("state", record.get("phase", record.get("terminal_state", "—")))
        known = {"state_rev", "revision", "index", "state", "phase", "terminal_state", "x", "y"}
        details = {key: value for key, value in record.items() if key not in known}
        values = (row + 1, event, revision, state, record.get("x", "—"), record.get("y", "—"), compact_value(details))
        for column, value in enumerate(values):
            self.table.setItem(row, column, QTableWidgetItem(compact_value(value)))
        self.notice.hide()
        self.table.show()
        self.table.scrollToBottom()

    def appendPlainText(self, message: str) -> None:  # noqa: N802
        self.append_event("stream error", {"message": message})

    def toPlainText(self) -> str:  # noqa: N802 - canonical export compatibility
        if not self._events:
            return self.notice.text()
        return "\n".join(
            f"{event}: {json.dumps(payload, ensure_ascii=False, allow_nan=False)}"
            for event, payload in self._events
        )


class JsonArrayTableEditor(QWidget):
    """Edit an array-of-objects JSON node using its declared nested schema."""

    valueChanged = pyqtSignal()

    def __init__(self, schema: dict[str, Any], value: object | None = None) -> None:
        super().__init__()
        self.schema = copy.deepcopy(schema)
        items = self.schema.get("items", {})
        self.properties: dict[str, dict[str, Any]] = copy.deepcopy(items.get("properties", {}))
        self.required = set(items.get("required", []))
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.table = QTableWidget(0, len(self.properties))
        self.table.setHorizontalHeaderLabels([human_label(key) for key in self.properties])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        if self.properties:
            self.table.horizontalHeader().setSectionResizeMode(
                len(self.properties) - 1, QHeaderView.ResizeMode.Stretch
            )
        self.table.setAlternatingRowColors(True)
        self.table.setAccessibleName("Structured array parameter")
        self.table.itemChanged.connect(lambda _item: self.valueChanged.emit())
        root.addWidget(self.table)
        actions = QHBoxLayout()
        add = QPushButton("+ Row")
        remove = QPushButton("− Row")
        add.clicked.connect(self.add_row)
        remove.clicked.connect(self.remove_selected_row)
        actions.addWidget(add)
        actions.addWidget(remove)
        constraints = []
        if self.schema.get("min_items") is not None or self.schema.get("max_items") is not None:
            constraints.append(f"rows {self.schema.get('min_items', 0)}–{self.schema.get('max_items', '∞')}")
        if self.schema.get("sum_field"):
            constraints.append(f"Σ {self.schema['sum_field']} ≤ {compact_value(self.schema.get('sum_maximum'))}")
        caption = QLabel(" · ".join(constraints) or "Values are validated by the registered nested schema.")
        caption.setWordWrap(True)
        caption.setObjectName("analysisNotice")
        actions.addWidget(caption, 1)
        root.insertLayout(0, actions)
        self.setMinimumHeight(190)
        if isinstance(value, list):
            self.set_value(value)

    def set_value(self, value: list[object]) -> None:
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for item in value:
            if not isinstance(item, dict):
                continue
            row = self.table.rowCount()
            self.table.insertRow(row)
            for column, key in enumerate(self.properties):
                self.table.setItem(row, column, QTableWidgetItem("" if key not in item else str(item[key])))
        self.table.blockSignals(False)
        self.valueChanged.emit()

    def add_row(self) -> None:
        maximum = self.schema.get("max_items")
        if isinstance(maximum, int) and self.table.rowCount() >= maximum:
            return
        row = self.table.rowCount()
        self.table.insertRow(row)
        for column in range(len(self.properties)):
            self.table.setItem(row, column, QTableWidgetItem(""))
        self.valueChanged.emit()

    def remove_selected_row(self) -> None:
        row = self.table.currentRow()
        minimum = int(self.schema.get("min_items", 0))
        if row >= 0 and self.table.rowCount() > minimum:
            self.table.removeRow(row)
            self.valueChanged.emit()

    @staticmethod
    def _parse(text: str, schema: dict[str, Any], path: str) -> object:
        kind = schema.get("type")
        if kind == "number":
            try:
                value: object = float(text)
            except ValueError as exc:
                raise ValueError(f"{path} must be a number") from exc
        elif kind == "integer":
            try:
                value = int(text)
            except ValueError as exc:
                raise ValueError(f"{path} must be an integer") from exc
        elif kind == "boolean":
            if text.strip().lower() not in {"true", "false"}:
                raise ValueError(f"{path} must be true or false")
            value = text.strip().lower() == "true"
        else:
            value = text
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            number = float(value)
            if not math.isfinite(number):
                raise ValueError(f"{path} must be finite")
            if schema.get("minimum") is not None and number < float(schema["minimum"]):
                raise ValueError(f"{path} must be ≥ {schema['minimum']}")
            if schema.get("maximum") is not None and number > float(schema["maximum"]):
                raise ValueError(f"{path} must be ≤ {schema['maximum']}")
            if schema.get("exclusive_minimum") is not None and number <= float(schema["exclusive_minimum"]):
                raise ValueError(f"{path} must be > {schema['exclusive_minimum']}")
        return value

    def value(self) -> list[dict[str, object]]:
        minimum = int(self.schema.get("min_items", 0))
        maximum = self.schema.get("max_items")
        if self.table.rowCount() < minimum:
            raise ValueError(f"needs at least {minimum} rows")
        if isinstance(maximum, int) and self.table.rowCount() > maximum:
            raise ValueError(f"accepts at most {maximum} rows")
        result: list[dict[str, object]] = []
        for row in range(self.table.rowCount()):
            record: dict[str, object] = {}
            for column, (key, spec) in enumerate(self.properties.items()):
                item = self.table.item(row, column)
                text = "" if item is None else item.text().strip()
                if not text:
                    if key in self.required:
                        raise ValueError(f"row {row + 1}.{key} is required")
                    continue
                record[key] = self._parse(text, spec, f"row {row + 1}.{key}")
            result.append(record)
        sum_field = self.schema.get("sum_field")
        if sum_field:
            total = sum(float(record[str(sum_field)]) for record in result)
            if total > float(self.schema["sum_maximum"]):
                raise ValueError(f"Σ {sum_field}={total} exceeds {self.schema['sum_maximum']}")
        return result


class SchemaParameterForm(QWidget):
    """Typed parameter form generated solely from API parameter declarations."""

    valueChanged = pyqtSignal()

    def __init__(self, *, accessible_name: str = "Input parameters") -> None:
        super().__init__()
        self.form = QFormLayout(self)
        self.form.setContentsMargins(0, 0, 0, 0)
        self.specs: dict[str, dict[str, Any]] = {}
        self.editors: dict[str, QWidget] = {}
        self.unsupported: list[str] = []
        self.setAccessibleName(accessible_name)

    def clear(self) -> None:
        while self.form.rowCount():
            self.form.removeRow(0)
        self.specs = {}
        self.editors = {}
        self.unsupported = []

    def set_parameters(
        self, parameters: list[dict[str, Any]], values: dict[str, Any] | None = None,
    ) -> None:
        self.clear()
        values = values or {}
        for source in parameters:
            spec = copy.deepcopy(source)
            name = str(spec.get("parameter_id", spec.get("name", "")))
            if not name:
                continue
            kind = str(spec.get("kind", spec.get("type", "")))
            spec["kind"] = kind
            spec["required"] = bool(spec.get("required", spec.get("default") is not None))
            initial = values[name] if name in values else spec.get("default")
            editor = self._editor(spec, initial)
            self.specs[name] = spec
            self.editors[name] = editor
            label = str(spec.get("label", human_label(name)))
            if spec.get("unit"):
                label += f" · {spec['unit']}"
            if spec["required"]:
                label += " *"
            editor.setToolTip(str(spec.get("description", "")))
            self.form.addRow(label, editor)

    def _editor(self, spec: dict[str, Any], initial: object) -> QWidget:
        kind = spec["kind"]
        has_initial = initial is not None
        if kind == "int" and has_initial:
            editor: QWidget = QSpinBox()
            assert isinstance(editor, QSpinBox)
            editor.setRange(
                int(spec.get("minimum") if spec.get("minimum") is not None else -2_147_483_648),
                int(spec.get("maximum") if spec.get("maximum") is not None else 2_147_483_647),
            )
            if spec.get("step") is not None:
                editor.setSingleStep(int(spec["step"]))
            editor.setValue(int(initial))
            editor.valueChanged.connect(lambda _value: self.valueChanged.emit())
            return editor
        if kind == "float" and has_initial:
            editor = QDoubleSpinBox()
            assert isinstance(editor, QDoubleSpinBox)
            editor.setDecimals(9)
            editor.setRange(
                float(spec.get("minimum") if spec.get("minimum") is not None else -1e100),
                float(spec.get("maximum") if spec.get("maximum") is not None else 1e100),
            )
            if spec.get("step") is not None:
                editor.setSingleStep(float(spec["step"]))
            editor.setValue(float(initial))
            editor.valueChanged.connect(lambda _value: self.valueChanged.emit())
            return editor
        if kind in {"int", "float"}:
            line = QLineEdit()
            if kind == "int":
                line.setValidator(QIntValidator())
            else:
                validator = QDoubleValidator()
                validator.setNotation(QDoubleValidator.Notation.ScientificNotation)
                line.setValidator(validator)
            constraints = []
            if spec.get("minimum") is not None:
                constraints.append(f"≥ {spec['minimum']}")
            if spec.get("maximum") is not None:
                constraints.append(f"≤ {spec['maximum']}")
            line.setPlaceholderText("required" if spec["required"] else "optional")
            if constraints:
                line.setPlaceholderText(f"{line.placeholderText()} · {' · '.join(constraints)}")
            line.textChanged.connect(lambda _text: self.valueChanged.emit())
            return line
        if kind == "bool" and has_initial:
            check = QCheckBox("Enabled")
            check.setChecked(bool(initial))
            check.toggled.connect(lambda _checked: self.valueChanged.emit())
            return check
        if kind == "bool":
            combo = QComboBox()
            combo.addItem("Select…", None)
            combo.addItem("False", False)
            combo.addItem("True", True)
            combo.currentIndexChanged.connect(lambda _index: self.valueChanged.emit())
            return combo
        if kind == "string":
            line = QLineEdit("" if initial is None else str(initial))
            line.setPlaceholderText("required" if spec["required"] else "optional")
            line.textChanged.connect(lambda _text: self.valueChanged.emit())
            return line
        schema = spec.get("schema")
        if (
            kind == "json" and isinstance(schema, dict) and schema.get("type") == "array"
            and isinstance(schema.get("items"), dict)
            and schema["items"].get("type") == "object"
        ):
            table = JsonArrayTableEditor(schema, initial)
            table.valueChanged.connect(self.valueChanged.emit)
            return table
        label = QLabel("Nested schema unavailable — this parameter cannot be submitted safely.")
        label.setWordWrap(True)
        label.setObjectName("errorNotice")
        self.unsupported.append(str(spec.get("parameter_id", spec.get("name"))))
        return label

    def values(self) -> dict[str, Any]:
        if self.unsupported:
            raise ValueError(f"missing nested schema for {', '.join(self.unsupported)}")
        result: dict[str, Any] = {}
        for name, editor in self.editors.items():
            spec = self.specs[name]
            required = bool(spec["required"])
            kind = spec["kind"]
            if isinstance(editor, QSpinBox):
                value: object = editor.value()
            elif isinstance(editor, QDoubleSpinBox):
                value = editor.value()
            elif isinstance(editor, QCheckBox):
                value = editor.isChecked()
            elif isinstance(editor, QComboBox):
                value = editor.currentData()
                if value is None:
                    if required:
                        raise ValueError(f"{name} is required")
                    continue
            elif isinstance(editor, JsonArrayTableEditor):
                value = editor.value()
            elif isinstance(editor, QLineEdit):
                text = editor.text().strip()
                if not text:
                    if required:
                        raise ValueError(f"{name} is required")
                    continue
                if kind == "int":
                    value = int(text)
                elif kind == "float":
                    value = float(text)
                else:
                    value = text
            else:
                raise ValueError(f"{name} has no safe editor")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError(f"{name} must be finite")
                if spec.get("minimum") is not None and number < float(spec["minimum"]):
                    raise ValueError(f"{name} must be ≥ {spec['minimum']}")
                if spec.get("maximum") is not None and number > float(spec["maximum"]):
                    raise ValueError(f"{name} must be ≤ {spec['maximum']}")
                if spec.get("step") is not None:
                    step = float(spec["step"])
                    origin = float(spec.get("minimum", 0))
                    steps = (number - origin) / step
                    if not math.isclose(
                        steps, round(steps), rel_tol=1e-9, abs_tol=1e-9
                    ):
                        raise ValueError(
                            f"{name} must align to step {spec['step']} from "
                            f"{spec.get('minimum', 0)}"
                        )
            result[name] = value
        return result


__all__ = [
    "AutoCalibrationContractView",
    "AutomationContractView",
    "EventTimelineView",
    "JsonArrayTableEditor",
    "SchemaParameterForm",
    "StructuredContractView",
    "compact_value",
    "human_label",
]
