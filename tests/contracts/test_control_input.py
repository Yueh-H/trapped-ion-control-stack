from __future__ import annotations

import copy

import pytest

from tisl.contracts.control_input import (
    MAX_QASM_BYTES,
    QASM_RUN_SCHEMA,
    SCAN_RUN_SCHEMA,
    ControlInputError,
    QasmRunRequest,
    ScanRunRequest,
)


def qasm_payload(**changes):
    payload = {
        "schema": QASM_RUN_SCHEMA,
        "qasm": "qubit[1] q; measure q[0];",
        "profile_id": "magic-reference",
        "adapter": "artiq_program",
        "shots": 20,
        "qubits": [0],
        "seed": 7,
        "analysis": "linear",
        "label": "one-shot",
        "extras": {"readout_source": "host_model"},
    }
    payload.update(changes)
    return payload


def scan_payload(**changes):
    payload = {
        "schema": SCAN_RUN_SCHEMA,
        "profile_id": "reference",
        "adapter": "artiq_sim",
        "program": {"kind": "none"},
        "axes": [
            {
                "block": "raman",
                "param": "time",
                "linear": {"start": 0.0, "stop": 12.0, "points": 5},
            }
        ],
        "shots": 20,
        "qubits": [0],
        "seed": 7,
        "analysis": "rabi",
        "label": "scan",
        "extras": {},
    }
    payload.update(changes)
    return payload


def test_qasm_is_a_true_zero_axis_one_shot_with_reserved_provenance() -> None:
    request = QasmRunRequest.from_dict(qasm_payload())
    config = request.to_run_config()
    assert config.axes == ()
    assert config.total_points == 1
    assert config.extras["qasm"] == request.qasm
    assert config.extras["profile"] == request.profile_id
    assert config.extras["control_request_schema"] == QASM_RUN_SCHEMA
    assert config.extras["control_program_kind"] == "qasm"
    assert request.to_dict() == qasm_payload()


def test_qasm_defaults_to_snapshot_analysis_and_stable_label() -> None:
    payload = qasm_payload()
    payload.pop("analysis")
    payload.pop("label")
    request = QasmRunRequest.from_dict(payload)
    assert request.analysis == "snapshot"
    assert request.label == "qasm-run"
    config = request.to_run_config()
    assert config.analysis == "snapshot"
    assert config.label == "qasm-run"


def test_contracts_reject_unknown_fields_and_invalid_run_fields() -> None:
    with pytest.raises(ControlInputError, match="unknown fields"):
        QasmRunRequest.from_dict(qasm_payload(unexpected="value"))
    with pytest.raises(ControlInputError, match="shots must be positive"):
        QasmRunRequest.from_dict(qasm_payload(shots=0))
    nested_unknown = scan_payload()
    nested_unknown["axes"][0]["linear"]["unit"] = "us"
    with pytest.raises(ControlInputError, match="unknown fields"):
        ScanRunRequest.from_dict(nested_unknown)


def test_qasm_is_bounded_by_utf8_bytes() -> None:
    base = "qubit[1] q; measure q[0];"
    accepted_qasm = " " * (MAX_QASM_BYTES - len(base)) + base
    accepted = qasm_payload(qasm=accepted_qasm)
    assert len(QasmRunRequest.from_dict(accepted).qasm) == MAX_QASM_BYTES
    with pytest.raises(ControlInputError, match="byte limit"):
        QasmRunRequest.from_dict(qasm_payload(qasm=accepted_qasm + " "))


def test_qasm_defaults_to_all_declared_qubits_and_rejects_missing_readout() -> None:
    bell = "qubit[2] q; h q[0]; cx q[0], q[1]; measure q[0]; measure q[1];"
    omitted = qasm_payload(qasm=bell)
    omitted.pop("qubits")
    assert QasmRunRequest.from_dict(omitted).qubits == (0, 1)

    with pytest.raises(ControlInputError, match="reserve every QASM-measured qubit"):
        QasmRunRequest.from_dict(qasm_payload(qasm=bell, qubits=[0]))
    with pytest.raises(ControlInputError, match="at least one measurement"):
        QasmRunRequest.from_dict(qasm_payload(qasm="qubit[1] q; x q[0];"))


