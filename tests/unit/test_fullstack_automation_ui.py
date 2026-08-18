"""PyQt automation controls are generated from server-owned schemas."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QDoubleSpinBox, QLineEdit

from tisl.contracts import sha256_of
from tisl.gui.defaults import CIRCUIT_PRESETS
from tisl.gui.fullstack_tab import FullstackTab
from tisl.gui.structured_views import JsonArrayTableEditor


@pytest.fixture(scope="module")
def application():
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def tab(application: QApplication):
    widget = FullstackTab()
    widget.set_catalog({
        "profiles": [
            {
                "device_id": "magic-reference",
                "modality": "microwave_nearfield",
                "addressing": "spectral",
                "laser_free_scope": "gates",
                "n_qubits": 2,
                "sha256": "f" * 64,
            },
            {
                "device_id": "software-reference-8q",
                "modality": "microwave_nearfield",
                "addressing": "spectral",
                "laser_free_scope": "gates",
                "n_qubits": 8,
                "notes": ["synthetic software compilation/simulation context"],
                "sha256": "e" * 64,
            },
        ],
        "profile_details": {
            "magic-reference": {
                "device_id": "magic-reference",
                "modality": "microwave_nearfield",
                "addressing": "spectral",
                "laser_free_scope": "gates",
                "n_qubits": 2,
                "sha256": "f" * 64,
            },
            "software-reference-8q": {
                "device_id": "software-reference-8q",
                "modality": "microwave_nearfield",
                "addressing": "spectral",
                "laser_free_scope": "gates",
                "n_qubits": 8,
                "notes": ["synthetic software compilation/simulation context"],
                "sha256": "e" * 64,
            },
        },
        "devices": {"devices": []},
        "control_optimizers": [{
            "optimizer_id": "rabi_pi_pulse",
            "label": "Rabi pi pulse",
            "description": "Request identity test optimizer.",
            "compatible_modalities": ["microwave_nearfield"],
            "parameters": [{
                "parameter_id": "max_iterations", "label": "Iterations",
                "kind": "int", "default": 10, "minimum": 1, "maximum": 100,
                "unit": "", "description": "Budget",
            }],
            "scan_bindings": [],
        }],
        "automation_blocks": [{
            "block_id": "device:awg0.configure_segments",
            "device_id": "awg0",
            "method": "configure_segments",
            "parameters": [{
                "name": "segments", "kind": "json", "required": True,
                "schema": {
                    "type": "array", "min_items": 1, "max_items": 32,
                    "sum_field": "duration_us", "sum_maximum": 2_000_000.0,
                    "items": {
                        "type": "object",
                        "required": ["duration_us", "amplitude", "phase_turns", "frequency_mhz"],
                        "properties": {
                            "duration_us": {"type": "number", "exclusive_minimum": 0.0},
                            "amplitude": {"type": "number", "minimum": -1.0, "maximum": 1.0},
                            "phase_turns": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                            "frequency_mhz": {"type": "number", "minimum": 0.0, "maximum": 500.0},
                        },
                    },
                },
            }],
        }],
        "automation_profiles": [{
            "profile_id": "segmented-awg-reference",
            "label": "Segmented reference",
            "description": "Typed device automation.",
            "sha256": "a" * 64,
            "notes": ["simulated"],
            "parameters": [
                {
                    "parameter_id": "dc_bias_v", "label": "DC bias", "kind": "float",
                    "default": 0.5, "minimum": -10.0, "maximum": 10.0,
                    "unit": "V", "description": "Bias",
                },
                {
                    "parameter_id": "segments", "label": "Segments", "kind": "json",
                    "default": [{
                        "duration_us": 1.0, "amplitude": 0.2,
                        "phase_turns": 0.0, "frequency_mhz": 80.0,
                    }],
                    "unit": "", "description": "Segment table",
                },
            ],
            "steps": [{
                "instance_id": "configure",
                "block_id": "device:awg0.configure_segments",
                "arguments": {"segments": {"$parameter": "segments"}},
            }, {"instance_id": "trigger"}],
        }],
        "autocalibration_recipes": [{
            "recipe_id": "rabi_pi_time", "fit_field": "t_pi",
        }],
        "autocalibration_graph": {
            "nodes": [
                {"node_id": "detection_freq", "scope": "global"},
                {"node_id": "rabi_pi_time", "scope": "per_qubit"},
                {"node_id": "ms_gate_time", "scope": "per_pair"},
            ],
            "recalibration_plan": ["raman.t_pi_us"],
        },
        "descriptor": {"schemas": {"optimization_request": {"passes": []}}},
    })
    widget.auto_compile.setChecked(False)
    yield widget
    widget.close()


def test_automation_parameters_are_schema_driven_and_emit_compile_execute(tab: FullstackTab):
    assert isinstance(tab.automation_parameter_widgets["dc_bias_v"], QDoubleSpinBox)
    assert isinstance(tab.automation_parameter_widgets["segments"], JsonArrayTableEditor)
    assert tab.automation_parameter_widgets["dc_bias_v"].minimum() == -10.0
    assert tab.automation_parameter_widgets["dc_bias_v"].maximum() == 10.0

    compiled: list[tuple[dict, str, int]] = []
    executed: list[dict] = []
    tab.compile_automation_requested.connect(
        lambda body, fingerprint, request_id: compiled.append((body, fingerprint, request_id))
    )
    tab.execute_automation_requested.connect(executed.append)
    tab._compile_automation()
    body, fingerprint, request_id = compiled[0]
    assert body["profile_id"] == "segmented-awg-reference"
    assert body["parameters"]["dc_bias_v"] == 0.5
    assert body["parameters"]["segments"][0]["frequency_mhz"] == 80.0
    tab.show_automation_result({
        "executed": False,
        "plan": {"plan_sha256": "c" * 64},
    }, request_fingerprint=fingerprint, request_id=request_id)
    assert tab.execute_automation.isEnabled()
    tab._execute_automation()

    assert executed == [{**body, "plan_sha256": "c" * 64}]
    assert "Steps" in tab.automation_result.profile.section_names
    assert "Plan" in tab.automation_result.plan.section_names


def test_autocalibration_preview_references_only_a_server_run(tab: FullstackTab):
    requests: list[dict] = []
    tab.preview_autocalibration_requested.connect(requests.append)
    tab.autocal_run_id.setText("20260806-000000-rabi-0001")
    tab._preview_autocalibration()

    assert requests == [{
        "recipe_id": "rabi_pi_time",
        "run_id": "20260806-000000-rabi-0001",
    }]


BOOTSTRAP_STATUS = {
    "schema_version": "tisl.autocal-status/v1",
    "graph_id": "reference", "graph_sha256": "d" * 64, "view": "staged",
    "store": {"persistent": False},
    "scope": {"qubit": None, "pair": None, "target": None},
    "skipped_pair_nodes": [],
    "summary": {"fresh": 0, "stale": 1, "unverified": 0, "check_only": 0},
    "instances": [{
        "instance_id": "detection_freq", "node_id": "detection_freq",
        "state": "stale", "view": "staged",
        "reasons": ["missing(block:detection.freq_mhz)"], "notes": [],
        "keys": ["block:detection.freq_mhz"],
    }],
}


def test_autocal_status_plan_and_values_are_selector_bound_read_only_queries(tab: FullstackTab):
    # set_catalog issued one best-effort status read (request 1) for the default selectors;
    # its response fills the tab and the key list without stealing focus.
    assert tab._autocal_request_ids["status"] == 1
    assert tab.autocal_status_summary.text() == "Evaluating status…"
    assert [tab.autocal_target.itemData(i) for i in range(tab.autocal_target.count())] == [
        None, "detection_freq", "rabi_pi_time", "ms_gate_time",
    ]
    tab.show_autocalibration_status_error("cannot reach", request_id=1)
    assert tab.autocal_status_summary.text() == "Status unavailable: cannot reach"
    assert tab.autocal_result.tabs.currentWidget() is not tab.autocal_result.status  # no focus steal
    tab.show_autocalibration_status(BOOTSTRAP_STATUS, request_id=1)
    assert tab.autocal_result.tabs.currentWidget() is not tab.autocal_result.status
    assert "stale 1" in tab.autocal_status_summary.text()
    assert "in-memory store" in tab.autocal_status_summary.text()
    assert tab.autocal_value_key.currentText() == "block:detection.freq_mhz"

    statuses: list[tuple[dict, int]] = []
    plans: list[tuple[dict, int]] = []
    values: list[tuple[dict, int]] = []
    sinks = {"status": statuses, "plan": plans, "values": values}
    tab.autocalibration_read_requested.connect(
        lambda kind, payload, rid: sinks[kind].append((payload, rid))
    )

    # Whole graph + staged is the default query; the whole-graph target cannot be planned.
    tab._request_autocalibration_status()
    assert statuses == [({"view": "staged"}, 2)]
    tab._derive_autocalibration_plan()
    assert plans == []
    assert "Choose a target node" in tab.autocal_result.plan.toPlainText()

    # Scope widgets follow the scope kind, and every query carries the selectors.
    assert not tab.autocal_qubit.isEnabled() and not tab.autocal_pair_first.isEnabled()
    tab.autocal_scope_kind.setCurrentIndex(tab.autocal_scope_kind.findData("pair"))
    assert tab.autocal_pair_first.isEnabled() and tab.autocal_pair_second.isEnabled()
    tab.autocal_pair_first.setValue(0)
    tab.autocal_pair_second.setValue(1)
    tab.autocal_view.setCurrentIndex(tab.autocal_view.findData("baseline"))
    tab.autocal_target.setCurrentIndex(tab.autocal_target.findData("ms_gate_time"))
    tab.autocal_force.setChecked(True)
    tab._request_autocalibration_status()
    tab._derive_autocalibration_plan()
    assert statuses[-1] == ({"view": "baseline", "pair": [0, 1], "target": "ms_gate_time"}, 3)
    assert plans == [({"target": "ms_gate_time", "view": "baseline", "force": True, "pair": [0, 1]}, 2)]

    # A late response for a superseded status request (the bootstrap one included) is discarded.
    tab.show_autocalibration_status(BOOTSTRAP_STATUS, request_id=1)
    tab.show_autocalibration_status(
        {"view": "staged", "summary": {"fresh": 9}, "instances": []}, request_id=2,
    )
    assert tab.autocal_status_summary.text() == "Evaluating status…"
    tab.show_autocalibration_status({
        "graph_id": "reference", "graph_sha256": "d" * 64, "view": "baseline",
        "store": {"persistent": True},
        "scope": {"qubit": None, "pair": [0, 1], "target": "ms_gate_time"},
        "skipped_pair_nodes": [],
        "summary": {"fresh": 2, "stale": 1, "unverified": 0, "check_only": 0},
        "instances": [
            {"instance_id": "qubit_freq[q0]", "state": "fresh", "keys": ["qubit:0.freq_mhz"]},
            {"instance_id": "ms_gate_time[q0_q1]", "state": "stale", "keys": ["pair:0_1.ms_gate_us"]},
        ],
    }, request_id=3)
    summary = tab.autocal_status_summary.text()
    for fragment in ("baseline view", "pair 0,1", "target ms_gate_time", "fresh 2", "stale 1", "persistent store"):
        assert fragment in summary
    assert tab.autocal_result.tabs.currentWidget() is tab.autocal_result.status  # user request focuses
    assert "Instances" in tab.autocal_result.status.section_names
    assert [tab.autocal_value_key.itemText(i) for i in range(tab.autocal_value_key.count())] == [
        "qubit:0.freq_mhz", "pair:0_1.ms_gate_us",
    ]
    assert tab.autocal_value_key.currentText() == "qubit:0.freq_mhz"

    # Editing a selector while a read is in flight supersedes it by payload: the response
    # is not shown under inputs that no longer describe it; editing it back re-validates.
    pair_status = {
        "view": "baseline", "summary": {"fresh": 1}, "scope": {"pair": [0, 1]},
        "instances": [{"instance_id": "ms_gate_time[q0_q1]", "state": "fresh", "keys": ["pair:0_1.ms_gate_us"]}],
    }
    tab._request_autocalibration_status()  # request 4 for pair 0,1
    tab.autocal_pair_second.setValue(2)
    tab.show_autocalibration_status(pair_status, request_id=4)
    assert tab.autocal_status_summary.text() == tab.STATUS_SELECTORS_CHANGED
    tab.show_autocalibration_status_error("boom", request_id=4)
    assert tab.autocal_status_summary.text() == tab.STATUS_SELECTORS_CHANGED
    tab.autocal_pair_second.setValue(1)
    tab.show_autocalibration_status(pair_status, request_id=4)
    assert "pair 0,1" in tab.autocal_status_summary.text() and "fresh 1" in tab.autocal_status_summary.text()
    tab._derive_autocalibration_plan()  # plan request 3 (force=True)
    tab.autocal_force.setChecked(False)
    tab.show_autocalibration_plan({"target": "ms_gate_time", "estimated_runs": 9, "planned": []}, request_id=3)
    assert tab.autocal_result.plan.toPlainText() == tab.PLAN_SELECTORS_CHANGED
    tab.autocal_force.setChecked(True)

    # A local rejection supersedes the in-flight plan: its late response cannot replace the hint.
    tab.autocal_target.setCurrentIndex(0)
    tab._derive_autocalibration_plan()
    assert tab._autocal_request_ids["plan"] == 4
    tab.show_autocalibration_plan({"target": "ms_gate_time", "estimated_runs": 4, "planned": []}, request_id=3)
    assert "Choose a target node" in tab.autocal_result.plan.toPlainText()
    tab.autocal_target.setCurrentIndex(tab.autocal_target.findData("ms_gate_time"))
    tab._derive_autocalibration_plan()  # plan request 5
    tab.show_autocalibration_plan_error("target 'x' is a per_pair node", request_id=5)
    assert tab.autocal_result.plan.toPlainText() == "Maintain plan rejected: target 'x' is a per_pair node"
    tab.show_autocalibration_plan({"target": "ms_gate_time", "estimated_runs": 4, "planned": [], "summary_lines": ["nothing"]}, request_id=5)
    assert "estimated_runs: 4" in tab.autocal_result.plan.toPlainText()

    # Values carry key / view / history / limit; the note says when the page limit may hide rows.
    tab.autocal_value_key.setCurrentText("pair:0_1.ms_gate_us")
    tab.autocal_value_history.setChecked(True)
    tab.autocal_value_limit.setValue(2)
    tab._load_autocalibration_values()
    assert values == [({"key": "pair:0_1.ms_gate_us", "view": "baseline", "history": True, "limit": 2}, 1)]
    tab.show_autocalibration_values({
        "key": "pair:0_1.ms_gate_us", "view": "baseline", "history": True, "limit": 2,
        "records": [{"tier": "baseline", "value": 40.0}, {"tier": "superseded", "value": 39.5}],
    }, request_id=1)
    assert tab.autocal_result.tabs.currentWidget() is tab.autocal_result.values
    assert "records[0].value: 40" in tab.autocal_result.values.toPlainText()
    assert tab.autocal_values_note.text() == (
        "2 history record(s), newest first · limit 2 reached: older records may exist; "
        "raise the limit to see them"
    )
    tab.autocal_value_limit.setValue(50)
    tab._load_autocalibration_values()
    tab.show_autocalibration_values(
        {"key": "pair:0_1.ms_gate_us", "view": "baseline", "history": True, "limit": 50,
         "records": [{"tier": "baseline", "value": 40.0}]},
        request_id=2,
    )
    assert tab.autocal_values_note.text() == "1 history record(s), newest first"

    tab.autocal_value_limit.setValue(3)  # edited while request 2 is "in flight"
    tab.show_autocalibration_values(
        {"key": "pair:0_1.ms_gate_us", "view": "baseline", "history": True, "limit": 50, "records": []},
        request_id=2,
    )
    assert tab.autocal_result.values.toPlainText() == tab.VALUES_SELECTORS_CHANGED
    assert tab.autocal_values_note.text() == ""

    # An empty key is a local rejection that also supersedes an in-flight values read.
    tab.autocal_value_key.setCurrentText("")
    tab._load_autocalibration_values()
    assert len(values) == 2 and tab._autocal_request_ids["values"] == 3
    assert "Enter a scoped calibration key" in tab.autocal_result.values.toPlainText()
    tab.show_autocalibration_values({"key": "k", "history": False, "limit": 50, "records": []}, request_id=2)
    assert "Enter a scoped calibration key" in tab.autocal_result.values.toPlainText()
    tab.show_autocalibration_status_error("cannot reach", request_id=4)  # newest status read
    assert tab.autocal_status_summary.text() == "Status unavailable: cannot reach"
    assert tab.autocal_result.tabs.currentWidget() is tab.autocal_result.status  # user-issued: focus


def test_settled_autocal_status_is_invalidated_immediately_when_selectors_change(
    tab: FullstackTab,
):
    tab.show_autocalibration_status(BOOTSTRAP_STATUS, request_id=1)
    assert "stale 1" in tab.autocal_status_summary.text()
    assert tab.autocal_value_key.currentText() == "block:detection.freq_mhz"

    tab.autocal_view.setCurrentIndex(tab.autocal_view.findData("baseline"))
    assert tab.autocal_status_summary.text() == tab.STATUS_SELECTORS_CHANGED
    assert tab.autocal_result.status.toPlainText() == tab.STATUS_SELECTORS_CHANGED
    assert tab.autocal_value_key.count() == 0
    assert tab.autocal_value_key.currentText() == ""

    # A manually entered key is not a projection of the stale status and survives
    # another scope change, while the status itself remains explicitly invalid.
    tab.autocal_value_key.setCurrentText("manual.scoped.key")
    tab.autocal_scope_kind.setCurrentIndex(tab.autocal_scope_kind.findData("qubit"))
    assert tab.autocal_status_summary.text() == tab.STATUS_SELECTORS_CHANGED
    assert tab.autocal_value_key.currentText() == "manual.scoped.key"

    tab._request_autocalibration_status()
    tab.show_autocalibration_status(
        {
            **BOOTSTRAP_STATUS,
            "view": "baseline",
            "scope": {"qubit": 0, "pair": None, "target": None},
        },
        request_id=2,
    )
    assert "qubit 0" in tab.autocal_status_summary.text()
    tab.autocal_target.setCurrentIndex(tab.autocal_target.findData("rabi_pi_time"))
    assert tab.autocal_status_summary.text() == tab.STATUS_SELECTORS_CHANGED
    assert tab.autocal_value_key.currentText() == "manual.scoped.key"


def test_circuit_profiles_include_honest_rb_and_2q_parity_samples(
    tab: FullstackTab,
) -> None:
    assert tab.sections.currentWidget() is tab.circuit_page
    assert tab.circuit_preset.accessibleName() == "Quantum circuit profile"
    assert tab.compile_button.text() == "Compile preview"
    assert "does not execute" in tab.compile_button.toolTip()
    assert tab.circuit_run_button.text() == "Run circuit → show results"
    assert tab.circuit_page.isAncestorOf(tab.circuit_input_group)
    assert not tab.input_parameters_page.isAncestorOf(tab.circuit_input_group)
    assert [
        tab.circuit_preset.itemData(index)
        for index in range(1, tab.circuit_preset.count())
    ] == [preset.preset_id for preset in CIRCUIT_PRESETS]

    bell = next(item for item in CIRCUIT_PRESETS if item.preset_id == "bell_phi_plus")
    assert bell.experiment_kind == "parity_check"
    assert "2Q parity check" in bell.label
    bell_index = tab.circuit_preset.findData(bell.preset_id)
    tab._load_circuit_preset(bell_index)
    assert tab.qasm.toPlainText() == bell.qasm
    assert "counts alone do not prove entanglement" in tab.circuit_preset_note.text()
    tab.prepare_circuit_result()
    assert tab.circuit_livepoint.tabs.currentWidget() is tab.circuit_livepoint.view(
        "parity"
    )

    parity_samples = {
        item.preset_id: item
        for item in CIRCUIT_PRESETS
        if item.experiment_kind == "parity_check"
    }
    assert set(parity_samples) == {"bell_phi_plus", "bell_psi_plus"}
    assert parity_samples["bell_phi_plus"].expected_states == ("00", "11")
    assert parity_samples["bell_psi_plus"].expected_states == ("01", "10")

    rb = next(item for item in CIRCUIT_PRESETS if item.experiment_kind == "rb_sample")
    rb_index = tab.circuit_preset.findData(rb.preset_id)
    tab._load_circuit_preset(rb_index)
    assert tab.qasm.toPlainText() == rb.qasm
    assert "not a uniformly sampled RB" in tab.circuit_preset_note.text()
    assert tab.qasm.toPlainText().count("measure") == 1

    tab.qasm.setPlainText("qubit[1] q;\nmeasure q[0];\n// operator draft\n")
    assert tab.circuit_preset.currentIndex() == 0
    assert "Custom QASM" in tab.circuit_preset_note.text()


def test_inline_circuit_run_control_emits_the_window_owned_action(
    tab: FullstackTab,
) -> None:
    requested = QSignalSpy(tab.run_circuit_requested)
    tab.circuit_run_button.setEnabled(True)

    tab.circuit_run_button.click()

    assert len(requested) == 1


def test_physical_circuit_requires_status_plan_hash_and_one_time_approval(
    tab: FullstackTab,
) -> None:
    status_requests = QSignalSpy(tab.hardware_status_requested)
    starts = QSignalSpy(tab.hardware_start_requested)
    tab._set_backend_catalog([{
        "backend_id": "physical_qasm",
        "accepted_program_kinds": ["qasm"],
        "synthetic": False,
        "requires_human_approval": True,
        "submission_path": "/api/v1/hardware/runs/prepare",
        "max_claim_level": "electrically_verified",
        "summary": "test-only physical-shaped lane",
    }])

    assert tab.backend_uses_hardware_control()
    assert not tab.hardware_execution_panel.isHidden()
    assert len(status_requests) >= 1
    assert not tab.hardware_can_prepare()
    tab.show_hardware_status({
        "software_inhibit": {"latched": False},
        "degraded": False,
        "audit": {"verified": True},
        "active_hardware_runs": [],
        "physical_output_authorized_by_status": False,
    })
    assert tab.hardware_can_prepare()

    fingerprint = "f" * 64
    request_id = tab.begin_hardware_prepare(fingerprint)
    plan_body = {
        "schema": "tisl.hardware-plan/v1",
        "adapter": "physical_qasm",
        "config": {
            "adapter": "physical_qasm",
            "shots": tab.circuit_shots.value(),
            "analysis": "snapshot",
            "axes": [],
            "extras": {"qasm": tab.qasm.toPlainText()},
        },
        "readiness": {"ready": True},
        "safety_documents": {
            "limits": {"shots_max": 1000},
            "calibration": {"revision": 1},
            "command_manifest": {"commands": ["measure"]},
        },
        "adapter_capability": {
            "synthetic": False,
            "requires_human_approval": True,
        },
    }
    plan = {**plan_body, "plan_sha256": sha256_of(plan_body)}
    assert tab.show_hardware_plan(
        plan, request_fingerprint=fingerprint, request_id=request_id,
    )
    assert tab.hardware_plan_view.payload == plan
    assert not tab.hardware_start_button.isEnabled()
    assert tab.hardware_approval_id.echoMode() == QLineEdit.EchoMode.Password

    tab.hardware_plan_reviewed.setChecked(True)
    tab.hardware_plan_confirmation.setText(plan["plan_sha256"])
    tab.hardware_approval_id.setText("one-time-approval")
    assert tab.hardware_start_button.isEnabled()
    tab.hardware_start_button.click()

    assert len(starts) == 1
    request = starts[0][0]
    assert request["plan_sha256"] == plan["plan_sha256"]
    assert request["approval_id"] == "one-time-approval"
    assert request["idempotency_key"].startswith("circuit-hw-")


def test_circuit_shots_are_independent_workspace_input(tab: FullstackTab) -> None:
    tab.circuit_shots.setValue(777)
    assert tab.circuit_shots_value() == 777
    assert tab.parameter_workspace_patch()["values"]["circuit.shots"] == 777


def test_profile_selection_loads_the_exact_circuit_editor_draft(
    tab: FullstackTab,
) -> None:
    swap = next(item for item in CIRCUIT_PRESETS if item.preset_id == "cnot_swap_2q")
    swap_index = tab.circuit_preset.findData(swap.preset_id)
    tab.circuit_preset.setCurrentIndex(swap_index)
    tab.circuit_preset.activated.emit(swap_index)

    assert tab.sections.currentWidget() is tab.circuit_page
    assert tab.circuit_preset.currentData() == swap.preset_id
    assert tab.qasm.toPlainText() == swap.qasm
    assert "SWAP" in tab.circuit_preset.currentText()


def test_large_catalog_circuit_selects_synthetic_8q_profile_without_switching_back(
    tab: FullstackTab,
) -> None:
    profile_changes: list[str] = []
    tab.profile_changed.connect(profile_changes.append)
    assert tab.profile.currentData() == "magic-reference"

    ghz_8q = next(item for item in CIRCUIT_PRESETS if item.preset_id == "ghz_8q")
    tab._load_circuit_preset(tab.circuit_preset.findData(ghz_8q.preset_id))

    assert tab.profile.currentData() == "software-reference-8q"
    assert profile_changes == ["software-reference-8q"]
    assert "Synthetic auto-selection" in tab.circuit_preset_note.text()
    assert "software-reference-8q" in tab.circuit_preset_note.text()
    assert "does not claim hardware capacity" in tab.circuit_preset_note.text()

    bell = next(item for item in CIRCUIT_PRESETS if item.preset_id == "bell_phi_plus")
    tab._load_circuit_preset(tab.circuit_preset.findData(bell.preset_id))

    assert tab.profile.currentData() == "software-reference-8q"
    assert profile_changes == ["software-reference-8q"]
    assert "Synthetic auto-selection" not in tab.circuit_preset_note.text()


def test_fullstack_results_show_typed_state_counts_and_evidence(
    tab: FullstackTab,
) -> None:
    tab.sections.setCurrentWidget(tab.input_parameters_page)
    tab._set_circuit_results_expanded(False)
    assert not tab.circuit_results_expanded()
    assert "collapsed" in tab.circuit_results_toggle.accessibleName()

    tab.prepare_circuit_result()
    assert tab.sections.currentWidget() is tab.circuit_page
    assert tab.circuit_results_expanded()
    assert "expanded" in tab.circuit_results_toggle.accessibleName()
    assert tab.circuit_results_toggle.property("panelState") == "expanded"
    assert tab.circuit_livepoint.tabs.currentWidget() is tab.circuit_livepoint.view(
        "state_counts"
    )

    tab.circuit_run_submitted("circuit-run-1")
    tab.handle_circuit_stream_event("point", {
        "index": 0,
        "x": 0.0,
        "coordinates": {},
        "shots": 20,
        "counts": [9, 1, 2, 8],
        "readout_qubits": [0, 1],
        "per_qubit": [],
    })
    assert tab.circuit_result_run_id.text() == "circuit-run-1"
    assert tab.circuit_livepoint.state_counts_chart._bars == [
        ("|00⟩", 9.0),
        ("|01⟩", 2.0),
        ("|10⟩", 1.0),
        ("|11⟩", 8.0),
    ]

    tab.finish_circuit_result({
        "terminal_state": "completed",
        "evidence": {
            "claim_level": "software_simulated",
            "does_not_prove": ["hardware execution"],
        },
    })
    assert "COMPLETED" in tab.circuit_result_status.text()
    assert "software_simulated" in tab.circuit_result_status.text()
    assert "20 displayed shots" in tab.circuit_result_status.text()
    assert "Does not prove" in tab.circuit_result_evidence.section_names

    tab.circuit_results_toggle.click()
    assert not tab.circuit_results_expanded()
    assert "collapsed" in tab.circuit_results_toggle.accessibleDescription()
    tab.circuit_results_toggle.click()
    assert tab.circuit_results_expanded()


def test_late_automation_and_autocal_responses_from_an_old_workspace_are_discarded(
    tab: FullstackTab,
):
    old_identity = {
        "schema_version": "tisl.parameter-workspace/v1",
        "revision": 1,
        "sha256": "a" * 64,
    }
    tab._parameter_workspace = {
        **old_identity,
        "revision": 2,
        "sha256": "b" * 64,
        "values": {},
        "selection": {},
    }
    tab.automation_result.setPlainText("current automation state")
    tab.autocal_result.setPlainText("current autocal state")

    tab.show_automation_result(
        {"executed": True, "status": "complete"},
        request_workspace=old_identity,
    )
    tab.show_autocalibration_result(
        {"candidate": {"value": 1.0}},
        request_workspace=old_identity,
    )

    assert tab.automation_result.plan.toPlainText() == "current automation state"
    assert tab.autocal_result.candidate.toPlainText() == "current autocal state"


def test_parameter_change_invalidates_the_preflighted_automation_hash(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    tab.compile_automation_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    tab._compile_automation()
    tab.show_automation_result({
        "executed": False,
        "plan": {"plan_sha256": "d" * 64},
    }, request_fingerprint=requests[-1][1], request_id=requests[-1][2])
    assert tab.execute_automation.isEnabled()
    tab.automation_parameter_widgets["dc_bias_v"].setValue(0.75)
    assert not tab.execute_automation.isEnabled()
    assert tab._automation_plan_sha256 is None


def test_late_automation_compile_response_cannot_replace_newer_plan(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    tab.compile_automation_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    parameter = tab.automation_parameter_widgets["dc_bias_v"]
    assert isinstance(parameter, QDoubleSpinBox)

    parameter.setValue(0.5)
    tab._compile_automation()
    fingerprint_a = requests[-1][1]
    parameter.setValue(0.75)
    tab._compile_automation()
    fingerprint_b = requests[-1][1]
    assert fingerprint_a != fingerprint_b

    tab.show_automation_result({
        "executed": False, "plan": {"plan_sha256": "a" * 64},
    }, request_fingerprint=fingerprint_a, request_id=requests[-2][2])
    assert not tab.execute_automation.isEnabled()
    assert tab._pending_automation_fingerprint == fingerprint_b

    tab.show_automation_result({
        "executed": False, "plan": {"plan_sha256": "b" * 64},
    }, request_fingerprint=fingerprint_b, request_id=requests[-1][2])
    assert tab.execute_automation.isEnabled()
    assert tab._automation_plan_sha256 == "b" * 64


def test_identical_automation_compile_requests_still_have_unique_response_identity(
    tab: FullstackTab,
):
    requests: list[tuple[dict, str, int]] = []
    tab.compile_automation_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    tab._compile_automation()
    tab._compile_automation()
    first, second = requests[-2:]
    assert first[1] == second[1]
    assert first[2] != second[2]

    tab.show_automation_result({
        "executed": False, "plan": {"plan_sha256": "a" * 64},
    }, request_fingerprint=first[1], request_id=first[2])
    assert not tab.execute_automation.isEnabled()
    assert tab._pending_automation_request_id == second[2]

    tab.show_automation_result({
        "executed": False, "plan": {"plan_sha256": "b" * 64},
    }, request_fingerprint=second[1], request_id=second[2])
    assert tab.execute_automation.isEnabled()
    assert tab._automation_plan_sha256 == "b" * 64


def test_late_device_schema_response_cannot_replace_the_current_selection(tab: FullstackTab):
    tab.device.blockSignals(True)
    tab.device.clear()
    tab.device.addItem("Device A", "a")
    tab.device.addItem("Device B", "b")
    tab.device.setCurrentIndex(1)
    tab.device.blockSignals(False)
    tab.device_detail = None
    detail_a = {"spec": {"methods": [{"name": "method_a", "parameters": []}]}}
    detail_b = {"spec": {"methods": [{"name": "method_b", "parameters": []}]}}

    tab.show_device_detail(detail_a, requested_name="a")
    assert tab.device_detail is None
    tab.show_device_detail(detail_b, requested_name="b")
    assert tab.device_detail == detail_b
    assert tab.method.currentData() == "method_b"


def _compile_result(*, abstract_count: int = 1) -> dict:
    abstract_operations = [
        {"index": index, "kind": "rx", "gate_class": "primitive", "qubits": [0], "angle": 1.0}
        for index in range(abstract_count)
    ]
    return {
        "device_id": "magic-reference",
        "modality": "microwave_nearfield",
        "native_ops": abstract_count,
        "pulses": abstract_count,
        "duration_us": 1.0,
        "addresses_total": 1,
        "abstract_circuit": {
            "n_qubits": 1, "operation_count": abstract_count, "circuit_class": "primitive",
            "operations": abstract_operations,
        },
        "primitive_circuit": {
            "n_qubits": 1, "operation_count": abstract_count, "target_gate_set": ["rx"],
            "operation_counts": {"rx": abstract_count}, "kernel_event_table": {},
            "operations": [dict(operation, gate_code=0) for operation in abstract_operations],
        },
        "timing": [], "channels": [], "readout_qubits": [], "notes": [],
    }


def _control_result(*, profile_hash: str = "f" * 64) -> dict:
    return {
        "optimizer_id": "rabi_pi_pulse", "profile_id": "magic-reference",
        "profile_hash": profile_hash,
        "objective": {"name": "test", "direction": "maximize", "before": 0.5, "after": 0.9},
        "best_parameters": {"duration_us": 4.0},
        "scan_bindings": [{
            "block_id": "gate_operation", "parameter": "duration_us", "role": "axis",
            "value": 4.0, "start": 3.0, "stop": 5.0, "points": 31,
        }],
        "metrics": {}, "trace": [], "simulation_model": "test", "does_not_prove": ["hardware"],
        "curves": {"initial": [], "optimized": []},
    }


def test_circuit_compile_fingerprint_gates_submission_readiness(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    readiness: list[bool] = []
    tab.compile_requested.connect(
        lambda body, fingerprint, request_id: requests.append(
            (body, fingerprint, request_id)
        )
    )
    tab.circuit_compile_ready_changed.connect(readiness.append)

    tab._compile()
    _body, fingerprint, request_id = requests[-1]
    result = _compile_result()
    result["readout_qubits"] = [0]
    tab.show_compile_result(
        result,
        request_fingerprint=fingerprint,
        request_id=request_id,
    )

    assert tab.circuit_compile_is_current()
    assert readiness[-1] is True
    tab.qasm.setPlainText(tab.qasm.toPlainText() + "\n// newer operator draft")
    assert not tab.circuit_compile_is_current()
    assert readiness[-1] is False


def test_late_compile_response_cannot_replace_a_new_qasm_preview(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    tab.compile_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    tab._compile()
    body, fingerprint, request_id = requests[-1]
    tab.qasm.setPlainText(body["qasm"] + "\n// newer draft")

    tab.show_compile_result(
        _compile_result(abstract_count=4),
        request_fingerprint=fingerprint,
        request_id=request_id,
    )

    assert tab.abstract_circuit.rowCount() == 0
    assert tab.primitive_circuit.rowCount() == 0
    assert b"0 operations" in tab.abstract_svg_view.svg_bytes
    assert b"0 operations" in tab.primitive_svg_view.svg_bytes
    assert "current QASM" in tab.compile_summary.text()


def test_auto_compile_debounces_rapid_qasm_changes(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    tab.compile_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    tab.auto_compile.setChecked(True)
    tab.qasm.setPlainText("qubit[1] q;\nrx(pi/2) q[0];")
    final_qasm = "qubit[1] q;\nrx(pi) q[0];\nmeasure q[0];"
    tab.qasm.setPlainText(final_qasm)

    QTest.qWait(150)
    assert requests == []
    QTest.qWait(350)

    assert len(requests) == 1
    assert requests[0][0]["qasm"] == final_qasm
    assert tab.compile_summary.text() == "Compiling…"


def test_catalog_bootstrap_schedules_exactly_one_auto_compile(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    tab.compile_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    payload = {
        "profiles": list(tab.profiles),
        "devices": {"devices": list(tab.devices)},
        "control_optimizers": list(tab.optimizers),
        "automation_blocks": list(tab.automation_blocks),
        "automation_profiles": list(tab.automation_profiles),
        "autocalibration_recipes": list(tab.autocalibration_recipes),
        "autocalibration_graph": {"nodes": [], "recalibration_plan": []},
        "descriptor": {"schemas": {"optimization_request": {"passes": []}}},
    }
    tab.auto_compile.setChecked(True)
    tab.set_catalog(payload)

    QTest.qWait(150)
    assert requests == []
    QTest.qWait(350)
    assert len(requests) == 1
    QTest.qWait(450)
    assert len(requests) == 1


def test_auto_compile_debounces_rapid_profile_changes(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    tab.compile_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    for profile_id in ("profile-b", "profile-c"):
        profile = dict(tab.profiles[0], device_id=profile_id)
        tab.profiles.append(profile)
        tab.profile.addItem(profile_id, profile_id)

    tab.auto_compile.setChecked(True)
    tab.profile.setCurrentIndex(tab.profile.findData("profile-b"))
    tab.profile.setCurrentIndex(tab.profile.findData("profile-c"))

    QTest.qWait(150)
    assert requests == []
    QTest.qWait(350)
    assert len(requests) == 1
    assert requests[0][0]["profile"] == "profile-c"


def test_disabling_auto_compile_cancels_a_queued_request(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    tab.compile_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    tab.auto_compile.setChecked(True)
    tab.qasm.setPlainText(tab.qasm.toPlainText() + "\n// draft")
    tab.auto_compile.setChecked(False)

    QTest.qWait(450)

    assert requests == []
    assert tab.compile_summary.text() == "Auto compile disabled; use Compile now."


def test_structured_profile_inputs_emit_one_hashable_session_override(tab: FullstackTab):
    profile_id = "magic-reference"
    definition = {
        "device_id": profile_id,
        "modality": "microwave_nearfield",
        "addressing": "spectral",
        "laser_free_scope": "gates",
        "channels": [{
            "name": "mw_drive", "role": "drive", "carrier_hz": 12.6e9,
            "max_amplitude": 1.0, "device": "dds0",
        }],
        "qubits": [{
            "qubit": 0,
            "values": {"rabi_khz": 94.8, "drive_amplitude": 0.4},
        }],
        "globals": {"cool_us": 200.0, "detect_us": 400.0},
        "notes": ["synthetic session input"],
    }
    tab.profile_definitions[profile_id] = definition
    tab.profile_drafts[profile_id] = {
        **definition,
        "channels": [dict(definition["channels"][0])],
        "qubits": [{"qubit": 0, "values": dict(definition["qubits"][0]["values"])}],
        "globals": dict(definition["globals"]),
    }
    tab._load_profile_inputs()
    requests: list[tuple[dict, str, int]] = []
    synchronized: list[tuple[str, object]] = []
    compile_spy = QSignalSpy(tab.compile_requested)
    tab.compile_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    tab.profile_inputs_changed.connect(
        lambda selected, draft: synchronized.append((selected, draft))
    )
    tab.auto_compile.setChecked(True)

    cool_us = tab.profile_parameter_widgets[("globals", "cool_us")]
    cool_us.setValue(250.0)
    assert compile_spy.wait(2_000), "auto-compile signal did not arrive before timeout"

    assert len(requests) == 1
    assert requests[0][0]["profile"]["globals"]["cool_us"] == 250.0
    assert synchronized[-1][0] == profile_id
    assert synchronized[-1][1]["globals"]["cool_us"] == 250.0
    assert "not persisted" in tab.profile_input_status.text()
    assert tab.reset_profile_inputs.isEnabled()

    tab.reset_profile_inputs.click()
    assert tab.profile_drafts[profile_id]["globals"]["cool_us"] == 200.0
    assert synchronized[-1] == (profile_id, None)


def test_manual_compile_cancels_queued_auto_and_late_result_cannot_replace_new_auto(
    tab: FullstackTab,
):
    requests: list[tuple[dict, str, int]] = []
    tab.compile_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    tab.auto_compile.setChecked(True)
    tab._compile()
    manual = requests[-1]

    QTest.qWait(450)
    assert len(requests) == 1

    tab.qasm.setPlainText(tab.qasm.toPlainText() + "\n// auto draft")
    QTest.qWait(450)
    assert len(requests) == 2
    automatic = requests[-1]
    assert automatic[2] > manual[2]

    tab.show_compile_result(
        _compile_result(abstract_count=4),
        request_fingerprint=manual[1], request_id=manual[2],
    )
    assert tab.abstract_circuit.rowCount() == 0
    assert tab._pending_compile_request_id == automatic[2]

    tab.show_compile_result(
        _compile_result(abstract_count=1),
        request_fingerprint=automatic[1], request_id=automatic[2],
    )
    assert tab.abstract_circuit.rowCount() == 1


def test_identical_compile_requests_use_monotonic_response_identity(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    tab.compile_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    tab._compile(); tab._compile()
    first, second = requests[-2:]
    assert first[1] == second[1]
    assert first[2] != second[2]

    tab.show_compile_result(
        _compile_result(abstract_count=4),
        request_fingerprint=first[1], request_id=first[2],
    )
    assert tab.abstract_circuit.rowCount() == 0
    tab.show_compile_result(
        _compile_result(abstract_count=1),
        request_fingerprint=second[1], request_id=second[2],
    )
    assert tab.abstract_circuit.rowCount() == 1
    assert b"1 operations" in tab.abstract_svg_view.svg_bytes


def test_late_program_optimization_cannot_replace_changed_inputs(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    tab.optimize_program_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    tab._optimize_program()
    _, fingerprint, request_id = requests[-1]
    tab.qasm.setPlainText(tab.qasm.toPlainText() + "\n// changed program")

    tab.show_program_result(
        {"status": "stale"},
        request_fingerprint=fingerprint,
        request_id=request_id,
    )

    assert "inputs changed" in tab.program_result.toPlainText().lower()


def test_control_result_is_bound_to_request_inputs_and_profile_hash(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    tab.optimize_control_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    tab._optimize_control()
    _, fingerprint, request_id = requests[-1]
    tab.parameter_widgets["max_iterations"].setValue(11)
    tab.show_control_result(
        _control_result(), request_fingerprint=fingerprint, request_id=request_id,
    )
    assert not tab.apply_control_to_scan.isEnabled()

    tab._optimize_control()
    _, fingerprint, request_id = requests[-1]
    tab.show_control_result(
        _control_result(profile_hash="stale"),
        request_fingerprint=fingerprint,
        request_id=request_id,
    )
    assert not tab.apply_control_to_scan.isEnabled()
    assert tab.optimizer_state.text() == "Stale response discarded"

    tab._optimize_control()
    _, fingerprint, request_id = requests[-1]
    tab.show_control_result(
        _control_result(), request_fingerprint=fingerprint, request_id=request_id,
    )
    assert tab.apply_control_to_scan.isEnabled()
    tab.parameter_widgets["max_iterations"].setValue(12)
    assert not tab.apply_control_to_scan.isEnabled()


def test_identical_control_requests_use_monotonic_response_identity(tab: FullstackTab):
    requests: list[tuple[dict, str, int]] = []
    tab.optimize_control_requested.connect(
        lambda body, fingerprint, request_id: requests.append((body, fingerprint, request_id))
    )
    tab._optimize_control(); tab._optimize_control()
    first, second = requests[-2:]
    assert first[1] == second[1]
    assert first[2] != second[2]

    tab.show_control_result(
        _control_result(), request_fingerprint=first[1], request_id=first[2],
    )
    assert not tab.apply_control_to_scan.isEnabled()
    tab.show_control_result(
        _control_result(), request_fingerprint=second[1], request_id=second[2],
    )
    assert tab.apply_control_to_scan.isEnabled()
