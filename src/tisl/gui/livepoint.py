"""Extensible LivePoint presentation over one typed, immutable snapshot."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSizePolicy,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..analysis import computational_basis_parity, computational_basis_populations
from .widgets import BarChart, CurveChart, HistogramChart, safe_integer_text

MAX_STATE_COUNT_BARS = 24
MAX_STATE_COUNT_POINTS = 64
MAX_STATE_COUNT_ROWS = 256


@dataclass(slots=True)
class _QubitSeries:
    xs: list[float] = field(default_factory=list)
    probabilities: list[float] = field(default_factory=list)
    mean_counts: list[float | None] = field(default_factory=list)
    photon_histogram: dict[int, int] = field(default_factory=dict)
    photon_points: int = 0


@dataclass(frozen=True, slots=True)
class QubitSeriesSnapshot:
    """Immutable per-qubit data exposed to presentation providers."""

    qubit: int
    xs: tuple[float, ...]
    probabilities: tuple[float, ...]
    mean_counts: tuple[float | None, ...]
    photon_histogram: tuple[tuple[int, int], ...]
    photon_points: int


@dataclass(frozen=True, slots=True)
class CurveSeriesSnapshot:
    """One immutable named curve."""

    name: str
    points: tuple[tuple[float, float], ...]


@dataclass(frozen=True, slots=True)
class OutcomeCountsSnapshot:
    """One point's exact computational-basis outcome counts."""

    point_index: int
    x: float
    coordinates: tuple[tuple[str, float], ...]
    readout_qubits: tuple[int, ...]
    shots: int
    counts: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class LivePointSnapshot:
    """Normalized data shared by every registered LivePoint view."""

    per_qubit: tuple[QubitSeriesSnapshot, ...]
    coordinates: tuple[tuple[tuple[str, float], ...], ...]
    state_counts: tuple[OutcomeCountsSnapshot, ...]
    joint_populations: tuple[CurveSeriesSnapshot, ...]
    parities: tuple[CurveSeriesSnapshot, ...]
    photon_count_threshold: int | None


