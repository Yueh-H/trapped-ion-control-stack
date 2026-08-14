"""Offscreen smoke tests for the native PyQt workspaces."""

from __future__ import annotations

import json
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QLineEdit

from tisl.contracts import PARAMETER_WORKSPACE_REFERENCE_FIELD
from tisl.contracts.workspace_keys import WorkspaceSelection as S, WorkspaceValue as V
from tisl.gui.api_client import ApiClient
from tisl.gui.defaults import (
    AUTOCAL_WORKSPACE,
    AUTOMATION_WORKSPACE,
    FULLSTACK_WORKSPACE,
    PARAMETERS_WORKSPACE,
    SCAN_WORKSPACE,
    WORKSPACE_START_ACTIONS,
)
from tisl.gui.main_window import (
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    ControlStudio,
)
from tisl.service import RunManager, make_server


@pytest.fixture(scope="module")
def application():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def api_server():
    server = make_server(RunManager(source_commit="qt-test"), host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)


def wait_until(application: QApplication, condition, *, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        application.processEvents()
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("condition did not become true before timeout")


def wait_for_workspace_idle(application: QApplication, window: ControlStudio) -> None:
    """Block until no workspace patch is queued or in flight."""
    wait_until(
        application,
        lambda: (
            not window._workspace_save_in_flight
            and not window._workspace_pending_values
            and not window._workspace_pending_selection
        ),
    )


def wait_for_workspace(application: QApplication, window: ControlStudio) -> None:
    wait_until(
        application,
        lambda: (
            window.api_status.text() == "Connected"
            and window.parameter_manager.snapshot is not None
            and window.parameter_manager.snapshot["revision"] > 0
            and not window._workspace_save_in_flight
        ),
    )


def test_desktop_bootstraps_both_native_workspaces_from_the_api(application, api_server):
    window = ControlStudio(ApiClient(api_server))
    saved_splitter = window.scan.settings.value("scan/workspace_splitter_sizes")
    try:
        window.show()
        wait_for_workspace(application, window)
        window.tabs.setCurrentWidget(window.scan)
        wait_until(application, window.start_button.isEnabled)
        assert window.width() == DEFAULT_WINDOW_WIDTH
        assert window.height() == DEFAULT_WINDOW_HEIGHT
        for workspace_index in range(window.tabs.count()):
            window.tabs.setCurrentIndex(workspace_index)
            application.processEvents()
            assert window.height() == DEFAULT_WINDOW_HEIGHT
        window.tabs.setCurrentWidget(window.scan)
        assert window.start_button.text() == WORKSPACE_START_ACTIONS[SCAN_WORKSPACE].label
        assert window.start_button.objectName() == "globalStartButton"
        assert window.start_button.isEnabled()
        assert window.stop_run_button.text() == "STOP RUN"
        assert window.stop_run_button.objectName() == "gracefulStopButton"
        assert window.stop_run_button.isEnabled()
        assert "Gracefully" in window.stop_run_button.accessibleName()
        semantics = " ".join(
            (
                window.stop_run_button.accessibleDescription(),
                window.stop_run_button.toolTip(),
            )
        )
        assert "Graceful stop" in semantics
        assert "partial evidence" in semantics
        assert "not a software inhibit" in semantics
        assert "physical E-stop" in semantics
        assert "safety interlock" in semantics
        assert window.control_status.text() == "READY"
        assert window.tabs.count() == 5
        assert [window.tabs.tabText(index).split(" · ", 1)[0] for index in range(5)] == [
            "Parameters", "Scan", "Automation", "AutoCal", "Quantum Fullstack",
        ]
        assert window.tabs.widget(0) is window.parameter_manager
        assert window.tabs.widget(2) is window.fullstack.automation_page
        assert window.tabs.widget(3) is window.fullstack.autocal_page
        assert window.parameter_manager.identity.text().startswith("schema tisl.parameter-workspace/v1")
        assert window.fullstack.sections.count() == 4
        assert window.fullstack.sections_scroll.widget() is window.fullstack.sections
        assert window.fullstack.sections_scroll.widgetResizable()
        assert [
            window.fullstack.sections.tabText(index) for index in range(4)
        ] == ["Input Parameters", "Circuit", "Optimization", "Device registry"]
        assert window.fullstack.sections.currentWidget() is window.fullstack.input_parameters_page
        assert [
            window.scan.sections.tabText(index) for index in range(window.scan.sections.count())
        ] == ["Input / Run / LivePoint", "Evidence"]
        assert window.scan.sections.currentWidget() is window.scan.input_parameters_page
        assert window.scan.input_parameters_page is window.scan.run_monitor_page
        assert [
            window.fullstack.automation_sections.tabText(index)
            for index in range(window.fullstack.automation_sections.count())
        ] == ["Input Parameters", "Profile Plan", "Compiled Plan", "Execution Trace"]
        assert (
            window.fullstack.automation_sections.currentWidget()
            is window.fullstack.automation_input_page
        )
        assert window.fullstack.automation_workspace_scroll.widget().isAncestorOf(
            window.fullstack.automation_sections
        )
        assert [
            window.fullstack.autocal_sections.tabText(index)
            for index in range(window.fullstack.autocal_sections.count())
        ] == ["Input Parameters", "Dependency Graph", "Candidate Preview"]
        assert (
            window.fullstack.autocal_sections.currentWidget()
            is window.fullstack.autocal_input_page
        )
        assert window.fullstack.autocal_workspace_scroll.widgetResizable()
        assert window.fullstack.autocal_workspace_scroll.widget().isAncestorOf(
            window.fullstack.autocal_sections
        )
        assert window.scan.lane.count() >= 4
        assert window.scan.template.count() >= 17
        assert window.scan.profile_search.placeholderText().startswith("Quick Open")
        assert {window.scan.analysis.itemText(index) for index in range(window.scan.analysis.count())} >= {
            "rabi", "ramsey", "lorentzian", "exponential_decay",
        }
        assert window.scan.workspace_splitter.widget(0) is window.scan.setup_pane
        assert window.scan.setup_pane.isAncestorOf(window.scan.template)
        assert window.scan.setup_pane.isAncestorOf(window.scan.profile)
        assert window.scan.sequence_table.rowCount() >= 5
        assert window.fullstack.profile.count() == 2
        assert window.fullstack.optimizer.count() == 2
        assert window.fullstack.device.count() >= 3
        assert window.scan.workspace_splitter.count() == 3
        assert window.scan.workspace_splitter.isCollapsible(0)
        assert not window.scan.workspace_splitter.isCollapsible(1)
        assert window.scan.workspace_splitter.isCollapsible(2)
        assert window.scan.workspace_splitter.widget(1) is window.scan.configure_scroll
        assert window.scan.workspace_splitter.widget(2) is window.scan.livepoint_group
        assert [
            window.scan.livepoint.tabs.tabText(index)
            for index in range(window.scan.livepoint.tabs.count())
        ] == [
            "Probability per qubit",
            "Mean count per qubit",
            "Photon histogram",
            "Joint population",
            "Parity",
        ]
        assert (
            window.scan.livepoint.tabs.currentWidget()
            is window.scan.livepoint.view("probability")
        )
        assert window.scan.profile_details.topLevelItem(0).text(1) == "magic-reference"
        assert window.fullstack.profile_parameter_table.rowCount() > 20
        assert ("globals", "cool_us") in window.fullstack.profile_parameter_widgets

        if window.scan.workspace_splitter.sizes()[0] == 0:
            window.scan.toggle_profile_pane()
        assert window.scan.workspace_splitter.sizes()[0] > 0
        window.scan.toggle_profile_pane()
        assert window.scan.workspace_splitter.sizes()[0] == 0
        window.scan.toggle_profile_pane()
        assert window.scan.workspace_splitter.sizes()[0] > 0

        if window.scan.workspace_splitter.sizes()[2] == 0:
            window.scan.toggle_livepoint_pane()
        window.scan.toggle_livepoint_pane()
        assert window.scan.workspace_splitter.sizes()[2] == 0
        window.scan.toggle_livepoint_pane()
        assert window.scan.workspace_splitter.sizes()[2] > 0
    finally:
        if saved_splitter is None:
            window.scan.settings.remove("scan/workspace_splitter_sizes")
        else:
            window.scan.settings.setValue("scan/workspace_splitter_sizes", saved_splitter)
        window.close()
        window.pool.waitForDone(5000)


def test_one_parameter_edit_updates_the_server_manager_scan_and_fullstack(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        before = window.parameter_manager.snapshot["revision"]
        editor = window.fullstack.profile_parameter_widgets[("globals", "cool_us")]
        assert isinstance(editor, QDoubleSpinBox)
        expected = editor.value() + 1.0
        editor.setValue(expected)

        wait_until(
            application,
            lambda: (
                window.parameter_manager.snapshot is not None
                and window.parameter_manager.snapshot["revision"] > before
                and not window._workspace_save_in_flight
            ),
        )
        active = window.parameter_manager.snapshot
        assert active is not None
        assert active["values"][V.DEVICE_PROFILE]["globals"]["cool_us"] == expected
        assert window.parameter_manager.draft_document()["values"][V.DEVICE_PROFILE][
            "globals"
        ]["cool_us"] == expected
        profile_id = str(window.fullstack.profile.currentData())
        assert window.fullstack.profile_drafts[profile_id]["globals"]["cool_us"] == expected
        assert window.scan.profile_drafts[profile_id]["globals"]["cool_us"] == expected

        server_snapshot = ApiClient(api_server).get("/parameters/workspace")
        assert server_snapshot["revision"] == active["revision"]
        assert server_snapshot["sha256"] == active["sha256"]
        assert server_snapshot["values"][V.DEVICE_PROFILE]["globals"]["cool_us"] == expected
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_all_execution_requests_reference_one_active_workspace(application, api_server):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        window.fullstack.autocal_run_id.setText("completed-software-run")
        wait_until(
            application,
            lambda: (
                window.parameter_manager.snapshot is not None
                and window.parameter_manager.snapshot["values"].get(V.AUTOCAL_RUN_ID)
                == "completed-software-run"
                and not window._workspace_save_in_flight
                and not window._workspace_pending_values
            ),
        )
        active = window.parameter_manager.snapshot
        assert active is not None
        identity = {
            "schema_version": active["schema_version"],
            "revision": active["revision"],
            "sha256": active["sha256"],
        }

        bodies = [
            window.fullstack._compile_body(),
            window.fullstack._program_body(),
            window.fullstack._automation_body(),
            window.fullstack._control_body(),
        ]
        assert all(body is not None for body in bodies)
        assert all(
            body[PARAMETER_WORKSPACE_REFERENCE_FIELD] == identity
            for body in bodies
            if body is not None
        )

        autocal: list[dict] = []
        window.fullstack.preview_autocalibration_requested.disconnect()
        window.fullstack.preview_autocalibration_requested.connect(autocal.append)
        window.fullstack._preview_autocalibration()
        assert autocal[0][PARAMETER_WORKSPACE_REFERENCE_FIELD] == identity

        runs: list[dict] = []
        window.scan.submit_requested.disconnect()
        window.scan.submit_requested.connect(runs.append)
        window.scan.request_run()
        assert runs[0][PARAMETER_WORKSPACE_REFERENCE_FIELD] == identity

        sequence: list[dict] = []
        window.scan.compile_sequence_requested.disconnect()
        window.scan.compile_sequence_requested.connect(sequence.append)
        window.scan.request_sequence_compile()
        assert sequence[0][PARAMETER_WORKSPACE_REFERENCE_FIELD] == identity
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_fullstack_compiles_and_runs_both_control_optimizers_offscreen(application, api_server):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        assert window.fullstack.auto_compile.isChecked()
        wait_until(application, lambda: "scan-safe addresses" in window.fullstack.compile_summary.text())
        assert [
            window.fullstack.circuit_views.tabText(index) for index in range(3)
        ] == ["Abstract Circuit", "Primitive Circuit", "Pulse Schedule"]
        assert window.fullstack.abstract_circuit.rowCount() == 4
        assert window.fullstack.primitive_circuit.rowCount() > window.fullstack.abstract_circuit.rowCount()
        assert window.fullstack.abstract_svg_view.canvas.renderer().isValid()
        assert window.fullstack.primitive_svg_view.canvas.renderer().isValid()
        assert b">CX<" not in window.fullstack.abstract_svg_view.svg_bytes
        assert b">XX<" in window.fullstack.primitive_svg_view.svg_bytes
        assert window.fullstack.timing.rowCount() > 0

        window.fullstack.optimizer.setCurrentIndex(0)
        window.fullstack._optimize_control()
        wait_until(application, lambda: window.fullstack.optimizer_state.text() == "Complete")
        assert "best_parameters" in window.fullstack.control_result.toPlainText()
        assert window.fullstack.apply_control_to_scan.isEnabled()
        window.fullstack.apply_control_to_scan.click()
        assert window.tabs.currentWidget() is window.scan
        gate_block = next(
            block for block in window.scan.sequence_document()["blocks"]
            if block["block_id"] == "gate_operation" and block["enabled"]
        )
        assert gate_block["parameters"]["duration_us"] > 0.0
        assert 0.05 <= gate_block["parameters"]["amplitude"] <= 1.0
        assert window.scan.read_axes()[0]["block"] == "block:gate_operation"
        assert window.scan.read_axes()[0]["param"] == "duration_us"
        assert window.scan.sequence_status.text().startswith("Applied rabi_pi_pulse")

        raman = window.fullstack.profile.findData("raman-reference")
        ms = next(
            index for index in range(window.fullstack.optimizer.count())
            if "MS" in window.fullstack.optimizer.itemText(index)
        )
        window.fullstack.profile.setCurrentIndex(raman)
        window.fullstack.optimizer.setCurrentIndex(ms)
        wait_until(
            application,
            lambda: (
                window.parameter_manager.snapshot is not None
                and window.parameter_manager.snapshot["selection"].get(
                    S.DEVICE_PROFILE
                ) == "raman-reference"
                and window.parameter_manager.snapshot["selection"].get(
                    S.CONTROL_OPTIMIZER
                ) == window.fullstack.optimizer.currentData()
                and not window._workspace_save_in_flight
                and not window._workspace_pending_selection
            ),
        )
        assert window.fullstack.run_control.isEnabled()
        window.fullstack._optimize_control()
        wait_until(application, lambda: window.fullstack.optimizer_state.text() == "Complete", timeout_s=30)
        assert "phase_turns" in window.fullstack.control_result.toPlainText()
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_scan_workspace_compiles_a_sequence_and_streams_evidence(application, api_server):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        window.scan.request_sequence_compile()
        wait_until(application, lambda: window.scan.compiled_sequence is not None)
        assert window.scan.sequence_status.text().startswith("Ready")

        sim = window.scan.lane.findData("sim")
        window.scan.lane.setCurrentIndex(sim)
        window.tabs.setCurrentWidget(window.scan)
        window.start_button.click()
        window.start_button.click()  # locked submission: must not create a second run
        wait_until(application, lambda: window.scan.current_run_id is not None)
        wait_until(
            application,
            lambda: (
                window.scan.run_button.isEnabled()
                and "claim_level:" in window.scan.evidence.toPlainText()
            ),
            timeout_s=20,
        )
        assert window.scan.points
        assert window.scan.livepoint.tabs.count() == 5
        assert window.scan.livepoint.tabs.widget(0) is window.scan.livepoint.view(
            "probability"
        )
        assert set(window.scan.livepoint.statistics()) == {0, 1}
        assert set(window.scan.livepoint.mean_count_chart._series) == {"q0", "q1"}
        assert window.scan.livepoint.joint_population_chart._series
        assert window.scan.livepoint.parity_chart._series
        first_point_event = next(
            json.loads(line.split(": ", 1)[1])
            for line in window.scan.events.toPlainText().splitlines()
            if line.startswith("point: ")
        )
        assert len(first_point_event["counts"]) == 4
        assert first_point_event["readout_qubits"] == [0, 1]
        assert "does_not_prove" in window.scan.evidence.toPlainText()
        assert "Summary" in window.scan.evidence.section_names
        assert "Does not prove" in window.scan.evidence.section_names
        assert len(ApiClient(api_server).get("/runs")) == 1
        point_count = len(window.scan.points)
        window.scan.handle_stream_event("stale-run", "point", {"x": 99, "y": 99})
        assert len(window.scan.points) == point_count
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_header_start_presents_and_dispatches_the_active_workspace_action(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        window.scan.request_sequence_compile()
        wait_until(application, lambda: window.scan.compiled_sequence is not None)
        wait_until(application, window.scan.run_button.isEnabled)

        for workspace, widget in (
            (PARAMETERS_WORKSPACE, window.parameter_manager),
            (SCAN_WORKSPACE, window.scan),
            (AUTOMATION_WORKSPACE, window.automation),
            (AUTOCAL_WORKSPACE, window.autocal),
            (FULLSTACK_WORKSPACE, window.fullstack),
        ):
            window.tabs.setCurrentWidget(widget)
            application.processEvents()
            spec = WORKSPACE_START_ACTIONS[workspace]
            assert window.start_button.text() == spec.label
            assert window.start_button.accessibleName() == spec.accessible_name
            assert window.start_button.toolTip() == spec.tooltip
            assert window.start_button.isEnabled() is bool(spec.action)

        runs: list[dict] = []
        window.scan.submit_requested.disconnect()
        window.scan.submit_requested.connect(runs.append)

        # Start from a lane that cannot carry a program and from a stale plan: one
        # SUBMIT CIRCUIT click has to prepare both before it submits.
        window.scan.lane.setCurrentIndex(window.scan.lane.findData("sim"))
        wait_for_workspace_idle(application, window)
        window.scan._invalidate_compiled_plan("test: force a recompile")
        assert not window.scan.program_lane_selected()
        assert not window.scan.compiled_plan_is_current()

        window.tabs.setCurrentWidget(window.fullstack)
        application.processEvents()
        assert window.start_button.isEnabled()
        window.start_button.click()
        wait_until(application, lambda: bool(runs), timeout_s=30)

        assert window.scan.program_lane_selected()
        assert window.scan.compiled_plan_is_current()
        assert len(runs) == 1
        assert runs[0]["extras"]["qasm"] == window.fullstack.qasm.toPlainText()
        assert window.tabs.currentWidget() is window.fullstack

    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_header_start_chains_automation_preflight_and_gates_autocal_preview(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        wait_until(application, lambda: bool(window.fullstack.automation_profiles))

        executed: list[dict] = []
        window.fullstack.execute_automation_requested.disconnect()
        window.fullstack.execute_automation_requested.connect(executed.append)
        assert window.fullstack._automation_plan_sha256 is None

        window.tabs.setCurrentWidget(window.automation)
        application.processEvents()
        assert window.start_button.isEnabled()
        window.start_button.click()
        assert "START AUTOMATION:" in window.statusBar().currentMessage()
        wait_until(application, lambda: bool(executed), timeout_s=30)
        assert executed[0]["plan_sha256"] == window.fullstack._automation_plan_sha256

        previews: list[dict] = []
        window.fullstack.preview_autocalibration_requested.disconnect()
        window.fullstack.preview_autocalibration_requested.connect(previews.append)

        window.tabs.setCurrentWidget(window.autocal)
        application.processEvents()
        assert not window.fullstack.autocal_run_id.text().strip()
        window.start_button.click()
        assert previews == []
        assert "START AUTOCAL rejected" in window.statusBar().currentMessage()

        window.fullstack.autocal_run_id.setText("completed-software-run")
        wait_until(
            application,
            lambda: (
                not window._workspace_save_in_flight
                and not window._workspace_pending_values
                and window.start_button.isEnabled()
            ),
        )
        window.start_button.click()
        assert "START AUTOCAL:" in window.statusBar().currentMessage()
        assert previews and previews[0]["run_id"] == "completed-software-run"
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_only_qasm_capable_public_lanes_count_as_program_lanes(application, api_server):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        wait_until(application, lambda: bool(window.scan.lanes))

        catalog = {str(lane["backend_id"]): lane for lane in window.scan.lanes}
        for backend_id, lane in catalog.items():
            kinds = lane.get("accepted_program_kinds") or []
            assert window.scan._lane_accepts_program(backend_id) is ("qasm" in kinds)

        # A script lane declares a program kind that is not QASM: the Fullstack
        # document must never be injected into it.
        window.scan.lanes = [
            {
                "backend_id": "script_lane",
                "accepted_program_kinds": ["installed_script"],
                "synthetic": True,
                "requires_human_approval": False,
            },
            {
                "backend_id": "approval_qasm",
                "accepted_program_kinds": ["qasm"],
                "synthetic": True,
                "requires_human_approval": True,
            },
            {
                "backend_id": "physical_qasm",
                "accepted_program_kinds": ["qasm"],
                "synthetic": False,
                "requires_human_approval": False,
            },
        ]
        assert not window.scan._lane_accepts_program("script_lane")
        assert window.scan._lane_accepts_program("approval_qasm")
        # Approval-gated and non-synthetic lanes are rejected by the public run path,
        # so automatic selection must not land on them.
        assert not window.scan._lane_uses_public_run_path("approval_qasm")
        assert not window.scan._lane_uses_public_run_path("physical_qasm")
        assert not window.scan.select_program_lane()
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_circuit_submission_rechecks_the_lane_it_is_about_to_use(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        window.scan.request_sequence_compile()
        wait_until(application, window.scan.run_button.isEnabled)

        runs: list[dict] = []
        window.scan.submit_requested.disconnect()
        window.scan.submit_requested.connect(runs.append)

        # Persist a non-program lane first, so the recheck reads it from the workspace
        # rather than from a widget edit that has not been saved yet.
        window.scan.lane.setCurrentIndex(window.scan.lane.findData("sim"))
        wait_for_workspace_idle(application, window)
        window.scan.request_sequence_compile()
        wait_until(application, lambda: window.scan.compiled_plan_is_current())
        assert not window.scan.program_lane_ready()

        # The chain is mid-preparation with a current plan and the wrong lane: it must
        # reselect before submitting, not post an ordinary lane without the circuit.
        window._circuit_submit_pending = True
        window._circuit_compile_attempts = 0
        window._circuit_lane_fixes = 0
        window._advance_circuit_submission()

        assert runs == []
        assert window._circuit_submit_pending
        assert window._circuit_lane_fixes == 1
        assert window.scan.lane.currentData() == "artiq_program"

        wait_until(application, lambda: bool(runs), timeout_s=30)
        assert window.scan.program_lane_ready()
        assert runs[0]["adapter"] == "artiq_program"
        assert runs[0]["extras"]["qasm"] == window.fullstack.qasm.toPlainText()
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_recheck_rejects_a_qasm_lane_the_public_run_path_refuses(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        wait_until(application, lambda: bool(window.scan.lanes))
        assert window.scan.select_program_lane()
        wait_for_workspace_idle(application, window)
        window.scan.request_sequence_compile()
        wait_until(application, lambda: window.scan.compiled_plan_is_current())

        runs: list[dict] = []
        window.scan.submit_requested.disconnect()
        window.scan.submit_requested.connect(runs.append)

        # Make every QASM lane approval-gated, which is what RunManager.submit
        # refuses. The QASM-only predicate still accepts them; only the public-run
        # predicate catches them, so this locks the branch this commit added.
        # Gating all of them keeps the test correct when a plugin ships another one.
        window.scan.lanes = [
            {**lane, "requires_human_approval": True}
            if "qasm" in (lane.get("accepted_program_kinds") or [])
            else lane
            for lane in window.scan.lanes
        ]
        assert any(
            "qasm" in (lane.get("accepted_program_kinds") or [])
            for lane in window.scan.lanes
        )
        assert window.scan.program_lane_selected()
        assert not window.scan.program_lane_ready()
        assert not window.scan.select_program_lane()

        window._circuit_submit_pending = True
        window._circuit_compile_attempts = 0
        window._circuit_lane_fixes = 0
        window._advance_circuit_submission()

        # No usable lane exists, so the chain must cancel instead of posting a run
        # that /runs would reject.
        assert runs == []
        assert not window._circuit_submit_pending
        assert "SUBMIT CIRCUIT cancelled" in window.statusBar().currentMessage()
        assert "public run path" in window.statusBar().currentMessage()
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_repeated_start_cannot_execute_one_automation_plan_twice(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        wait_until(application, lambda: bool(window.fullstack.automation_profiles))

        executed: list[dict] = []
        window.fullstack.execute_automation_requested.disconnect()
        window.fullstack.execute_automation_requested.connect(executed.append)

        window.tabs.setCurrentWidget(window.automation)
        application.processEvents()
        window.start_button.click()
        wait_until(application, lambda: bool(executed), timeout_s=30)

        # The execute request is outstanding: the action must be latched everywhere.
        assert window._automation_executing
        assert not window.start_button.isEnabled()
        assert not window.fullstack.execute_automation.isEnabled()
        window.fullstack.start_automation()
        window.fullstack._execute_automation()
        assert len(executed) == 1

        window.fullstack.show_automation_result({"executed": True, "status": "completed"})
        application.processEvents()
        assert not window._automation_executing
        assert window.fullstack.execute_automation.isEnabled()
        assert window.start_button.isEnabled()
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_start_stays_locked_across_tabs_until_a_workspace_conflict_resolves(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        window.tabs.setCurrentWidget(window.scan)
        wait_until(application, window.start_button.isEnabled)

        active = window.parameter_manager.snapshot
        assert active is not None
        window._parameter_workspace_conflict_loaded(active, values={}, selection={})
        assert not window.start_button.isEnabled()

        # Switching workspaces must not recompute the lock away.
        for widget in (window.automation, window.autocal, window.fullstack, window.scan):
            window.tabs.setCurrentWidget(widget)
            application.processEvents()
            assert not window.start_button.isEnabled()

        window._set_parameter_actions_saving(False)
        window.tabs.setCurrentWidget(window.scan)
        application.processEvents()
        assert window.start_button.isEnabled()
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_async_run_rejection_reaches_the_shared_status_bar(application, api_server):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        window.tabs.setCurrentWidget(window.fullstack)
        application.processEvents()

        window._submission_rejected("server admission failed")

        assert window.tabs.currentWidget() is window.fullstack
        message = window.statusBar().currentMessage()
        assert "Run submission rejected" in message
        assert "server admission failed" in message
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_fullstack_lists_qasm_backends_from_the_catalog_and_submits_the_choice(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        wait_until(application, lambda: window.fullstack.backend.count() > 0)

        # Every listed backend is a QASM lane the server declared; none is invented.
        listed = [
            window.fullstack.backend.itemData(index)
            for index in range(window.fullstack.backend.count())
        ]
        catalog = {str(lane["backend_id"]): lane for lane in window.scan.lanes}
        assert listed
        for backend_id in listed:
            assert "qasm" in (catalog[backend_id].get("accepted_program_kinds") or [])
        assert window.fullstack.selected_backend() in listed

        # The notice must state the claim ceiling, never upgrade it.
        notice = window.fullstack.backend_notice.text()
        selected = catalog[window.fullstack.selected_backend()]
        assert str(selected["max_claim_level"]) in notice
        assert "synthetic" in notice

        runs: list[dict] = []
        window.scan.submit_requested.disconnect()
        window.scan.submit_requested.connect(runs.append)
        window.tabs.setCurrentWidget(window.fullstack)
        application.processEvents()
        window.start_button.click()
        wait_until(application, lambda: bool(runs), timeout_s=30)
        assert runs[0]["adapter"] == window.fullstack.selected_backend()
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_backends_the_public_run_path_refuses_are_listed_but_not_selectable(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        wait_until(application, lambda: window.fullstack.backend.count() > 0)

        window.fullstack._set_backend_catalog([
            {
                "backend_id": "gated_qasm",
                "accepted_program_kinds": ["qasm"],
                "synthetic": True,
                "requires_human_approval": True,
                "max_claim_level": "physical_ion_verified",
                "summary": "approval-gated",
            },
            {
                "backend_id": "local_qasm",
                "accepted_program_kinds": ["qasm"],
                "synthetic": True,
                "requires_human_approval": False,
                "max_claim_level": "software_simulated",
                "summary": "host-side",
            },
            {
                "backend_id": "script_only",
                "accepted_program_kinds": ["installed_script"],
                "synthetic": True,
                "requires_human_approval": False,
                "max_claim_level": "software_simulated",
                "summary": "not a circuit lane",
            },
        ])

        listed = [
            window.fullstack.backend.itemData(index)
            for index in range(window.fullstack.backend.count())
        ]
        # Non-QASM lanes are absent; the gated QASM lane is visible but unselectable.
        assert listed == ["gated_qasm", "local_qasm"]
        model = window.fullstack.backend.model()
        assert not model.item(0).isEnabled()
        assert model.item(1).isEnabled()
        # Selection lands on the usable one, never on the gated one.
        assert window.fullstack.selected_backend() == "local_qasm"
        # A disabled lane can never become current, so its row has to carry the reason.
        assert "requires human approval" in window.fullstack.backend.itemText(0)
        assert "requires human approval" in model.item(0).toolTip()
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_backend_choice_survives_refresh_and_binds_the_submitted_lane(
    application, api_server,
):
    two_lanes = [
        {
            "backend_id": "alpha_qasm", "accepted_program_kinds": ["qasm"],
            "synthetic": True, "requires_human_approval": False,
            "max_claim_level": "software_simulated", "summary": "alpha",
        },
        {
            "backend_id": "beta_qasm", "accepted_program_kinds": ["qasm"],
            "synthetic": True, "requires_human_approval": False,
            "max_claim_level": "software_simulated", "summary": "beta",
        },
    ]
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        window.fullstack._set_backend_catalog(two_lanes)
        assert window.fullstack.selected_backend() == "alpha_qasm"

        window.fullstack.backend.setCurrentIndex(
            window.fullstack.backend.findData("beta_qasm")
        )
        assert window.fullstack.selected_backend() == "beta_qasm"

        # A registry refresh rebuilds the combo; an explicit choice must not be lost.
        window.fullstack._set_backend_catalog(two_lanes)
        assert window.fullstack.selected_backend() == "beta_qasm"

        # A choice that disappears from the catalog falls back to a usable lane.
        window.fullstack._set_backend_catalog(two_lanes[:1])
        assert window.fullstack.selected_backend() == "alpha_qasm"
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_a_lane_whose_plugin_schema_is_incomplete_fails_closed(application, api_server):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        rejected: list[str] = []
        window.scan.parameter_workspace_valid_changed.connect(
            lambda valid, message: rejected.append(message) if not valid else None
        )
        # A JSON plugin parameter with no nested schema makes values() raise. That
        # happens inside the Qt slot a lane switch triggers, so it must be converted
        # into a validity rejection instead of escaping and killing the application.
        lane_id = str(window.scan.lane.currentData())
        window.scan.plugins = {
            lane_id: {
                "plugin_id": lane_id,
                "config_schema": {
                    "parameters": [
                        {"name": "payload", "kind": "json", "required": True},
                    ]
                },
            }
        }
        window.scan._plugin_form_adapter = None

        window.scan._lane_selection_changed(window.scan.lane.currentIndex())
        application.processEvents()

        assert rejected, "the schema error must surface as a workspace rejection"
        assert "payload" in rejected[-1]
        assert not window.scan._parameter_workspace_valid
        # The shared gate is what actually stops a submission from this state.
        assert not window._workspace_inputs_valid["scan"]
        window.tabs.setCurrentWidget(window.fullstack)
        application.processEvents()
        assert not window.start_button.isEnabled()
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_adding_a_sequence_block_survives_the_row_inserted_signal(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        wait_until(application, lambda: bool(window.scan.blocks))
        wait_for_workspace_idle(application, window)

        # rowsInserted publishes the workspace before add_sequence_block has filled
        # the row's cells. Reading a half-built row raised AttributeError inside the
        # Qt slot, which takes the application down rather than failing closed.
        block_id = str(window.scan.blocks[0]["block_id"])
        before = window.scan.sequence_table.rowCount()
        window.scan.add_sequence_block(block_id, f"{block_id}_regression", {}, True)
        application.processEvents()

        assert window.scan.sequence_table.rowCount() == before + 1
        instances = [
            entry["instance_id"] for entry in window.scan.sequence_document()["blocks"]
        ]
        assert f"{block_id}_regression" in instances
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_a_finished_run_always_states_its_evidence_grade(application, api_server):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        window.scan.lane.setCurrentIndex(window.scan.lane.findData("sim"))
        wait_for_workspace_idle(application, window)

        # Watch from Fullstack: the operator who submits a circuit never sees Scan's
        # Evidence pane, so a bare "COMPLETED" there would read as a real result.
        window.tabs.setCurrentWidget(window.fullstack)
        application.processEvents()
        window.scan.request_run()
        wait_until(
            application,
            lambda: window.control_status.text().startswith("READY ·"),
            timeout_s=40,
        )

        assert "software_simulated" in window.control_status.text()
        message = window.statusBar().currentMessage()
        assert "claim: software_simulated" in message
        assert "does not prove" in message
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_a_run_without_evidence_is_reported_as_proving_nothing(application, api_server):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        # Evidence missing entirely: the badge must not imply a graded result.
        window._run_finished({"terminal_state": "completed", "evidence": None})
        assert "NO EVIDENCE" in window.control_status.text()
        assert "proves nothing" in window.statusBar().currentMessage()

        # Evidence present but with no claim level is the same failure.
        window._run_finished({"terminal_state": "completed", "evidence": {"lane": {}}})
        assert "NO EVIDENCE" in window.control_status.text()
        assert "evidence contract violation" in window.statusBar().currentMessage()

        # A claim level without its limitations must not display as a graded result:
        # a legacy or malformed response could otherwise look safer than it is.
        for limits in ({}, {"does_not_prove": []}):
            evidence = {"claim_level": "software_simulated", **limits}
            window._run_finished({"terminal_state": "completed", "evidence": evidence})
            assert "NO EVIDENCE" in window.control_status.text()
            assert "software_simulated" not in window.control_status.text()
            assert "evidence contract violation" in window.statusBar().currentMessage()
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_a_failed_run_reports_the_servers_own_reason(application, api_server):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        # This template scans one qubit while the default circuit measures two, so the
        # compiler fails the run deterministically.
        window.scan.template.setCurrentIndex(
            window.scan.template.findData("13_carrier_spectroscopy_sim")
        )
        wait_for_workspace_idle(application, window)
        assert window.scan.read_qubits() == [0]

        window.tabs.setCurrentWidget(window.fullstack)
        application.processEvents()
        window.start_button.click()
        wait_until(
            application,
            lambda: window.scan.run_state.text().lower().startswith("failed"),
            timeout_s=30,
        )

        # The GUI must not restate the rule; it must show what the server said.
        for surface in (window.scan.run_state.text(), window.statusBar().currentMessage()):
            assert "measured qubits [0, 1]" in surface
            assert "Nothing was executed" in surface
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_global_stop_run_is_graceful_and_makes_no_inhibit_or_interlock_claim(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    requested: list[str] = []
    try:
        wait_for_workspace(application, window)
        window.scan.terminate_requested.disconnect(window._terminate_run)
        window.scan.terminate_requested.connect(requested.append)
        window.scan.current_run_id = "software-run"
        window.scan.stop_button.setEnabled(True)
        window.scan._refresh_run_button_state()

        window.stop_run_button.click()

        assert requested == ["software-run"]
        assert window._stop_run_latched
        assert window.control_status.text() == "STOP REQUESTED"
        assert not window.start_button.isEnabled()
        assert "point boundary" in window.scan.run_state.text()
        assert "graceful stop" in window.scan.run_state.text().lower()
        assert "partial evidence" in window.scan.run_state.text()
        assert "EMERGENCY" not in window.scan.run_state.text()
        assert "not a software inhibit" in window.stop_run_button.toolTip()
        assert "physical E-stop" in window.stop_run_button.toolTip()
        assert "safety interlock" in window.stop_run_button.toolTip()
        assert "partial evidence" in window.statusBar().currentMessage()
    finally:
        window.close()
        window.pool.waitForDone(5000)


def test_optimizer_form_supports_extensible_schema_kinds_and_fails_unknown_closed(
    application, api_server,
):
    window = ControlStudio(ApiClient(api_server))
    try:
        wait_for_workspace(application, window)
        synthetic = {
            "optimizer_id": "schema-test",
            "label": "Schema test",
            "description": "UI contract only",
            "compatible_modalities": ["microwave_nearfield"],
            "parameters": [
                {"parameter_id": "enabled", "label": "Enabled", "kind": "bool", "default": True},
                {"parameter_id": "label", "label": "Label", "kind": "string", "default": "demo"},
                {"parameter_id": "mode", "label": "Mode", "kind": "string",
                 "default": "safe", "choices": ["safe", "fast"]},
            ],
        }
        window.fullstack.optimizers.append(synthetic)
        window.fullstack.optimizer.addItem(synthetic["label"], synthetic["optimizer_id"])
        window.fullstack.optimizer.setCurrentIndex(window.fullstack.optimizer.count() - 1)
        assert isinstance(window.fullstack.parameter_widgets["enabled"], QCheckBox)
        assert isinstance(window.fullstack.parameter_widgets["label"], QLineEdit)
        assert isinstance(window.fullstack.parameter_widgets["mode"], QComboBox)
        wait_until(
            application,
            lambda: (
                window.parameter_manager.snapshot is not None
                and window.parameter_manager.snapshot["selection"].get(
                    S.CONTROL_OPTIMIZER
                ) == "schema-test"
                and not window._workspace_save_in_flight
                and not window._workspace_pending_selection
                and window.fullstack.run_control.isEnabled()
            ),
        )
        assert window.fullstack.run_control.isEnabled()

        captured = []
        window.fullstack.optimize_control_requested.connect(
            lambda body, fingerprint, request_id: captured.append(
                (body, fingerprint, request_id)
            )
        )
        window.fullstack._optimize_control()
        assert captured[0][0]["parameters"] == {
            "enabled": True, "label": "demo", "mode": "safe",
        }
        assert len(captured[0][1]) == 64
        assert captured[0][2] > 0

        unsupported = {
            **synthetic,
            "optimizer_id": "unsupported-test",
            "label": "Unsupported test",
            "parameters": [{"parameter_id": "payload", "label": "Payload", "kind": "object"}],
        }
        window.fullstack.optimizers.append(unsupported)
        window.fullstack.optimizer.addItem(unsupported["label"], unsupported["optimizer_id"])
        window.fullstack.optimizer.setCurrentIndex(window.fullstack.optimizer.count() - 1)
        assert not window.fullstack.run_control.isEnabled()
        assert window.fullstack.optimizer_state.text() == "Unsupported schema"
    finally:
        window.close()
        window.pool.waitForDone(5000)
