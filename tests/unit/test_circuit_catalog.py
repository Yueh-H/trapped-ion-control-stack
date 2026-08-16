from __future__ import annotations

import copy
import json
from importlib.resources import files

import pytest

from tisl.circuit_catalog import (
    EXPECTED_CATALOG_SIZE,
    CircuitCatalogError,
    _load_catalog_document,
    get_entry,
    load_catalog,
)


EXPECTED_IDS = {
    "identity_zero",
    "single_plus",
    "single_rx_half",
    "single_t_state",
    "single_x",
    "single_y",
    "bell_phi_plus",
    "bell_psi_plus",
    "cnot_chain_3q",
    "cnot_swap_2q",
    "uniform_2q",
    "bernstein_vazirani_2q",
    "deutsch_1q",
    "deutsch_jozsa_2q",
    "grover_2q",
    "qft_2q",
    "qft_3q",
    "toffoli_3q",
    "ghz_3q",
    "ghz_4q",
    "ghz_5q",
    "ghz_6q",
    "ghz_8q",
    "w_3q",
    "x_all_8q",
    "x_alternating_8q",
    "native_xx_pair",
    "native_rabi_single",
}

EXPECTED_SOURCE_PATHS = {
    "scripts/circuits/1q/dark.qasm",
    "scripts/circuits/1q/h.qasm",
    "scripts/circuits/1q/rabi_half.qasm",
    "scripts/circuits/1q/t_state.qasm",
    "scripts/circuits/1q/x.qasm",
    "scripts/circuits/1q/y.qasm",
    "scripts/circuits/2q/bell.qasm",
    "scripts/circuits/2q/bell_minus.qasm",
    "scripts/circuits/2q/cnot_chain.qasm",
    "scripts/circuits/2q/swap.qasm",
    "scripts/circuits/2q/uniform2.qasm",
    "scripts/circuits/algo/bernstein_vazirani_2.qasm",
    "scripts/circuits/algo/deutsch.qasm",
    "scripts/circuits/algo/deutsch_jozsa_2.qasm",
    "scripts/circuits/algo/grover2.qasm",
    "scripts/circuits/algo/qft2.qasm",
    "scripts/circuits/algo/qft3.qasm",
    "scripts/circuits/algo/toffoli.qasm",
    "scripts/circuits/entangle/ghz3.qasm",
    "scripts/circuits/entangle/ghz4.qasm",
    "scripts/circuits/entangle/ghz5.qasm",
    "scripts/circuits/entangle/ghz6.qasm",
    "scripts/circuits/entangle/ghz8.qasm",
    "scripts/circuits/entangle/w3.qasm",
    "scripts/circuits/nq/x_all8.qasm",
    "scripts/circuits/nq/x_alt8.qasm",
    "scripts/circuits/primitive/ms_only.qasm",
    "scripts/circuits/primitive/rabi_single.qasm",
}


def _manifest() -> tuple[dict[str, object], object]:
    root = files("tisl.circuit_catalog")
    document = json.loads(root.joinpath("catalog.json").read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document, root


def test_catalog_has_exact_reference_inventory_and_unique_metadata() -> None:
    entries = load_catalog()

    assert len(entries) == EXPECTED_CATALOG_SIZE == 28
    assert {entry.preset_id for entry in entries} == EXPECTED_IDS
    assert {entry.reference_path for entry in entries} == EXPECTED_SOURCE_PATHS
    assert len({entry.label for entry in entries}) == 28
    assert len({entry.resource for entry in entries}) == 28
    assert max(entry.n_qubits for entry in entries) == 8

    for entry in entries:
        source_suffix = entry.resource.removeprefix("qasm/")
        assert entry.reference_path == f"scripts/circuits/{source_suffix}"
        assert entry.qasm.endswith("\n")
        assert all(len(state) == len(entry.measured_qubits) for state in entry.expected_states)


def test_catalog_preserves_abstract_source_gates_and_adjusts_xx_angle() -> None:
    expected_abstract_gate = {
        "single_t_state": "t q[0];",
        "cnot_swap_2q": "swap q[0], q[1];",
        "grover_2q": "cz q[0], q[1];",
        "qft_2q": "cp(pi/2) q[1], q[0];",
        "qft_3q": "cp(pi/4) q[2], q[0];",
        "toffoli_3q": "ccx q[0], q[1], q[2];",
        "w_3q": "cry(1.5707963267948966) q[1], q[2];",
    }

    for preset_id, statement in expected_abstract_gate.items():
        assert statement in get_entry(preset_id).qasm

    ms_qasm = get_entry("native_xx_pair").qasm
    assert "xxphase(pi/4) q[0], q[1];" in ms_qasm
    assert "xxphase(pi/2)" not in ms_qasm
    assert "xxphase(1.5707963267948966)" not in ms_qasm


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda document: document["entries"].pop(), "exactly 28"),
        (
            lambda document: document["entries"][1].update(
                {"preset_id": document["entries"][0]["preset_id"]}
            ),
            "preset_id values must be unique",
        ),
        (
            lambda document: document["entries"][0].update(
                {"resource": "qasm/../dark.qasm"}
            ),
            "canonical .qasm path",
        ),
        (
            lambda document: document["entries"][0].update({"unexpected": True}),
            "fields differ from the schema",
        ),
    ],
)
def test_catalog_loader_rejects_manifest_drift(mutate: object, match: str) -> None:
    document, root = _manifest()
    invalid = copy.deepcopy(document)
    assert callable(mutate)
    mutate(invalid)

    with pytest.raises(CircuitCatalogError, match=match):
        _load_catalog_document(invalid, root)


def test_unknown_catalog_id_is_refused() -> None:
    with pytest.raises(CircuitCatalogError, match="unknown circuit catalog id"):
        get_entry("not_a_catalog_circuit")