class _LivePointState:
    """The only reducer allowed to interpret transport-level point payloads."""

    def __init__(self) -> None:
        self._per_qubit: dict[int, _QubitSeries] = {}
        self._coordinates: list[tuple[tuple[str, float], ...]] = []
        self._state_counts: list[OutcomeCountsSnapshot] = []
        self._joint_populations: dict[str, list[tuple[float, float]]] = {}
        self._parities: dict[str, list[tuple[float, float]]] = {}
        self._photon_count_thresholds: set[int | None] = set()

    def add_point(self, payload: dict[str, Any]) -> LivePointSnapshot:
        x = float(payload["x"])
        raw_coordinates = payload.get("coordinates", {})
        if not isinstance(raw_coordinates, dict):
            raise ValueError("LivePoint coordinates must be an object")
        coordinates = tuple(
            sorted(
                (str(address), float(value))
                for address, value in raw_coordinates.items()
            )
        )
        self._coordinates.append(coordinates)
        raw_threshold = payload.get("photon_count_threshold")
        has_photon_histogram = False
        for item in payload.get("per_qubit") or []:
            qubit = int(item["qubit"])
            probability = float(item["probability"])
            series = self._per_qubit.setdefault(qubit, _QubitSeries())
            series.xs.append(x)
            series.probabilities.append(probability)
            photon_histogram = item.get("photon_histogram")
            point_mean_count: float | None = None
            if isinstance(photon_histogram, dict):
                has_photon_histogram = True
                point_samples = 0
                point_weighted_counts = 0
                for raw_bin, raw_frequency in photon_histogram.items():
                    photon_bin = int(raw_bin)
                    frequency = int(raw_frequency)
                    point_samples += frequency
                    point_weighted_counts += photon_bin * frequency
                    series.photon_histogram[photon_bin] = (
                        series.photon_histogram.get(photon_bin, 0) + frequency
                    )
                series.photon_points += 1
                if point_samples:
                    point_mean_count = point_weighted_counts / point_samples
            series.mean_counts.append(point_mean_count)
        if has_photon_histogram:
            threshold = (
                raw_threshold
                if (not isinstance(raw_threshold, bool)
                    and isinstance(raw_threshold, int) and raw_threshold >= 0)
                else None
            )
            self._photon_count_thresholds.add(threshold)

        readout = self._validated_readout(payload)
        if readout is not None:
            qubits, counts, shots = readout
            raw_index = payload.get("index", len(self._state_counts))
            point_index = (
                raw_index
                if isinstance(raw_index, int) and not isinstance(raw_index, bool)
                and raw_index >= 0
                else len(self._state_counts)
            )
            labels = tuple(
                (self._state_label(outcome, len(qubits)), count)
                for outcome, count in enumerate(counts)
            )
            self._state_counts.append(OutcomeCountsSnapshot(
                point_index=point_index,
                x=x,
                coordinates=coordinates,
                readout_qubits=qubits,
                shots=shots,
                counts=labels,
            ))
            if len(self._state_counts) > MAX_STATE_COUNT_POINTS:
                del self._state_counts[:-MAX_STATE_COUNT_POINTS]
        if readout is not None and len(readout[0]) >= 2:
            qubits, counts, shots = readout
            qubit_label = ",".join(str(qubit) for qubit in qubits)
            populations = computational_basis_populations(counts, shots=shots)
            for outcome, population in enumerate(populations):
                # counts bit k belongs to readout_qubits[k] (LSB first).  The
                # displayed state follows that declared qubit order so |10⟩ means
                # the first declared readout qubit is bright and the second is dark.
                state = self._state_label(outcome, len(qubits))
                self._joint_populations.setdefault(
                    f"q[{qubit_label}] |{state}⟩", []
                ).append((x, population))
            parity = computational_basis_parity(counts, shots=shots)
            self._parities.setdefault(f"q[{qubit_label}]", []).append((x, parity))
        return self.snapshot()

    @staticmethod
    def _validated_readout(
        payload: dict[str, Any],
    ) -> tuple[tuple[int, ...], tuple[int, ...], int] | None:
        raw_qubits = payload.get("readout_qubits")
        raw_counts = payload.get("counts")
        raw_shots = payload.get("shots")
        if not isinstance(raw_qubits, list) or not raw_qubits:
            return None
        if any(type(qubit) is not int or qubit < 0 for qubit in raw_qubits):
            return None
        if not isinstance(raw_counts, list):
            return None
        if isinstance(raw_shots, bool) or not isinstance(raw_shots, int) or raw_shots <= 0:
            return None
        qubits = tuple(raw_qubits)
        if len(set(qubits)) != len(qubits) or len(raw_counts) != 1 << len(qubits):
            return None
        if any(isinstance(count, bool) or not isinstance(count, int) or count < 0
               for count in raw_counts):
            return None
        counts = tuple(raw_counts)
        if sum(counts) != raw_shots:
            return None
        return qubits, counts, raw_shots

    @staticmethod
    def _state_label(outcome: int, qubit_count: int) -> str:
        """Display digits in declared readout-qubit order (wire order is LSB first)."""

        return "".join(
            "1" if outcome & (1 << position) else "0"
            for position in range(qubit_count)
        )

    def reset(self) -> LivePointSnapshot:
        self._per_qubit.clear()
        self._coordinates.clear()
        self._state_counts.clear()
        self._joint_populations.clear()
        self._parities.clear()
        self._photon_count_thresholds.clear()
        return self.snapshot()

    def snapshot(self) -> LivePointSnapshot:
        return LivePointSnapshot(
            per_qubit=tuple(
                QubitSeriesSnapshot(
                    qubit=qubit,
                    xs=tuple(series.xs),
                    probabilities=tuple(series.probabilities),
                    mean_counts=tuple(series.mean_counts),
                    photon_histogram=tuple(sorted(series.photon_histogram.items())),
                    photon_points=series.photon_points,
                )
                for qubit, series in sorted(self._per_qubit.items())
            ),
            coordinates=tuple(self._coordinates),
            state_counts=tuple(self._state_counts),
            joint_populations=self._curve_snapshots(self._joint_populations),
            parities=self._curve_snapshots(self._parities),
            photon_count_threshold=(
                next(iter(self._photon_count_thresholds))
                if (
                    len(self._photon_count_thresholds) == 1
                    and None not in self._photon_count_thresholds
                )
                else None
            ),
        )

    @staticmethod
    def _curve_snapshots(
        source: dict[str, list[tuple[float, float]]],
    ) -> tuple[CurveSeriesSnapshot, ...]:
        return tuple(
            CurveSeriesSnapshot(name=name, points=tuple(points))
            for name, points in sorted(source.items())
        )

    def statistics(self) -> dict[int, dict[str, float | int | None]]:
        result: dict[int, dict[str, float | int | None]] = {}
        for qubit, series in sorted(self._per_qubit.items()):
            photon_samples = sum(series.photon_histogram.values())
            weighted_counts = sum(
                photon_bin * frequency
                for photon_bin, frequency in series.photon_histogram.items()
            )
            result[qubit] = {
                "points": len(series.probabilities),
                "photon_points": series.photon_points,
                "photon_samples": photon_samples,
                "mean_count": weighted_counts / photon_samples if photon_samples else None,
                "mean_probability": sum(series.probabilities) / len(series.probabilities),
            }
        return result


