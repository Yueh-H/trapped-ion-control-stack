"""Thin PyQt facade for the Scan workspace."""

from __future__ import annotations

from typing import Any

from PyQt6.QtCore import QSettings, pyqtSignal
from PyQt6.QtWidgets import QWidget

from .defaults import DEFAULT_QASM
from .scan_layout import ScanLayoutMixin
from .scan_run import ScanRunMixin
from .scan_sequence import ScanSequenceMixin
from .scan_workspace import ScanWorkspaceMixin


class ScanTab(
    ScanLayoutMixin,
    ScanWorkspaceMixin,
    ScanSequenceMixin,
    ScanRunMixin,
    QWidget,
):
    """Compose independent Scan controllers behind the historical QWidget API."""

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
        self.last_fault = ""
        self.points: list[dict[str, Any]] = []
        self._build()


__all__ = ["DEFAULT_QASM", "ScanTab"]
