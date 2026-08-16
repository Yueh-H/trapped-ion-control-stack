"""The multi-circuit gallery is derived from executable compiler scenarios."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from tisl.contracts.circuit import parse_qasm
from tisl.gui.circuit_gallery import CircuitGallery
from tisl.gui.defaults import CATALOG_PRESETS, CIRCUIT_PRESETS, EXTRA_CIRCUIT_PRESETS
from tisl.simulation.statevector import simulate


def _ideal_readout_support(qasm: str) -> set[str]:
    program = parse_qasm(qasm).lower()
    support: set[str] = set()
    for outcome, probability in enumerate(simulate(program).probabilities()):
        if probability <= 1e-10:
            continue
        support.add("".join(
            "1" if outcome & (1 << qubit) else "0"
            for qubit in program.measured_qubits
        ))
    return support


def test_catalog_extras_and_combined_presets_have_exact_unique_inventories() -> None:
    assert len(CATALOG_PRESETS) == 28
    assert len(EXTRA_CIRCUIT_PRESETS) == 5
    assert len(CIRCUIT_PRESETS) == 33

    catalog_ids = {preset.preset_id for preset in CATALOG_PRESETS}
    extra_ids = {preset.preset_id for preset in EXTRA_CIRCUIT_PRESETS}
    combined_ids = {preset.preset_id for preset in CIRCUIT_PRESETS}
    assert len(catalog_ids) == len(CATALOG_PRESETS)
    assert len(extra_ids) == len(EXTRA_CIRCUIT_PRESETS)
    assert len(combined_ids) == len(CIRCUIT_PRESETS)
    assert catalog_ids.isdisjoint(extra_ids)
    assert combined_ids == catalog_ids | extra_ids


def test_every_combined_preset_has_exact_compiler_simulated_support() -> None:
    assert {preset.category for preset in CIRCUIT_PRESETS} >= {
        "Baseline", "Single-qubit", "Two-qubit", "Entanglement", "Benchmark sample",
    }
    for preset in CIRCUIT_PRESETS:
        assert preset.expected_states
        assert _ideal_readout_support(preset.qasm) == set(preset.expected_states)


def test_gallery_shows_multiple_svg_cards_filters_and_loads_one_scenario() -> None:
    application = QApplication.instance() or QApplication([])  # noqa: F841
    gallery = CircuitGallery()
    requested: list[str] = []
    gallery.preset_activated.connect(requested.append)
    try:
        assert gallery.visible_preset_ids() == tuple(
            preset.preset_id for preset in CATALOG_PRESETS
        )
        assert tuple(gallery.cards) == tuple(
            preset.preset_id for preset in CATALOG_PRESETS
        )
        assert len(gallery.cards) == len(CATALOG_PRESETS) == 28
        assert set(gallery.cards).isdisjoint(
            preset.preset_id for preset in EXTRA_CIRCUIT_PRESETS
        )
        assert tuple(
            gallery.category_filter.itemData(index)
            for index in range(1, gallery.category_filter.count())
        ) == tuple(dict.fromkeys(preset.category for preset in CATALOG_PRESETS))
        for card in gallery.cards.values():
            assert card.preview.renderer().isValid()
            assert card.preview_svg.startswith(b'<?xml version="1.0"')

        gallery.search.setText("cnot_swap_2q")
        assert gallery.visible_preset_ids() == ("cnot_swap_2q",)
        gallery.cards["cnot_swap_2q"].open_button.click()
        assert requested == ["cnot_swap_2q"]

        gallery.search.clear()
        category_index = gallery.category_filter.findData("Single-qubit")
        gallery.category_filter.setCurrentIndex(category_index)
        assert gallery.visible_preset_ids() == tuple(
            preset.preset_id
            for preset in CATALOG_PRESETS
            if preset.category == "Single-qubit"
        )
    finally:
        gallery.close()