class LivePointView(QWidget):
    """Base contract for a registry-provided presentation view."""

    def update_snapshot(self, snapshot: LivePointSnapshot) -> None:
        raise NotImplementedError

    def reset_view(self) -> None:
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class LivePointViewSpec:
    view_id: str
    title: str
    factory: Callable[[], LivePointView]


class LivePointViewRegistry:
    """Ordered, instance-scoped registry used as the OCP extension seam."""

    def __init__(self, specs: Iterable[LivePointViewSpec] = ()) -> None:
        self._specs: list[LivePointViewSpec] = []
        self._ids: set[str] = set()
        for spec in specs:
            self.register(spec)

    def register(self, spec: LivePointViewSpec) -> None:
        if not spec.view_id or spec.view_id in self._ids:
            raise ValueError(f"duplicate or empty LivePoint view id {spec.view_id!r}")
        if not spec.title:
            raise ValueError(f"LivePoint view {spec.view_id!r} needs a title")
        self._ids.add(spec.view_id)
        self._specs.append(spec)

    def specs(self) -> tuple[LivePointViewSpec, ...]:
        return tuple(self._specs)


def _chart_series(
    series: tuple[CurveSeriesSnapshot, ...],
) -> dict[str, list[dict[str, float]]]:
    return {
        item.name: [{"x": x, "y": y} for x, y in item.points]
        for item in series
    }


def _description(text: str) -> QLabel:
    """Return a compact caption that never consumes the chart's spare height."""
    label = QLabel(text)
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
    return label


def _add_responsive_chart(
    layout: QVBoxLayout,
    chart: BarChart | CurveChart | HistogramChart,
) -> None:
    """Give plot space to the chart while keeping a useful compact minimum."""
    chart.setMinimumHeight(160)
    chart.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    layout.addWidget(chart, 1)


class _ProbabilityView(LivePointView):
    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        explanation = _description(
            "Per-qubit bright probability versus the declared scan axis. "
            "For N-D runs the chart is a first-axis projection; the immutable "
            "snapshot retains every complete coordinate tuple."
        )
        layout.addWidget(explanation)
        self.chart = CurveChart(
            empty_text="Waiting for per-qubit probabilities",
            fixed_y_range=(0.0, 1.0),
            connect_points=False,
            show_points=True,
        )
        self.chart.setObjectName("per_qubit_probability")
        self.chart.setAccessibleName("Per-qubit probability")
        _add_responsive_chart(layout, self.chart)

    def update_snapshot(self, snapshot: LivePointSnapshot) -> None:
        self.chart.set_series({
            f"q{series.qubit}": [
                {"x": x, "y": probability}
                for x, probability in zip(
                    series.xs, series.probabilities, strict=True,
                )
            ]
            for series in snapshot.per_qubit
        })

    def reset_view(self) -> None:
        self.chart.set_series(None)


class _MeanCountView(LivePointView):
    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        explanation = _description(
            "Per-point mean synthetic photon count versus the declared scan axis."
        )
        layout.addWidget(explanation)
        self.chart = CurveChart(
            empty_text="Waiting for per-qubit photon-count means",
            connect_points=False,
            show_points=True,
        )
        self.chart.setObjectName("per_qubit_mean_count")
        self.chart.setAccessibleName("Per-qubit mean photon count")
        _add_responsive_chart(layout, self.chart)

    def update_snapshot(self, snapshot: LivePointSnapshot) -> None:
        self.chart.set_series({
            f"q{series.qubit}": [
                {"x": x, "y": mean_count}
                for x, mean_count in zip(series.xs, series.mean_counts, strict=True)
                if mean_count is not None
            ]
            for series in snapshot.per_qubit
        })

    def reset_view(self) -> None:
        self.chart.set_series(None)


