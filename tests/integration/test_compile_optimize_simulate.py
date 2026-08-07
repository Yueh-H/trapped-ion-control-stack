from __future__ import annotations

import json

import pytest

from tisl.compiler.profiles import magic_reference
from tisl.optimization import SCHEMA_VERSION, compile_optimize_simulate


def test_qasm_profile_optimization_and_simulation_form_one_json_safe_slice():
    qasm = """
    OPENQASM 3.0;
    qubit[3] q;
    bit[1] c;
    rx(pi/3) q[0];
    rx(-pi/3) q[0];
    measure q[0] -> c[0];
    """
    result = compile_optimize_simulate(qasm, magic_reference(3), seed=20260806)
    payload = result.to_dict()

    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["profile_id"] == "magic-reference"
    assert len(payload["profile_hash"]) == 64
    assert payload["after"]["operations"] < payload["before"]["operations"]
    assert payload["fidelity"] == pytest.approx(1.0, abs=1e-12)
    assert len(payload["after_probabilities"]) == 8, "declared but idle qubits stay in the state"
    assert payload["readout_qubits"] == [0]
    assert payload["simulation_model"] == "ideal_statevector"
    assert any("hardware fidelity" in item for item in payload["does_not_prove"])
    json.loads(json.dumps(payload, allow_nan=False))
