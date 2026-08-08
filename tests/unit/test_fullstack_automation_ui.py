"""PyQt automation controls are generated from server-owned schemas."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QDoubleSpinBox

from tisl.gui.fullstack_tab import FullstackTab
from tisl.gui.structured_views import JsonArrayTableEditor


@pytest.fixture(scope="module")
def application():
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def tab(application: QApplication):
    widget = FullstackTab()
    widget.set_catalog({
        "profiles": [{
            "device_id": "magic-reference",
            "modality": "microwave_nearfield",
            "addressing": "spectral",
            "laser_free_scope": "gates",
            "sha256": "f" * 64,
        }],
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
            "nodes": [], "recalibration_plan": ["raman.t_pi_us"],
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
    tab.profile.setCurrentIndex(1)
    tab.profile.setCurrentIndex(2)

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
