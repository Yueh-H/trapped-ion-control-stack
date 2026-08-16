"""Scan workspace keeps compile previews bound to the draft that produced them."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox, QSpinBox

from tisl.contracts import PLUGIN_PARAMETERS_KEY
from tisl.contracts.workspace_keys import WorkspaceSelection
from tisl.gui.scan_tab import ScanTab


@pytest.fixture(scope="module")
def application():
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def tab(application: QApplication):
    widget = ScanTab()
    widget.set_catalog({
        "descriptor": {"schemas": {"run_request": {
            "registered_analyses": [
                "exponential_decay", "linear", "lorentzian", "rabi", "ramsey",
                "parity_phase", "snapshot",
            ],
            "synthetic_models": [{
                "model_id": "ramsey", "label": "Ramsey", "summary": "fringe",
                "correlated_readout": False,
                "parameters": [
                    {"parameter_id": "period", "kind": "float", "default": 4.0,
                     "minimum": 1e-6},
                    {"parameter_id": "contrast", "kind": "float", "default": 0.9,
                     "minimum": 0.0, "maximum": 1.0},
                ],
            }],
        }}},
        "lanes": [
            {
                "backend_id": "artiq_program",
                "max_claim_level": "software_simulated",
                "synthetic": True,
                "summary": "program lane",
                "accepted_program_kinds": ["qasm"],
            },
            {
                "backend_id": "sim",
                "max_claim_level": "software_simulated",
                "synthetic": True,
                "summary": "host lane",
                "accepted_program_kinds": ["none"],
            },
            {
                "backend_id": "typed_runtime",
                "max_claim_level": "software_simulated",
                "synthetic": True,
                "summary": "external typed lane",
            },
        ],
        "plugins": {
            "schema_version": "tisl.plugin-catalog/v1",
            "plugins": [{
                "plugin_id": "typed_runtime",
                "config_schema": {
                    "parameters": [{
                        "name": "batch_size", "kind": "int", "default": 4,
                        "minimum": 2, "maximum": 10, "step": 2,
                        "label": "Batch size",
                    }],
                    "additional_properties": False,
                },
            }],
        },
        "profiles": [
            {
                "device_id": "magic-reference",
                "modality": "microwave_nearfield",
                "addressing": "spectral",
                "n_qubits": 2,
                "channels": [],
                "globals": {},
                "notes": [],
                "sha256": "a" * 64,
            },
            {
                "device_id": "raman-reference",
                "modality": "raman_laser",
                "addressing": "spatial",
                "n_qubits": 2,
                "channels": [],
                "globals": {},
                "notes": [],
                "sha256": "b" * 64,
            },
        ],
        "scans": [],
        "blocks": [{
            "block_id": "gate_operation",
            "label": "Gate operation",
            "include_in_default": True,
            "default_order": 10,
            "parameters": [
                {"parameter_id": "duration_us"},
                {"parameter_id": "amplitude"},
            ],
        }],
    })
    yield widget
    widget.close()


def compile_current(tab: ScanTab, *, addresses: list[str] | None = None) -> None:
    requests = []
    tab.compile_sequence_requested.connect(requests.append)
    try:
        tab.request_sequence_compile()
    finally:
        tab.compile_sequence_requested.disconnect(requests.append)
    assert requests
    tab.sequence_compiled({
        "blocks": requests[-1]["sequence"]["blocks"],
        "pulses": 2,
        "duration_us": 10.0,
        "addresses_total": len(addresses or ["block:gate_operation.duration_us"]),
        "addresses": addresses or ["block:gate_operation.duration_us"],
    })
    assert tab.compiled_sequence is not None
    assert tab.run_button.isEnabled()


def test_experiment_profile_quick_open_loads_typed_model_extras(tab: ScanTab):
    profile = {
        "id": "ramsey-profile", "title": "Ramsey detuning", "category": "Coherence",
        "tags": ["Ramsey", "detuning"], "note": "Synthetic Ramsey workflow",
        "adapter": "sim", "analysis": "ramsey", "shots": 321, "seed": 7,
        "profile": "magic-reference", "qubits": [0],
        "extras": {
            "experiment_model": "ramsey",
            "model_parameters": {"period": 4.0, "contrast": 0.9},
        },
        "axes": [{
            "block": "ramsey", "param": "detuning_khz",
            "start": -6.0, "stop": 6.0, "points": 41,
        }],
    }
    tab.remote_scans = [profile]
    tab.profile_search.setText("detuning")

    assert tab.template.count() == 1
    assert tab.template.currentData() == "ramsey-profile"
    assert "Coherence" in tab.template.currentText()
    assert "model: ramsey" in tab.template_summary.text()
    assert tab.model_arguments_group.isVisibleTo(tab)
    assert set(tab.model_arguments.editors) == {"period", "contrast"}
    assert tab.analysis.currentText() == "ramsey"
    assert tab.shots.value() == 321
    assert tab.qubits.text() == "0"

    submitted = []
    tab.submit_requested.connect(submitted.append)
    tab.request_run()
    assert submitted
    assert submitted[-1]["extras"]["experiment_model"] == "ramsey"
    assert submitted[-1]["extras"]["model_parameters"]["period"] == 4.0


def test_parity_profile_selection_loads_exact_axis_and_parity_view(tab: ScanTab):
    profile = {
        "id": "parity-profile",
        "title": "2Q parity phase scan",
        "category": "Two-qubit validation",
        "tags": ["parity", "phase"],
        "note": "33 displayed points; endpoint is a closure check.",
        "adapter": "artiq_program",
        "analysis": "parity_phase",
        "shots": 400,
        "seed": 7,
        "profile": "magic-reference",
        "qubits": [0, 1],
        "qasm": "qubit[2] q; h q[0]; cx q[0],q[1]; measure q[0]; measure q[1];",
        "axes": [{
            "block": "gate:rz", "param": "phase_turns",
            "start": 0.0, "stop": 1.0, "points": 33,
        }],
    }
    tab.remote_scans = [profile]

    assert tab.select_experiment_profile("parity-profile")
    assert tab.template.currentData() == "parity-profile"
    assert tab.analysis.currentText() == "parity_phase"
    assert tab.shots.value() == 400
    assert tab.read_axes() == profile["axes"]
    assert tab.livepoint.tabs.currentWidget() is tab.livepoint.view("parity")
    assert not tab.select_experiment_profile("missing-profile")


def test_execution_plugin_schema_drives_gui_and_submitted_namespace(tab: ScanTab):
    tab.lane.setCurrentIndex(tab.lane.findData("typed_runtime"))

    assert tab.plugin_arguments_group.isVisibleTo(tab)
    assert set(tab.plugin_arguments.editors) == {"batch_size"}
    editor = tab.plugin_arguments.editors["batch_size"]
    assert isinstance(editor, QSpinBox)
    assert editor.singleStep() == 2
    editor.setValue(5)
    assert not tab._parameter_workspace_valid
    editor.setValue(8)
    assert tab._parameter_workspace_valid

    submissions: list[dict] = []
    tab.submit_requested.connect(submissions.append)
    tab.request_run()

    assert submissions
    assert submissions[-1]["extras"][PLUGIN_PARAMETERS_KEY] == {"batch_size": 8}

    tab.submission_rejected("test reset")
    tab.lane.setCurrentIndex(tab.lane.findData("sim"))
    submissions.clear()
    tab.request_run()
    assert submissions
    assert PLUGIN_PARAMETERS_KEY not in submissions[-1]["extras"]


def test_profile_signal_and_public_selection_invalidate_the_plan(tab: ScanTab):
    compile_current(tab)
    changed = []
    tab.profile_changed.connect(changed.append)

    assert tab.select_profile("raman-reference") is True
    assert changed == ["raman-reference"]
    assert tab.compiled_sequence is None
    assert not tab.run_button.isEnabled()
    assert "recompile" in tab.sequence_status.text().lower()
    assert tab.select_profile("not-registered") is False


def test_every_compile_relevant_table_or_program_edit_invalidates(tab: ScanTab):
    mutations = [
        lambda: tab.sequence_table.item(0, 3).setText('{"duration_us": 7.0}'),
        lambda: tab.add_sequence_block("gate_operation", "gate_operation_2", {}, True),
        lambda: tab.sequence_table.removeRow(tab.sequence_table.rowCount() - 1),
        lambda: tab.axes_table.item(0, 2).setText("0.25"),
        lambda: tab.add_axis({
            "block": "block:gate_operation", "param": "amplitude",
            "start": 0.1, "stop": 0.5, "points": 5,
        }),
        lambda: tab.axes_table.removeRow(tab.axes_table.rowCount() - 1),
        lambda: tab.set_program_qasm(tab.program_qasm + "\n// changed"),
        lambda: tab.qubits.setText("0"),
    ]
    for mutate in mutations:
        compile_current(tab)
        mutate()
        assert tab.compiled_sequence is None
        assert not tab.run_button.isEnabled()
        assert "recompile" in tab.sequence_status.text().lower()


def test_response_for_a_draft_changed_in_flight_is_discarded(tab: ScanTab):
    requests = []
    tab.compile_sequence_requested.connect(requests.append)
    tab.request_sequence_compile()
    assert requests and not tab.compile_sequence.isEnabled()

    tab.axes_table.item(0, 3).setText("9.0")
    tab.sequence_compiled({
        "blocks": requests[-1]["sequence"]["blocks"],
        "pulses": 1,
        "duration_us": 1.0,
        "addresses_total": 1,
        "addresses": ["block:gate_operation.duration_us"],
    })

    assert tab.compiled_sequence is None
    assert tab.compile_sequence.isEnabled()
    assert not tab.run_button.isEnabled()
    assert "discarded" in tab.sequence_status.text().lower()


def test_compile_input_fingerprint_is_canonical(tab: ScanTab):
    left = tab.sequence_document()
    left["blocks"][0]["parameters"] = {"duration_us": 7.0, "amplitude": 0.2}
    right = tab.sequence_document()
    right["blocks"][0]["parameters"] = {"amplitude": 0.2, "duration_us": 7.0}

    assert tab._compile_input_fingerprint(left) == tab._compile_input_fingerprint(right)


def test_fullstack_profile_draft_is_the_same_snapshot_for_scan_compile_and_run(
    tab: ScanTab,
):
    draft = {
        "device_id": "magic-reference",
        "modality": "microwave_nearfield",
        "addressing": "spectral",
        "laser_free_scope": "gates",
        "channels": [{
            "name": "mw_drive", "role": "drive", "carrier_hz": 12.6e9,
            "max_amplitude": 1.0, "device": "dds0",
        }],
        "qubits": [{"qubit": 0, "values": {"rabi_khz": 95.0}}],
        "globals": {"cool_us": 250.0},
        "notes": ["session override"],
    }
    tab.set_profile_draft("magic-reference", draft)
    compile_requests: list[dict] = []
    tab.compile_sequence_requested.connect(compile_requests.append)
    tab.request_sequence_compile()

    assert compile_requests[-1]["profile"] == draft
    tab.sequence_compiled({
        "blocks": compile_requests[-1]["sequence"]["blocks"],
        "pulses": 1,
        "duration_us": 1.0,
        "addresses_total": 1,
        "addresses": ["block:gate_operation.duration_us"],
    })
    submissions: list[dict] = []
    tab.submit_requested.connect(submissions.append)
    tab.request_run()

    assert submissions[-1]["extras"]["profile"] == draft
    assert tab.profile_details.topLevelItem(3).child(0).text(1) == "Fullstack input draft active"


def test_new_axis_uses_an_address_returned_by_compile(tab: ScanTab):
    compile_current(tab, addresses=[
        "op:0.duration_us",
        "block:gate_operation.amplitude",
        "global.cool_us",
    ])
    tab.axes_table.setRowCount(0)
    tab.add_axis()

    assert tab.axes_table.item(0, 0).text() == "block:gate_operation"
    assert tab.axes_table.item(0, 1).text() == "amplitude"
    assert tab.compiled_sequence is None, "adding the axis must require a fresh acknowledgement"


def test_compiled_circuit_readout_becomes_a_true_zero_axis_one_shot(tab: ScanTab):
    tab.set_program_qasm("qubit[2] q;\nx q[1];\nmeasure q[1];\n")
    tab.prepare_circuit_one_shot([1])

    assert tab.read_axes() == []
    assert tab.read_qubits() == [1]
    assert tab.analysis.currentText() == "snapshot"
    assert tab.compiled_sequence is None
    assert "one-shot" in tab.sequence_status.text().lower()

    patch = tab.parameter_workspace_patch()
    patch["selection"].update({
        WorkspaceSelection.EXPERIMENT_PROFILE: "circuit-one-shot",
        WorkspaceSelection.DEVICE_PROFILE: "magic-reference",
    })
    tab.add_axis({
        "block": "block:gate_operation", "param": "duration_us",
        "start": 1.0, "stop": 2.0, "points": 3,
    })
    tab.apply_parameter_workspace({
        "schema_version": "tisl.parameter-workspace/v1",
        "revision": 7,
        "sha256": "c" * 64,
        **patch,
    })
    assert tab.read_axes() == [], "the server echo must not resurrect the old axis"

    compile_current(tab)
    submissions: list[dict] = []
    tab.submit_requested.connect(submissions.append)
    tab.request_run()

    assert len(submissions) == 1
    assert submissions[0]["axes"] == []
    assert submissions[0]["qubits"] == [1]
    assert submissions[0]["analysis"] == "snapshot"
    assert submissions[0]["extras"]["sequence"]["qubits"] == [1]


@pytest.mark.parametrize("readout_qubits", [[], [0, 0], [-1], [True]])
def test_circuit_one_shot_rejects_invalid_readout_without_mutating(
    tab: ScanTab, readout_qubits: list[int],
):
    before_axes = tab.read_axes()
    before_qubits = tab.read_qubits()
    before_analysis = tab.analysis.currentText()

    with pytest.raises(ValueError, match="unique, non-negative measured qubits"):
        tab.prepare_circuit_one_shot(readout_qubits)

    assert tab.read_axes() == before_axes
    assert tab.read_qubits() == before_qubits
    assert tab.analysis.currentText() == before_analysis


def test_zero_axes_remain_fail_closed_for_a_normal_scan_lane(tab: ScanTab):
    tab.lane.setCurrentIndex(tab.lane.findData("sim"))
    tab.axes_table.setRowCount(0)
    tab._publish_active_parameters()

    assert tab.read_axes() == []
    assert not tab._parameter_workspace_valid
    assert not tab.run_button.isEnabled()
    with pytest.raises(ValueError, match="normal Scan requires at least one axis"):
        tab._active_axes()


def test_optimizer_bindings_update_setpoints_and_replace_axes_atomically(tab: ScanTab):
    compile_current(tab)
    message = tab.apply_optimization_bindings({
        "optimizer_id": "rabi_pi_pulse",
        "profile_id": "magic-reference",
        "profile_hash": "a" * 64,
        "scan_bindings": [
            {
                "block_id": "gate_operation", "parameter": "duration_us",
                "role": "axis", "value": 4.0, "start": 3.0, "stop": 5.0, "points": 31,
            },
            {
                "block_id": "gate_operation", "parameter": "amplitude",
                "role": "setpoint", "value": 0.75,
            },
        ],
    })

    parameters = tab.sequence_document()["blocks"][0]["parameters"]
    assert parameters == {"amplitude": 0.75, "duration_us": 4.0}
    assert tab.read_axes() == [{
        "block": "block:gate_operation", "param": "duration_us",
        "start": 3.0, "stop": 5.0, "points": 31,
    }]
    assert message.startswith("Applied rabi_pi_pulse")
    assert tab.compiled_sequence is None
    assert not tab.run_button.isEnabled()


def test_invalid_optimizer_binding_cannot_partially_mutate_scan(tab: ScanTab):
    before_sequence = tab.sequence_document()
    before_axes = tab.read_axes()

    with pytest.raises(ValueError, match="unknown gate_operation parameter"):
        tab.apply_optimization_bindings({
            "optimizer_id": "broken",
            "profile_id": "magic-reference",
            "profile_hash": "a" * 64,
            "scan_bindings": [
                {
                    "block_id": "gate_operation", "parameter": "duration_us",
                    "role": "axis", "value": 4.0,
                    "start": 3.0, "stop": 5.0, "points": 31,
                },
                {
                    "block_id": "gate_operation", "parameter": "not_registered",
                    "role": "setpoint", "value": 0.5,
                },
            ],
        })

    assert tab.sequence_document() == before_sequence
    assert tab.read_axes() == before_axes


@pytest.mark.parametrize("profile_id,profile_hash,match", [
    ("raman-reference", "b" * 64, "but Scan uses"),
    ("magic-reference", "stale", "profile hash is stale"),
])
def test_stale_optimizer_context_cannot_mutate_scan(
    tab: ScanTab, profile_id: str, profile_hash: str, match: str,
):
    before_sequence = tab.sequence_document()
    before_axes = tab.read_axes()

    with pytest.raises(ValueError, match=match):
        tab.apply_optimization_bindings({
            "optimizer_id": "rabi_pi_pulse",
            "profile_id": profile_id,
            "profile_hash": profile_hash,
            "scan_bindings": [{
                "block_id": "gate_operation", "parameter": "duration_us",
                "role": "axis", "value": 4.0,
                "start": 3.0, "stop": 5.0, "points": 31,
            }],
        })

    assert tab.sequence_document() == before_sequence
    assert tab.read_axes() == before_axes


def test_stale_program_plan_cannot_be_submitted_even_if_called_directly(
    tab: ScanTab, monkeypatch: pytest.MonkeyPatch,
):
    compile_current(tab)
    tab.axes_table.item(0, 4).setText("7")
    warnings: list[str] = []
    submissions = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _parent, _title, message: warnings.append(str(message)),
    )
    tab.submit_requested.connect(submissions.append)

    # A disabled button is the normal UI path.  Force-enable it to prove the
    # request boundary itself also rejects stale state.
    tab.run_button.setEnabled(True)
    tab.request_run()

    assert not submissions
    assert warnings and "stale" in warnings[-1]
