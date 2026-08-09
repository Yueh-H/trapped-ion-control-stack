"""Widget-only section builder for the Quantum Fullstack workspace.

The stateful ``FullstackTab`` remains responsible for request generations,
auto-compile scheduling, catalog projection, and response freshness.  This
module only creates widgets, layouts, and their signal connections while
assigning the established public widget attributes to the host.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .circuit_svg import CircuitSvgView
from .structured_views import (
    AutoCalibrationContractView,
    AutomationContractView,
    SchemaParameterForm,
    StructuredContractView,
)
from .widgets import CurveChart


@dataclass(frozen=True, slots=True)
class EmbeddedInputWorkspace:
    """A workspace whose contract tabs receive a leading input page."""

    page: QWidget
    input_page: QWidget
    sections: QTabWidget


class FullstackSectionBuilder:
    """Build all API-backed Fullstack presentation sections."""

    def __init__(self, host: Any, *, default_qasm: str) -> None:
        self.host = host
        self.default_qasm = default_qasm

    def registry_page(self) -> QWidget:
        tab = self.host
        page = QWidget()
        layout = QHBoxLayout(page)
        controls = QGroupBox("Allowlisted software endpoints")
        controls_layout = QVBoxLayout(controls)
        selector_form = QFormLayout()
        tab.device = QComboBox()
        tab.method = QComboBox()
        tab.device.currentIndexChanged.connect(tab._request_device_detail)
        tab.method.currentIndexChanged.connect(tab._method_changed)
        tab.device_args = SchemaParameterForm(
            accessible_name="Device endpoint input parameters"
        )
        invoke = QPushButton("Invoke endpoint")
        invoke.clicked.connect(tab._invoke_device)
        tab.invoke_device_button = invoke
        selector_form.addRow("Endpoint", tab.device)
        selector_form.addRow("Operation", tab.method)
        controls_layout.addLayout(selector_form)
        controls_layout.addWidget(invoke, alignment=Qt.AlignmentFlag.AlignLeft)
        input_group = QGroupBox("Input parameters")
        input_layout = QVBoxLayout(input_group)
        input_hint = QLabel(
            "Required values are marked *; nested arrays use schema-validated tables."
        )
        input_hint.setWordWrap(True)
        input_hint.setObjectName("analysisNotice")
        input_layout.addWidget(input_hint)
        input_layout.addWidget(tab.device_args, 1)
        controls_layout.addWidget(input_group, 1)
        controls.setMinimumWidth(410)
        tab.device_schema = StructuredContractView(
            "Select an endpoint.",
            accessible_name="Device endpoint schema",
        )
        tab.device_result = StructuredContractView(
            "No invocation yet.",
            accessible_name="Device invocation result",
        )
        results = QTabWidget()
        results.addTab(tab.device_schema, "Schema")
        results.addTab(tab.device_result, "Result")
        layout.addWidget(controls, 1)
        layout.addWidget(results, 2)
        return page

    def input_parameters_page(self) -> QWidget:
        tab = self.host
        page = QWidget()
        layout = QVBoxLayout(page)
        heading = QLabel(
            "Manage the selected profile as structured Fullstack inputs. "
            "Numeric changes are sent as a complete, hashable session override; "
            "registered values are not persisted or changed. Units are display "
            "hints; the API validates the complete profile."
        )
        heading.setWordWrap(True)
        heading.setObjectName("analysisNotice")
        layout.addWidget(heading)
        layout.addWidget(tab.circuit_input_group)

        identity = QGroupBox("Profile identity")
        identity_form = QFormLayout(identity)
        tab.input_device_id = QLabel("—")
        tab.input_modality = QLabel("—")
        tab.input_addressing = QLabel("—")
        tab.input_scope = QLabel("—")
        identity_form.addRow("Device ID", tab.input_device_id)
        identity_form.addRow("Modality", tab.input_modality)
        identity_form.addRow("Addressing", tab.input_addressing)
        identity_form.addRow("Laser-free scope", tab.input_scope)
        layout.addWidget(identity)

        parameters = QGroupBox("Input parameters")
        parameters_layout = QVBoxLayout(parameters)
        tab.profile_parameter_table = QTableWidget(0, 4)
        tab.profile_parameter_table.setHorizontalHeaderLabels(
            ["Scope", "Parameter", "Value", "Unit"]
        )
        tab.profile_parameter_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        tab.profile_parameter_table.setAlternatingRowColors(True)
        header = tab.profile_parameter_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        tab.profile_parameter_table.setColumnWidth(2, 230)
        tab.profile_parameter_table.setAccessibleName("Fullstack input parameters")
        parameters_layout.addWidget(tab.profile_parameter_table)
        layout.addWidget(parameters, 1)

        tab.profile_notes = QLabel("—")
        tab.profile_notes.setWordWrap(True)
        tab.profile_notes.setObjectName("analysisNotice")
        layout.addWidget(tab.profile_notes)
        actions = QHBoxLayout()
        reset = QPushButton("Reset registered values")
        reset.clicked.connect(tab._reset_profile_inputs)
        tab.reset_profile_inputs = reset
        tab.profile_input_status = QLabel("Profile registry is loading…")
        actions.addWidget(reset)
        actions.addWidget(tab.profile_input_status, 1)
        layout.addLayout(actions)
        return page

    def circuit_page(self) -> QWidget:
        tab = self.host
        page = QWidget()
        layout = QVBoxLayout(page)
        editor_group = QGroupBox("OpenQASM subset")
        editor_layout = QVBoxLayout(editor_group)
        tab.qasm = QPlainTextEdit(self.default_qasm)
        tab.qasm.textChanged.connect(tab._compile_input_changed)
        editor_layout.addWidget(tab.qasm)
        compile_button = QPushButton("Compile now")
        compile_button.setObjectName("primaryButton")
        compile_button.clicked.connect(tab._compile)
        tab.compile_button = compile_button
        tab.auto_compile = QCheckBox("Auto compile")
        tab.auto_compile.setChecked(True)
        tab.auto_compile.setToolTip(
            "Compile after initial API bootstrap and 400 ms after QASM or profile changes."
        )
        tab.auto_compile.toggled.connect(tab._auto_compile_toggled)
        tab.compile_summary = QLabel("Not compiled yet.")
        tab.compile_summary.setWordWrap(True)
        actions = QHBoxLayout()
        actions.addWidget(compile_button)
        actions.addWidget(tab.auto_compile)
        actions.addWidget(tab.compile_summary, 1)
        editor_layout.addLayout(actions)
        tab.circuit_input_group = editor_group

        tab.circuit_views = QTabWidget()
        tab.circuit_views.setObjectName("circuitRepresentations")
        tab.abstract_circuit = QTableWidget(0, 5)
        tab.abstract_circuit.setHorizontalHeaderLabels(
            ["#", "Gate", "Class", "Qubits", "Angle"]
        )
        tab.abstract_circuit.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        tab.abstract_circuit.horizontalHeader().setStretchLastSection(True)
        tab.abstract_circuit.setAccessibleName("Abstract circuit operation table")
        tab.primitive_circuit = QTableWidget(0, 6)
        tab.primitive_circuit.setHorizontalHeaderLabels(
            ["#", "Primitive", "Class", "Qubits", "Angle", "Gate code"]
        )
        tab.primitive_circuit.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        tab.primitive_circuit.horizontalHeader().setStretchLastSection(True)
        tab.primitive_circuit.setAccessibleName(
            "Primitive circuit operation table"
        )
        tab.timing = QTableWidget(0, 11)
        tab.timing.setHorizontalHeaderLabels(
            [
                "#",
                "Gate",
                "Qubits",
                "Channel",
                "Start µs",
                "Duration µs",
                "Freq MHz",
                "Amplitude",
                "Phase",
                "PM depth",
                "Detuning MHz",
            ]
        )
        tab.timing.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        tab.timing.horizontalHeader().setStretchLastSection(True)
        tab.abstract_svg_view = CircuitSvgView("Abstract Circuit")
        tab.primitive_svg_view = CircuitSvgView("Primitive Circuit")
        abstract_representation = QSplitter(Qt.Orientation.Vertical)
        abstract_representation.addWidget(tab.abstract_svg_view)
        abstract_representation.addWidget(tab.abstract_circuit)
        abstract_representation.setSizes([430, 150])
        primitive_representation = QSplitter(Qt.Orientation.Vertical)
        primitive_representation.addWidget(tab.primitive_svg_view)
        primitive_representation.addWidget(tab.primitive_circuit)
        primitive_representation.setSizes([430, 150])
        tab.circuit_views.addTab(abstract_representation, "Abstract Circuit")
        tab.circuit_views.addTab(primitive_representation, "Primitive Circuit")
        tab.circuit_views.addTab(tab.timing, "Pulse Schedule")
        layout.addWidget(tab.circuit_views, 1)
        tab.compile_details = StructuredContractView(
            "Compiled contract will appear here.",
            accessible_name="Compiled circuit details",
        )
        tab.compile_details.setMaximumHeight(250)
        layout.addWidget(tab.compile_details)
        return page

    def optimization_page(self) -> QWidget:
        tab = self.host
        page = QWidget()
        page_layout = QVBoxLayout(page)
        splitter = QSplitter(Qt.Orientation.Vertical)

        program = QGroupBox("Deterministic circuit pipeline")
        program_layout = QVBoxLayout(program)
        program_layout.addWidget(
            QLabel(
                "Allowlisted passes with ideal state-vector equivalence. "
                "This is not hardware fidelity."
            )
        )
        tab.passes = QWidget()
        tab.passes_layout = QHBoxLayout(tab.passes)
        tab.passes_layout.setContentsMargins(0, 0, 0, 0)
        program_layout.addWidget(tab.passes)
        optimize = QPushButton("Optimize and simulate")
        optimize.clicked.connect(tab._optimize_program)
        tab.optimize_program = optimize
        program_layout.addWidget(optimize, alignment=Qt.AlignmentFlag.AlignLeft)
        tab.program_result = StructuredContractView(
            "Not run yet.",
            accessible_name="Program optimization result",
        )
        program_layout.addWidget(tab.program_result)

        control = QGroupBox("Rabi && MS control design")
        control_layout = QVBoxLayout(control)
        top = QHBoxLayout()
        tab.optimizer = QComboBox()
        tab.optimizer.currentIndexChanged.connect(tab._optimizer_changed)
        tab.optimizer_state = QLabel("Ready")
        top.addWidget(QLabel("Target"))
        top.addWidget(tab.optimizer, 1)
        top.addWidget(tab.optimizer_state)
        control_layout.addLayout(top)
        tab.optimizer_description = QLabel()
        tab.optimizer_description.setWordWrap(True)
        control_layout.addWidget(tab.optimizer_description)
        tab.parameters = QWidget()
        tab.parameters_layout = QFormLayout(tab.parameters)
        control_layout.addWidget(tab.parameters)
        run_control = QPushButton("Optimize control parameters")
        run_control.clicked.connect(tab._optimize_control)
        tab.run_control = run_control
        tab.apply_control_to_scan = QPushButton("Apply best parameters to Scan")
        tab.apply_control_to_scan.setEnabled(False)
        tab.apply_control_to_scan.clicked.connect(tab._apply_control_result_to_scan)
        control_actions = QHBoxLayout()
        control_actions.addWidget(run_control)
        control_actions.addWidget(tab.apply_control_to_scan)
        control_actions.addStretch()
        control_layout.addLayout(control_actions)
        integration_notice = QLabel(
            "The API declares which optimized values become Scan axes or "
            "sequence setpoints."
        )
        integration_notice.setWordWrap(True)
        control_layout.addWidget(integration_notice)
        lower = QSplitter(Qt.Orientation.Horizontal)
        tab.control_chart = CurveChart()
        tab.control_result = StructuredContractView(
            "Choose a target and run the optimizer.",
            accessible_name="Control optimization result",
        )
        lower.addWidget(tab.control_chart)
        lower.addWidget(tab.control_result)
        lower.setSizes([650, 550])
        control_layout.addWidget(lower)

        splitter.addWidget(program)
        splitter.addWidget(control)
        splitter.setSizes([260, 560])
        page_layout.addWidget(splitter)
        return page

    def automation_page(self) -> EmbeddedInputWorkspace:
        tab = self.host
        page = QWidget()
        layout = QVBoxLayout(page)
        automation = QGroupBox("Composable device automation")
        automation_layout = QVBoxLayout(automation)
        tab.automation_result = AutomationContractView()
        input_page = QWidget()
        input_layout = QVBoxLayout(input_page)
        input_notice = QLabel(
            "Select one registered profile, edit its schema-owned parameters, "
            "then compile or execute."
        )
        input_notice.setWordWrap(True)
        input_notice.setObjectName("analysisNotice")
        input_layout.addWidget(input_notice)
        selector = QHBoxLayout()
        tab.automation_profile = QComboBox()
        tab.automation_profile.currentIndexChanged.connect(
            tab._automation_profile_changed
        )
        selector.addWidget(QLabel("Profile"))
        selector.addWidget(tab.automation_profile, 1)
        tab.automation_state = QLabel("Registry loading")
        selector.addWidget(tab.automation_state)
        input_layout.addLayout(selector)
        tab.automation_description = QLabel()
        tab.automation_description.setWordWrap(True)
        input_layout.addWidget(tab.automation_description)
        parameter_group = QGroupBox("Profile parameters")
        parameter_layout = QVBoxLayout(parameter_group)
        tab.automation_parameter_form = SchemaParameterForm(
            accessible_name="Automation profile input parameters"
        )
        tab.automation_parameter_form.valueChanged.connect(
            tab._invalidate_automation_plan
        )
        tab.automation_parameter_form.valueChanged.connect(
            tab._publish_active_parameters
        )
        tab.automation_parameters_layout = tab.automation_parameter_form.form
        parameter_layout.addWidget(tab.automation_parameter_form)
        input_layout.addWidget(parameter_group, 1)
        actions = QHBoxLayout()
        validate = QPushButton("Compile / preflight")
        validate.clicked.connect(tab._compile_automation)
        tab.compile_automation = validate
        execute = QPushButton("Execute simulated plan")
        execute.setObjectName("primaryButton")
        execute.clicked.connect(tab._execute_automation)
        tab.execute_automation = execute
        actions.addWidget(validate)
        actions.addWidget(execute)
        actions.addStretch()
        input_layout.addLayout(actions)

        automation_layout.addWidget(tab.automation_result, 1)
        tab.automation_workspace_scroll = QScrollArea()
        tab.automation_workspace_scroll.setObjectName("automationWorkspaceScroll")
        tab.automation_workspace_scroll.setWidgetResizable(True)
        tab.automation_workspace_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        tab.automation_workspace_scroll.setWidget(automation)
        tab.automation_workspace_scroll.setMinimumHeight(300)
        layout.addWidget(tab.automation_workspace_scroll, 1)
        return EmbeddedInputWorkspace(
            page=page,
            input_page=input_page,
            sections=tab.automation_result.tabs,
        )

    def autocalibration_page(self) -> EmbeddedInputWorkspace:
        tab = self.host
        page = QWidget()
        layout = QVBoxLayout(page)
        autocal = QGroupBox("AutoCalibration preview")
        autocal_layout = QVBoxLayout(autocal)
        tab.autocal_result = AutoCalibrationContractView(
            "Synthetic candidates are preview-only; this service has no "
            "trusted-real writeback provider."
        )
        input_page = QWidget()
        input_layout = QVBoxLayout(input_page)
        scope = QLabel(
            "Preview a candidate derived from a completed server run. Synthetic "
            "evidence cannot be committed."
        )
        scope.setWordWrap(True)
        scope.setObjectName("analysisNotice")
        input_layout.addWidget(scope)
        inputs = QWidget()
        input_form = QFormLayout(inputs)
        tab.autocal_recipe = QComboBox()
        tab.autocal_run_id = QLineEdit()
        tab.autocal_run_id.setPlaceholderText("Completed run id")
        tab.autocal_run_id.textChanged.connect(
            lambda _text: tab._publish_active_parameters()
        )
        tab.autocal_recipe.currentIndexChanged.connect(
            lambda _index: tab._publish_active_parameters()
        )
        preview = QPushButton("Preview candidate from server run")
        preview.clicked.connect(tab._preview_autocalibration)
        tab.preview_autocalibration = preview
        input_form.addRow("Recipe", tab.autocal_recipe)
        input_form.addRow("Run ID", tab.autocal_run_id)
        input_form.addRow("", preview)
        input_layout.addWidget(inputs)
        input_layout.addStretch()

        autocal_layout.addWidget(tab.autocal_result, 1)
        tab.autocal_workspace_scroll = QScrollArea()
        tab.autocal_workspace_scroll.setObjectName("autocalWorkspaceScroll")
        tab.autocal_workspace_scroll.setWidgetResizable(True)
        tab.autocal_workspace_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        tab.autocal_workspace_scroll.setWidget(autocal)
        tab.autocal_workspace_scroll.setMinimumHeight(300)
        layout.addWidget(tab.autocal_workspace_scroll, 1)
        return EmbeddedInputWorkspace(
            page=page,
            input_page=input_page,
            sections=tab.autocal_result.tabs,
        )


__all__ = ["EmbeddedInputWorkspace", "FullstackSectionBuilder"]
