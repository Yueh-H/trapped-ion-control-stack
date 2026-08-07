"""Focused offscreen regressions for the Scan workspace panes and LivePoint views."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication

from tisl.gui.livepoint import LivePointPanel
from tisl.gui.scan_tab import ScanTab


@pytest.fixture(scope="module")
def application() -> QApplication:
    app = QApplication.instance() or QApplication([])
    yield app


def _pump(application: QApplication) -> None:
    for _ in range(3):
        application.processEvents()


def test_scan_splitter_persists_dragged_sizes_and_restores_collapsible_panes(
    application: QApplication,
) -> None:
    key = "scan/workspace_splitter_sizes"
    first = ScanTab()
    saved_keys = (
        key,
        "scan/profile_pane_width",
        "scan/livepoint_pane_width",
    )
    previous = {setting_key: first.settings.value(setting_key) for setting_key in saved_keys}
    second: ScanTab | None = None
    third: ScanTab | None = None
    try:
        first.resize(1500, 850)
        first.show()
        _pump(application)

        splitter = first.workspace_splitter
        assert splitter.count() == 3
        assert splitter.handleWidth() > 0
        assert splitter.isCollapsible(0)
        assert not splitter.isCollapsible(1)
        assert splitter.isCollapsible(2)
        assert splitter.widget(0) is first.setup_pane
        assert first.setup_pane.isAncestorOf(first.template)
        assert first.setup_pane.isAncestorOf(first.profile)
        assert first.input_run_splitter.count() == 2
        assert not first.input_run_splitter.isCollapsible(0)
        assert not first.input_run_splitter.isCollapsible(1)
        assert first.input_parameters_page is first.run_monitor_page

        # setSizes plus the signal handler is the deterministic equivalent of a
        # completed handle drag; QSplitter emits splitterMoved for user drags.
        splitter.setSizes([330, 650, 430])
        first._workspace_splitter_moved(0, 1)
        dragged = splitter.sizes()
        assert all(size > 0 for size in dragged)
        assert [int(value) for value in first.settings.value(key)] == dragged
        first.settings.sync()

        first.close()
        first.deleteLater()
        _pump(application)

        second = ScanTab()
        second.resize(1500, 850)
        second.show()
        _pump(application)
        # Reapply after final geometry, as the real window does when its saved
        # state is restored, and verify the combined three-pane workspace.
        second._restore_splitter_sizes()
        restored = second.workspace_splitter.sizes()
        assert [value / sum(restored) for value in restored] == pytest.approx(
            [value / sum(dragged) for value in dragged], abs=0.01,
        )

        left_width, center_width, right_width = restored
        second.toggle_profile_pane()
        collapsed = second.workspace_splitter.sizes()
        assert collapsed[0] == 0
        assert collapsed[1] == pytest.approx(center_width + left_width, abs=2)
        assert collapsed[2] == pytest.approx(right_width, abs=2)
        second.toggle_profile_pane()
        expanded = second.workspace_splitter.sizes()
        assert expanded[0] == pytest.approx(left_width, abs=2)
        assert expanded[1] == pytest.approx(center_width, abs=2)
        assert expanded[2] == pytest.approx(right_width, abs=2)

        left_width, center_width, right_width = expanded
        second.toggle_livepoint_pane()
        collapsed = second.workspace_splitter.sizes()
        assert collapsed[0] == pytest.approx(left_width, abs=2)
        assert collapsed[1] == pytest.approx(center_width + right_width, abs=2)
        assert collapsed[2] == 0
        second.toggle_livepoint_pane()
        expanded = second.workspace_splitter.sizes()
        assert expanded[0] == pytest.approx(left_width, abs=2)
        assert expanded[1] == pytest.approx(center_width, abs=2)
        assert expanded[2] == pytest.approx(right_width, abs=2)

        # A session may end while a pane is collapsed. The zero-size layout and
        # its last non-zero width must both survive the next ScanTab instance.
        left_width, center_width, right_width = expanded
        second.toggle_profile_pane()
        second.settings.sync()
        second.close()
        second.deleteLater()
        _pump(application)

        third = ScanTab()
        third.resize(1500, 850)
        third.show()
        _pump(application)
        third._restore_splitter_sizes()
        collapsed = third.workspace_splitter.sizes()
        assert collapsed[0] == 0
        third.toggle_profile_pane()
        expanded = third.workspace_splitter.sizes()
        assert expanded[0] == pytest.approx(left_width, abs=2)
        assert expanded[1] == pytest.approx(center_width, abs=2)
        assert expanded[2] == pytest.approx(right_width, abs=2)
    finally:
        settings = (third or second or first).settings
        for setting_key, previous_value in previous.items():
            if previous_value is None:
                settings.remove(setting_key)
            else:
                settings.setValue(setting_key, previous_value)
        settings.sync()
        if second is not None:
            second.close()
            second.deleteLater()
        if third is not None:
            third.close()
            third.deleteLater()
        first.close()
        _pump(application)


def test_livepoint_three_views_use_only_typed_per_qubit_telemetry(
    application: QApplication,
) -> None:
    panel = LivePointPanel()
    panel.show()
    try:
        assert panel.mean_table.objectName() == "per_qubit_mean_count"
        assert panel.histogram_chart.objectName() == "per_qubit_histogram"
        assert panel.probability_chart.objectName() == "per_qubit_probability"

        panel.add_point(
            {
                "x": 1.0,
                "y": 0.99,
                "per_qubit": [
                    {"qubit": 0, "probability": 0.2, "histogram": {"0": 8, "1": 2},
                     "photon_histogram": {"0": 1, "1": 1, "8": 8}},
                    {"qubit": 2, "probability": 0.7, "histogram": {"0": 3, "1": 7},
                     "photon_histogram": {"1": 3, "9": 7}},
                ],
            }
        )
        panel.add_point(
            {
                "x": 2.0,
                "y": 0.01,
                "per_qubit": [
                    {"qubit": 0, "probability": 0.4, "histogram": {"0": 6, "1": 4},
                     "photon_histogram": {"0": 2, "2": 4, "8": 4}},
                    {"qubit": 2, "probability": 0.1, "histogram": {"0": 9, "1": 1},
                     "photon_histogram": {"2": 9, "10": 1}},
                ],
            }
        )
        _pump(application)

        assert panel.statistics() == {
            0: {
                "points": 2,
                "photon_points": 2,
                "photon_samples": 20,
                "mean_count": 5.25,
                "mean_probability": pytest.approx(0.3),
            },
            2: {
                "points": 2,
                "photon_points": 2,
                "photon_samples": 20,
                "mean_count": 4.7,
                "mean_probability": pytest.approx(0.4),
            },
        }
        assert [
            [panel.mean_table.item(row, column).text() for column in range(4)]
            for row in range(panel.mean_table.rowCount())
        ] == [
            ["0", "2", "20", "5.2500"],
            ["2", "2", "20", "4.7000"],
        ]
        assert panel.histogram_chart._histograms == {
            "q0": {0: 3.0, 1: 1.0, 2: 4.0, 8: 12.0},
            "q2": {1: 3.0, 2: 9.0, 9: 7.0, 10: 1.0},
        }
        assert panel.probability_chart._series == {
            "q0": [{"x": 1.0, "y": 0.2}, {"x": 2.0, "y": 0.4}],
            "q2": [{"x": 1.0, "y": 0.7}, {"x": 2.0, "y": 0.1}],
        }

        # Binary outcome histogram is not a photon histogram.  If the typed
        # photon field is absent, mean/histogram stay unavailable rather than
        # silently relabeling the 0/1 outcome counts.
        panel.reset()
        panel.add_point({
            "x": 2.5,
            "per_qubit": [
                {"qubit": 0, "probability": 0.4, "histogram": {"0": 6, "1": 4}},
            ],
        })
        assert panel.statistics()[0]["mean_count"] is None
        assert panel.mean_table.item(0, 2).text() == "Unavailable"
        assert panel.mean_table.item(0, 3).text() == "Unavailable"
        assert panel.histogram_chart._histograms == {"q0": {}}

        # Aggregate y alone is deliberately insufficient: the panel must not
        # invent a qubit series from it.
        panel.reset()
        panel.add_point({"x": 3.0, "y": 0.75})
        assert panel.statistics() == {}
        assert panel.mean_table.rowCount() == 0
        assert panel.histogram_chart._histograms == {}
        assert panel.probability_chart._series == {}
    finally:
        panel.close()
        panel.deleteLater()
        _pump(application)
