"""Safe SVG quantum-circuit rendering for the native PyQt client.

The compiler owns circuit semantics.  This module only renders its typed JSON
description and deliberately emits static SVG: no scripts, external resources,
HTML, or user-controlled XML fragments are allowed into the document.
"""

from __future__ import annotations

import html
import math
from dataclasses import dataclass
from typing import Any

from PyQt6.QtCore import QByteArray, Qt
from PyQt6.QtSvgWidgets import QSvgWidget
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

MAX_QUBITS = 64
MAX_OPERATIONS = 1_000
MIN_ZOOM = 0.35
MAX_ZOOM = 3.0

_SINGLE_QUBIT_GATES = frozenset({
    "h", "idle", "measure", "rx", "ry", "rz", "s", "sdg", "sx", "sxdg",
    "t", "tdg", "x", "y", "z",
})
_TWO_QUBIT_GATES = frozenset({
    "ch", "cnot", "cp", "cry", "cx", "cy", "cz", "iswap", "swap", "xxphase",
})
_THREE_QUBIT_GATES = frozenset({"ccx"})


class CircuitDiagramError(ValueError):
    """A compiler circuit description is invalid or unsafe to render."""


@dataclass(frozen=True, slots=True)
class CircuitDiagram:
    svg: bytes
    width: int
    height: int
    operation_count: int


