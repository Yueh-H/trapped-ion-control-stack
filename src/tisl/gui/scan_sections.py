"""Composable Qt section builder for the Scan workspace.

``ScanTab`` owns state transitions, signals, persistence, and public widget
attributes.  This module owns only widget construction and layout wiring.  The
builder deliberately assigns widgets onto the host so the established
``ScanTab`` API and Qt object identity remain unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .livepoint import LivePointPanel
from .structured_views import (
    EventTimelineView,
    SchemaParameterForm,
    StructuredContractView,
)
from .widgets import ProfileSummaryView


@dataclass(frozen=True, slots=True)
class ScanSectionPages:
    """Top-level pages returned to the stateful ``ScanTab`` facade."""

    input_page: QWidget
    evidence_page: QWidget


class ScanSectionBuilder:
    """Build setup, run, LivePoint, and evidence sections for one ScanTab."""

    def __init__(self, host: Any) -> None:
        self.host = host

    def build(self) -> ScanSectionPages:
        tab = self.host
        tab.sections = QTabWidget()
        tab.sections.setObjectName("scanSections")

        input_page = QWidget()
        input_layout = QVBoxLayout(input_page)
        self._build_pane_controls(input_layout)
        self._build_run_status(input_layout)

        tab.workspace_splitter = QSplitter(Qt.Orientation.Horizontal)
        tab.workspace_splitter.setObjectName("scanWorkspaceSplitter")
        tab.workspace_splitter.setHandleWidth(7)
        tab.workspace_splitter.setChildrenCollapsible(True)
        tab.workspace_splitter.splitterMoved.connect(tab._workspace_splitter_moved)
        input_layout.addWidget(tab.workspace_splitter)

        tab.setup_pane = self._build_setup_pane()
        tab.configure_scroll = self._build_run_pane()
        tab.livepoint_group = self._build_livepoint_pane()
        tab.workspace_splitter.addWidget(tab.setup_pane)
        tab.workspace_splitter.addWidget(tab.configure_scroll)
        tab.workspace_splitter.addWidget(tab.livepoint_group)
        tab.workspace_splitter.setCollapsible(0, True)
        tab.workspace_splitter.setCollapsible(1, False)
        tab.workspace_splitter.setCollapsible(2, True)

        return ScanSectionPages(
            input_page=input_page,
            evidence_page=self._build_evidence_page(),
        )

    def _build_pane_controls(self, input_layout: QVBoxLayout) -> None:
        tab = self.host
        pane_controls = QHBoxLayout()
        tab.profile_toggle = QPushButton("Hide Setup")
        tab.profile_toggle.setAccessibleName("Toggle Experiment Setup pane")
        tab.profile_toggle.clicked.connect(tab.toggle_profile_pane)
        pane_controls.addWidget(tab.profile_toggle)
        pane_controls.addStretch()
        tab.livepoint_toggle = QPushButton("Hide LivePoint")
        tab.livepoint_toggle.setAccessibleName("Toggle LivePoint pane")
        tab.livepoint_toggle.clicked.connect(tab.toggle_livepoint_pane)
        pane_controls.addWidget(tab.livepoint_toggle)
        input_layout.addLayout(pane_controls)

    def _build_run_status(self, input_layout: QVBoxLayout) -> None:
        tab = self.host
        tab.run_status_group = QGroupBox("Run status")
        tab.run_status_group.setObjectName("runStatusGroup")
        tab.run_status_group.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Maximum,
        )
        status_layout = QFormLayout(tab.run_status_group)
        tab.run_state = QLabel("Ready")
        tab.run_id = QLabel("—")
        tab.progress = QProgressBar()
        tab.progress.setRange(0, 1)
        tab.progress.setValue(0)
        tab.fit = QLabel("—")
        tab.fit.setWordWrap(True)
        status_layout.addRow("State", tab.run_state)
        status_layout.addRow("Run ID", tab.run_id)
        status_layout.addRow("Progress", tab.progress)
        status_layout.addRow("Fit", tab.fit)
        input_layout.addWidget(tab.run_status_group)

    def _build_setup_pane(self) -> QScrollArea:
        tab = self.host
        profile_pane = QWidget()
        profile_pane.setObjectName("experimentSetupContent")
        profile_layout = QVBoxLayout(profile_pane)

        setup_group = QGroupBox("Experiment Setup")
        setup_layout = QVBoxLayout(setup_group)
        setup_layout.addWidget(QLabel("Experiment Profile"))
        tab.profile_search = QLineEdit()
        tab.profile_search.setPlaceholderText(
            "Quick Open: filter profiles by name, category, or tag (Ctrl+P)"
        )
        tab.profile_search.setClearButtonEnabled(True)
        tab.profile_search.setAccessibleName("Filter experiment profiles")
        tab.profile_search.textChanged.connect(
            lambda _text: tab._refresh_templates()
        )
        tab.template = QComboBox()
        tab.template.setAccessibleName("Experiment profile")
        tab.template.currentIndexChanged.connect(tab.load_selected_template)
        tab.template_summary = QLabel("Experiment profile registry is loading…")
        tab.template_summary.setWordWrap(True)
        tab.template_summary.setObjectName("analysisNotice")
        tab.quick_open_shortcut = QShortcut(QKeySequence("Ctrl+P"), tab)
        tab.quick_open_shortcut.activated.connect(tab._focus_profile_search)
        setup_layout.addWidget(tab.profile_search)
        setup_layout.addWidget(tab.template)
        setup_layout.addWidget(tab.template_summary)

        tab.model_arguments_group = QGroupBox("Experiment model arguments")
        model_arguments_layout = QVBoxLayout(tab.model_arguments_group)
        tab.model_arguments = SchemaParameterForm(
            accessible_name="Synthetic experiment model input parameters"
        )
        tab.model_arguments.valueChanged.connect(tab._model_arguments_changed)
        model_arguments_layout.addWidget(tab.model_arguments)
        tab.model_arguments_group.setVisible(False)
        setup_layout.addWidget(tab.model_arguments_group)

        actions = QHBoxLayout()
        tab.save_draft = QPushButton("Save draft")
        tab.export = QPushButton("Export JSON")
        tab.delete_draft = QPushButton("Delete draft")
        tab.save_draft.clicked.connect(tab.save_local_draft)
        tab.export.clicked.connect(tab.export_scan)
        tab.delete_draft.clicked.connect(tab.delete_local_draft)
        actions.addWidget(tab.save_draft)
        actions.addWidget(tab.export)
        actions.addWidget(tab.delete_draft)
        setup_layout.addLayout(actions)

        setup_layout.addWidget(QLabel("Registered device profile"))
        tab.profile = QComboBox()
        tab.profile.setAccessibleName("Device profile")
        tab.profile.currentIndexChanged.connect(tab._profile_selection_changed)
        tab.profile_details = ProfileSummaryView("Profile registry is loading…")
        tab.profile_details.setAccessibleName("Selected profile details")
        setup_layout.addWidget(tab.profile)
        setup_layout.addWidget(tab.profile_details, 1)
        profile_layout.addWidget(setup_group, 1)

        profile_scope = QLabel(
            "The selected template and registered device profile form one Scan "
            "input context. They are used together by sequence compilation and "
            "execution."
        )
        profile_scope.setWordWrap(True)
        profile_scope.setObjectName("analysisNotice")
        profile_layout.addWidget(profile_scope)

        pane = QScrollArea()
        pane.setObjectName("experimentSetupPane")
        pane.setWidgetResizable(True)
        pane.setFrameShape(QScrollArea.Shape.NoFrame)
        pane.setWidget(profile_pane)
        pane.setMinimumWidth(260)
        pane.setMinimumHeight(300)
        return pane

    def _build_run_pane(self) -> QScrollArea:
        configure = QWidget()
        configure_layout = QVBoxLayout(configure)
        self._build_run_configuration(configure_layout)
        self._build_plugin_arguments(configure_layout)
        self._build_sequence(configure_layout)
        self._build_axes(configure_layout)
        self._build_run_controls(configure_layout)
        configure_layout.addStretch()

        pane = QScrollArea()
        pane.setWidgetResizable(True)
        pane.setFrameShape(QScrollArea.Shape.NoFrame)
        pane.setWidget(configure)
        pane.setMinimumWidth(540)
        pane.setMinimumHeight(300)
        return pane

    def _build_run_configuration(self, configure_layout: QVBoxLayout) -> None:
        tab = self.host
        run_config = QGroupBox("Run configuration")
        form = QFormLayout(run_config)
        tab.lane = QComboBox()
        tab.analysis = QComboBox()
        tab.analysis.addItems(["rabi", "exponential_decay", "linear", "snapshot"])
        tab.shots = QSpinBox()
        tab.shots.setRange(1, 10_000_000)
        tab.shots.setValue(200)
        tab.seed = QSpinBox()
        tab.seed.setRange(0, 2_147_483_647)
        tab.seed.setValue(20260806)
        tab.qubits = QLineEdit("0,1")
        tab.qubits.textChanged.connect(
            lambda _text: tab._invalidate_compiled_plan(
                "Qubit selection changed; recompile this sequence."
            )
        )
        tab.readout = QComboBox()
        tab.readout.addItems(["host_model", "edge_counter"])
        for label, widget in (
            ("Execution lane", tab.lane),
            ("Analysis", tab.analysis),
            ("Shots", tab.shots),
            ("Seed", tab.seed),
            ("Qubits", tab.qubits),
            ("Readout", tab.readout),
        ):
            form.addRow(label, widget)
        tab.claim_ceiling = QLabel("—")
        tab.claim_ceiling.setWordWrap(True)
        form.addRow("Claim ceiling", tab.claim_ceiling)
        tab.lane.currentIndexChanged.connect(tab._lane_selection_changed)
        tab.analysis.currentTextChanged.connect(
            lambda _text: tab._publish_active_parameters()
        )
        tab.shots.valueChanged.connect(
            lambda _value: tab._publish_active_parameters()
        )
        tab.seed.valueChanged.connect(
            lambda _value: tab._publish_active_parameters()
        )
        tab.qubits.textChanged.connect(
            lambda _text: tab._publish_active_parameters()
        )
        tab.readout.currentTextChanged.connect(
            lambda _text: tab._publish_active_parameters()
        )
        configure_layout.addWidget(run_config)

    def _build_plugin_arguments(self, configure_layout: QVBoxLayout) -> None:
        tab = self.host
        tab.plugin_arguments_group = QGroupBox("Execution plugin parameters")
        plugin_arguments_layout = QVBoxLayout(tab.plugin_arguments_group)
        tab.plugin_arguments = SchemaParameterForm(
            accessible_name="Execution plugin input parameters"
        )
        tab.plugin_arguments.valueChanged.connect(tab._plugin_arguments_changed)
        plugin_arguments_layout.addWidget(tab.plugin_arguments)
        tab.plugin_arguments_group.setVisible(False)
        configure_layout.addWidget(tab.plugin_arguments_group)

    def _build_sequence(self, configure_layout: QVBoxLayout) -> None:
        tab = self.host
        sequence = QGroupBox("Experiment sequence")
        sequence_layout = QVBoxLayout(sequence)
        tab.program_status = QLabel(
            "Quantum program is owned by the Quantum Fullstack tab. This sequence "
            "references it read-only."
        )
        tab.program_status.setWordWrap(True)
        sequence_layout.addWidget(tab.program_status)
        tab.sequence_table = QTableWidget(0, 4)
        tab.sequence_table.setHorizontalHeaderLabels(
            ["Enabled", "Block", "Instance", "Parameters"]
        )
        tab.sequence_table.horizontalHeader().setStretchLastSection(True)
        tab.sequence_table.setMinimumHeight(170)
        tab.sequence_table.itemChanged.connect(
            lambda _item: tab._invalidate_compiled_plan(
                "Sequence changed; recompile before running."
            )
        )
        tab.sequence_table.itemChanged.connect(
            lambda _item: tab._publish_active_parameters()
        )
        tab.sequence_table.cellDoubleClicked.connect(
            tab._sequence_cell_double_clicked
        )
        tab.sequence_table.model().rowsInserted.connect(
            lambda *_args: tab._invalidate_compiled_plan(
                "Sequence changed; recompile before running."
            )
        )
        tab.sequence_table.model().rowsInserted.connect(
            lambda *_args: tab._publish_active_parameters()
        )
        tab.sequence_table.model().rowsRemoved.connect(
            lambda *_args: tab._invalidate_compiled_plan(
                "Sequence changed; recompile before running."
            )
        )
        tab.sequence_table.model().rowsRemoved.connect(
            lambda *_args: tab._publish_active_parameters()
        )
        sequence_layout.addWidget(tab.sequence_table)

        actions = QHBoxLayout()
        tab.add_block = QPushButton("+ Block")
        tab.remove_block = QPushButton("− Block")
        tab.edit_block_parameters = QPushButton("Edit Parameters")
        tab.compile_sequence = QPushButton("Compile sequence")
        tab.add_block.clicked.connect(tab._add_block_dialog)
        tab.remove_block.clicked.connect(tab._remove_selected_block)
        tab.edit_block_parameters.clicked.connect(
            tab._edit_selected_block_parameters
        )
        tab.compile_sequence.clicked.connect(tab.request_sequence_compile)
        actions.addWidget(tab.add_block)
        actions.addWidget(tab.remove_block)
        actions.addWidget(tab.edit_block_parameters)
        actions.addStretch()
        actions.addWidget(tab.compile_sequence)
        sequence_layout.addLayout(actions)
        tab.sequence_status = QLabel("Not compiled")
        sequence_layout.addWidget(tab.sequence_status)
        configure_layout.addWidget(sequence)

    def _build_axes(self, configure_layout: QVBoxLayout) -> None:
        tab = self.host
        axes = QGroupBox("Scan axes (optional for a circuit one-shot)")
        axes_layout = QVBoxLayout(axes)
        tab.axes_table = QTableWidget(0, 5)
        tab.axes_table.setHorizontalHeaderLabels(
            ["Scope", "Parameter", "Start", "Stop", "Points"]
        )
        tab.axes_table.horizontalHeader().setStretchLastSection(True)
        tab.axes_table.itemChanged.connect(
            lambda _item: tab._axis_draft_changed()
        )
        tab.axes_table.model().rowsInserted.connect(
            lambda *_args: tab._axis_draft_changed()
        )
        tab.axes_table.model().rowsRemoved.connect(
            lambda *_args: tab._axis_draft_changed()
        )
        axes_layout.addWidget(tab.axes_table)
        actions = QHBoxLayout()
        tab.add_axis_button = QPushButton("+ Axis")
        remove_axis = QPushButton("− Axis")
        tab.add_axis_button.clicked.connect(tab._add_axis_dialog)
        remove_axis.clicked.connect(tab._remove_selected_axis)
        actions.addWidget(tab.add_axis_button)
        actions.addWidget(remove_axis)
        actions.addStretch()
        axes_layout.addLayout(actions)
        configure_layout.addWidget(axes)

    def _build_run_controls(self, configure_layout: QVBoxLayout) -> None:
        tab = self.host
        controls = QHBoxLayout()
        tab.run_button = QPushButton("Run scan")
        tab.run_button.setObjectName("primaryButton")
        tab.stop_button = QPushButton("Stop")
        tab.stop_button.setEnabled(False)
        tab.run_button.clicked.connect(tab.request_run)
        tab.stop_button.clicked.connect(tab.request_stop)
        controls.addWidget(tab.run_button)
        controls.addWidget(tab.stop_button)
        controls.addStretch()
        configure_layout.addLayout(controls)

    def _build_livepoint_pane(self) -> QGroupBox:
        tab = self.host
        group = QGroupBox("LivePoint analysis")
        layout = QVBoxLayout(group)
        tab.livepoint = LivePointPanel()
        layout.addWidget(tab.livepoint)
        return group

    def _build_evidence_page(self) -> QWidget:
        tab = self.host
        details = QTabWidget()
        tab.evidence = StructuredContractView(
            "Evidence will appear after a run settles.",
            accessible_name="Evidence and limitations",
        )
        tab.events = EventTimelineView(
            "Lifecycle and point events will appear here."
        )
        details.addTab(tab.evidence, "Evidence && limitations")
        details.addTab(tab.events, "Live events")

        evidence_page = QWidget()
        evidence_layout = QVBoxLayout(evidence_page)
        evidence_notice = QLabel(
            "Evidence boundaries and ordered lifecycle events remain attached "
            "to the completed run."
        )
        evidence_notice.setWordWrap(True)
        evidence_notice.setObjectName("analysisNotice")
        evidence_layout.addWidget(evidence_notice)
        evidence_layout.addWidget(details, 1)
        return evidence_page


__all__ = ["ScanSectionBuilder", "ScanSectionPages"]
