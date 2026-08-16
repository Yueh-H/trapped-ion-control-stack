"""Focused offscreen regressions for the Scan workspace panes and LivePoint views."""

from __future__ import annotations

import os
from dataclasses import FrozenInstanceError

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication, QScrollArea, QSizePolicy

from tisl.gui.livepoint import (
    LivePointPanel,
    LivePointSnapshot,
    LivePointView,
    LivePointViewSpec,
    default_livepoint_registry,
)
from tisl.gui.scan_tab import ScanTab
from tisl.gui.widgets import HistogramChart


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
        assert isinstance(first.setup_pane, QScrollArea)
        assert first.setup_pane.widgetResizable()
        assert first.setup_pane.isAncestorOf(first.template)
        assert first.setup_pane.isAncestorOf(first.profile)
        input_layout = first.input_parameters_page.layout()
        assert input_layout.indexOf(first.run_status_group) < input_layout.indexOf(
            first.workspace_splitter
        )
        assert first.run_status_group.objectName() == "runStatusGroup"
        assert (
            first.run_status_group.sizePolicy().verticalPolicy()
            == QSizePolicy.Policy.Maximum
        )
        assert splitter.widget(1) is first.configure_scroll
        assert splitter.widget(2) is first.livepoint_group
        assert [
            first.livepoint.tabs.tabText(index)
            for index in range(first.livepoint.tabs.count())
        ] == [
            "State counts",
            "Probability per qubit",
            "Mean count per qubit",
            "Photon histogram",
            "Joint population",
            "Parity",
        ]
        assert first.livepoint.tabs.currentWidget() is first.livepoint.view(
            "state_counts"
        )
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