class _PhotonHistogramView(LivePointView):
    def __init__(self) -> None:
        super().__init__()
        self._run_threshold: int | None = None
        layout = QVBoxLayout(self)
        explanation = _description(
            "Cumulative synthetic photon-count histogram across received LivePoints. "
            "The dashed line is the typed discriminator threshold; bins at or above it "
            "are classified bright."
        )
        layout.addWidget(explanation)
        controls = QHBoxLayout()
        self.follow_run_threshold = QCheckBox("Follow run threshold")
        self.follow_run_threshold.setChecked(True)
        self.follow_run_threshold.setAccessibleName("Follow typed run threshold")
        self.threshold_input = QLineEdit("6")
        self.threshold_input.setEnabled(False)
        self.threshold_input.setMaximumWidth(120)
        self.threshold_input.setAccessibleName("Photon-count display threshold")
        self.threshold_input.setToolTip(
            "Manual mode changes this histogram visualization only; it does not "
            "reclassify backend data or change the fit."
        )
        self.threshold_status = QLabel("Run threshold unavailable")
        controls.addWidget(self.follow_run_threshold)
        controls.addWidget(QLabel("Threshold"))
        controls.addWidget(self.threshold_input)
        controls.addWidget(self.threshold_status)
        controls.addStretch()
        layout.addLayout(controls)
        self.chart = HistogramChart()
        self.chart.setObjectName("per_qubit_histogram")
        _add_responsive_chart(layout, self.chart)
        self.follow_run_threshold.toggled.connect(self._threshold_mode_changed)
        self.threshold_input.textChanged.connect(self._manual_threshold_changed)

    def _threshold_mode_changed(self, follow_run: bool) -> None:
        self.threshold_input.setEnabled(not follow_run)
        if follow_run:
            self._apply_run_threshold()
        else:
            self._manual_threshold_changed(self.threshold_input.text())

    def _manual_threshold_changed(self, text: str) -> None:
        if self.follow_run_threshold.isChecked():
            return
        stripped = text.strip()
        if not stripped.isdecimal():
            self.threshold_status.setText("Enter a non-negative integer")
            self.chart.set_threshold(None)
            return
        try:
            threshold = int(stripped)
        except ValueError:
            self.threshold_status.setText("Threshold exceeds decimal input limit")
            self.chart.set_threshold(None)
            return
        self.threshold_status.setText("Visualization only")
        self.chart.set_threshold(threshold)

    def _apply_run_threshold(self) -> None:
        threshold = self._run_threshold
        if threshold is None:
            self.threshold_status.setText("Run threshold unavailable")
            self.chart.set_threshold(None)
            return
        blocked = self.threshold_input.blockSignals(True)
        display = safe_integer_text(threshold)
        self.threshold_input.setText(display)
        self.threshold_input.blockSignals(blocked)
        self.threshold_status.setText(
            "Typed run threshold" if display.isdecimal()
            else "Typed run threshold · large integer"
        )
        self.chart.set_threshold(threshold)

    def update_snapshot(self, snapshot: LivePointSnapshot) -> None:
        self._run_threshold = snapshot.photon_count_threshold
        if self.follow_run_threshold.isChecked():
            self._apply_run_threshold()
        self.chart.set_histograms({
            f"q{series.qubit}": {
                photon_bin: float(frequency)
                for photon_bin, frequency in series.photon_histogram
                if frequency
            }
            for series in snapshot.per_qubit
        })

    def reset_view(self) -> None:
        self._run_threshold = None
        if self.follow_run_threshold.isChecked():
            self._apply_run_threshold()
        self.chart.set_histograms(None)