def test_qasm_scan_uses_the_same_readout_reservation_contract() -> None:
    bell = "qubit[2] q; h q[0]; cx q[0], q[1]; measure q[0]; measure q[1];"
    omitted = scan_payload(program={"kind": "qasm", "source": bell})
    omitted.pop("qubits")
    assert ScanRunRequest.from_dict(omitted).qubits == (0, 1)
    with pytest.raises(ControlInputError, match="reserve every QASM-measured qubit"):
        ScanRunRequest.from_dict(scan_payload(program={"kind": "qasm", "source": bell}, qubits=[0]))


def test_qasm_sequence_cannot_omit_or_disable_the_gate_operation() -> None:
    qasm = "qubit[1] q; x q[0]; measure q[0];"
    for blocks in (
        [{"block_id": "detection", "instance_id": "detection"}],
        [
            {
                "block_id": "gate_operation",
                "instance_id": "gate",
                "enabled": False,
            }
        ],
        [
            {"block_id": "gate_operation", "instance_id": "gate_a"},
            {"block_id": "gate_operation", "instance_id": "gate_b"},
        ],
    ):
        with pytest.raises(ControlInputError, match="exactly one enabled gate_operation"):
            QasmRunRequest.from_dict(
                qasm_payload(
                    qasm=qasm,
                    extras={"sequence": {"blocks": blocks, "qubits": [0]}},
                )
            )


def test_qasm_sequence_readout_qubits_must_match_qasm_measurements() -> None:
    qasm = "qubit[2] q; x q[0]; measure q[0];"
    with pytest.raises(ControlInputError, match="exactly equal.*measured qubits"):
        QasmRunRequest.from_dict(
            qasm_payload(
                qasm=qasm,
                qubits=[0, 1],
                extras={
                    "sequence": {
                        "blocks": [
                            {
                                "block_id": "gate_operation",
                                "instance_id": "gate",
                            },
                            {"block_id": "detection", "instance_id": "detection"},
                        ],
                        "qubits": [1],
                    }
                },
            )
        )


def test_explicit_values_use_scan_axis_contract_and_round_trip() -> None:
    payload = scan_payload(
        axes=[
            {
                "block": "logical:drive",
                "param": "amplitude",
                "explicit": {"values": [0, 0.25, 0.9]},
            }
        ]
    )
    request = ScanRunRequest.from_dict(payload)
    assert request.axes[0].values() == [0.0, 0.25, 0.9]
    assert request.axes[0].explicit_values == (0.0, 0.25, 0.9)
    assert request.to_run_config().axes == request.axes
    assert request.to_dict() == payload


def test_non_finite_values_and_duplicate_axes_fail_closed() -> None:
    with pytest.raises(ControlInputError, match="NaN|finite"):
        ScanRunRequest.from_dict(
            scan_payload(
                axes=[
                    {
                        "block": "raman",
                        "param": "time",
                        "explicit": {"values": [0.0, float("nan")]},
                    }
                ]
            )
        )
    duplicate = scan_payload()["axes"] * 2
    with pytest.raises(ControlInputError, match="duplicate"):
        ScanRunRequest.from_dict(scan_payload(axes=duplicate))


@pytest.mark.parametrize(
    "nested",
    [
        {"gateway": {"endpoint": "http://127.0.0.1"}},
        {"gateway": {"url": "http://127.0.0.1"}},
        {"metadata": [{"api" + "Token": None}]},
        {"metadata": {"sec" + "ret": None, "pass" + "word": None}},
        {"auth": {"credential": "synthetic"}},
        {"runner": {"argv": ["python"], "cwd": "/tmp"}},
        {"runner": {"executable": "python"}},
        {"artifact_path": "result.bin"},
        {"host": "localhost"},
        {"credentials": {"user": "demo"}},
        {"api_" + "key": None},
        {"command": "python worker.py"},
    ],
)
def test_forbidden_client_connection_and_execution_keys_are_recursive(nested) -> None:
    with pytest.raises(ControlInputError, match="forbidden key"):
        ScanRunRequest.from_dict(scan_payload(extras=nested))


@pytest.mark.parametrize(
    "value",
    [
        "https://lab.invalid/run",
        "/opt/lab/worker.py",
        "127.0.0.1",
        "[::1]:443",
    ],
)
def test_forbidden_connection_and_path_values_cannot_hide_in_safe_keys(value: str) -> None:
    with pytest.raises(ControlInputError, match="server-owned"):
        ScanRunRequest.from_dict(scan_payload(extras={"metadata": {"target": value}}))