def test_livepoint_per_qubit_views_use_only_typed_telemetry(
    application: QApplication,
) -> None:
    panel = LivePointPanel()
    panel.show()
    try:
        assert panel.mean_count_chart.objectName() == "per_qubit_mean_count"
        assert panel.histogram_chart.objectName() == "per_qubit_histogram"
        assert panel.probability_chart.objectName() == "per_qubit_probability"
        assert panel.joint_population_chart.objectName() == "joint_population"
        assert panel.parity_chart.objectName() == "joint_parity"
        for chart in (
            panel.mean_count_chart,
            panel.probability_chart,
            panel.joint_population_chart,
        ):
            assert chart._show_points
            assert not chart._connect_points
        assert panel.parity_chart._show_points
        assert panel.parity_chart._connect_points
        assert panel.histogram_chart._render_mode == "bars"

        panel.add_point(
            {
                "x": 1.0,
                "y": 0.99,
                "coordinates": {"drive.amplitude": 0.2, "drive.phase": -1.0},
                "photon_count_threshold": 6,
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
                "coordinates": {"drive.amplitude": 0.4, "drive.phase": 1.0},
                "photon_count_threshold": 6,
                "per_qubit": [
                    {"qubit": 0, "probability": 0.4, "histogram": {"0": 6, "1": 4},
                     "photon_histogram": {"0": 2, "2": 4, "8": 4}},
                    {"qubit": 2, "probability": 0.1, "histogram": {"0": 9, "1": 1},
                     "photon_histogram": {"2": 9, "10": 1}},
                ],
            }
        )
        _pump(application)

        assert panel.snapshot().coordinates == (
            (("drive.amplitude", 0.2), ("drive.phase", -1.0)),
            (("drive.amplitude", 0.4), ("drive.phase", 1.0)),
        )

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
        assert panel.mean_count_chart._series == {
            "q0": [{"x": 1.0, "y": 6.5}, {"x": 2.0, "y": 4.0}],
            "q2": [{"x": 1.0, "y": 6.6}, {"x": 2.0, "y": 2.8}],
        }
        assert panel.histogram_chart._histograms == {
            "q0": {0: 3.0, 1: 1.0, 2: 4.0, 8: 12.0},
            "q2": {1: 3.0, 2: 9.0, 9: 7.0, 10: 1.0},
        }
        assert panel.histogram_chart._bar_order_text == (
            "Bar order within each photon bin: q0 → q2 (left to right)"
        )
        assert panel.histogram_chart.toolTip() == panel.histogram_chart._bar_order_text
        assert panel.histogram_chart._threshold == 6
        assert panel.histogram_chart._bar_color(5, 0).name() == "#2563eb"
        assert panel.histogram_chart._bar_color(6, 0).name() == "#dc2626"
        histogram_view = panel.view("photon_histogram")
        assert histogram_view.follow_run_threshold.isChecked()
        assert not histogram_view.threshold_input.isEnabled()
        assert histogram_view.threshold_input.text() == "6"
        assert histogram_view.threshold_status.text() == "Typed run threshold"
        histogram_view.follow_run_threshold.setChecked(False)
        histogram_view.threshold_input.setText("8")
        assert panel.histogram_chart._threshold == 8
        assert panel.histogram_chart._bar_color(7, 1).name() == "#2563eb"
        assert panel.histogram_chart._bar_color(8, 1).name() == "#dc2626"
        assert histogram_view.threshold_status.text() == "Visualization only"
        histogram_view.threshold_input.setText("")
        assert panel.histogram_chart._threshold is None
        assert histogram_view.threshold_status.text() == "Enter a non-negative integer"
        histogram_view.follow_run_threshold.setChecked(True)
        assert panel.histogram_chart._threshold == 6
        assert panel.probability_chart._series == {
            "q0": [{"x": 1.0, "y": 0.2}, {"x": 2.0, "y": 0.4}],
            "q2": [{"x": 1.0, "y": 0.7}, {"x": 2.0, "y": 0.1}],
        }

        # A threshold applies only when every histogram-bearing point declares
        # the same value. Missing metadata must hide the line, not reuse stale state.
        panel.add_point({
            "x": 3.0,
            "per_qubit": [
                {"qubit": 0, "probability": 0.5, "photon_histogram": {"2": 10}},
            ],
        })
        assert panel.histogram_chart._threshold is None

        # Binary outcome histogram is not a photon histogram.  If the typed
        # photon field is absent, mean/histogram stay unavailable rather than
        # silently relabeling the 0/1 outcome counts.
        panel.reset()
        assert panel.histogram_chart._threshold is None
        panel.add_point({
            "x": 2.5,
            "per_qubit": [
                {"qubit": 0, "probability": 0.4, "histogram": {"0": 6, "1": 4}},
            ],
        })
        assert panel.statistics()[0]["mean_count"] is None
        assert panel.mean_count_chart._series == {"q0": []}
        assert panel.histogram_chart._histograms == {"q0": {}}

        # Aggregate y alone is deliberately insufficient: the panel must not
        # invent a qubit series from it.
        panel.reset()
        panel.add_point({"x": 3.0, "y": 0.75})
        assert panel.statistics() == {}
        assert panel.mean_count_chart._series == {}
        assert panel.histogram_chart._histograms == {}
        assert panel.probability_chart._series == {}

        # The telemetry contract permits any non-negative Python int; the GUI
        # must not narrow a valid threshold to Qt's signed 32-bit spinbox range.
        panel.reset()
        panel.add_point({
            "x": 4.0,
            "photon_count_threshold": 2_147_483_648,
            "per_qubit": [
                {"qubit": 0, "probability": 0.0, "photon_histogram": {"0": 10}},
            ],
        })
        assert histogram_view.threshold_input.text() == "2147483648"
        assert panel.histogram_chart._threshold == 2_147_483_648

        histogram_view.follow_run_threshold.setChecked(False)
        histogram_view.threshold_input.setText("9" * 4301)
        assert panel.histogram_chart._threshold is None
        assert histogram_view.threshold_status.text() == "Threshold exceeds decimal input limit"

        histogram_view.follow_run_threshold.setChecked(True)
        panel.reset()
        huge_threshold = 10 ** 4300
        panel.add_point({
            "x": 5.0,
            "photon_count_threshold": huge_threshold,
            "per_qubit": [
                {"qubit": 0, "probability": 0.0, "photon_histogram": {"0": 10}},
            ],
        })
        assert histogram_view.threshold_input.text() == (
            f"<{huge_threshold.bit_length()}-bit non-negative integer>"
        )
        assert histogram_view.threshold_status.text() == "Typed run threshold · large integer"
        assert panel.histogram_chart._threshold == huge_threshold
        assert panel.histogram_chart.grab().toImage().isNull() is False
    finally:
        panel.close()
        panel.deleteLater()
        _pump(application)