class _StateCountsView(LivePointView):
    """Exact bitstring counts for one selected point, without state reconstruction."""

    def __init__(self) -> None:
        super().__init__()
        self._points: tuple[OutcomeCountsSnapshot, ...] = ()
        layout = QVBoxLayout(self)
        layout.addWidget(_description(
            "Computational-basis state counts for one circuit/scan point. "
            "Counts are classical readout outcomes, not a complete quantum state."
        ))
        controls = QHBoxLayout()
        controls.addWidget(QLabel("Result point"))
        self.point_selector = QComboBox()
        self.point_selector.setAccessibleName("State-count result point")
        self.point_selector.currentIndexChanged.connect(self._point_changed)
        controls.addWidget(self.point_selector, 1)
        self.summary = QLabel("Waiting for typed outcome counts")
        self.summary.setWordWrap(True)
        controls.addWidget(self.summary, 2)
        layout.addLayout(controls)

        self.chart = BarChart(empty_text="Waiting for computational-basis counts")
        self.chart.setObjectName("state_counts")
        self.chart.setAccessibleName("Computational-basis state counts")
        _add_responsive_chart(layout, self.chart)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["State", "Count", "Probability"])
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setAccessibleName("Computational-basis state-count table")
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setMaximumHeight(180)
        layout.addWidget(self.table)

    @staticmethod
    def _point_label(point: OutcomeCountsSnapshot) -> str:
        if not point.coordinates:
            return f"Point {point.point_index} · one-shot"
        coordinates = ", ".join(
            f"{address}={value:.6g}" for address, value in point.coordinates
        )
        return f"Point {point.point_index} · {coordinates}"

    def update_snapshot(self, snapshot: LivePointSnapshot) -> None:
        self._points = snapshot.state_counts
        blocked = self.point_selector.blockSignals(True)
        self.point_selector.clear()
        for point in self._points:
            self.point_selector.addItem(self._point_label(point), point.point_index)
        if self._points:
            self.point_selector.setCurrentIndex(len(self._points) - 1)
        self.point_selector.blockSignals(blocked)
        self._render_selected()

    def _point_changed(self, _index: int) -> None:
        self._render_selected()

    def _render_selected(self) -> None:
        index = self.point_selector.currentIndex()
        if not 0 <= index < len(self._points):
            self.summary.setText("Waiting for typed outcome counts")
            self.chart.set_bars(None)
            self.table.setRowCount(0)
            return
        point = self._points[index]
        qubits = ",".join(str(qubit) for qubit in point.readout_qubits)
        self.summary.setText(
            f"{point.shots} shots · readout q[{qubits}] · "
            "state digits follow this declared qubit order (LSB first)"
        )
        ranked = sorted(
            enumerate(point.counts),
            key=lambda item: (-item[1][1], item[0]),
        )
        bar_indices = sorted(
            (index for index, _item in ranked[:MAX_STATE_COUNT_BARS]),
            key=lambda index: point.counts[index][0],
        )
        table_indices = sorted(
            (index for index, _item in ranked[:MAX_STATE_COUNT_ROWS]),
            key=lambda index: point.counts[index][0],
        )
        self.chart.set_bars([
            (f"|{point.counts[index][0]}⟩", float(point.counts[index][1]))
            for index in bar_indices
        ])
        self.table.setRowCount(len(table_indices))
        for row, outcome_index in enumerate(table_indices):
            state, count = point.counts[outcome_index]
            probability = count / point.shots
            for column, value in enumerate(
                (f"|{state}⟩", safe_integer_text(count), f"{probability:.6f}")
            ):
                item = QTableWidgetItem(value)
                horizontal = (
                    Qt.AlignmentFlag.AlignRight
                    if column
                    else Qt.AlignmentFlag.AlignLeft
                )
                item.setTextAlignment(horizontal | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(row, column, item)
        if len(point.counts) > MAX_STATE_COUNT_BARS:
            self.summary.setText(
                f"{self.summary.text()} · chart shows top {MAX_STATE_COUNT_BARS} of "
                f"{len(point.counts)} states"
            )
        if len(point.counts) > MAX_STATE_COUNT_ROWS:
            self.summary.setText(
                f"{self.summary.text()} · table shows top {MAX_STATE_COUNT_ROWS}"
            )

    def reset_view(self) -> None:
        self._points = ()
        self.point_selector.clear()
        self._render_selected()


class _JointPopulationView(LivePointView):
    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        explanation = _description(
            "Joint computational-basis populations from typed outcome counts. "
            "State digits follow the displayed readout-qubit order."
        )
        layout.addWidget(explanation)
        self.chart = CurveChart(
            empty_text="Requires joint counts for at least two readout qubits",
            fixed_y_range=(0.0, 1.0),
            connect_points=False,
            show_points=True,
        )
        self.chart.setObjectName("joint_population")
        self.chart.setAccessibleName("Joint computational-basis populations")
        _add_responsive_chart(layout, self.chart)

    def update_snapshot(self, snapshot: LivePointSnapshot) -> None:
        self.chart.set_series(_chart_series(snapshot.joint_populations))

    def reset_view(self) -> None:
        self.chart.set_series(None)


class _ParityView(LivePointView):
    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        explanation = _description(
            "Computational-basis parity Σ(-1)^popcount P(state). Lines connect "
            "successive phase samples for navigation; the terminal fit is reported "
            "separately. A constant parity does not demonstrate Bell coherence or "
            "physical gate fidelity."
        )
        layout.addWidget(explanation)
        self.chart = CurveChart(
            empty_text="Requires joint counts for at least two readout qubits",
            fixed_y_range=(-1.0, 1.0),
            connect_points=True,
            show_points=True,
        )
        self.chart.setObjectName("joint_parity")
        self.chart.setAccessibleName("Joint computational-basis parity")
        _add_responsive_chart(layout, self.chart)

    def update_snapshot(self, snapshot: LivePointSnapshot) -> None:
        self.chart.set_series(_chart_series(snapshot.parities))

    def reset_view(self) -> None:
        self.chart.set_series(None)


def default_livepoint_registry() -> LivePointViewRegistry:
    """Return the default ordered views; callers may register more providers."""
    return LivePointViewRegistry((
        LivePointViewSpec("state_counts", "State counts", _StateCountsView),
        LivePointViewSpec("probability", "Probability per qubit", _ProbabilityView),
        LivePointViewSpec("mean_count", "Mean count per qubit", _MeanCountView),
        LivePointViewSpec("photon_histogram", "Photon histogram", _PhotonHistogramView),
        LivePointViewSpec("joint_population", "Joint population", _JointPopulationView),
        LivePointViewSpec("parity", "Parity", _ParityView),
    ))


class LivePointPanel(QWidget):
    """Render one normalized LivePoint state through registered view providers."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        registry: LivePointViewRegistry | None = None,
    ) -> None:
        super().__init__(parent)
        self._state = _LivePointState()
        self._views: dict[str, LivePointView] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.notice = QLabel(
            "Synthetic readout model only. These values are not measured by a "
            "physical PMT, camera, or ion."
        )
        self.notice.setWordWrap(True)
        self.notice.setObjectName("analysisNotice")
        self.notice.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum
        )
        layout.addWidget(self.notice)

        self.tabs = QTabWidget()
        self.tabs.setAccessibleName("LivePoint analysis views")
        self.tabs.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        for spec in (registry or default_livepoint_registry()).specs():
            view = spec.factory()
            if not isinstance(view, LivePointView):
                raise TypeError(
                    f"LivePoint view {spec.view_id!r} factory must return LivePointView"
                )
            self._views[spec.view_id] = view
            self.tabs.addTab(view, spec.title)
        layout.addWidget(self.tabs, 1)

    def view(self, view_id: str) -> LivePointView:
        try:
            return self._views[view_id]
        except KeyError:
            raise KeyError(
                f"unknown LivePoint view {view_id!r}; known: {sorted(self._views)}"
            ) from None

    def add_point(self, payload: dict[str, Any]) -> None:
        snapshot = self._state.add_point(payload)
        for view in self._views.values():
            view.update_snapshot(snapshot)

    def reset(self) -> None:
        self._state.reset()
        for view in self._views.values():
            view.reset_view()

    def statistics(self) -> dict[int, dict[str, float | int | None]]:
        return self._state.statistics()

    def snapshot(self) -> LivePointSnapshot:
        """Return the immutable point state, including every N-D coordinate map."""

        return self._state.snapshot()

    # Compatibility accessors for existing controllers and tests.  New views
    # use view(view_id), so extending the registry never modifies this class.
    @property
    def mean_count_chart(self) -> CurveChart:
        view = self.view("mean_count")
        assert isinstance(view, _MeanCountView)
        return view.chart

    @property
    def state_counts_chart(self) -> BarChart:
        view = self.view("state_counts")
        assert isinstance(view, _StateCountsView)
        return view.chart

    @property
    def state_counts_table(self) -> QTableWidget:
        view = self.view("state_counts")
        assert isinstance(view, _StateCountsView)
        return view.table

    @property
    def histogram_chart(self) -> HistogramChart:
        view = self.view("photon_histogram")
        assert isinstance(view, _PhotonHistogramView)
        return view.chart

    @property
    def probability_chart(self) -> CurveChart:
        view = self.view("probability")
        assert isinstance(view, _ProbabilityView)
        return view.chart

    @property
    def joint_population_chart(self) -> CurveChart:
        view = self.view("joint_population")
        assert isinstance(view, _JointPopulationView)
        return view.chart

    @property
    def parity_chart(self) -> CurveChart:
        view = self.view("parity")
        assert isinstance(view, _ParityView)
        return view.chart


__all__ = [
    "CurveSeriesSnapshot",
    "LivePointPanel",
    "LivePointSnapshot",
    "LivePointView",
    "LivePointViewRegistry",
    "LivePointViewSpec",
    "OutcomeCountsSnapshot",
    "QubitSeriesSnapshot",
    "default_livepoint_registry",
]