def _xml_text(value: object, *, field: str, maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise CircuitDiagramError(f"{field} must be a non-empty string of at most {maximum} characters")
    for character in value:
        codepoint = ord(character)
        if not (
            codepoint in {0x09, 0x0A, 0x0D}
            or 0x20 <= codepoint <= 0xD7FF
            or 0xE000 <= codepoint <= 0xFFFD
            or 0x10000 <= codepoint <= 0x10FFFF
        ):
            raise CircuitDiagramError(f"{field} contains a character forbidden by XML 1.0")
    return html.escape(value, quote=True)


def _finite_number(value: object, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CircuitDiagramError(f"{field} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise CircuitDiagramError(f"{field} must be a finite number")
    return number


def _angle_label(angle: float) -> str:
    if abs(angle) < 1e-12:
        return "0"
    ratio = angle / math.pi
    for denominator in (1, 2, 4, 8, 16):
        numerator = round(ratio * denominator)
        if abs(ratio - numerator / denominator) > 1e-9:
            continue
        sign = "−" if numerator < 0 else ""
        magnitude = abs(numerator)
        if denominator == 1:
            return f"{sign}{'' if magnitude == 1 else magnitude}π"
        return f"{sign}{'' if magnitude == 1 else magnitude}π/{denominator}"
    return f"{angle:.5g}"


def _gate_palette(gate_class: str) -> tuple[str, str]:
    if gate_class == "abstract":
        return "#dbeafe", "#2563eb"
    if gate_class == "measurement":
        return "#ffedd5", "#c2410c"
    return "#ccfbf1", "#0f766e"


def _validated_operations(circuit: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
    n_qubits = circuit.get("n_qubits")
    if isinstance(n_qubits, bool) or not isinstance(n_qubits, int):
        raise CircuitDiagramError("n_qubits must be an integer")
    if not 1 <= n_qubits <= MAX_QUBITS:
        raise CircuitDiagramError(f"n_qubits must be in [1, {MAX_QUBITS}]")
    raw_operations = circuit.get("operations")
    if not isinstance(raw_operations, list):
        raise CircuitDiagramError("operations must be a JSON array")
    if len(raw_operations) > MAX_OPERATIONS:
        raise CircuitDiagramError(
            f"circuit has {len(raw_operations)} operations; SVG limit is {MAX_OPERATIONS}"
        )

    operations: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_operations):
        if not isinstance(raw, dict):
            raise CircuitDiagramError(f"operation {index} must be a JSON object")
        kind = raw.get("kind")
        gate_class = raw.get("gate_class", "primitive")
        qubits = raw.get("qubits")
        if not isinstance(kind, str):
            raise CircuitDiagramError(f"operation {index} has an invalid kind")
        _xml_text(kind, field=f"operation {index} kind", maximum=64)
        if gate_class not in {"abstract", "primitive", "measurement"}:
            raise CircuitDiagramError(f"operation {index} has an invalid gate_class")
        if not isinstance(qubits, list) or not qubits:
            raise CircuitDiagramError(f"operation {index} must target at least one qubit")
        if len(qubits) > n_qubits:
            raise CircuitDiagramError(f"operation {index} targets too many qubits")
        checked_qubits: list[int] = []
        for qubit in qubits:
            if isinstance(qubit, bool) or not isinstance(qubit, int) or not 0 <= qubit < n_qubits:
                raise CircuitDiagramError(f"operation {index} targets invalid qubit {qubit!r}")
            if qubit in checked_qubits:
                raise CircuitDiagramError(f"operation {index} targets qubit {qubit} twice")
            checked_qubits.append(qubit)
        normalized_kind = kind.lower()
        if normalized_kind in _SINGLE_QUBIT_GATES and len(checked_qubits) != 1:
            raise CircuitDiagramError(
                f"operation {index} gate {kind!r} requires exactly one qubit"
            )
        if normalized_kind in _TWO_QUBIT_GATES and len(checked_qubits) != 2:
            raise CircuitDiagramError(
                f"operation {index} gate {kind!r} requires exactly two qubits"
            )
        if normalized_kind in _THREE_QUBIT_GATES and len(checked_qubits) != 3:
            raise CircuitDiagramError(
                f"operation {index} gate {kind!r} requires exactly three qubits"
            )
        operations.append({
            "kind": normalized_kind,
            "gate_class": gate_class,
            "qubits": checked_qubits,
            "angle": _finite_number(raw.get("angle", 0.0), field=f"operation {index} angle"),
        })
    return n_qubits, operations


def render_circuit_svg(
    circuit: dict[str, Any],
    *,
    title: str,
    empty_message: str = "No operations in this representation.",
) -> CircuitDiagram:
    """Render one compiler-owned circuit representation as static light-theme SVG."""
    if not isinstance(circuit, dict):
        raise CircuitDiagramError("circuit must be a JSON object")
    n_qubits, operations = _validated_operations(circuit)
    left, right, top = 88, 48, 104
    x_step, wire_step = 88, 72
    width = max(620, left + right + max(1, len(operations)) * x_step)
    height = top + max(1, n_qubits - 1) * wire_step + 94
    wire_end = width - right
    safe_title = _xml_text(title, field="title", maximum=128)
    safe_empty = _xml_text(empty_message, field="empty_message", maximum=512)

    svg: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img">',
        f"<title>{safe_title}</title>",
        f"<desc>{len(operations)} operations on {n_qubits} qubits</desc>",
        '<rect width="100%" height="100%" rx="12" fill="#ffffff"/>',
        '<style>text{font-family:-apple-system,BlinkMacSystemFont,&quot;Segoe UI&quot;,sans-serif;}'
        '.wire{stroke:#94a3b8;stroke-width:2}.gate{stroke-width:2}.main{fill:#0f172a}'
        '.muted{fill:#64748b}.index{fill:#94a3b8;font-size:10px}</style>',
        f'<text x="24" y="30" class="main" font-size="17" font-weight="650">{safe_title}</text>',
        f'<text x="24" y="52" class="muted" font-size="12">{n_qubits} qubits · '
        f'{len(operations)} operations · static compiler representation</text>',
    ]

    for qubit in range(n_qubits):
        y = top + qubit * wire_step
        svg.extend([
            f'<text x="24" y="{y + 5}" class="main" font-size="13" '
            f'font-family="ui-monospace,monospace">q{qubit}</text>',
            f'<line x1="{left}" y1="{y}" x2="{wire_end}" y2="{y}" class="wire"/>',
        ])

    if not operations:
        svg.append(
            f'<text x="{left + 24}" y="{top + 5}" class="muted" font-size="14">{safe_empty}</text>'
        )

    for index, operation in enumerate(operations):
        x = left + 44 + index * x_step
        kind = operation["kind"]
        qubits = operation["qubits"]
        angle = operation["angle"]
        fill, stroke = _gate_palette(operation["gate_class"])
        svg.append(
            f'<text x="{x}" y="{top - 32}" text-anchor="middle" class="index">{index}</text>'
        )

        if kind in {"cx", "cnot"} and len(qubits) == 2:
            control_y, target_y = (top + qubit * wire_step for qubit in qubits)
            svg.extend([
                f'<line x1="{x}" y1="{min(control_y, target_y)}" x2="{x}" '
                f'y2="{max(control_y, target_y)}" stroke="{stroke}" stroke-width="2.5"/>',
                f'<circle cx="{x}" cy="{control_y}" r="6" fill="{stroke}"/>',
                f'<circle cx="{x}" cy="{target_y}" r="15" fill="#fff" stroke="{stroke}" '
                'stroke-width="2.5"/>',
                f'<line x1="{x - 9}" y1="{target_y}" x2="{x + 9}" y2="{target_y}" '
                f'stroke="{stroke}" stroke-width="2"/>',
                f'<line x1="{x}" y1="{target_y - 9}" x2="{x}" y2="{target_y + 9}" '
                f'stroke="{stroke}" stroke-width="2"/>',
            ])
            continue

        if kind == "swap" and len(qubits) == 2:
            first_y, second_y = (top + qubit * wire_step for qubit in qubits)
            svg.append(
                f'<line x1="{x}" y1="{min(first_y, second_y)}" x2="{x}" '
                f'y2="{max(first_y, second_y)}" stroke="{stroke}" stroke-width="2.5"/>'
            )
            for y in (first_y, second_y):
                svg.extend([
                    f'<line x1="{x - 8}" y1="{y - 8}" x2="{x + 8}" y2="{y + 8}" '
                    f'stroke="{stroke}" stroke-width="2.5"/>',
                    f'<line x1="{x + 8}" y1="{y - 8}" x2="{x - 8}" y2="{y + 8}" '
                    f'stroke="{stroke}" stroke-width="2.5"/>',
                ])
            continue

        if len(qubits) > 1:
            ys = [top + qubit * wire_step for qubit in qubits]
            svg.append(
                f'<line x1="{x}" y1="{min(ys)}" x2="{x}" y2="{max(ys)}" '
                f'stroke="{stroke}" stroke-width="2.5"/>'
            )

        for target_index, qubit in enumerate(qubits):
            y = top + qubit * wire_step
            if kind == "measure":
                svg.extend([
                    f'<rect x="{x - 25}" y="{y - 19}" width="50" height="38" rx="7" '
                    f'fill="{fill}" stroke="{stroke}" class="gate"/>',
                    f'<path d="M {x - 14} {y + 9} A 14 14 0 0 1 {x + 14} {y + 9}" '
                    f'fill="none" stroke="{stroke}" stroke-width="2"/>',
                    f'<line x1="{x}" y1="{y + 8}" x2="{x + 9}" y2="{y - 7}" '
                    f'stroke="{stroke}" stroke-width="2"/>',
                ])
                continue
            label = "XX" if kind == "xxphase" else kind.upper()
            label = _xml_text(label[:10], field=f"operation {index} label", maximum=10)
            svg.extend([
                f'<rect x="{x - 27}" y="{y - 20}" width="54" height="40" rx="7" '
                f'fill="{fill}" stroke="{stroke}" class="gate"/>',
                f'<text x="{x}" y="{y + 4}" text-anchor="middle" fill="{stroke}" '
                f'font-size="13" font-weight="700">{label}</text>',
            ])
            if target_index == len(qubits) - 1 and kind in {
                "cp", "cry", "rx", "ry", "rz", "xxphase",
            }:
                svg.append(
                    f'<text x="{x}" y="{y + 34}" text-anchor="middle" class="muted" '
                    f'font-size="10">{html.escape(_angle_label(angle))}</text>'
                )

    legend_y = height - 24
    for legend_index, (label, gate_class) in enumerate((
        ("abstract", "abstract"), ("primitive", "primitive"), ("measurement", "measurement"),
    )):
        fill, stroke = _gate_palette(gate_class)
        legend_x = 24 + legend_index * 118
        svg.extend([
            f'<rect x="{legend_x}" y="{legend_y - 12}" width="14" height="14" rx="3" '
            f'fill="{fill}" stroke="{stroke}"/>',
            f'<text x="{legend_x + 21}" y="{legend_y}" class="muted" font-size="11">{label}</text>',
        ])
    svg.append("</svg>")
    return CircuitDiagram("".join(svg).encode("utf-8"), width, height, len(operations))


class CircuitSvgView(QWidget):
    """Scrollable vector circuit view with bounded operator-controlled zoom."""

    def __init__(self, title: str) -> None:
        super().__init__()
        self.title = title
        self._base_width = 620
        self._base_height = 170
        self._zoom = 1.0
        self._svg = b""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        toolbar = QHBoxLayout()
        self.summary = QLabel("Compile a circuit to render SVG.")
        self.summary.setObjectName("analysisNotice")
        toolbar.addWidget(self.summary, 1)
        zoom_out = QPushButton("−")
        zoom_out.setAccessibleName(f"Zoom out {title}")
        zoom_out.clicked.connect(lambda: self.set_zoom(self._zoom / 1.25))
        reset = QPushButton("100%")
        reset.setAccessibleName(f"Reset zoom {title}")
        reset.clicked.connect(lambda: self.set_zoom(1.0))
        fit = QPushButton("Fit")
        fit.setAccessibleName(f"Fit {title} to width")
        fit.clicked.connect(self.fit_width)
        zoom_in = QPushButton("+")
        zoom_in.setAccessibleName(f"Zoom in {title}")
        zoom_in.clicked.connect(lambda: self.set_zoom(self._zoom * 1.25))
        self.zoom_label = QLabel("100%")
        for widget in (zoom_out, reset, fit, zoom_in, self.zoom_label):
            toolbar.addWidget(widget)
        layout.addLayout(toolbar)

        self.canvas = QSvgWidget()
        self.canvas.setAccessibleName(f"{title} SVG quantum circuit")
        self.scroll = QScrollArea()
        self.scroll.setWidget(self.canvas)
        self.scroll.setWidgetResizable(False)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll.setMinimumHeight(230)
        layout.addWidget(self.scroll, 1)
        self.clear()

    @property
    def svg_bytes(self) -> bytes:
        return self._svg

    @property
    def zoom(self) -> float:
        return self._zoom

    def set_circuit(self, circuit: dict[str, Any]) -> None:
        diagram = render_circuit_svg(circuit, title=self.title)
        self._load(diagram)
        self.summary.setText(
            f"SVG · {circuit['n_qubits']} qubits · {diagram.operation_count} operations"
        )

    def clear(self, message: str = "Compile a circuit to render SVG.") -> None:
        diagram = render_circuit_svg(
            {"n_qubits": 1, "operations": []},
            title=self.title,
            empty_message=message,
        )
        self._load(diagram)
        self.summary.setText(message)

    def _load(self, diagram: CircuitDiagram) -> None:
        self._svg = diagram.svg
        self._base_width = diagram.width
        self._base_height = diagram.height
        self.canvas.load(QByteArray(diagram.svg))
        if not self.canvas.renderer().isValid():
            raise CircuitDiagramError("Qt rejected the generated SVG document")
        self.set_zoom(1.0)

    def set_zoom(self, zoom: float) -> None:
        self._zoom = min(MAX_ZOOM, max(MIN_ZOOM, float(zoom)))
        self.canvas.resize(
            max(1, round(self._base_width * self._zoom)),
            max(1, round(self._base_height * self._zoom)),
        )
        self.zoom_label.setText(f"{round(self._zoom * 100)}%")

    def fit_width(self) -> None:
        available = max(1, self.scroll.viewport().width() - 24)
        self.set_zoom(available / self._base_width)


__all__ = [
    "CircuitDiagram",
    "CircuitDiagramError",
    "CircuitSvgView",
    "MAX_OPERATIONS",
    "MAX_QUBITS",
    "render_circuit_svg",
]