def test_livepoint_histogram_stays_fully_visible_in_a_compact_pane(
    application: QApplication,
) -> None:
    panel = LivePointPanel()
    panel.resize(560, 650)
    panel.show()
    try:
        histogram_view = panel.view("photon_histogram")
        panel.tabs.setCurrentWidget(histogram_view)
        panel.add_point({
            "x": 1.8,
            "photon_count_threshold": 6,
            "per_qubit": [{
                "qubit": 0,
                "probability": 0.7,
                "photon_histogram": {
                    "0": 120, "1": 350, "5": 2935, "6": 600, "9": 1300,
                },
            }],
        })
        _pump(application)

        view_layout = histogram_view.layout()
        description = view_layout.itemAt(0).widget()
        controls_geometry = view_layout.itemAt(1).geometry()
        chart = histogram_view.chart

        assert (
            description.sizePolicy().verticalPolicy()
            == QSizePolicy.Policy.Maximum
        )
        assert chart.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Expanding
        assert controls_geometry.bottom() < chart.geometry().top()
        assert chart.height() >= 160
        assert chart.geometry().bottom() <= histogram_view.contentsRect().bottom()
        assert chart.visibleRegion().boundingRect().height() == chart.height()
        assert chart._histograms == {
            "q0": {0: 120.0, 1: 350.0, 5: 2935.0, 6: 600.0, 9: 1300.0}
        }
        image = chart.grab().toImage()
        assert not image.isNull()
        plot_left = 48.0
        plot_bottom = chart.height() - 46.0
        plot_height = chart.height() - 76.0
        slot = (chart.width() - 62.0) / 10.0
        blue_bar = chart._bar_geometry(
            plot_left, plot_bottom, plot_height, slot,
            5, 0, 1, 2935.0, 2935.0,
        )
        red_bar = chart._bar_geometry(
            plot_left, plot_bottom, plot_height, slot,
            9, 0, 1, 1300.0, 2935.0,
        )
        blue_pixels = sum(
            image.pixelColor(int(blue_bar.center().x()), y).name() == "#2563eb"
            for y in range(image.height())
        )
        red_pixels = sum(
            image.pixelColor(int(red_bar.center().x()), y).name() == "#dc2626"
            for y in range(image.height())
        )
        assert blue_pixels > plot_height * 0.8
        assert red_pixels > plot_height * 0.3
    finally:
        panel.close()
        panel.deleteLater()
        _pump(application)


