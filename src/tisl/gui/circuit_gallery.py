"""Multi-circuit scenario gallery for the native Fullstack workspace."""

from __future__ import annotations

from PyQt6.QtCore import QByteArray, Qt, pyqtSignal
from PyQt6.QtSvgWidgets import QSvgWidget
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..compiler import describe_abstract_circuit
from .circuit_svg import render_circuit_svg
from .defaults import CATALOG_PRESETS, CircuitPreset


class CircuitGalleryCard(QFrame):
    """One compiler-derived, non-interactive circuit preview with a load action."""

    load_requested = pyqtSignal(str)

    def __init__(self, preset: CircuitPreset) -> None:
        super().__init__()
        self.preset = preset
        self.description = describe_abstract_circuit(preset.qasm)
        self.setObjectName("circuitGalleryCard")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setMinimumWidth(430)

        layout = QVBoxLayout(self)
        heading = QHBoxLayout()
        title = QLabel(preset.label)
        title.setObjectName("appTitle")
        title.setWordWrap(True)
        heading.addWidget(title, 1)
        category = QLabel(preset.category)
        category.setObjectName("analysisNotice")
        heading.addWidget(category, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addLayout(heading)

        operation_count = int(self.description["operation_count"])
        n_qubits = int(self.description["n_qubits"])
        identity = QLabel(
            f"{n_qubits} qubit{'s' if n_qubits != 1 else ''} · "
            f"{operation_count} source operation{'s' if operation_count != 1 else ''} · "
            f"{preset.catalog_path}"
        )
        identity.setObjectName("analysisNotice")
        layout.addWidget(identity)

        diagram = render_circuit_svg(self.description, title=preset.label)
        self.preview_svg = diagram.svg
        self.preview = QSvgWidget()
        self.preview.setAccessibleName(f"{preset.label} circuit preview")
        self.preview.load(QByteArray(diagram.svg))
        if not self.preview.renderer().isValid():
            raise ValueError(f"Qt rejected the generated gallery SVG for {preset.preset_id}")
        self.preview.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.preview.setMinimumHeight(190)
        self.preview.setMaximumHeight(230)
        layout.addWidget(self.preview)

        states = ", ".join(f"|{state}⟩" for state in preset.expected_states) or "not declared"
        expected = QLabel(f"Ideal non-zero Z-basis outcomes: {states}")
        expected.setWordWrap(True)
        expected.setAccessibleName(f"{preset.label} expected outcomes")
        layout.addWidget(expected)

        note = QLabel(preset.note)
        note.setWordWrap(True)
        note.setObjectName("analysisNotice")
        layout.addWidget(note)

        self.open_button = QPushButton("Open in Circuit editor")
        self.open_button.setAccessibleName(f"Open {preset.label} in Circuit editor")
        self.open_button.clicked.connect(
            lambda _checked=False: self.load_requested.emit(preset.preset_id)
        )
        layout.addWidget(
            self.open_button,
            alignment=Qt.AlignmentFlag.AlignRight,
        )


class CircuitGallery(QWidget):
    """Filterable two-column gallery that keeps multiple circuits visible together."""

    preset_activated = pyqtSignal(str)

    def __init__(self) -> None:
        super().__init__()
        root = QVBoxLayout(self)
        notice = QLabel(
            "Browse the 28 compiler-supported catalog circuits. Each card is an "
            "abstract circuit preview; open a card to compile and submit that exact QASM. "
            "Expected outcomes describe ideal computational-basis support, not a complete "
            "quantum-state reconstruction."
        )
        notice.setWordWrap(True)
        notice.setObjectName("analysisNotice")
        root.addWidget(notice)

        filters = QHBoxLayout()
        filters.addWidget(QLabel("Category"))
        self.category_filter = QComboBox()
        self.category_filter.setAccessibleName("Circuit gallery category")
        self.category_filter.addItem("All scenarios", None)
        for category in dict.fromkeys(preset.category for preset in CATALOG_PRESETS):
            self.category_filter.addItem(category, category)
        filters.addWidget(self.category_filter)
        filters.addWidget(QLabel("Search"))
        self.search = QLineEdit()
        self.search.setPlaceholderText("name, note, expected state…")
        self.search.setAccessibleName("Search circuit gallery")
        filters.addWidget(self.search, 1)
        self.summary = QLabel()
        filters.addWidget(self.summary)
        root.addLayout(filters)

        self.viewport = QWidget()
        self.grid = QGridLayout(self.viewport)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.grid.setHorizontalSpacing(12)
        self.grid.setVerticalSpacing(12)
        self.cards: dict[str, CircuitGalleryCard] = {}
        for preset in CATALOG_PRESETS:
            card = CircuitGalleryCard(preset)
            card.load_requested.connect(self.preset_activated)
            self.cards[preset.preset_id] = card

        scroll = QScrollArea()
        scroll.setObjectName("circuitGalleryScroll")
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.viewport)
        root.addWidget(scroll, 1)
        self.scroll = scroll

        self.category_filter.currentIndexChanged.connect(self._apply_filter)
        self.search.textChanged.connect(self._apply_filter)
        self._apply_filter()

    def _matches(self, preset: CircuitPreset) -> bool:
        category = self.category_filter.currentData()
        if category is not None and preset.category != category:
            return False
        query = self.search.text().strip().casefold()
        if not query:
            return True
        haystack = " ".join((
            preset.preset_id,
            preset.label,
            preset.category,
            preset.catalog_path,
            preset.note,
            " ".join(preset.expected_states),
        )).casefold()
        return query in haystack

    def _apply_filter(self, _value: object = None) -> None:
        while self.grid.count():
            item = self.grid.takeAt(0)
            if item.widget() is not None:
                item.widget().setVisible(False)
        visible = [
            card for card in self.cards.values()
            if self._matches(card.preset)
        ]
        for index, card in enumerate(visible):
            self.grid.addWidget(card, index // 2, index % 2)
            card.setVisible(True)
        self.summary.setText(f"{len(visible)} of {len(self.cards)} scenarios")

    def visible_preset_ids(self) -> tuple[str, ...]:
        """Return the current filter projection for tests and accessibility tooling."""

        return tuple(
            card.preset.preset_id
            for card in self.cards.values()
            if not card.isHidden()
        )


__all__ = ["CircuitGallery", "CircuitGalleryCard"]