@pytest.mark.parametrize(
    ("kind", "source"),
    [("backend_ref", "approved.program-1"), ("installed_script", "artiq_sim")],
)
def test_program_references_are_opaque_ids(kind: str, source: str) -> None:
    request = ScanRunRequest.from_dict(scan_payload(program={"kind": kind, "source": source}))
    config = request.to_run_config()
    assert config.extras[kind] == source
    assert config.extras["control_program_kind"] == kind
    with pytest.raises(ControlInputError, match="opaque id"):
        ScanRunRequest.from_dict(scan_payload(program={"kind": kind, "source": "../../bin/python"}))


def test_program_kind_source_contract_is_exact() -> None:
    qasm = ScanRunRequest.from_dict(
        scan_payload(
            program={
                "kind": "qasm",
                "source": "qubit[1] q; measure q[0];",
            }
        )
    )
    assert qasm.to_run_config().extras["qasm"] == qasm.program_source
    assert qasm.to_run_config().extras["control_program_kind"] == "qasm"
    with pytest.raises(ControlInputError, match="must not contain source"):
        ScanRunRequest.from_dict(scan_payload(program={"kind": "none", "source": "x"}))
    with pytest.raises(ControlInputError, match="one of"):
        ScanRunRequest.from_dict(scan_payload(program={"kind": "url", "source": "x"}))


def test_hash_is_deterministic_and_input_is_detached() -> None:
    first_payload = qasm_payload(extras={"plugin_parameters": {"b": 2, "a": {"values": [1, 2]}}})
    second_payload = qasm_payload(extras={"plugin_parameters": {"a": {"values": [1, 2]}, "b": 2}})
    first = QasmRunRequest.from_dict(first_payload)
    second = QasmRunRequest.from_dict(second_payload)
    assert first.sha256() == second.sha256()
    original_hash = first.sha256()
    first_payload["extras"]["plugin_parameters"]["a"]["values"].append(3)
    assert first.sha256() == original_hash
    detached = first.to_dict()
    detached["extras"]["plugin_parameters"]["a"]["values"].append(4)
    assert first.sha256() == original_hash

    # Semantic conversions use the validated canonical snapshot captured at
    # construction, even if compatibility callers mutate the exposed mapping.
    first.extras["plugin_parameters"]["a"]["values"].append(5)
    assert first.sha256() == original_hash
    assert first.to_run_config().extras["plugin_parameters"]["a"]["values"] == [1, 2]


def test_extras_cannot_override_generated_bindings() -> None:
    payload = copy.deepcopy(qasm_payload())
    payload["extras"]["profile"] = "other"
    with pytest.raises(ControlInputError, match="reserved"):
        QasmRunRequest.from_dict(payload)


def test_extras_are_allowlisted_and_program_marker_is_reserved() -> None:
    with pytest.raises(ControlInputError, match="unsupported fields"):
        ScanRunRequest.from_dict(scan_payload(extras={"arbitrary": 1}))
    payload = qasm_payload()
    payload["extras"]["control_program_kind"] = "none"
    with pytest.raises(ControlInputError, match="reserved"):
        QasmRunRequest.from_dict(payload)


def test_extra_value_shapes_are_typed_and_sequence_has_no_second_qasm() -> None:
    with pytest.raises(ControlInputError, match="finite number"):
        ScanRunRequest.from_dict(scan_payload(extras={"point_delay_s": "slow"}))
    with pytest.raises(ControlInputError, match="finite number"):
        ScanRunRequest.from_dict(scan_payload(extras={"overrides": {"op:0.duration": "1"}}))
    with pytest.raises(ControlInputError, match="only program truth"):
        ScanRunRequest.from_dict(
            scan_payload(
                extras={
                    "sequence": {
                        "blocks": [{"block_id": "gate_operation", "instance_id": "gate"}],
                        "qubits": [0],
                        "qasm": "qubit[1] q; measure q[0];",
                    }
                }
            )
        )


def test_installed_script_identity_and_program_kind_fail_at_input_boundary() -> None:
    with pytest.raises(ControlInputError, match="exactly match adapter"):
        ScanRunRequest.from_dict(
            scan_payload(
                adapter="trusted_script_demo",
                program={"kind": "installed_script", "source": "another-script"},
            )
        )
    with pytest.raises(ControlInputError, match="program.kind must be one of"):
        ScanRunRequest.from_dict(scan_payload(program={"kind": []}))
