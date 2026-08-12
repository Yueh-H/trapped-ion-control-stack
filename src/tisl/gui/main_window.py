"""Main PyQt window and presentation-layer API orchestration."""

from __future__ import annotations

import copy
from typing import Any

from PyQt6.QtCore import QThreadPool, QTimer
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..contracts import (
    PARAMETER_WORKSPACE_REFERENCE_FIELD,
    ParameterWorkspace,
    ParameterWorkspaceContractError,
)
from .api_client import PARAMETER_WORKSPACE_PATH, ApiClient
from .defaults import (
    AUTOCAL_WORKSPACE,
    AUTOMATION_WORKSPACE,
    FULLSTACK_WORKSPACE,
    PARAMETERS_WORKSPACE,
    SCAN_WORKSPACE,
    WORKSPACE_START_ACTIONS,
    WorkspaceStartAction,
)
from .fullstack_tab import FullstackTab
from .parameter_manager import ParameterManagerTab
from .scan_tab import ScanTab
from .workers import ApiTask, SseTask


CIRCUIT_COMPILE_ATTEMPTS = 3
CIRCUIT_LANE_FIXES = 2
DEFAULT_WINDOW_WIDTH = 1440
DEFAULT_WINDOW_HEIGHT = 840


class ControlStudio(QMainWindow):
    """Desktop shell; business rules remain behind the versioned API."""

    def __init__(self, client: ApiClient) -> None:
        super().__init__()
        self.client = client
        self._stop_run_latched = False
        self._scan_can_start = False
        self._scan_active = False
        self._automation_executing = False
        self._circuit_submit_pending = False
        self._circuit_compile_attempts = 0
        self._circuit_lane_fixes = 0
        self._circuit_advancing = False
        self.pool = QThreadPool.globalInstance()
        self._tasks: set[object] = set()
        self._streams: dict[str, SseTask] = {}
        self._parameter_workspace: dict[str, Any] | None = None
        self._workspace_pending_values: dict[str, Any] = {}
        self._workspace_pending_selection: dict[str, Any] = {}
        self._workspace_in_flight_values: dict[str, Any] = {}
        self._workspace_in_flight_selection: dict[str, Any] = {}
        self._workspace_save_in_flight = False
        self._workspace_actions_locked = True
        self._applying_parameter_workspace = False
        self._workspace_inputs_valid = {"scan": True, "fullstack": True}
        self._workspace_timer = QTimer(self)
        self._workspace_timer.setSingleShot(True)
        self._workspace_timer.setInterval(120)
        self._workspace_timer.timeout.connect(self._flush_parameter_workspace_patch)
        self.setWindowTitle("TISL Control Studio")
        self.resize(DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT)
        self._build()
        self._wire()
        self._set_parameter_actions_saving(True)
        self.refresh()

    def _build(self) -> None:
        central = QWidget(); root = QVBoxLayout(central)
        header = QHBoxLayout()
        title = QLabel("TISL Control Studio")
        title.setObjectName("appTitle")
        subtitle = QLabel("Synthetic reference environment · desktop client")
        subtitle.setObjectName("appSubtitle")
        title_box = QVBoxLayout(); title_box.addWidget(title); title_box.addWidget(subtitle)
        header.addLayout(title_box); header.addStretch()
        self.start_button = QPushButton()
        self.start_button.setObjectName("globalStartButton")
        self.start_button.setEnabled(False)
        self.start_button.clicked.connect(self._start_current_workspace)
        self.stop_run_button = QPushButton("STOP RUN")
        self.stop_run_button.setObjectName("gracefulStopButton")
        self.stop_run_button.setAccessibleName("Gracefully stop the active Scan after its current point")
        graceful_stop_description = (
            "Graceful stop after the current point boundary; partial evidence is retained. "
            "This is not a software inhibit, physical E-stop, or safety interlock."
        )
        self.stop_run_button.setAccessibleDescription(graceful_stop_description)
        self.stop_run_button.setToolTip(graceful_stop_description)
        self.stop_run_button.setEnabled(False)
        self.stop_run_button.clicked.connect(self._stop_run)
        self.control_status = QLabel("CONTROL OFFLINE")
        self.control_status.setObjectName("controlStatusBadge")
        header.addWidget(self.start_button)
        header.addWidget(self.stop_run_button)
        header.addWidget(self.control_status)
        self.api_status = QLabel("Connecting")
        self.api_status.setObjectName("statusBadge")
        self.api_address = QLabel(self.client.base_url)
        refresh = QPushButton("Refresh registries")
        refresh.clicked.connect(self.refresh)
        header.addWidget(self.api_status); header.addWidget(self.api_address); header.addWidget(refresh)
        root.addLayout(header)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("workspaces")
        self.scan = ScanTab()
        self.fullstack = FullstackTab()
        self.parameter_manager = ParameterManagerTab()
        self.automation = self.fullstack.automation_page
        self.autocal = self.fullstack.autocal_page
        self.tabs.addTab(self.parameter_manager, "Parameters · active workspace")
        self.tabs.addTab(self.scan, "Scan · parameter sweeps && evidence")
        self.tabs.addTab(self.automation, "Automation · device plans")
        self.tabs.addTab(self.autocal, "AutoCal · calibration previews")
        self.tabs.addTab(self.fullstack, "Quantum Fullstack · circuit && optimization")
        self.tabs.currentChanged.connect(lambda _index: self._apply_start_action())
        root.addWidget(self.tabs)
        self.setCentralWidget(central)
        self._apply_start_action()
        self.statusBar().showMessage("Loading API contracts…")

    def _wire(self) -> None:
        self.parameter_manager.save_requested.connect(self._replace_parameter_workspace)
        self.parameter_manager.reload_requested.connect(self._reload_parameter_workspace)
        self.scan.active_parameters_changed.connect(self._queue_parameter_workspace_patch)
        self.fullstack.active_parameters_changed.connect(self._queue_parameter_workspace_patch)
        self.scan.parameter_workspace_valid_changed.connect(
            lambda valid, message: self._parameter_workspace_validity("scan", valid, message)
        )
        self.fullstack.parameter_workspace_valid_changed.connect(
            lambda valid, message: self._parameter_workspace_validity(
                "fullstack", valid, message
            )
        )
        self.scan.compile_sequence_requested.connect(
            lambda body: self._request(
                lambda: self.client.post("/sequences/compile", body),
                self.scan.sequence_compiled,
                self._sequence_rejected,
            )
        )
        self.scan.submit_requested.connect(self._submit_run)
        self.scan.terminate_requested.connect(self._terminate_run)
        self.scan.control_state_changed.connect(self._sync_global_controls)
        self.scan.run_terminal.connect(self._finish_run)
        self.scan.program_requested.connect(self._set_program)
        self.scan.profile_changed.connect(self.fullstack.select_profile)
        self.fullstack.profile_changed.connect(self.scan.select_profile)
        self.fullstack.profile_inputs_changed.connect(self.scan.set_profile_draft)
        self.fullstack.qasm.textChanged.connect(
            lambda: self.scan.set_program_qasm(self.fullstack.qasm.toPlainText())
        )

        self.fullstack.resolve_device_requested.connect(self._resolve_device)
        self.fullstack.invoke_device_requested.connect(self._invoke_device)
        self.fullstack.compile_requested.connect(
            lambda body, fingerprint, request_id: self._request(
                lambda: self.client.post("/programs/compile", body),
                lambda result, token=fingerprint, rid=request_id: self.fullstack.show_compile_result(
                    result, request_fingerprint=token, request_id=rid,
                ),
                lambda message, token=fingerprint, rid=request_id: self.fullstack.show_compile_error(
                    message, request_fingerprint=token, request_id=rid,
                ),
            )
        )
        self.fullstack.optimize_program_requested.connect(
            lambda body, fingerprint, request_id: self._request(
                lambda: self.client.post("/optimizations", body),
                lambda result, token=fingerprint, rid=request_id: self.fullstack.show_program_result(
                    result, request_fingerprint=token, request_id=rid,
                ),
                lambda message, token=fingerprint, rid=request_id: self.fullstack.show_program_error(
                    message, request_fingerprint=token, request_id=rid,
                ),
            )
        )
        self.fullstack.optimize_control_requested.connect(
            lambda body, fingerprint, request_id: self._request(
                lambda: self.client.post("/control-optimizations", body),
                lambda result, token=fingerprint, rid=request_id: self.fullstack.show_control_result(
                    result, request_fingerprint=token, request_id=rid,
                ),
                lambda message, token=fingerprint, rid=request_id: self.fullstack.show_control_error(
                    message, request_fingerprint=token, request_id=rid,
                ),
            )
        )
        self.fullstack.apply_optimization_to_scan_requested.connect(
            self._apply_optimization_to_scan
        )
        self.fullstack.compile_automation_requested.connect(
            lambda body, fingerprint, request_id: self._request(
                lambda: self.client.post("/automation/plans/compile", body),
                lambda result, token=fingerprint, rid=request_id: self.fullstack.show_automation_result(
                    result, request_fingerprint=token, request_id=rid,
                ),
                lambda message, token=fingerprint, rid=request_id: self.fullstack.show_automation_error(
                    message, request_fingerprint=token, request_id=rid,
                ),
            )
        )
        self.fullstack.execute_automation_requested.connect(
            self._execute_automation
        )
        self.fullstack.preview_autocalibration_requested.connect(
            self._preview_autocalibration
        )
        self.fullstack.automation_busy_changed.connect(self._automation_busy_changed)

    def _request(self, operation, success, error=None) -> None:
        task = ApiTask(operation)
        self._tasks.add(task)
        task.signals.result.connect(success)
        task.signals.error.connect(error or self._show_error)
        task.signals.finished.connect(lambda task=task: self._tasks.discard(task))
        self.pool.start(task)

    def refresh(self) -> None:
        self.api_status.setText("Connecting")
        self.statusBar().showMessage("Loading API contracts…")
        self._request(self.client.bootstrap, self._bootstrapped, self._bootstrap_failed)

    def _bootstrapped(self, payload: dict[str, Any]) -> None:
        descriptor, health = payload["descriptor"], payload["health"]
        self.api_status.setText("Connected")
        self.api_address.setText(
            f"{self.client.base_url} · API {descriptor['api_version']} · "
            f"{descriptor['api_route_count']} routes"
        )
        self._applying_parameter_workspace = True
        try:
            self.scan.set_catalog(payload)
            self.fullstack.set_catalog(payload)
            self.parameter_manager.set_catalog(payload)
        finally:
            self._applying_parameter_workspace = False
        self.scan.set_program_qasm(self.fullstack.qasm.toPlainText())
        workspace = payload.get("parameter_workspace")
        if not isinstance(workspace, dict):
            self._bootstrap_failed("Backend did not provide a Parameter Workspace contract.")
            return
        if not workspace.get("values") and not workspace.get("selection"):
            document = self.parameter_manager.default_document()
            # Existing schema-driven forms contribute sequence defaults and the full
            # registered device profile to the first persisted snapshot.
            for owner in (self.scan, self.fullstack):
                try:
                    patch = owner.parameter_workspace_patch()
                except (TypeError, ValueError):
                    continue
                document["values"].update(patch.get("values", {}))
                document["selection"].update(patch.get("selection", {}))
            self._parameter_workspace = workspace
            self._replace_parameter_workspace(document)
        else:
            self._activate_parameter_workspace(workspace)
        self._sync_global_controls(
            self.scan.run_button.isEnabled(),
            self.scan._submission_in_progress or self.scan.stop_button.isEnabled(),
        )
        self.statusBar().showMessage(
            f"Backend ready · {health['runs']} runs · no physical-hardware claim", 8000
        )

    # ---------------------------------------------------------- parameter workspace

    def _workspace_update_body(
        self, *, values: dict[str, Any], selection: dict[str, Any], partial: bool,
    ) -> dict[str, Any]:
        if self._parameter_workspace is None:
            raise ValueError("parameter workspace has not loaded")
        body: dict[str, Any] = {
            "expected_revision": self._parameter_workspace["revision"],
            "expected_sha256": self._parameter_workspace["sha256"],
        }
        if not partial or values:
            body["values"] = values
        if not partial or selection:
            body["selection"] = selection
        return body

    def _replace_parameter_workspace(self, document: dict[str, Any]) -> None:
        if self._workspace_save_in_flight or self._parameter_workspace is None:
            self.parameter_manager.set_error("Another workspace save is already in progress.")
            return
        values, selection = document.get("values"), document.get("selection")
        if not isinstance(values, dict) or not isinstance(selection, dict):
            self.parameter_manager.set_error("Workspace replacement requires values and selection.")
            return
        body = self._workspace_update_body(
            values=values, selection=selection, partial=False,
        )
        self._workspace_in_flight_values = copy.deepcopy(values)
        self._workspace_in_flight_selection = copy.deepcopy(selection)
        self._workspace_save_in_flight = True
        self._set_parameter_actions_saving(True)
        self.parameter_manager.set_saving()
        self._request(
            lambda: self.client.put(PARAMETER_WORKSPACE_PATH, body),
            self._parameter_workspace_saved,
            self._parameter_workspace_rejected,
        )

    def _queue_parameter_workspace_patch(self, patch: dict[str, Any]) -> None:
        if self._applying_parameter_workspace or self._parameter_workspace is None:
            return
        values, selection = patch.get("values", {}), patch.get("selection", {})
        if not isinstance(values, dict) or not isinstance(selection, dict):
            return
        self._workspace_pending_values.update(copy.deepcopy(values))
        self._workspace_pending_selection.update(copy.deepcopy(selection))
        self._set_parameter_actions_saving(True)
        self.parameter_manager.status.setText("Saving editor changes to the central workspace…")
        self._workspace_timer.start()

    def _flush_parameter_workspace_patch(self) -> None:
        if self._workspace_save_in_flight or self._parameter_workspace is None:
            return
        if not self._workspace_pending_values and not self._workspace_pending_selection:
            return
        values = self._workspace_pending_values
        selection = self._workspace_pending_selection
        self._workspace_pending_values = {}
        self._workspace_pending_selection = {}
        body = self._workspace_update_body(
            values=values, selection=selection, partial=True,
        )
        self._workspace_in_flight_values = copy.deepcopy(values)
        self._workspace_in_flight_selection = copy.deepcopy(selection)
        self._workspace_save_in_flight = True
        self._set_parameter_actions_saving(True)
        self.parameter_manager.set_saving()
        self._request(
            lambda: self.client.patch(PARAMETER_WORKSPACE_PATH, body),
            self._parameter_workspace_saved,
            self._parameter_workspace_rejected,
        )

    def _parameter_workspace_saved(self, snapshot: dict[str, Any]) -> None:
        self._workspace_save_in_flight = False
        self._workspace_in_flight_values = {}
        self._workspace_in_flight_selection = {}
        self._activate_parameter_workspace(snapshot)
        if self._workspace_pending_values or self._workspace_pending_selection:
            self._set_parameter_actions_saving(True)
            self._workspace_timer.start()

    def _parameter_workspace_rejected(self, message: str) -> None:
        self._workspace_save_in_flight = False
        values = {
            **self._workspace_in_flight_values,
            **self._workspace_pending_values,
        }
        selection = {
            **self._workspace_in_flight_selection,
            **self._workspace_pending_selection,
        }
        self._workspace_in_flight_values = {}
        self._workspace_in_flight_selection = {}
        self._workspace_pending_values = {}
        self._workspace_pending_selection = {}
        self.parameter_manager.set_error(message)
        self.statusBar().showMessage(f"Parameter Workspace rejected: {message}", 12000)
        self._request(
            lambda: self.client.get(PARAMETER_WORKSPACE_PATH),
            lambda active: self._parameter_workspace_conflict_loaded(
                active, values=values, selection=selection,
            ),
            self.parameter_manager.set_error,
        )

    def _parameter_workspace_conflict_loaded(
        self,
        active: dict[str, Any],
        *,
        values: dict[str, Any],
        selection: dict[str, Any],
    ) -> None:
        self._activate_parameter_workspace(active)
        if self._parameter_workspace is None:
            return
        self.parameter_manager.set_conflict_draft(
            active, values=values, selection=selection,
        )
        self._set_parameter_actions_saving(True)

    def _reload_parameter_workspace(self) -> None:
        if self._workspace_save_in_flight:
            return
        self._request(
            lambda: self.client.get(PARAMETER_WORKSPACE_PATH),
            self._activate_parameter_workspace,
            self.parameter_manager.set_error,
        )

    def _activate_parameter_workspace(self, snapshot: dict[str, Any]) -> None:
        try:
            active = ParameterWorkspace.from_dict(snapshot).to_dict()
        except ParameterWorkspaceContractError as exc:
            self._parameter_workspace = None
            self.parameter_manager.reject_snapshot(
                f"Invalid or unsupported server workspace: {exc}"
            )
            self._set_parameter_actions_saving(True)
            return
        self._parameter_workspace = copy.deepcopy(active)
        self._applying_parameter_workspace = True
        try:
            self.parameter_manager.set_snapshot(active)
            self.fullstack.apply_parameter_workspace(active)
            self.scan.apply_parameter_workspace(active)
        except (TypeError, ValueError, KeyError) as exc:
            self._parameter_workspace = None
            self.parameter_manager.set_error(str(exc))
            self._set_parameter_actions_saving(True)
            return
        finally:
            self._applying_parameter_workspace = False
        self._set_parameter_actions_saving(False)
        self._sync_global_controls(
            self.scan.run_button.isEnabled(),
            self.scan._submission_in_progress or self.scan.stop_button.isEnabled(),
        )

    def _set_parameter_actions_saving(self, saving: bool) -> None:
        """Latch every workspace action, including header START, from one place."""
        self._workspace_actions_locked = saving
        self.scan.set_parameter_workspace_saving(saving)
        self.fullstack.set_parameter_workspace_saving(saving)
        self._apply_start_action()
        if not saving:
            self._advance_circuit_submission()

    def _parameter_workspace_validity(
        self, owner: str, valid: bool, message: str,
    ) -> None:
        self._workspace_inputs_valid[owner] = valid
        if not valid:
            self.parameter_manager.set_error(f"{owner}: {message}")
        self._sync_global_controls(
            self.scan.run_button.isEnabled(),
            self.scan._submission_in_progress or self.scan.stop_button.isEnabled(),
        )

    def _bootstrap_failed(self, message: str) -> None:
        self.api_status.setText("Unavailable")
        self.start_button.setEnabled(False)
        self.stop_run_button.setEnabled(False)
        self.control_status.setText("CONTROL OFFLINE")
        self.statusBar().showMessage(message)
        QMessageBox.critical(
            self, "Cannot reach TISL API",
            f"{message}\n\nStart it with `tisl serve`, or launch this client with `tisl gui --start-server`.",
        )

    def _show_error(self, message: str) -> None:
        self.statusBar().showMessage(f"Rejected: {message}", 12000)

    def _resolve_device(self, name: str) -> None:
        quoted = self.client.encode_segment(name)
        self._request(
            lambda: self.client.get(f"/devices/{quoted}"),
            lambda result, name=name: self.fullstack.show_device_detail(
                result, requested_name=name,
            ),
        )

    def _invoke_device(self, name: str, method: str, kwargs: dict[str, Any]) -> None:
        device = self.client.encode_segment(name)
        operation = self.client.encode_segment(method)
        self._request(
            lambda: self.client.post(f"/devices/{device}/calls/{operation}", {"kwargs": kwargs}),
            self.fullstack.show_device_result,
            lambda message: self.fullstack.device_result.setPlainText(f"Invocation rejected: {message}"),
        )

    def _execute_automation(self, body: dict[str, Any]) -> None:
        identity = copy.deepcopy(body.get(PARAMETER_WORKSPACE_REFERENCE_FIELD))
        self._request(
            lambda: self.client.post("/automation/plans/execute", body),
            lambda result: self.fullstack.show_automation_result(
                result, request_workspace=identity,
            ),
            lambda message: self.fullstack.show_automation_error(
                message, request_workspace=identity,
            ),
        )

    def _preview_autocalibration(self, body: dict[str, Any]) -> None:
        identity = copy.deepcopy(body.get(PARAMETER_WORKSPACE_REFERENCE_FIELD))
        self._request(
            lambda: self.client.post("/autocalibration/previews", body),
            lambda result: self.fullstack.show_autocalibration_result(
                result, request_workspace=identity,
            ),
            lambda message: self.fullstack.show_autocalibration_error(
                message, request_workspace=identity,
            ),
        )

    def _submit_run(self, body: dict[str, Any]) -> None:
        self._request(
            lambda: self.client.post("/runs", body),
            lambda result: self._run_submitted(str(result["run_id"])),
            self._submission_rejected,
        )

    # -------------------------------------------------------------- header START

    def _active_workspace(self) -> str:
        current = self.tabs.currentWidget()
        if current is self.scan:
            return SCAN_WORKSPACE
        if current is self.automation:
            return AUTOMATION_WORKSPACE
        if current is self.autocal:
            return AUTOCAL_WORKSPACE
        if current is self.fullstack:
            return FULLSTACK_WORKSPACE
        return PARAMETERS_WORKSPACE

    def _start_action_allowed(self, spec: WorkspaceStartAction) -> bool:
        """Gate START on the shared workspace contract, not on the visible tab."""
        ready = (
            self.api_status.text() == "Connected"
            and self._parameter_workspace is not None
            and not self._workspace_actions_locked
            and not self._workspace_save_in_flight
            and not self._workspace_pending_values
            and not self._workspace_pending_selection
            and all(self._workspace_inputs_valid.values())
            and not self._stop_run_latched
        )
        if spec.requires_automation_idle and self._automation_executing:
            return False
        if spec.requires_run_idle and (self._scan_active or self._circuit_submit_pending):
            return False
        if spec.requires_scan_run_gate:
            return ready and self._scan_can_start
        return ready

    def _apply_start_action(self) -> None:
        spec = WORKSPACE_START_ACTIONS[self._active_workspace()]
        self.start_button.setText(spec.label)
        self.start_button.setAccessibleName(spec.accessible_name)
        self.start_button.setToolTip(spec.tooltip)
        self.start_button.setEnabled(
            bool(spec.action) and self._start_action_allowed(spec)
        )

    def _start_current_workspace(self) -> None:
        spec = WORKSPACE_START_ACTIONS[self._active_workspace()]
        handlers = {
            "scan": self._start_current_scan,
            "automation": self._start_automation_workspace,
            "autocal": self._start_autocal_workspace,
            "circuit": self._start_circuit_submission,
        }
        handler = handlers.get(spec.action)
        if handler is None:
            self.statusBar().showMessage(
                "This workspace has no startable action.", 8000,
            )
            return
        handler()

    def _start_current_scan(self) -> None:
        if not self.scan.run_button.isEnabled():
            self.statusBar().showMessage(
                "START SCAN rejected: the current Scan is locked or requires compilation.",
                8000,
            )
            return
        self.control_status.setText("SUBMITTING")
        self.scan.request_run()

    def _start_circuit_submission(self) -> None:
        """Prepare the Scan program lane, then submit through the single run path."""
        if self._circuit_submit_pending:
            self.statusBar().showMessage(
                "SUBMIT CIRCUIT: the previous submission is still being prepared.", 8000,
            )
            return
        if not self._select_circuit_backend():
            self.statusBar().showMessage(
                "SUBMIT CIRCUIT rejected: no execution backend accepts a QASM program "
                "on the public run path.",
                12000,
            )
            return
        self._circuit_submit_pending = True
        self._circuit_compile_attempts = 0
        self._circuit_lane_fixes = 0
        self._apply_start_action()
        self.statusBar().showMessage(
            "SUBMIT CIRCUIT: preparing the Scan program lane…", 8000,
        )
        self._advance_circuit_submission()

    def _select_circuit_backend(self) -> bool:
        """Honour the operator's Fullstack backend choice; fall back to any usable one."""
        chosen = self.fullstack.selected_backend()
        if chosen and self.scan.select_lane(chosen):
            return True
        return self.scan.select_program_lane()

    def _advance_circuit_submission(self) -> None:
        """Drive lane change -> sequence compile -> submit as each step settles."""
        if not self._circuit_submit_pending or self._circuit_advancing:
            return
        # Each step emits control_state_changed synchronously, which lands back here;
        # without this guard one transition would spend the whole retry budget.
        self._circuit_advancing = True
        try:
            self._advance_circuit_step()
        finally:
            self._circuit_advancing = False

    def _advance_circuit_step(self) -> None:
        if (
            self._workspace_actions_locked
            or self._workspace_save_in_flight
            or self._workspace_pending_values
            or self._workspace_pending_selection
        ):
            # Scan refuses compile and run requests while the workspace latch is held;
            # the next _sync_global_controls after it clears resumes the chain.
            return
        if not self.scan.compiled_plan_is_current():
            if self.scan.sequence_compile_in_flight():
                return
            # Applying a new workspace revision can invalidate the plan again, so allow
            # a bounded number of retries instead of giving up after the first compile.
            if self._circuit_compile_attempts >= CIRCUIT_COMPILE_ATTEMPTS:
                self._cancel_circuit_submission(
                    "the sequence kept going stale before it could be submitted"
                )
                return
            self._circuit_compile_attempts += 1
            self.statusBar().showMessage(
                "SUBMIT CIRCUIT: compiling the sequence…", 8000,
            )
            if not self.scan.request_sequence_compile():
                # No compile is on its way, so no later signal would resume the chain.
                self._cancel_circuit_submission(
                    "the sequence could not be compiled from the current inputs"
                )
            return
        # Scan stays editable while the chain waits, so the lane it will actually
        # submit is only known now.
        # The selector stays editable while the chain waits, so the lane about to be
        # submitted must still be the one the operator can see selected.
        chosen = self.fullstack.selected_backend()
        lane_matches_choice = not chosen or self.scan.active_lane_id() == chosen
        if not self.scan.program_lane_ready() or not lane_matches_choice:
            if self._circuit_lane_fixes >= CIRCUIT_LANE_FIXES:
                self._cancel_circuit_submission(
                    "the Scan lane kept moving off a QASM-capable backend"
                )
                return
            self._circuit_lane_fixes += 1
            if not self._select_circuit_backend():
                self._cancel_circuit_submission(
                    "no configured lane accepts a QASM program on the public run path"
                )
            return
        self._circuit_submit_pending = False
        self.control_status.setText("SUBMITTING")
        self.scan.request_run()
        self._apply_start_action()

    def _sequence_rejected(self, message: str) -> None:
        # Cancel first: sequence_rejected() emits control_state_changed synchronously,
        # which would otherwise re-enter the chain and start another compile.
        self._cancel_circuit_submission(f"the sequence was rejected — {message}")
        self.scan.sequence_rejected(message)

    def _cancel_circuit_submission(self, reason: str) -> None:
        if not self._circuit_submit_pending:
            return
        self._circuit_submit_pending = False
        self._circuit_compile_attempts = 0
        self._circuit_lane_fixes = 0
        self._apply_start_action()
        self.statusBar().showMessage(f"SUBMIT CIRCUIT cancelled: {reason}", 12000)

    def _automation_busy_changed(self, executing: bool) -> None:
        self._automation_executing = executing
        self._apply_start_action()

    def _start_automation_workspace(self) -> None:
        started, message = self.fullstack.start_automation()
        prefix = "START AUTOMATION" if started else "START AUTOMATION rejected"
        self.statusBar().showMessage(f"{prefix}: {message}", 8000)

    def _start_autocal_workspace(self) -> None:
        started, message = self.fullstack.start_autocalibration()
        prefix = "START AUTOCAL" if started else "START AUTOCAL rejected"
        self.statusBar().showMessage(f"{prefix}: {message}", 8000)

    def _stop_run(self) -> None:
        disposition = self.scan.request_emergency_stop()
        if disposition == "idle":
            self.control_status.setText("READY · NO ACTIVE RUN")
            self.statusBar().showMessage("No active Scan run to stop.", 6000)
            return
        self._stop_run_latched = True
        self.start_button.setEnabled(False)
        self.control_status.setText("STOP REQUESTED")
        if disposition == "awaiting_run_id":
            self.scan.run_state.setText(
                "STOP RUN armed · graceful stop after the first point boundary · "
                "partial evidence retained"
            )
        else:
            self.scan.run_state.setText(
                "STOP RUN requested · graceful stop after the current point boundary · "
                "partial evidence retained"
            )
        self.statusBar().showMessage(
            "STOP RUN requested: graceful termination after the current point boundary; "
            "partial evidence will be retained. This is not a software inhibit, "
            "physical E-stop, or safety interlock.",
            12000,
        )

    def _sync_global_controls(self, can_start: bool, active: bool) -> None:
        connected = self.api_status.text() == "Connected"
        self._scan_can_start = can_start
        self._scan_active = active
        self._apply_start_action()
        self.stop_run_button.setEnabled(connected)
        self._advance_circuit_submission()
        if self._stop_run_latched:
            self.control_status.setText("STOP REQUESTED")
        elif active:
            self.control_status.setText("RUNNING")
        elif connected:
            self.control_status.setText("READY")

    def _submission_rejected(self, message: str) -> None:
        """Surface the rejection where the operator is, not only inside Scan."""
        self._stop_run_latched = False
        self.scan.submission_rejected(message)
        self.statusBar().showMessage(f"Run submission rejected: {message}", 12000)

    def _set_program(self, qasm: str) -> None:
        """Keep Quantum Fullstack as the sole owner of the program document."""
        if self.fullstack.qasm.toPlainText() != qasm:
            self.fullstack.qasm.setPlainText(qasm)
        self.scan.set_program_qasm(qasm)

    def _apply_optimization_to_scan(self, result: dict[str, Any]) -> None:
        try:
            message = self.scan.apply_optimization_bindings(result)
        except (TypeError, ValueError) as exc:
            self._show_error(str(exc))
            QMessageBox.warning(self, "Cannot apply optimization", str(exc))
            return
        self.tabs.setCurrentWidget(self.scan)
        self.statusBar().showMessage(message, 12000)

    def _run_submitted(self, run_id: str) -> None:
        self.scan.run_submitted(run_id)
        stream = SseTask(lambda stop: self.client.stream_run(run_id, stop))
        self._tasks.add(stream); self._streams[run_id] = stream
        stream.signals.event.connect(
            lambda event, payload, run_id=run_id: self.scan.handle_stream_event(
                run_id, event, payload,
            )
        )
        stream.signals.error.connect(
            lambda message, run_id=run_id: self.scan.stream_failed(run_id, message)
        )
        stream.signals.finished.connect(lambda run_id=run_id, task=stream: self._stream_finished(run_id, task))
        self.pool.start(stream)
        if self._stop_run_latched:
            self.scan.request_emergency_stop()
            self.scan.run_state.setText(
                "STOP RUN requested · graceful stop after the current point boundary · "
                "partial evidence retained"
            )

    def _stream_finished(self, run_id: str, task: SseTask) -> None:
        self._tasks.discard(task)
        self._streams.pop(run_id, None)

    def _terminate_run(self, run_id: str) -> None:
        quoted = self.client.encode_segment(run_id)
        self._request(
            lambda: self.client.post(f"/runs/{quoted}/terminate", {}),
            lambda _result: self.statusBar().showMessage(
                "Stop requested; partial evidence will be retained.", 8000
            ),
        )

    def _finish_run(self, run_id: str) -> None:
        quoted = self.client.encode_segment(run_id)
        self._request(lambda: self.client.get(f"/runs/{quoted}"), self._run_finished)

    def _run_finished(self, info: dict[str, Any]) -> None:
        self._stop_run_latched = False
        self.scan.finish_run(info)
        terminal = str(info.get("terminal_state") or "done").upper()
        self.control_status.setText(f"READY · {terminal}")
        # The submission may have come from another workspace, so the reason has to
        # reach the shared status bar rather than only the Scan run-state label.
        if self.scan.last_fault:
            self.statusBar().showMessage(f"Run {terminal}: {self.scan.last_fault}", 20000)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        for stream in tuple(self._streams.values()):
            stream.stop()
        self.pool.waitForDone(2000)
        super().closeEvent(event)


__all__ = ["ControlStudio", "DEFAULT_WINDOW_HEIGHT", "DEFAULT_WINDOW_WIDTH"]