def test_joint_population_and_parity_come_only_from_typed_joint_counts(
    application: QApplication,
) -> None:
    panel = LivePointPanel()
    panel.show()
    try:
        panel.add_point({
            "x": 1.0,
            "shots": 10,
            "counts": [4, 2, 1, 3],
            "readout_qubits": [0, 2],
            "per_qubit": [],
        })
        panel.add_point({
            "x": 2.0,
            "shots": 10,
            "counts": [1, 3, 4, 2],
            "readout_qubits": [0, 2],
            "per_qubit": [],
        })
        _pump(application)

        assert panel.joint_population_chart._series == {
            "q[0,2] |00⟩": [{"x": 1.0, "y": 0.4}, {"x": 2.0, "y": 0.1}],
            "q[0,2] |01⟩": [{"x": 1.0, "y": 0.1}, {"x": 2.0, "y": 0.4}],
            "q[0,2] |10⟩": [{"x": 1.0, "y": 0.2}, {"x": 2.0, "y": 0.3}],
            "q[0,2] |11⟩": [{"x": 1.0, "y": 0.3}, {"x": 2.0, "y": 0.2}],
        }
        assert list(panel.parity_chart._series) == ["q[0,2]"]
        assert [point["x"] for point in panel.parity_chart._series["q[0,2]"]] == [1.0, 2.0]
        assert [
            point["y"] for point in panel.parity_chart._series["q[0,2]"]
        ] == pytest.approx([0.4, -0.4])
        chart = panel.joint_population_chart
        chart.resize(396, 280)
        label_widths = [
            max(42.0, chart.fontMetrics().horizontalAdvance(name) + 24.0) + 18.0
            for name in chart._series
        ]
        positions = chart._wrapped_legend_positions(
            label_widths, left=54.0, right=chart.width() - 18.0
        )
        assert len({y for _x, y in positions}) >= 2
        assert all(
            x + width <= chart.width() - 18.0
            for (x, _y), width in zip(positions, label_widths, strict=True)
        )
        assert chart.grab().toImage().isNull() is False

        # Marginals cannot reconstruct correlation; never invent joint data.
        panel.reset()
        panel.add_point({
            "x": 3.0,
            "per_qubit": [
                {"qubit": 0, "probability": 0.5},
                {"qubit": 2, "probability": 0.5},
            ],
        })
        assert panel.joint_population_chart._series == {}
        assert panel.parity_chart._series == {}
    finally:
        panel.close()
        panel.deleteLater()
        _pump(application)


def test_state_counts_preserve_raw_shots_and_support_point_selection(
    application: QApplication,
) -> None:
    panel = LivePointPanel()
    panel.show()
    try:
        panel.add_point({
            "index": 4,
            "x": 0.0,
            "coordinates": {},
            "shots": 10,
            "counts": [3, 7],
            "readout_qubits": [4],
            "per_qubit": [],
        })
        panel.add_point({
            "index": 5,
            "x": 1.25,
            "coordinates": {"rabi.detuning": 1.25},
            "shots": 10,
            "counts": [4, 2, 1, 3],
            "readout_qubits": [0, 2],
            "per_qubit": [],
        })
        _pump(application)

        view = panel.view("state_counts")
        assert view.point_selector.count() == 2
        assert "rabi.detuning=1.25" in view.point_selector.currentText()
        assert panel.state_counts_chart._bars == [
            ("|00⟩", 4.0),
            ("|01⟩", 1.0),
            ("|10⟩", 2.0),
            ("|11⟩", 3.0),
        ]
        assert panel.state_counts_table.rowCount() == 4
        assert [
            panel.state_counts_table.item(row, 1).text() for row in range(4)
        ] == ["4", "1", "2", "3"]
        assert [
            panel.state_counts_table.item(row, 2).text() for row in range(4)
        ] == ["0.400000", "0.100000", "0.200000", "0.300000"]
        assert "LSB first" in view.summary.text()

        view.point_selector.setCurrentIndex(0)
        _pump(application)
        assert panel.state_counts_chart._bars == [("|0⟩", 3.0), ("|1⟩", 7.0)]
        assert "10 shots" in view.summary.text()
        assert "q[4]" in view.summary.text()

        # Invalid transport-level counts never reach a presentation view.
        panel.reset()
        panel.add_point({
            "x": 2.0,
            "shots": 10,
            "counts": [5, 4],
            "readout_qubits": [0],
            "per_qubit": [],
        })
        assert panel.snapshot().state_counts == ()
        assert panel.state_counts_chart._bars == []

        panel.add_point({
            "x": 3.0,
            "shots": 1,
            "counts": [1, 0],
            "readout_qubits": [True],
            "per_qubit": [],
        })
        assert panel.snapshot().state_counts == ()

        for point_index in range(65):
            panel.add_point({
                "index": point_index,
                "x": float(point_index),
                "shots": 1,
                "counts": [1, 0],
                "readout_qubits": [0],
                "per_qubit": [],
            })
        assert len(panel.snapshot().state_counts) == 64
        assert panel.snapshot().state_counts[0].point_index == 1
        assert view.point_selector.count() == 64
    finally:
        panel.close()
        panel.deleteLater()
        _pump(application)


