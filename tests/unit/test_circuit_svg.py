"""Static SVG circuit diagrams are safe, valid, and scalable in PyQt."""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication

from tisl.gui.circuit_svg import (
    MAX_OPERATIONS,
    CircuitDiagramError,
    CircuitSvgView,
    render_circuit_svg,
)


@pytest.fixture(scope="module")
def application():
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def circuit() -> dict:
    return {
        "n_qubits": 2,
        "operations": [
            {"kind": "h", "gate_class": "abstract", "qubits": [0], "angle": 0.0},
            {"kind": "cx", "gate_class": "abstract", "qubits": [0, 1], "angle": 0.0},
            {
                "kind": "xxphase", "gate_class": "primitive",
                "qubits": [0, 1], "angle": 0.7853981633974483,
            },
            {
                "kind": "measure", "gate_class": "measurement",
                "qubits": [1], "angle": 0.0,
            },
        ],
    }


def test_renderer_emits_well_formed_static_svg_for_quantum_gate_shapes(circuit: dict):
    diagram = render_circuit_svg(circuit, title="Abstract Circuit")
    root = ET.fromstring(diagram.svg)

    assert root.tag == "{http://www.w3.org/2000/svg}svg"
    assert diagram.operation_count == 4
    assert diagram.width >= 620 and diagram.height >= 200
    assert b">H<" in diagram.svg
    assert b">XX<" in diagram.svg
    assert "π/4".encode() in diagram.svg
    assert b"<script" not in diagram.svg
    assert b"<foreignObject" not in diagram.svg
    assert b"href=" not in diagram.svg


def test_renderer_escapes_all_user_controlled_xml_text():
    diagram = render_circuit_svg({
        "n_qubits": 1,
        "operations": [{
            "kind": "a&<bad>", "gate_class": "abstract", "qubits": [0], "angle": 0.0,
        }],
    }, title='Circuit <unsafe>&"')

    ET.fromstring(diagram.svg)
    assert b"<bad>" not in diagram.svg
    assert b"&lt;unsafe&gt;" in diagram.svg
    assert b"A&amp;&lt;BAD" in diagram.svg


@pytest.mark.parametrize("payload,match", [
    ({"n_qubits": 0, "operations": []}, "n_qubits"),
    ({"n_qubits": 2, "operations": [
        {"kind": "x", "gate_class": "abstract", "qubits": [2], "angle": 0.0},
    ]}, "invalid qubit"),
    ({"n_qubits": 1, "operations": [
        {"kind": "x", "gate_class": "abstract", "qubits": [0], "angle": float("nan")},
    ]}, "finite"),
    ({"n_qubits": 1, "operations": [
        {"kind": "x\x00bad", "gate_class": "abstract", "qubits": [0], "angle": 0.0},
    ]}, "forbidden by XML"),
    ({"n_qubits": 1, "operations": [
        {"kind": "x", "gate_class": "abstract", "qubits": [0], "angle": 0.0}
        for _ in range(MAX_OPERATIONS + 1)
    ]}, "SVG limit"),
])
def test_renderer_fails_closed_on_invalid_or_unbounded_contracts(payload: dict, match: str):
    with pytest.raises(CircuitDiagramError, match=match):
        render_circuit_svg(payload, title="Invalid")


@pytest.mark.parametrize("kind,qubits,match", [
    ("cx", [0], "exactly two"),
    ("cp", [0], "exactly two"),
    ("cry", [0], "exactly two"),
    ("rx", [0, 1], "exactly one"),
    ("measure", [0, 1], "exactly one"),
    ("xxphase", [0], "exactly two"),
    ("ccx", [0, 1], "exactly three"),
])
def test_renderer_rejects_known_gates_with_wrong_arity(kind: str, qubits: list[int], match: str):
    with pytest.raises(CircuitDiagramError, match=match):
        render_circuit_svg({
            "n_qubits": 3,
            "operations": [{
                "kind": kind, "gate_class": "primitive", "qubits": qubits, "angle": 0.0,
            }],
        }, title="Wrong arity")


def test_renderer_labels_parameterized_controlled_gate_angles():
    diagram = render_circuit_svg({
        "n_qubits": 2,
        "operations": [{
            "kind": "cp", "gate_class": "abstract",
            "qubits": [0, 1], "angle": 1.5707963267948966,
        }],
    }, title="Controlled phase")

    assert "π/2".encode() in diagram.svg


def test_renderer_rejects_xml_forbidden_characters_in_titles():
    with pytest.raises(CircuitDiagramError, match="forbidden by XML"):
        render_circuit_svg(
            {"n_qubits": 1, "operations": []}, title="Broken\x00title",
        )


def test_pyqt_svg_view_loads_and_bounds_vector_zoom(application: QApplication, circuit: dict):
    view = CircuitSvgView("Primitive Circuit")
    try:
        view.set_circuit(circuit)
        assert view.canvas.renderer().isValid()
        assert view.svg_bytes.startswith(b"<?xml")
        view.set_zoom(99.0)
        assert view.zoom == 3.0
        view.set_zoom(0.01)
        assert view.zoom == 0.35
        view.set_zoom(1.25)
        assert view.zoom_label.text() == "125%"
    finally:
        view.close()
