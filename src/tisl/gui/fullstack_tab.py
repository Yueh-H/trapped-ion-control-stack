"""Thin PyQt facade for the API-backed Quantum Fullstack workspace."""

from __future__ import annotations

from typing import Any

from PyQt6.QtCore import QTimer, pyqtSignal
from PyQt6.QtWidgets import QCheckBox, QDoubleSpinBox, QWidget

from .fullstack_automation import FullstackAutomationMixin
from .fullstack_circuit import FullstackCircuitMixin
from .fullstack_control import FullstackControlMixin
from .fullstack_hardware import FullstackHardwareMixin
from .fullstack_layout import FullstackLayoutMixin
from .fullstack_workspace import FullstackWorkspaceMixin


class FullstackTab(
    FullstackLayoutMixin, FullstackWorkspaceMixin, FullstackCircuitMixin,
    FullstackHardwareMixin, FullstackAutomationMixin, FullstackControlMixin,
    QWidget,
):
    """Compose independent controllers behind the historical QWidget API."""

    resolve_device_requested = pyqtSignal(str)
    invoke_device_requested = pyqtSignal(str, str, object)
    compile_requested = pyqtSignal(object, str, int)
    optimize_program_requested = pyqtSignal(object, str, int)
    optimize_control_requested = pyqtSignal(object, str, int)
    compile_automation_requested = pyqtSignal(object, str, int)
    execute_automation_requested = pyqtSignal(object)
    preview_autocalibration_requested = pyqtSignal(object)
    autocalibration_read_requested = pyqtSignal(str, object, int)
    automation_busy_changed = pyqtSignal(bool)
    apply_optimization_to_scan_requested = pyqtSignal(object)
    profile_changed = pyqtSignal(str)
    profile_inputs_changed = pyqtSignal(str, object)
    active_parameters_changed = pyqtSignal(object)
    parameter_workspace_valid_changed = pyqtSignal(bool, str)
    circuit_compile_ready_changed = pyqtSignal(bool)
    run_circuit_requested = pyqtSignal()
    parity_phase_scan_requested = pyqtSignal()
    hardware_status_requested = pyqtSignal()
    hardware_start_requested = pyqtSignal(object)
    hardware_state_changed = pyqtSignal()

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
        self._init_autocal_read_state()
        self._automation_plan_sha256: str | None = None
        self._automation_autostart = False
        self._automation_execute_in_flight = False
        self._compiled_readout_qubits: list[int] = []
        self._compiled_circuit_fingerprint: str | None = None
        self.backend_lanes: list[dict[str, Any]] = []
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
        self._loading_circuit_preset = False
        self._circuit_result_experiment_kind = "circuit"
        self._init_hardware_state()
        self._catalog_ready = False
        self._parameter_workspace: dict[str, Any] | None = None
        self._applying_parameter_workspace = False
        self._parameter_workspace_saving = False
        self._auto_compile_timer = QTimer(self)
        self._auto_compile_timer.setSingleShot(True)
        self._auto_compile_timer.setInterval(400)
        self._auto_compile_timer.timeout.connect(self._auto_compile_current)
        self._build()


__all__ = ["FullstackTab"]