@pytest.mark.parametrize("readout_qubits", [[True], [-1], [0.5], ["0"], ["bad"]])
def test_state_counts_reject_malformed_readout_qubit_ids_without_coercion(
    application: QApplication,
    readout_qubits: list[object],
) -> None:
    panel = LivePointPanel()
    try:
        panel.add_point({
            "x": 0.0,
            "shots": 1,
            "counts": [1, 0],
            "readout_qubits": readout_qubits,
            "per_qubit": [],
        })
        assert panel.snapshot().state_counts == ()
        assert panel.state_counts_chart._bars == []
    finally:
        panel.close()
        panel.deleteLater()
        _pump(application)


def test_livepoint_registry_is_an_open_extension_seam(
    application: QApplication,
) -> None:
    class ProbeView(LivePointView):
        def __init__(self) -> None:
            super().__init__()
            self.snapshots: list[LivePointSnapshot] = []
            self.reset_count = 0

        def update_snapshot(self, snapshot: LivePointSnapshot) -> None:
            self.snapshots.append(snapshot)

        def reset_view(self) -> None:
            self.reset_count += 1

    registry = default_livepoint_registry()
    registry.register(LivePointViewSpec("probe", "Probe", ProbeView))
    with pytest.raises(ValueError, match="duplicate"):
        registry.register(LivePointViewSpec("probe", "Duplicate", ProbeView))

    panel = LivePointPanel(registry=registry)
    panel.show()
    try:
        assert panel.tabs.tabText(panel.tabs.count() - 1) == "Probe"
        probe = panel.view("probe")
        assert isinstance(probe, ProbeView)
        panel.add_point({
            "x": 1.0,
            "per_qubit": [{"qubit": 0, "probability": 0.25}],
        })
        assert len(probe.snapshots) == 1
        assert probe.snapshots[0].per_qubit[0].probabilities == (0.25,)
        with pytest.raises(FrozenInstanceError):
            probe.snapshots[0].per_qubit = ()  # type: ignore[misc]
        panel.reset()
        assert probe.reset_count == 1
    finally:
        panel.close()
        panel.deleteLater()
        _pump(application)


def test_histogram_grouped_bars_stay_inside_bins_and_scale_from_baseline(
    application: QApplication,
) -> None:
    chart = HistogramChart()
    chart.resize(600, 320)
    chart.set_histograms({
        f"q{qubit}": {photon_bin: float(qubit + photon_bin + 1)
                       for photon_bin in range(11)}
        for qubit in range(12)
    })
    chart.show()
    try:
        _pump(application)
        plot_left = 48.0
        plot_width = chart.width() - 62.0
        plot_bottom = chart.height() - 46.0
        plot_height = chart.height() - 76.0
        slot = plot_width / 11
        for photon_bin in range(11):
            bin_left = plot_left + photon_bin * slot
            bin_right = bin_left + slot
            for series_index in range(12):
                frequency = float(series_index + photon_bin + 1)
                bar = chart._bar_geometry(
                    plot_left, plot_bottom, plot_height, slot,
                    photon_bin, series_index, 12, frequency, 22.0,
                )
                assert bin_left < bar.left() < bar.right() < bin_right
                assert bar.bottom() == pytest.approx(plot_bottom)
                assert bar.height() == pytest.approx(
                    frequency / 22.0 * plot_height
                )
        assert chart.grab().toImage().isNull() is False
    finally:
        chart.close()
        chart.deleteLater()
        _pump(application)
