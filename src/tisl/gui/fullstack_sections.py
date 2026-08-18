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
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..contracts import AUTOCAL_VALUES_LIMIT_DEFAULT, AUTOCAL_VALUES_LIMIT_MAX
from .circuit_svg import CircuitSvgView
from .defaults import CIRCUIT_PRESETS
from .livepoint import LivePointPanel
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
        pane_controls = QHBoxLayout()
        pane_controls.addStretch()
        tab.circuit_results_toggle = QPushButton("Show Results")
        tab.circuit_results_toggle.setCheckable(True)
        tab.circuit_results_toggle.setAccessibleName(
            "Show circuit results panel; currently collapsed"
        )
        tab.circuit_results_toggle.setAccessibleDescription(
            "Circuit results panel is collapsed. Activate to expand it on the right."
        )
        tab.circuit_results_toggle.clicked.connect(tab.toggle_circuit_results_panel)
        pane_controls.addWidget(tab.circuit_results_toggle)
        layout.addLayout(pane_controls)

        tab.circuit_splitter = QSplitter(Qt.Orientation.Horizontal)
        tab.circuit_splitter.setObjectName("circuitWorkspaceSplitter")
        tab.circuit_splitter.setAccessibleName("Circuit editor and results")
        tab.circuit_editor_panel = QWidget()
        circuit_layout = QVBoxLayout(tab.circuit_editor_panel)
        circuit_layout.setContentsMargins(0, 0, 0, 0)

        editor_group = QGroupBox("OpenQASM subset")
        editor_layout = QVBoxLayout(editor_group)
        preset_row = QHBoxLayout()
        preset_row.addWidget(QLabel("Circuit profile"))
        tab.circuit_preset = QComboBox()
        tab.circuit_preset.setAccessibleName("Quantum circuit profile")
        tab.circuit_preset.setToolTip(
            "Select a compiler-supported circuit profile and load its exact QASM."
        )
        tab.circuit_preset.addItem("Custom QASM", None)
        for preset in CIRCUIT_PRESETS:
            tab.circuit_preset.addItem(
                f"{preset.collection} · {preset.label}",
                preset.preset_id,
            )
        reference_index = tab.circuit_preset.findData(CIRCUIT_PRESETS[0].preset_id)
        tab.circuit_preset.setCurrentIndex(reference_index)
        tab.circuit_preset.activated.connect(tab._load_circuit_preset)
        preset_row.addWidget(tab.circuit_preset, 1)
        tab.circuit_preset_note = QLabel(CIRCUIT_PRESETS[0].note)
        tab.circuit_preset_note.setWordWrap(True)
        tab.circuit_preset_note.setObjectName("analysisNotice")
        preset_row.addWidget(tab.circuit_preset_note, 2)
        editor_layout.addLayout(preset_row)
        tab.qasm = QPlainTextEdit(self.default_qasm)
        tab.qasm.textChanged.connect(tab._compile_input_changed)
        editor_layout.addWidget(tab.qasm)
        compile_button = QPushButton("Compile preview")
        compile_button.setAccessibleName(
            "Compile Abstract and Primitive circuit previews without running shots"
        )
        compile_button.setToolTip(
            "Update the compiler previews only; this does not execute a circuit."
        )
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
        actions.addWidget(QLabel("Shots"))
        tab.circuit_shots = QSpinBox()
        tab.circuit_shots.setRange(1, 10_000_000)
        tab.circuit_shots.setValue(200)
        tab.circuit_shots.setKeyboardTracking(False)
        tab.circuit_shots.setAccessibleName("Circuit execution shots")
        tab.circuit_shots.setToolTip(
            "Independent one-shot circuit budget; changing it does not change Scan shots."
        )
        tab.circuit_shots.valueChanged.connect(tab._circuit_shots_changed)
        actions.addWidget(tab.circuit_shots)
        tab.parity_phase_scan_button = QPushButton(
            "Open 33-point parity phase scan"
        )
        tab.parity_phase_scan_button.setAccessibleName(
            "Open the two-qubit 33-point parity phase profile in Scan"
        )
        tab.parity_phase_scan_button.setToolTip(
            "Load the backend-owned phase-scan profile; this does not submit a run."
        )
        tab.parity_phase_scan_button.setVisible(False)
        tab.parity_phase_scan_button.clicked.connect(
            lambda _checked=False: tab.parity_phase_scan_requested.emit()
        )
        actions.addWidget(tab.parity_phase_scan_button)
        tab.circuit_run_button = QPushButton("Run circuit → show results")
        tab.circuit_run_button.setObjectName("primaryButton")
        tab.circuit_run_button.setAccessibleName(
            "Run the current circuit and show state-count results"
        )
        tab.circuit_run_button.setToolTip(
            "Submit one software-simulated circuit run and automatically expand Results."
        )
        tab.circuit_run_button.setEnabled(False)
        tab.circuit_run_button.clicked.connect(
            lambda _checked=False: tab.run_circuit_requested.emit()
        )
        actions.addWidget(tab.circuit_run_button)
        editor_layout.addLayout(actions)
        editor_layout.addWidget(self._hardware_execution_panel())
        tab.circuit_input_group = editor_group
        circuit_layout.addWidget(editor_group)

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
        circuit_layout.addWidget(tab.circuit_views, 1)
        tab.compile_details = StructuredContractView(
            "Compiled contract will appear here.",
            accessible_name="Compiled circuit details",
        )
        tab.compile_details.setMaximumHeight(250)
        circuit_layout.addWidget(tab.compile_details)

        tab.circuit_results_panel = self._circuit_results_panel()
        tab.circuit_splitter.addWidget(tab.circuit_editor_panel)
        tab.circuit_splitter.addWidget(tab.circuit_results_panel)
        tab.circuit_splitter.setCollapsible(0, False)
        tab.circuit_splitter.setCollapsible(1, True)
        tab.circuit_splitter.setStretchFactor(0, 3)
        tab.circuit_splitter.setStretchFactor(1, 2)
        tab.circuit_splitter.splitterMoved.connect(tab._circuit_splitter_moved)
        layout.addWidget(tab.circuit_splitter, 1)
        tab._circuit_results_panel_expanded = False
        tab._last_circuit_results_width = 560
        tab._set_circuit_results_expanded(False)
        return page

    def _hardware_execution_panel(self) -> QWidget:
        """Build the fail-closed PREPARE/review/approval/START surface."""

        tab = self.host
        panel = QGroupBox("Physical execution · approval gated")
        panel.setObjectName("hardwareExecutionPanel")
        layout = QVBoxLayout(panel)
        notice = QLabel(
            "Physical output uses the authenticated hardware control plane only: "
            "PREPARE captures an exact immutable plan, an external authority issues "
            "one approval bound to that plan, and START rechecks readiness. This GUI "
            "and STOP RUN are not a physical E-stop or certified interlock."
        )
        notice.setWordWrap(True)
        notice.setObjectName("analysisNotice")
        layout.addWidget(notice)

        status_row = QHBoxLayout()
        tab.hardware_status_summary = QLabel("Hardware status has not been checked.")
        tab.hardware_status_summary.setWordWrap(True)
        status_row.addWidget(tab.hardware_status_summary, 1)
        tab.hardware_status_refresh = QPushButton("Refresh hardware status")
        tab.hardware_status_refresh.clicked.connect(tab._request_hardware_status)
        status_row.addWidget(tab.hardware_status_refresh)
        layout.addLayout(status_row)

        plan_form = QFormLayout()
        tab.hardware_plan_sha = QLabel("—")
        tab.hardware_plan_sha.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        tab.hardware_plan_sha.setAccessibleName("Prepared hardware plan SHA-256")
        tab.hardware_plan_state = QLabel("No hardware plan prepared.")
        tab.hardware_plan_state.setWordWrap(True)
        plan_form.addRow("Plan SHA-256", tab.hardware_plan_sha)
        plan_form.addRow("Plan state", tab.hardware_plan_state)
        layout.addLayout(plan_form)

        tab.hardware_plan_view = StructuredContractView(
            "PREPARE the current circuit to inspect readiness, limits, calibration, "
            "command manifest, resources, timeout, and hashes.",
            accessible_name="Prepared physical execution plan",
        )
        tab.hardware_plan_view.setMinimumHeight(240)
        layout.addWidget(tab.hardware_plan_view)

        approval = QGroupBox("One-time START authorization")
        approval_layout = QFormLayout(approval)
        tab.hardware_plan_reviewed = QCheckBox(
            "I reviewed this exact plan, safety documents, and external interlock state"
        )
        tab.hardware_plan_reviewed.toggled.connect(tab._hardware_start_fields_changed)
        tab.hardware_plan_confirmation = QLineEdit()
        tab.hardware_plan_confirmation.setPlaceholderText(
            "Paste the complete 64-character plan SHA-256"
        )
        tab.hardware_plan_confirmation.setMaxLength(64)
        tab.hardware_plan_confirmation.textChanged.connect(
            tab._hardware_start_fields_changed
        )
        tab.hardware_approval_id = QLineEdit()
        tab.hardware_approval_id.setEchoMode(QLineEdit.EchoMode.Password)
        tab.hardware_approval_id.setPlaceholderText(
            "Out-of-band, plan-bound, single-use approval"
        )
        tab.hardware_approval_id.setMaxLength(512)
        tab.hardware_approval_id.textChanged.connect(tab._hardware_start_fields_changed)
        tab.hardware_idempotency_key = QLineEdit()
        tab.hardware_idempotency_key.setReadOnly(True)
        tab.hardware_idempotency_key.setAccessibleName(
            "Server start idempotency key"
        )
        approval_layout.addRow(tab.hardware_plan_reviewed)
        approval_layout.addRow("Confirm plan SHA", tab.hardware_plan_confirmation)
        approval_layout.addRow("One-time approval", tab.hardware_approval_id)
        approval_layout.addRow("Idempotency key", tab.hardware_idempotency_key)
        tab.hardware_start_button = QPushButton("START APPROVED HARDWARE RUN")
        tab.hardware_start_button.setObjectName("gracefulStopButton")
        tab.hardware_start_button.setEnabled(False)
        tab.hardware_start_button.setAccessibleName(
            "Start the exact approved physical execution plan"
        )
        tab.hardware_start_button.clicked.connect(tab._request_hardware_start)
        approval_layout.addRow(tab.hardware_start_button)
        layout.addWidget(approval)

        panel.hide()
        tab.hardware_execution_panel = panel
        return panel

    def _circuit_results_panel(self) -> QWidget:
        """Build the collapsible result surface embedded beside the circuit."""

        tab = self.host
        panel = QGroupBox("Circuit Results")
        panel.setObjectName("circuitResultsPanel")
        panel.setAccessibleName("Circuit results panel")
        layout = QVBoxLayout(panel)
        explanation = QLabel(
            "Each row and bar is a computational-basis readout outcome from the "
            "typed run stream. Counts are not a complete quantum-state reconstruction; "
            "tomography requires measurements in additional bases."
        )
        explanation.setWordWrap(True)
        explanation.setObjectName("analysisNotice")
        layout.addWidget(explanation)

        identity = QGroupBox("Circuit run")
        identity_layout = QFormLayout(identity)
        tab.circuit_result_run_id = QLabel("—")
        tab.circuit_result_run_id.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        tab.circuit_result_status = QLabel("No circuit run yet.")
        tab.circuit_result_status.setWordWrap(True)
        identity_layout.addRow("Run ID", tab.circuit_result_run_id)
        identity_layout.addRow("Status", tab.circuit_result_status)
        layout.addWidget(identity)

        tab.circuit_result_views = QTabWidget()
        tab.circuit_livepoint = LivePointPanel()
        tab.circuit_result_evidence = StructuredContractView(
            "Evidence will appear after the circuit run settles.",
            accessible_name="Circuit run evidence",
        )
        tab.circuit_result_views.addTab(tab.circuit_livepoint, "State counts && views")
        tab.circuit_result_views.addTab(tab.circuit_result_evidence, "Evidence")
        layout.addWidget(tab.circuit_result_views, 1)
        return panel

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
        autocal = QGroupBox("AutoCalibration · status, plans and previews are read-only")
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
        input_layout.addWidget(self._autocal_graph_controls())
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

    def _autocal_graph_controls(self) -> QWidget:
        """Build the read-only status / maintain-plan / value-history query surface."""

        tab = self.host
        group = QGroupBox("Graph status, maintain plan && values · read-only")
        group.setObjectName("autocalGraphControls")
        layout = QVBoxLayout(group)
        notice = QLabel(
            "Status and plans are derived by the server from the declarative graph and "
            "the calibration store; nothing here submits runs or stages values. Execute "
            "a plan with `tisl autocal maintain` on the CLI."
        )
        notice.setWordWrap(True)
        notice.setObjectName("analysisNotice")
        layout.addWidget(notice)

        form = QFormLayout()
        tab.autocal_view = QComboBox()
        tab.autocal_view.setAccessibleName("Calibration view")
        tab.autocal_view.addItem("Staged (staged if present, else baseline)", "staged")
        tab.autocal_view.addItem("Baseline only", "baseline")
        form.addRow("View", tab.autocal_view)

        scope_row = QHBoxLayout()
        tab.autocal_scope_kind = QComboBox()
        tab.autocal_scope_kind.setAccessibleName("Calibration scope kind")
        tab.autocal_scope_kind.addItem("Whole graph (global)", "global")
        tab.autocal_scope_kind.addItem("Single qubit", "qubit")
        tab.autocal_scope_kind.addItem("Qubit pair", "pair")
        tab.autocal_qubit = QSpinBox()
        tab.autocal_qubit.setRange(0, 1023)
        tab.autocal_qubit.setAccessibleName("Calibration scope qubit")
        tab.autocal_pair_first = QSpinBox()
        tab.autocal_pair_first.setRange(0, 1023)
        tab.autocal_pair_first.setAccessibleName("Calibration scope pair first qubit")
        tab.autocal_pair_second = QSpinBox()
        tab.autocal_pair_second.setRange(0, 1023)
        tab.autocal_pair_second.setValue(1)
        tab.autocal_pair_second.setAccessibleName("Calibration scope pair second qubit")
        tab.autocal_scope_kind.currentIndexChanged.connect(
            lambda _index: tab._autocal_scope_kind_changed()
        )
        scope_row.addWidget(tab.autocal_scope_kind, 1)
        scope_row.addWidget(QLabel("qubit"))
        scope_row.addWidget(tab.autocal_qubit)
        scope_row.addWidget(QLabel("pair"))
        scope_row.addWidget(tab.autocal_pair_first)
        scope_row.addWidget(tab.autocal_pair_second)
        form.addRow("Scope", scope_row)

        tab.autocal_target = QComboBox()
        tab.autocal_target.setAccessibleName("Calibration target node")
        tab.autocal_target.addItem("Whole graph (status only)", None)
        form.addRow("Target node", tab.autocal_target)
        tab.autocal_force = QCheckBox("Force: plan the whole target chain even when fresh")
        form.addRow("", tab.autocal_force)
        layout.addLayout(form)

        actions = QHBoxLayout()
        tab.autocal_refresh_status = QPushButton("Refresh status")
        tab.autocal_refresh_status.clicked.connect(tab._request_autocalibration_status)
        tab.autocal_derive_plan = QPushButton("Derive maintain plan")
        tab.autocal_derive_plan.setToolTip(
            "POST /autocalibration/plans: compute-only; the plan is shown, never executed."
        )
        tab.autocal_derive_plan.clicked.connect(tab._derive_autocalibration_plan)
        actions.addWidget(tab.autocal_refresh_status)
        actions.addWidget(tab.autocal_derive_plan)
        actions.addStretch()
        layout.addLayout(actions)
        tab.autocal_status_summary = QLabel("Status has not been evaluated yet.")
        tab.autocal_status_summary.setWordWrap(True)
        tab.autocal_status_summary.setAccessibleName("Calibration status summary")
        layout.addWidget(tab.autocal_status_summary)

        values_row = QHBoxLayout()
        tab.autocal_value_key = QComboBox()
        tab.autocal_value_key.setEditable(True)
        tab.autocal_value_key.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        tab.autocal_value_key.setAccessibleName("Calibration value key")
        tab.autocal_value_key.lineEdit().setPlaceholderText(
            "scoped key, e.g. block:detection.freq_mhz"
        )
        tab.autocal_value_history = QCheckBox("History, newest")
        tab.autocal_value_history.setToolTip(
            "Unchecked: the one current record for the view. Checked: the newest records "
            "across every tier, up to the limit; the server has no pagination cursor."
        )
        tab.autocal_value_limit = QSpinBox()
        tab.autocal_value_limit.setRange(1, AUTOCAL_VALUES_LIMIT_MAX)
        tab.autocal_value_limit.setValue(AUTOCAL_VALUES_LIMIT_DEFAULT)
        tab.autocal_value_limit.setAccessibleName("Calibration value history limit")
        tab.autocal_load_values = QPushButton("Load values")
        tab.autocal_load_values.clicked.connect(tab._load_autocalibration_values)
        values_row.addWidget(QLabel("Key"))
        values_row.addWidget(tab.autocal_value_key, 1)
        values_row.addWidget(tab.autocal_value_history)
        values_row.addWidget(tab.autocal_value_limit)
        values_row.addWidget(tab.autocal_load_values)
        layout.addLayout(values_row)
        tab.autocal_values_note = QLabel("")
        tab.autocal_values_note.setWordWrap(True)
        tab.autocal_values_note.setObjectName("analysisNotice")
        tab.autocal_values_note.setAccessibleName("Calibration value history note")
        layout.addWidget(tab.autocal_values_note)

        for selector in (tab.autocal_view, tab.autocal_scope_kind, tab.autocal_target):
            selector.currentIndexChanged.connect(
                lambda _index: tab._autocal_status_selectors_changed()
            )
        for selector in (
            tab.autocal_qubit,
            tab.autocal_pair_first,
            tab.autocal_pair_second,
        ):
            selector.valueChanged.connect(
                lambda _value: tab._autocal_status_selectors_changed()
            )
        tab._autocal_scope_kind_changed()
        return group


__all__ = ["EmbeddedInputWorkspace", "FullstackSectionBuilder"]
