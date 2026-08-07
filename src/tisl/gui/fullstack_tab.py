"""PyQt Quantum Fullstack workspace backed exclusively by the HTTP API."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from PyQt6.QtCore import QTimer, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
    QPlainTextEdit,
)

from ..contracts import PARAMETER_WORKSPACE_REFERENCE_FIELD
from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue
from .scan_tab import DEFAULT_QASM
from .circuit_svg import CircuitDiagramError, CircuitSvgView
from .structured_views import (
    AutoCalibrationContractView,
    AutomationContractView,
    SchemaParameterForm,
    StructuredContractView,
)
from .widgets import CurveChart


class FullstackTab(QWidget):
    resolve_device_requested = pyqtSignal(str)
    invoke_device_requested = pyqtSignal(str, str, object)
    compile_requested = pyqtSignal(object, str, int)
    optimize_program_requested = pyqtSignal(object, str, int)
    optimize_control_requested = pyqtSignal(object, str, int)
    compile_automation_requested = pyqtSignal(object, str, int)
    execute_automation_requested = pyqtSignal(object)
    preview_autocalibration_requested = pyqtSignal(object)
    apply_optimization_to_scan_requested = pyqtSignal(object)
    profile_changed = pyqtSignal(str)
    profile_inputs_changed = pyqtSignal(str, object)
    active_parameters_changed = pyqtSignal(object)
    parameter_workspace_valid_changed = pyqtSignal(bool, str)

    def __init__(self) -> None:
        super().__init__()
        self.profiles: list[dict[str, Any]] = []
        self.profile_definitions: dict[str, dict[str, Any]] = {}
        self.profile_drafts: dict[str, dict[str, Any]] = {}
        self.profile_parameter_widgets: dict[tuple[object, ...], QDoubleSpinBox] = {}
        self._dirty_profile_drafts: set[str] = set()
        self._loading_profile_inputs = False
        self.devices: list[dict[str, Any]] = []
        self.device_detail: dict[str, Any] | None = None
        self.device_parameter_widgets: dict[str, QWidget] = {}
        self.optimizers: list[dict[str, Any]] = []
        self.parameter_widgets: dict[str, QWidget] = {}
        self.unsupported_parameters: list[str] = []
        self.pass_checks: list[QCheckBox] = []
        self.automation_profiles: list[dict[str, Any]] = []
        self.automation_blocks: list[dict[str, Any]] = []
        self.automation_parameter_widgets: dict[str, QWidget] = {}
        self.autocalibration_recipes: list[dict[str, Any]] = []
        self._automation_plan_sha256: str | None = None
        self._pending_automation_fingerprint: str | None = None
        self._automation_request_generation = 0
        self._pending_automation_request_id: int | None = None
        self._compile_request_generation = 0
        self._pending_compile_fingerprint: str | None = None
        self._pending_compile_request_id: int | None = None
        self._program_request_generation = 0
        self._pending_program_fingerprint: str | None = None
        self._pending_program_request_id: int | None = None
        self._control_request_generation = 0
        self._pending_control_fingerprint: str | None = None
        self._pending_control_request_id: int | None = None
        self._latest_control_result: dict[str, Any] | None = None
        self._catalog_ready = False
        self._parameter_workspace: dict[str, Any] | None = None
        self._applying_parameter_workspace = False
        self._parameter_workspace_saving = False
        self._auto_compile_timer = QTimer(self)
        self._auto_compile_timer.setSingleShot(True)
        self._auto_compile_timer.setInterval(400)
        self._auto_compile_timer.timeout.connect(self._auto_compile_current)
        self._build()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        context = QHBoxLayout()
        context.addWidget(QLabel("Device profile"))
        self.profile = QComboBox()
        self.profile.currentIndexChanged.connect(self._profile_changed)
        context.addWidget(self.profile, 1)
        self.profile_notice = QLabel("Synthetic reference context")
        self.profile_notice.setWordWrap(True)
        context.addWidget(self.profile_notice, 2)
        root.addLayout(context)

        self.sections = QTabWidget()
        self.circuit_page = self._circuit_page()
        self.input_parameters_page = self._input_parameters_page()
        self.optimization_page = self._optimization_page()
        self.registry_page = self._registry_page()
        self.sections.addTab(self.input_parameters_page, "Input Parameters")
        self.sections.addTab(self.circuit_page, "Circuit")
        self.sections.addTab(self.optimization_page, "Optimization")
        self.sections.addTab(self.registry_page, "Device registry")
        self.sections.setCurrentWidget(self.input_parameters_page)
        # These pages are built by the same API-backed controller but mounted by
        # ControlStudio as first-class workspace tabs.
        self.automation_page = self._automation_page()
        self.automation_page.setObjectName("automationWorkspace")
        self.autocal_page = self._autocalibration_page()
        self.autocal_page.setObjectName("autocalWorkspace")
        self.sections_scroll = QScrollArea()
        self.sections_scroll.setObjectName("fullstackSectionsScroll")
        self.sections_scroll.setWidgetResizable(True)
        self.sections_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.sections_scroll.setWidget(self.sections)
        self.sections_scroll.setMinimumHeight(300)
        root.addWidget(self.sections_scroll, 1)

    def _profile_changed(self) -> None:
        self._load_profile_inputs()
        self._invalidate_compile_preview("Profile changed; auto compile queued.")
        self._schedule_auto_compile()
        self._invalidate_control_request()
        self._invalidate_program_request()
        self._update_optimizer_compatibility()
        profile_id = self.profile.currentData()
        if profile_id:
            self.profile_changed.emit(str(profile_id))
        self._publish_active_parameters()

    def _registry_page(self) -> QWidget:
        page = QWidget(); layout = QHBoxLayout(page)
        controls = QGroupBox("Allowlisted software endpoints")
        controls_layout = QVBoxLayout(controls)
        selector_form = QFormLayout()
        self.device = QComboBox()
        self.method = QComboBox()
        self.device.currentIndexChanged.connect(self._request_device_detail)
        self.method.currentIndexChanged.connect(self._method_changed)
        self.device_args = SchemaParameterForm(accessible_name="Device endpoint input parameters")
        invoke = QPushButton("Invoke endpoint")
        invoke.clicked.connect(self._invoke_device)
        self.invoke_device_button = invoke
        selector_form.addRow("Endpoint", self.device)
        selector_form.addRow("Operation", self.method)
        controls_layout.addLayout(selector_form)
        controls_layout.addWidget(invoke, alignment=Qt.AlignmentFlag.AlignLeft)
        input_group = QGroupBox("Input parameters")
        input_layout = QVBoxLayout(input_group)
        input_hint = QLabel("Required values are marked *; nested arrays use schema-validated tables.")
        input_hint.setWordWrap(True)
        input_hint.setObjectName("analysisNotice")
        input_layout.addWidget(input_hint)
        input_layout.addWidget(self.device_args, 1)
        controls_layout.addWidget(input_group, 1)
        controls.setMinimumWidth(410)
        self.device_schema = StructuredContractView(
            "Select an endpoint.", accessible_name="Device endpoint schema",
        )
        self.device_result = StructuredContractView(
            "No invocation yet.", accessible_name="Device invocation result",
        )
        results = QTabWidget(); results.addTab(self.device_schema, "Schema"); results.addTab(self.device_result, "Result")
        layout.addWidget(controls, 1); layout.addWidget(results, 2)
        return page

    def _input_parameters_page(self) -> QWidget:
        page = QWidget(); layout = QVBoxLayout(page)
        heading = QLabel(
            "Manage the selected profile as structured Fullstack inputs. "
            "Numeric changes are sent as a complete, hashable session override; registered values are not "
            "persisted or changed. Units are display hints; the API validates the complete profile."
        )
        heading.setWordWrap(True)
        heading.setObjectName("analysisNotice")
        layout.addWidget(heading)
        layout.addWidget(self.circuit_input_group)

        identity = QGroupBox("Profile identity")
        identity_form = QFormLayout(identity)
        self.input_device_id = QLabel("—")
        self.input_modality = QLabel("—")
        self.input_addressing = QLabel("—")
        self.input_scope = QLabel("—")
        identity_form.addRow("Device ID", self.input_device_id)
        identity_form.addRow("Modality", self.input_modality)
        identity_form.addRow("Addressing", self.input_addressing)
        identity_form.addRow("Laser-free scope", self.input_scope)
        layout.addWidget(identity)

        parameters = QGroupBox("Input parameters")
        parameters_layout = QVBoxLayout(parameters)
        self.profile_parameter_table = QTableWidget(0, 4)
        self.profile_parameter_table.setHorizontalHeaderLabels([
            "Scope", "Parameter", "Value", "Unit",
        ])
        self.profile_parameter_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.profile_parameter_table.setAlternatingRowColors(True)
        header = self.profile_parameter_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.profile_parameter_table.setColumnWidth(2, 230)
        self.profile_parameter_table.setAccessibleName("Fullstack input parameters")
        parameters_layout.addWidget(self.profile_parameter_table)
        layout.addWidget(parameters, 1)

        self.profile_notes = QLabel("—")
        self.profile_notes.setWordWrap(True)
        self.profile_notes.setObjectName("analysisNotice")
        layout.addWidget(self.profile_notes)
        actions = QHBoxLayout()
        reset = QPushButton("Reset registered values")
        reset.clicked.connect(self._reset_profile_inputs)
        self.reset_profile_inputs = reset
        self.profile_input_status = QLabel("Profile registry is loading…")
        actions.addWidget(reset)
        actions.addWidget(self.profile_input_status, 1)
        layout.addLayout(actions)
        return page

    def _circuit_page(self) -> QWidget:
        page = QWidget(); layout = QVBoxLayout(page)
        editor_group = QGroupBox("OpenQASM subset")
        editor_layout = QVBoxLayout(editor_group)
        self.qasm = QPlainTextEdit(DEFAULT_QASM)
        self.qasm.textChanged.connect(self._compile_input_changed)
        editor_layout.addWidget(self.qasm)
        compile_button = QPushButton("Compile now")
        compile_button.setObjectName("primaryButton")
        compile_button.clicked.connect(self._compile)
        self.compile_button = compile_button
        self.auto_compile = QCheckBox("Auto compile")
        self.auto_compile.setChecked(True)
        self.auto_compile.setToolTip(
            "Compile after initial API bootstrap and 400 ms after QASM or profile changes."
        )
        self.auto_compile.toggled.connect(self._auto_compile_toggled)
        self.compile_summary = QLabel("Not compiled yet.")
        self.compile_summary.setWordWrap(True)
        actions = QHBoxLayout()
        actions.addWidget(compile_button)
        actions.addWidget(self.auto_compile)
        actions.addWidget(self.compile_summary, 1)
        editor_layout.addLayout(actions)
        self.circuit_input_group = editor_group

        self.circuit_views = QTabWidget()
        self.circuit_views.setObjectName("circuitRepresentations")
        self.abstract_circuit = QTableWidget(0, 5)
        self.abstract_circuit.setHorizontalHeaderLabels([
            "#", "Gate", "Class", "Qubits", "Angle",
        ])
        self.abstract_circuit.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.abstract_circuit.horizontalHeader().setStretchLastSection(True)
        self.abstract_circuit.setAccessibleName("Abstract circuit operation table")
        self.primitive_circuit = QTableWidget(0, 6)
        self.primitive_circuit.setHorizontalHeaderLabels([
            "#", "Primitive", "Class", "Qubits", "Angle", "Gate code",
        ])
        self.primitive_circuit.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.primitive_circuit.horizontalHeader().setStretchLastSection(True)
        self.primitive_circuit.setAccessibleName("Primitive circuit operation table")
        self.timing = QTableWidget(0, 11)
        self.timing.setHorizontalHeaderLabels([
            "#", "Gate", "Qubits", "Channel", "Start µs", "Duration µs", "Freq MHz",
            "Amplitude", "Phase", "PM depth", "Detuning MHz",
        ])
        self.timing.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.timing.horizontalHeader().setStretchLastSection(True)
        self.abstract_svg_view = CircuitSvgView("Abstract Circuit")
        self.primitive_svg_view = CircuitSvgView("Primitive Circuit")
        abstract_representation = QSplitter(Qt.Orientation.Vertical)
        abstract_representation.addWidget(self.abstract_svg_view)
        abstract_representation.addWidget(self.abstract_circuit)
        abstract_representation.setSizes([430, 150])
        primitive_representation = QSplitter(Qt.Orientation.Vertical)
        primitive_representation.addWidget(self.primitive_svg_view)
        primitive_representation.addWidget(self.primitive_circuit)
        primitive_representation.setSizes([430, 150])
        self.circuit_views.addTab(abstract_representation, "Abstract Circuit")
        self.circuit_views.addTab(primitive_representation, "Primitive Circuit")
        self.circuit_views.addTab(self.timing, "Pulse Schedule")
        layout.addWidget(self.circuit_views, 1)
        self.compile_details = StructuredContractView(
            "Compiled contract will appear here.", accessible_name="Compiled circuit details",
        )
        self.compile_details.setMaximumHeight(250)
        layout.addWidget(self.compile_details)
        return page

    def _optimization_page(self) -> QWidget:
        page = QWidget(); page_layout = QVBoxLayout(page)
        splitter = QSplitter(Qt.Orientation.Vertical)

        program = QGroupBox("Deterministic circuit pipeline")
        program_layout = QVBoxLayout(program)
        program_layout.addWidget(QLabel(
            "Allowlisted passes with ideal state-vector equivalence. This is not hardware fidelity."
        ))
        self.passes = QWidget(); self.passes_layout = QHBoxLayout(self.passes)
        self.passes_layout.setContentsMargins(0, 0, 0, 0)
        program_layout.addWidget(self.passes)
        optimize = QPushButton("Optimize and simulate")
        optimize.clicked.connect(self._optimize_program)
        self.optimize_program = optimize
        program_layout.addWidget(optimize, alignment=Qt.AlignmentFlag.AlignLeft)
        self.program_result = StructuredContractView(
            "Not run yet.", accessible_name="Program optimization result",
        )
        program_layout.addWidget(self.program_result)

        control = QGroupBox("Rabi && MS control design")
        control_layout = QVBoxLayout(control)
        top = QHBoxLayout()
        self.optimizer = QComboBox()
        self.optimizer.currentIndexChanged.connect(self._optimizer_changed)
        self.optimizer_state = QLabel("Ready")
        top.addWidget(QLabel("Target")); top.addWidget(self.optimizer, 1); top.addWidget(self.optimizer_state)
        control_layout.addLayout(top)
        self.optimizer_description = QLabel(); self.optimizer_description.setWordWrap(True)
        control_layout.addWidget(self.optimizer_description)
        self.parameters = QWidget(); self.parameters_layout = QFormLayout(self.parameters)
        control_layout.addWidget(self.parameters)
        run_control = QPushButton("Optimize control parameters")
        run_control.clicked.connect(self._optimize_control)
        self.run_control = run_control
        self.apply_control_to_scan = QPushButton("Apply best parameters to Scan")
        self.apply_control_to_scan.setEnabled(False)
        self.apply_control_to_scan.clicked.connect(self._apply_control_result_to_scan)
        control_actions = QHBoxLayout()
        control_actions.addWidget(run_control)
        control_actions.addWidget(self.apply_control_to_scan)
        control_actions.addStretch()
        control_layout.addLayout(control_actions)
        integration_notice = QLabel(
            "The API declares which optimized values become Scan axes or sequence setpoints."
        )
        integration_notice.setWordWrap(True)
        control_layout.addWidget(integration_notice)
        lower = QSplitter(Qt.Orientation.Horizontal)
        self.control_chart = CurveChart()
        self.control_result = StructuredContractView(
            "Choose a target and run the optimizer.", accessible_name="Control optimization result",
        )
        lower.addWidget(self.control_chart); lower.addWidget(self.control_result)
        lower.setSizes([650, 550])
        control_layout.addWidget(lower)

        splitter.addWidget(program); splitter.addWidget(control); splitter.setSizes([260, 560])
        page_layout.addWidget(splitter)
        return page

    def _automation_page(self) -> QWidget:
        page = QWidget(); layout = QVBoxLayout(page)
        automation = QGroupBox("Composable device automation")
        automation_layout = QVBoxLayout(automation)
        self.automation_result = AutomationContractView()
        input_page = QWidget()
        input_layout = QVBoxLayout(input_page)
        input_notice = QLabel(
            "Select one registered profile, edit its schema-owned parameters, then compile or execute."
        )
        input_notice.setWordWrap(True)
        input_notice.setObjectName("analysisNotice")
        input_layout.addWidget(input_notice)
        selector = QHBoxLayout()
        self.automation_profile = QComboBox()
        self.automation_profile.currentIndexChanged.connect(self._automation_profile_changed)
        selector.addWidget(QLabel("Profile")); selector.addWidget(self.automation_profile, 1)
        self.automation_state = QLabel("Registry loading")
        selector.addWidget(self.automation_state)
        input_layout.addLayout(selector)
        self.automation_description = QLabel()
        self.automation_description.setWordWrap(True)
        input_layout.addWidget(self.automation_description)
        parameter_group = QGroupBox("Profile parameters")
        parameter_layout = QVBoxLayout(parameter_group)
        self.automation_parameter_form = SchemaParameterForm(
            accessible_name="Automation profile input parameters"
        )
        self.automation_parameter_form.valueChanged.connect(self._invalidate_automation_plan)
        self.automation_parameter_form.valueChanged.connect(self._publish_active_parameters)
        self.automation_parameters_layout = self.automation_parameter_form.form
        parameter_layout.addWidget(self.automation_parameter_form)
        input_layout.addWidget(parameter_group, 1)
        actions = QHBoxLayout()
        validate = QPushButton("Compile / preflight")
        validate.clicked.connect(self._compile_automation)
        self.compile_automation = validate
        execute = QPushButton("Execute simulated plan")
        execute.setObjectName("primaryButton")
        execute.clicked.connect(self._execute_automation)
        self.execute_automation = execute
        actions.addWidget(validate); actions.addWidget(execute); actions.addStretch()
        input_layout.addLayout(actions)
        self.automation_sections = self.automation_result.tabs
        self.automation_sections.setObjectName("automationSections")
        self.automation_sections.insertTab(0, input_page, "Input Parameters")
        self.automation_sections.setTabText(1, "Profile Plan")
        self.automation_input_page = input_page
        self.automation_sections.setCurrentWidget(input_page)
        automation_layout.addWidget(self.automation_result, 1)
        self.automation_workspace_scroll = QScrollArea()
        self.automation_workspace_scroll.setObjectName("automationWorkspaceScroll")
        self.automation_workspace_scroll.setWidgetResizable(True)
        self.automation_workspace_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.automation_workspace_scroll.setWidget(automation)
        self.automation_workspace_scroll.setMinimumHeight(300)
        layout.addWidget(self.automation_workspace_scroll, 1)
        return page

    def _autocalibration_page(self) -> QWidget:
        page = QWidget(); layout = QVBoxLayout(page)
        autocal = QGroupBox("AutoCalibration preview")
        autocal_layout = QVBoxLayout(autocal)
        self.autocal_result = AutoCalibrationContractView(
            "Synthetic candidates are preview-only; this service has no trusted-real writeback provider."
        )
        input_page = QWidget()
        input_layout = QVBoxLayout(input_page)
        scope = QLabel(
            "Preview a candidate derived from a completed server run. Synthetic evidence cannot be committed."
        )
        scope.setWordWrap(True)
        scope.setObjectName("analysisNotice")
        input_layout.addWidget(scope)
        inputs = QWidget(); input_form = QFormLayout(inputs)
        self.autocal_recipe = QComboBox()
        self.autocal_run_id = QLineEdit()
        self.autocal_run_id.setPlaceholderText("Completed run id")
        self.autocal_run_id.textChanged.connect(lambda _text: self._publish_active_parameters())
        self.autocal_recipe.currentIndexChanged.connect(
            lambda _index: self._publish_active_parameters()
        )
        preview = QPushButton("Preview candidate from server run")
        preview.clicked.connect(self._preview_autocalibration)
        self.preview_autocalibration = preview
        input_form.addRow("Recipe", self.autocal_recipe)
        input_form.addRow("Run ID", self.autocal_run_id)
        input_form.addRow("", preview)
        input_layout.addWidget(inputs)
        input_layout.addStretch()
        self.autocal_sections = self.autocal_result.tabs
        self.autocal_sections.setObjectName("autocalSections")
        self.autocal_sections.insertTab(0, input_page, "Input Parameters")
        self.autocal_input_page = input_page
        self.autocal_sections.setCurrentWidget(input_page)
        autocal_layout.addWidget(self.autocal_result, 1)
        self.autocal_workspace_scroll = QScrollArea()
        self.autocal_workspace_scroll.setObjectName("autocalWorkspaceScroll")
        self.autocal_workspace_scroll.setWidgetResizable(True)
        self.autocal_workspace_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.autocal_workspace_scroll.setWidget(autocal)
        self.autocal_workspace_scroll.setMinimumHeight(300)
        layout.addWidget(self.autocal_workspace_scroll, 1)
        return page

    def set_catalog(self, payload: dict[str, Any]) -> None:
        self._catalog_ready = False
        self._auto_compile_timer.stop()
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
        self.autocal_result.set_graph({
            "graph": payload.get("autocalibration_graph", {}),
            "writeback": "disabled without server-side trusted-real evidence",
        })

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
            if isinstance(values.get(WorkspaceValue.AUTOCAL_RUN_ID), str):
                self.autocal_run_id.setText(values[WorkspaceValue.AUTOCAL_RUN_ID])

            passes = values.get(WorkspaceValue.PROGRAM_PASSES)
            if isinstance(passes, list) and all(isinstance(item, str) for item in passes):
                selected_passes = set(passes)
                for checkbox in self.pass_checks:
                    checkbox.setChecked(str(checkbox.property("pass_id")) in selected_passes)
        finally:
            self._applying_parameter_workspace = False

        self.profile_input_status.setText(
            f"Central workspace revision {snapshot.get('revision')} · active snapshot"
        )
        self._invalidate_compile_preview("Central parameters changed; auto compile queued.")
        self._invalidate_program_request()
        self._invalidate_control_request()
        self._invalidate_automation_plan()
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

    def _invalidate_compile_preview(self, message: str) -> None:
        self._pending_compile_fingerprint = None
        self._pending_compile_request_id = None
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

    def _selected_optimizer(self) -> dict[str, Any] | None:
        return next((item for item in self.optimizers if item["optimizer_id"] == self.optimizer.currentData()), None)

    def _clear_parameter_form(self) -> None:
        while self.parameters_layout.rowCount():
            self.parameters_layout.removeRow(0)
        self.parameter_widgets = {}
        self.unsupported_parameters = []

    def _clear_automation_form(self) -> None:
        self.automation_parameter_form.clear()
        self.automation_parameter_widgets = {}

    def _selected_automation_profile(self) -> dict[str, Any] | None:
        return next(
            (
                item for item in self.automation_profiles
                if item["profile_id"] == self.automation_profile.currentData()
            ),
            None,
        )

    def _automation_nested_schema(
        self, profile: dict[str, Any], parameter_id: str,
    ) -> dict[str, Any] | None:
        """Resolve a JSON parameter schema through its registered block binding."""

        schemas: list[dict[str, Any]] = []
        blocks = {
            str(block.get("block_id")): block
            for block in self.automation_blocks
            if isinstance(block, dict)
        }
        for step in profile.get("steps", []):
            if not isinstance(step, dict):
                continue
            block = blocks.get(str(step.get("block_id")))
            if not isinstance(block, dict):
                continue
            arguments = step.get("arguments", {})
            if not isinstance(arguments, dict):
                continue
            for argument_name, binding in arguments.items():
                if binding != {"$parameter": parameter_id}:
                    continue
                declared = next(
                    (
                        item for item in block.get("parameters", [])
                        if isinstance(item, dict) and item.get("name") == argument_name
                    ),
                    None,
                )
                if isinstance(declared, dict) and isinstance(declared.get("schema"), dict):
                    schemas.append(copy.deepcopy(declared["schema"]))
        if not schemas:
            return None
        canonical = {
            json.dumps(schema, sort_keys=True, separators=(",", ":")) for schema in schemas
        }
        return schemas[0] if len(canonical) == 1 else None

    def _automation_profile_changed(self) -> None:
        profile = self._selected_automation_profile()
        self._invalidate_automation_plan()
        self._clear_automation_form()
        if profile is None:
            self.automation_state.setText("No profile")
            self.execute_automation.setEnabled(False)
            return
        self.automation_description.setText(profile["description"])
        parameters = copy.deepcopy(list(profile.get("parameters", [])))
        for parameter in parameters:
            if parameter.get("kind") == "json" and not isinstance(parameter.get("schema"), dict):
                parameter["schema"] = self._automation_nested_schema(
                    profile, str(parameter.get("parameter_id", ""))
                )
        self.automation_parameter_form.set_parameters(parameters)
        self.automation_parameter_widgets = dict(self.automation_parameter_form.editors)
        unsupported = self.automation_parameter_form.unsupported
        self.automation_state.setText(
            f"{len(profile.get('steps', []))} blocks · {len(profile.get('parameters', []))} parameters"
            if not unsupported else f"Unsupported: {', '.join(unsupported)}"
        )
        self.execute_automation.setEnabled(False)
        self.automation_result.set_profile({
            "profile_id": profile["profile_id"],
            "profile_sha256": profile["sha256"],
            "parameters": profile.get("parameters", []),
            "steps": profile.get("steps", []),
            "notes": profile.get("notes", []),
        })
        self._publish_active_parameters()

    def _automation_body(self) -> dict[str, Any] | None:
        profile = self._selected_automation_profile()
        if profile is None:
            return None
        try:
            values = self._workspace_value(
                WorkspaceValue.AUTOMATION_PARAMETERS,
                self.automation_parameter_form.values(),
            )
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "Invalid automation parameter", str(exc))
            return None
        profile_id = self._workspace_selection(
            WorkspaceSelection.AUTOMATION_PROFILE, profile["profile_id"]
        )
        return self._attach_workspace_identity({
            "profile_id": profile_id,
            "parameters": values,
        })

    def _automation_fingerprint(self, body: dict[str, Any]) -> str:
        raw = json.dumps(
            body, ensure_ascii=False, allow_nan=False,
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _invalidate_automation_plan(self, *_args: object) -> None:
        self._automation_plan_sha256 = None
        self._pending_automation_fingerprint = None
        self._pending_automation_request_id = None
        if hasattr(self, "execute_automation"):
            self.execute_automation.setEnabled(False)
            self.execute_automation.setText("Execute simulated plan · preflight required")

    def _compile_automation(self) -> None:
        if self._parameter_workspace_saving:
            return
        body = self._automation_body()
        if body is not None:
            self._automation_plan_sha256 = None
            fingerprint = self._automation_fingerprint(body)
            self._automation_request_generation += 1
            request_id = self._automation_request_generation
            self._pending_automation_fingerprint = fingerprint
            self._pending_automation_request_id = request_id
            self.execute_automation.setEnabled(False)
            self.automation_state.setText("Preflighting")
            self.compile_automation_requested.emit(body, fingerprint, request_id)

    def _execute_automation(self) -> None:
        if self._parameter_workspace_saving:
            return
        body = self._automation_body()
        if body is not None and self._automation_plan_sha256 is not None:
            body["plan_sha256"] = self._automation_plan_sha256
            self.automation_state.setText("Executing")
            self.execute_automation_requested.emit(body)

    def show_automation_result(
        self,
        result: dict[str, Any],
        *,
        request_fingerprint: str | None = None,
        request_id: int | None = None,
        request_workspace: dict[str, Any] | None = None,
    ) -> None:
        if (
            request_workspace is not None
            and request_workspace != self._workspace_identity()
        ):
            return
        if result.get("executed") is False:
            if (
                request_id != self._pending_automation_request_id
                or request_fingerprint != self._pending_automation_fingerprint
            ):
                return
            current = self._automation_body()
            current_fingerprint = (
                None if current is None else self._automation_fingerprint(current)
            )
            if (
                self._pending_automation_fingerprint is None
                or current_fingerprint != request_fingerprint
            ):
                self._invalidate_automation_plan()
                self.automation_state.setText("Stale compile discarded")
                return
            self._automation_plan_sha256 = str(result["plan"]["plan_sha256"])
            self._pending_automation_fingerprint = None
            self._pending_automation_request_id = None
            self.execute_automation.setEnabled(True)
            self.execute_automation.setText("Execute simulated plan")
        self.automation_state.setText(
            "Compiled" if result.get("executed") is False else str(result.get("status", "Complete")).title()
        )
        self.automation_result.set_result(result)

    def show_automation_error(
        self,
        message: str,
        *,
        request_fingerprint: str | None = None,
        request_id: int | None = None,
        request_workspace: dict[str, Any] | None = None,
    ) -> None:
        if (
            request_workspace is not None
            and request_workspace != self._workspace_identity()
        ):
            return
        if (
            request_fingerprint is not None
            and (
                request_id != self._pending_automation_request_id
                or request_fingerprint != self._pending_automation_fingerprint
            )
        ):
            return
        self._invalidate_automation_plan()
        self.automation_state.setText("Rejected")
        self.automation_result.setPlainText(f"Automation rejected: {message}")

    def _preview_autocalibration(self) -> None:
        if self._parameter_workspace_saving:
            return
        run_id = str(
            self._workspace_value(
                WorkspaceValue.AUTOCAL_RUN_ID, self.autocal_run_id.text().strip()
            )
        ).strip()
        if not run_id:
            QMessageBox.warning(self, "Run ID required", "Choose a completed server-side run.")
            return
        body = {
            "recipe_id": self._workspace_selection(
                WorkspaceSelection.AUTOCAL_RECIPE, self.autocal_recipe.currentData()
            ),
            "run_id": run_id,
        }
        self.preview_autocalibration_requested.emit(self._attach_workspace_identity(body))

    def show_autocalibration_result(
        self,
        result: dict[str, Any],
        *,
        request_workspace: dict[str, Any] | None = None,
    ) -> None:
        if (
            request_workspace is not None
            and request_workspace != self._workspace_identity()
        ):
            return
        self.autocal_result.set_candidate(result)

    def show_autocalibration_error(
        self,
        message: str,
        *,
        request_workspace: dict[str, Any] | None = None,
    ) -> None:
        if (
            request_workspace is not None
            and request_workspace != self._workspace_identity()
        ):
            return
        self.autocal_result.setPlainText(f"AutoCalibration rejected: {message}")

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


__all__ = ["FullstackTab"]
