"""PyQt Scan workspace: templates, sequence contracts, runs, and evidence."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from typing import Any

from PyQt6.QtCore import QSettings, Qt, pyqtSignal
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
    QProgressBar,
    QScrollArea,
    QSizePolicy,
    QDialog,
    QDialogButtonBox,
)

from ..contracts import PARAMETER_WORKSPACE_REFERENCE_FIELD, PLUGIN_PARAMETERS_KEY
from ..contracts.workspace_keys import WorkspaceSelection, WorkspaceValue
from .livepoint import LivePointPanel
from .structured_views import (
    EventTimelineView,
    SchemaParameterForm,
    StructuredContractView,
    compact_value,
)
from .widgets import ProfileSummaryView

DEFAULT_QASM = (
    "qubit[2] q;\n"
    "rx(pi) q[0];\n"
    "cx q[0], q[1];\n"
    "measure q[0];\n"
    "measure q[1];\n"
)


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


class ScanTab(QWidget):
    submit_requested = pyqtSignal(object)
    terminate_requested = pyqtSignal(str)
    compile_sequence_requested = pyqtSignal(object)
    run_terminal = pyqtSignal(str)
    program_requested = pyqtSignal(str)
    profile_changed = pyqtSignal(str)
    control_state_changed = pyqtSignal(bool, bool)
    active_parameters_changed = pyqtSignal(object)
    parameter_workspace_valid_changed = pyqtSignal(bool, str)

    def __init__(self) -> None:
        super().__init__()
        self.settings = QSettings("TISL", "ControlStudio")
        self.scans: list[dict[str, Any]] = []
        self.remote_scans: list[dict[str, Any]] = []
        self.blocks: list[dict[str, Any]] = []
        self.profiles: list[dict[str, Any]] = []
        self.profile_drafts: dict[str, dict[str, Any]] = {}
        self.lanes: list[dict[str, Any]] = []
        self.plugins: dict[str, dict[str, Any]] = {}
        self._plugin_form_adapter: str | None = None
        self.synthetic_models: dict[str, dict[str, Any]] = {}
        self.compiled_sequence: dict[str, Any] | None = None
        self._draft_revision = 0
        self._compiled_fingerprint: str | None = None
        self._compiled_revision: int | None = None
        self._pending_compile_fingerprint: str | None = None
        self._pending_compile_revision: int | None = None
        self._compiled_addresses: tuple[str, ...] = ()
        self._submission_in_progress = False
        self._active_template_extras: dict[str, Any] = {}
        self._parameter_workspace: dict[str, Any] | None = None
        self._applying_parameter_workspace = False
        self._parameter_workspace_valid = True
        self._parameter_workspace_saving = False
        self.program_qasm = DEFAULT_QASM
        self.current_run_id: str | None = None
        self.points: list[dict[str, float]] = []
        self._build()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        self.sections = QTabWidget()
        self.sections.setObjectName("scanSections")
        input_page = QWidget()
        input_layout = QVBoxLayout(input_page)
        pane_controls = QHBoxLayout()
        self.profile_toggle = QPushButton("Hide Setup")
        self.profile_toggle.setAccessibleName("Toggle Experiment Setup pane")
        self.profile_toggle.clicked.connect(self.toggle_profile_pane)
        pane_controls.addWidget(self.profile_toggle)
        pane_controls.addStretch()
        self.livepoint_toggle = QPushButton("Hide LivePoint")
        self.livepoint_toggle.setAccessibleName("Toggle LivePoint pane")
        self.livepoint_toggle.clicked.connect(self.toggle_livepoint_pane)
        pane_controls.addWidget(self.livepoint_toggle)
        input_layout.addLayout(pane_controls)

        self.run_status_group = QGroupBox("Run status")
        self.run_status_group.setObjectName("runStatusGroup")
        self.run_status_group.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum
        )
        status_layout = QFormLayout(self.run_status_group)
        self.run_state = QLabel("Ready")
        self.run_id = QLabel("—")
        self.progress = QProgressBar(); self.progress.setRange(0, 1); self.progress.setValue(0)
        self.fit = QLabel("—"); self.fit.setWordWrap(True)
        status_layout.addRow("State", self.run_state)
        status_layout.addRow("Run ID", self.run_id)
        status_layout.addRow("Progress", self.progress)
        status_layout.addRow("Fit", self.fit)
        input_layout.addWidget(self.run_status_group)

        self.workspace_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.workspace_splitter.setObjectName("scanWorkspaceSplitter")
        self.workspace_splitter.setHandleWidth(7)
        self.workspace_splitter.setChildrenCollapsible(True)
        self.workspace_splitter.splitterMoved.connect(self._workspace_splitter_moved)
        input_layout.addWidget(self.workspace_splitter)

        profile_pane = QWidget()
        profile_pane.setObjectName("experimentSetupContent")
        profile_layout = QVBoxLayout(profile_pane)

        setup_group = QGroupBox("Experiment Setup")
        setup_layout = QVBoxLayout(setup_group)
        template_label = QLabel("Experiment Profile")
        self.profile_search = QLineEdit()
        self.profile_search.setPlaceholderText("Quick Open: filter profiles by name, category, or tag (Ctrl+P)")
        self.profile_search.setClearButtonEnabled(True)
        self.profile_search.setAccessibleName("Filter experiment profiles")
        self.profile_search.textChanged.connect(lambda _text: self._refresh_templates())
        self.template = QComboBox()
        self.template.setAccessibleName("Experiment profile")
        self.template.currentIndexChanged.connect(self.load_selected_template)
        self.template_summary = QLabel("Experiment profile registry is loading…")
        self.template_summary.setWordWrap(True)
        self.template_summary.setObjectName("analysisNotice")
        self.quick_open_shortcut = QShortcut(QKeySequence("Ctrl+P"), self)
        self.quick_open_shortcut.activated.connect(self._focus_profile_search)
        setup_layout.addWidget(template_label)
        setup_layout.addWidget(self.profile_search)
        setup_layout.addWidget(self.template)
        setup_layout.addWidget(self.template_summary)
        self.model_arguments_group = QGroupBox("Experiment model arguments")
        model_arguments_layout = QVBoxLayout(self.model_arguments_group)
        self.model_arguments = SchemaParameterForm(
            accessible_name="Synthetic experiment model input parameters"
        )
        self.model_arguments.valueChanged.connect(self._model_arguments_changed)
        model_arguments_layout.addWidget(self.model_arguments)
        self.model_arguments_group.setVisible(False)
        setup_layout.addWidget(self.model_arguments_group)
        actions = QHBoxLayout()
        self.save_draft = QPushButton("Save draft")
        self.export = QPushButton("Export JSON")
        self.delete_draft = QPushButton("Delete draft")
        self.save_draft.clicked.connect(self.save_local_draft)
        self.export.clicked.connect(self.export_scan)
        self.delete_draft.clicked.connect(self.delete_local_draft)
        actions.addWidget(self.save_draft)
        actions.addWidget(self.export)
        actions.addWidget(self.delete_draft)
        setup_layout.addLayout(actions)

        profile_label = QLabel("Registered device profile")
        self.profile = QComboBox()
        self.profile.setAccessibleName("Device profile")
        self.profile.currentIndexChanged.connect(self._profile_selection_changed)
        self.profile_details = ProfileSummaryView("Profile registry is loading…")
        self.profile_details.setAccessibleName("Selected profile details")
        setup_layout.addWidget(profile_label)
        setup_layout.addWidget(self.profile)
        setup_layout.addWidget(self.profile_details, 1)
        profile_layout.addWidget(setup_group, 1)
        profile_scope = QLabel(
            "The selected template and registered device profile form one Scan input context. "
            "They are used together by sequence compilation and execution."
        )
        profile_scope.setWordWrap(True)
        profile_scope.setObjectName("analysisNotice")
        profile_layout.addWidget(profile_scope)
        self.setup_pane = QScrollArea()
        self.setup_pane.setObjectName("experimentSetupPane")
        self.setup_pane.setWidgetResizable(True)
        self.setup_pane.setFrameShape(QScrollArea.Shape.NoFrame)
        self.setup_pane.setWidget(profile_pane)
        self.setup_pane.setMinimumWidth(260)
        self.setup_pane.setMinimumHeight(300)

        configure = QWidget()
        configure_layout = QVBoxLayout(configure)

        run_config = QGroupBox("Run configuration")
        form = QFormLayout(run_config)
        self.lane = QComboBox()
        self.analysis = QComboBox()
        self.analysis.addItems(["rabi", "exponential_decay", "linear"])
        self.shots = QSpinBox(); self.shots.setRange(1, 10_000_000); self.shots.setValue(200)
        self.seed = QSpinBox(); self.seed.setRange(0, 2_147_483_647); self.seed.setValue(20260806)
        self.qubits = QLineEdit("0,1")
        self.qubits.textChanged.connect(
            lambda _text: self._invalidate_compiled_plan("Qubit selection changed; recompile this sequence.")
        )
        self.readout = QComboBox(); self.readout.addItems(["host_model", "edge_counter"])
        for label, widget in (
            ("Execution lane", self.lane),
            ("Analysis", self.analysis), ("Shots", self.shots),
            ("Seed", self.seed), ("Qubits", self.qubits), ("Readout", self.readout),
        ):
            form.addRow(label, widget)
        self.claim_ceiling = QLabel("—")
        self.claim_ceiling.setWordWrap(True)
        form.addRow("Claim ceiling", self.claim_ceiling)
        self.lane.currentIndexChanged.connect(self._lane_selection_changed)
        self.analysis.currentTextChanged.connect(lambda _text: self._publish_active_parameters())
        self.shots.valueChanged.connect(lambda _value: self._publish_active_parameters())
        self.seed.valueChanged.connect(lambda _value: self._publish_active_parameters())
        self.qubits.textChanged.connect(lambda _text: self._publish_active_parameters())
        self.readout.currentTextChanged.connect(lambda _text: self._publish_active_parameters())
        configure_layout.addWidget(run_config)

        self.plugin_arguments_group = QGroupBox("Execution plugin parameters")
        plugin_arguments_layout = QVBoxLayout(self.plugin_arguments_group)
        self.plugin_arguments = SchemaParameterForm(
            accessible_name="Execution plugin input parameters"
        )
        self.plugin_arguments.valueChanged.connect(
            self._plugin_arguments_changed
        )
        plugin_arguments_layout.addWidget(self.plugin_arguments)
        self.plugin_arguments_group.setVisible(False)
        configure_layout.addWidget(self.plugin_arguments_group)

        sequence = QGroupBox("Experiment sequence")
        sequence_layout = QVBoxLayout(sequence)
        self.program_status = QLabel(
            "Quantum program is owned by the Quantum Fullstack tab. This sequence references it read-only."
        )
        self.program_status.setWordWrap(True)
        sequence_layout.addWidget(self.program_status)
        self.sequence_table = QTableWidget(0, 4)
        self.sequence_table.setHorizontalHeaderLabels(["Enabled", "Block", "Instance", "Parameters"])
        self.sequence_table.horizontalHeader().setStretchLastSection(True)
        self.sequence_table.setMinimumHeight(170)
        self.sequence_table.itemChanged.connect(
            lambda _item: self._invalidate_compiled_plan("Sequence changed; recompile before running.")
        )
        self.sequence_table.itemChanged.connect(lambda _item: self._publish_active_parameters())
        self.sequence_table.cellDoubleClicked.connect(self._sequence_cell_double_clicked)
        self.sequence_table.model().rowsInserted.connect(
            lambda *_args: self._invalidate_compiled_plan("Sequence changed; recompile before running.")
        )
        self.sequence_table.model().rowsInserted.connect(
            lambda *_args: self._publish_active_parameters()
        )
        self.sequence_table.model().rowsRemoved.connect(
            lambda *_args: self._invalidate_compiled_plan("Sequence changed; recompile before running.")
        )
        self.sequence_table.model().rowsRemoved.connect(
            lambda *_args: self._publish_active_parameters()
        )
        sequence_layout.addWidget(self.sequence_table)
        seq_actions = QHBoxLayout()
        self.add_block = QPushButton("+ Block")
        self.remove_block = QPushButton("− Block")
        self.edit_block_parameters = QPushButton("Edit Parameters")
        self.compile_sequence = QPushButton("Compile sequence")
        self.add_block.clicked.connect(self._add_block_dialog)
        self.remove_block.clicked.connect(self._remove_selected_block)
        self.edit_block_parameters.clicked.connect(self._edit_selected_block_parameters)
        self.compile_sequence.clicked.connect(self.request_sequence_compile)
        seq_actions.addWidget(self.add_block); seq_actions.addWidget(self.remove_block)
        seq_actions.addWidget(self.edit_block_parameters)
        seq_actions.addStretch(); seq_actions.addWidget(self.compile_sequence)
        sequence_layout.addLayout(seq_actions)
        self.sequence_status = QLabel("Not compiled")
        sequence_layout.addWidget(self.sequence_status)
        configure_layout.addWidget(sequence)

        axes = QGroupBox("Scan axes")
        axes_layout = QVBoxLayout(axes)
        self.axes_table = QTableWidget(0, 5)
        self.axes_table.setHorizontalHeaderLabels(["Scope", "Parameter", "Start", "Stop", "Points"])
        self.axes_table.horizontalHeader().setStretchLastSection(True)
        self.axes_table.itemChanged.connect(lambda _item: self._axis_draft_changed())
        self.axes_table.model().rowsInserted.connect(lambda *_args: self._axis_draft_changed())
        self.axes_table.model().rowsRemoved.connect(lambda *_args: self._axis_draft_changed())
        axes_layout.addWidget(self.axes_table)
        axis_actions = QHBoxLayout()
        self.add_axis_button = QPushButton("+ Axis"); remove_axis = QPushButton("− Axis")
        self.add_axis_button.clicked.connect(self._add_axis_dialog)
        remove_axis.clicked.connect(self._remove_selected_axis)
        axis_actions.addWidget(self.add_axis_button); axis_actions.addWidget(remove_axis); axis_actions.addStretch()
        axes_layout.addLayout(axis_actions)
        configure_layout.addWidget(axes)

        controls = QHBoxLayout()
        self.run_button = QPushButton("Run scan")
        self.run_button.setObjectName("primaryButton")
        self.stop_button = QPushButton("Stop")
        self.stop_button.setEnabled(False)
        self.run_button.clicked.connect(self.request_run)
        self.stop_button.clicked.connect(self.request_stop)
        controls.addWidget(self.run_button); controls.addWidget(self.stop_button); controls.addStretch()
        configure_layout.addLayout(controls)
        configure_layout.addStretch()

        self.livepoint_group = QGroupBox("LivePoint analysis")
        livepoint_layout = QVBoxLayout(self.livepoint_group)
        self.livepoint = LivePointPanel()
        livepoint_layout.addWidget(self.livepoint)
        details = QTabWidget()
        self.evidence = StructuredContractView(
            "Evidence will appear after a run settles.", accessible_name="Evidence and limitations",
        )
        self.events = EventTimelineView("Lifecycle and point events will appear here.")
        details.addTab(self.evidence, "Evidence && limitations")
        details.addTab(self.events, "Live events")

        self.configure_scroll = QScrollArea()
        self.configure_scroll.setWidgetResizable(True)
        self.configure_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.configure_scroll.setWidget(configure)
        self.configure_scroll.setMinimumWidth(540)
        self.configure_scroll.setMinimumHeight(300)

        self.workspace_splitter.addWidget(self.setup_pane)
        self.workspace_splitter.addWidget(self.configure_scroll)
        self.workspace_splitter.addWidget(self.livepoint_group)
        self.workspace_splitter.setCollapsible(0, True)
        self.workspace_splitter.setCollapsible(1, False)
        self.workspace_splitter.setCollapsible(2, True)

        evidence_page = QWidget()
        evidence_layout = QVBoxLayout(evidence_page)
        evidence_notice = QLabel(
            "Evidence boundaries and ordered lifecycle events remain attached to the completed run."
        )
        evidence_notice.setWordWrap(True)
        evidence_notice.setObjectName("analysisNotice")
        evidence_layout.addWidget(evidence_notice)
        evidence_layout.addWidget(details, 1)

        self.input_parameters_page = input_page
        self.run_monitor_page = input_page
        self.evidence_page = evidence_page
        self.sections.addTab(input_page, "Input / Run / LivePoint")
        self.sections.addTab(evidence_page, "Evidence")
        self.sections.setCurrentWidget(input_page)
        root.addWidget(self.sections)
        self._last_profile_width = 320
        self._last_livepoint_width = 610
        self._restore_splitter_sizes()

    @property
    def chart(self):
        """Compatibility alias for the primary scan projection.

        The separate aggregate Scan curve was retired in favor of the typed
        per-qubit probability view; callers that previously selected ``chart``
        now receive that primary projection.
        """
        return self.livepoint.probability_chart

    def _restore_splitter_sizes(self) -> None:
        self._last_profile_width = self._saved_pane_width(
            "scan/profile_pane_width", self._last_profile_width,
        )
        self._last_livepoint_width = self._saved_pane_width(
            "scan/livepoint_pane_width", self._last_livepoint_width,
        )
        raw = self.settings.value("scan/workspace_splitter_sizes")
        saved_sizes: list[int] = []
        if isinstance(raw, (list, tuple)):
            try:
                saved_sizes = [int(value) for value in raw]
            except (TypeError, ValueError):
                saved_sizes = []
        if len(saved_sizes) == 3:
            if saved_sizes[0] > 0:
                self._last_profile_width = saved_sizes[0]
            if saved_sizes[2] > 0:
                self._last_livepoint_width = saved_sizes[2]
        else:
            saved_sizes = [self._last_profile_width, 900, self._last_livepoint_width]
        self.workspace_splitter.setSizes(saved_sizes)
        self._update_pane_buttons()

    def _saved_pane_width(self, key: str, fallback: int) -> int:
        try:
            width = int(self.settings.value(key, fallback))
        except (TypeError, ValueError):
            return fallback
        return width if width > 0 else fallback

    def _workspace_splitter_moved(self, _position: int, _index: int) -> None:
        sizes = self.workspace_splitter.sizes()
        if sizes[0] > 0:
            self._last_profile_width = sizes[0]
            self.settings.setValue("scan/profile_pane_width", sizes[0])
        if sizes[2] > 0:
            self._last_livepoint_width = sizes[2]
            self.settings.setValue("scan/livepoint_pane_width", sizes[2])
        self._save_splitter_sizes()
        self._update_pane_buttons()

    def _profile_splitter_moved(self, position: int, index: int) -> None:
        self._workspace_splitter_moved(position, index)

    def _livepoint_splitter_moved(self, position: int, index: int) -> None:
        self._workspace_splitter_moved(position, index)

    def _save_splitter_sizes(self) -> None:
        self.settings.setValue(
            "scan/workspace_splitter_sizes", self.workspace_splitter.sizes(),
        )

    def _update_pane_buttons(self) -> None:
        sizes = self.workspace_splitter.sizes()
        self.profile_toggle.setText("Hide Setup" if sizes[0] > 0 else "Show Setup")
        self.livepoint_toggle.setText("Hide LivePoint" if sizes[2] > 0 else "Show LivePoint")

    def toggle_profile_pane(self) -> None:
        sizes = self.workspace_splitter.sizes()
        if sizes[0] > 0:
            self._last_profile_width = sizes[0]
            self.settings.setValue("scan/profile_pane_width", sizes[0])
            sizes[1] += sizes[0]
            sizes[0] = 0
        else:
            target = max(260, self._last_profile_width)
            sizes[0] = target
            sizes[1] = max(0, sizes[1] - target)
        self.workspace_splitter.setSizes(sizes)
        self._profile_splitter_moved(0, 0)

    def toggle_livepoint_pane(self) -> None:
        sizes = self.workspace_splitter.sizes()
        if sizes[2] > 0:
            self._last_livepoint_width = sizes[2]
            self.settings.setValue("scan/livepoint_pane_width", sizes[2])
            sizes[1] += sizes[2]
            sizes[2] = 0
        else:
            target = max(310, self._last_livepoint_width)
            sizes[2] = target
            sizes[1] = max(0, sizes[1] - target)
        self.workspace_splitter.setSizes(sizes)
        self._workspace_splitter_moved(0, 2)

    # ------------------------------------------------------------------ draft identity

    def _is_program_lane(self) -> bool:
        return "program" in str(
            self._workspace_value(WorkspaceValue.SCAN_ADAPTER, self.lane.currentData() or "")
        )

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
        enabled = not locked and (not self._is_program_lane() or self._compiled_plan_is_current())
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
        self._refresh_plugin_arguments()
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
        if self._applying_parameter_workspace or not self.remote_scans:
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
            if isinstance(axes, list) and axes:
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
            parameters = self._sequence_parameters(row)
            blocks.append({
                "block_id": self.sequence_table.item(row, 1).text(),
                "instance_id": self.sequence_table.item(row, 2).text(),
                "enabled": self.sequence_table.item(row, 0).checkState() == Qt.CheckState.Checked,
                "parameters": parameters,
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

    def request_sequence_compile(self) -> None:
        if self._parameter_workspace_saving or self._pending_compile_fingerprint is not None:
            return
        try:
            document = self._active_sequence_document()
            fingerprint = self._compile_input_fingerprint(document)
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "Invalid sequence", str(exc))
            return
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
        if not axes:
            raise ValueError("at least one scan axis is required")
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
        if not isinstance(value, list) or not value:
            raise ValueError("active parameter workspace has no scan axes")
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

    def request_run(self) -> None:
        if not self.run_button.isEnabled():
            return
        try:
            if not self._parameter_workspace_valid:
                raise ValueError("the central parameter workspace has invalid unsaved Scan inputs")
            axes, qubits = self._active_axes(), self._active_qubits()
            lane = str(
                self._workspace_value(WorkspaceValue.SCAN_ADAPTER, self.lane.currentData())
            )
            if "program" in lane and not self._compiled_plan_is_current():
                raise ValueError(
                    "the compiled sequence is stale; recompile the current profile, program, "
                    "blocks, qubits, and scan axes before running a program lane"
                )
            extras = self._workspace_value(
                WorkspaceValue.EXPERIMENT_EXTRAS, self._active_template_extras
            )
            if not isinstance(extras, dict):
                raise ValueError("active experiment extras must be an object")
            extras["readout_source"] = self._workspace_value(
                WorkspaceValue.SCAN_READOUT_SOURCE, self.readout.currentText()
            )
            if "program" in lane:
                extras.update(
                    qasm=self.program_qasm, profile=self._active_profile_spec(),
                    sequence=self._active_sequence_document(),
                )
            body = {
                "adapter": lane,
                "label": "pyqt",
                "profile_id": str(
                    (self._parameter_workspace or {}).get("selection", {}).get(
                        WorkspaceSelection.EXPERIMENT_PROFILE,
                        self.template.currentData() or "adhoc",
                    )
                ),
                "shots": self._workspace_value(WorkspaceValue.SCAN_SHOTS, self.shots.value()),
                "seed": self._workspace_value(WorkspaceValue.SCAN_SEED, self.seed.value()),
                "analysis": self._workspace_value(
                    WorkspaceValue.SCAN_ANALYSIS, self.analysis.currentText()
                ),
                "axes": axes,
                "qubits": qubits,
                "extras": extras,
            }
            body = self._attach_workspace_identity(body)
        except ValueError as exc:
            QMessageBox.warning(self, "Run rejected", str(exc)); return
        self.reset_run()
        self._submission_in_progress = True
        self.stop_button.setEnabled(False)
        self.run_state.setText("Submitting")
        self._refresh_run_button_state()
        self.submit_requested.emit(body)

    def submission_rejected(self, message: str) -> None:
        self._submission_in_progress = False
        self.stop_button.setEnabled(False)
        self.run_state.setText(f"Rejected · {message}")
        self._refresh_run_button_state()

    def run_submitted(self, run_id: str) -> None:
        self._submission_in_progress = False
        self.current_run_id = run_id
        self.run_id.setText(run_id)
        self.run_state.setText("Running")
        self.sections.setCurrentWidget(self.run_monitor_page)
        self.run_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self._refresh_run_button_state()
        total = 1
        for axis in self.read_axes():
            total *= max(1, axis["points"])
        self.progress.setRange(0, total)

    def request_stop(self) -> None:
        if self.current_run_id:
            self.terminate_requested.emit(self.current_run_id)
            self.run_state.setText("Stop requested")

    def handle_stream_event(self, run_id: str, event: str, payload: dict[str, Any]) -> None:
        if self.current_run_id != run_id:
            return
        self.events.append_event(event, payload)
        if event == "point":
            self.points.append({"x": float(payload["x"]), "y": float(payload["y"])})
            self.progress.setValue(len(self.points))
            self.livepoint.add_point(payload)
        elif event == "terminal":
            self.run_terminal.emit(run_id)

    def stream_failed(self, run_id: str, message: str) -> None:
        if self.current_run_id != run_id:
            return
        self.events.appendPlainText(f"stream error: {message}")
        self.run_terminal.emit(run_id)

    def finish_run(self, info: dict[str, Any]) -> None:
        self._submission_in_progress = False
        self.current_run_id = None
        self.stop_button.setEnabled(False)
        self.run_state.setText(info.get("terminal_state") or ("Rejected" if info.get("error") else "Done"))
        self.progress.setMaximum(max(1, int(info.get("total_points", 1))))
        self.progress.setValue(int(info.get("completed_points", len(self.points))))
        fit = info.get("fit") or {}
        self.fit.setText(" · ".join(f"{name}={value:.6g}" for name, value in sorted(fit.items())) or "—")
        evidence = info.get("evidence")
        required = {"schema", "claim_level", "lane", "provenance", "terminal_state", "does_not_prove"}
        if not isinstance(evidence, dict) or not required.issubset(evidence):
            missing = sorted(required - set(evidence or {})) if isinstance(evidence, dict) else sorted(required)
            self.evidence.setPlainText(
                "Evidence unavailable — contract violation. "
                f"Missing required fields: {', '.join(missing)}. No hardware or physics claim is allowed."
            )
        else:
            self.evidence.set_payload(evidence)
        self._refresh_run_button_state()

    def reset_run(self) -> None:
        self.points = []
        self.current_run_id = None
        self.run_id.setText("—")
        self.fit.setText("—")
        self.progress.setRange(0, 1); self.progress.setValue(0)
        self.livepoint.reset()
        self.evidence.setPlainText("Evidence will appear after a run settles.")
        self.events.setPlainText("Lifecycle and point events will appear here.")


__all__ = ["DEFAULT_QASM", "ScanTab"]
