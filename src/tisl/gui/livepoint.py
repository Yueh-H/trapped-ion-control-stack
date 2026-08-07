"""LivePoint presentation derived only from typed per-qubit telemetry."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .widgets import CurveChart, HistogramChart


@dataclass(slots=True)
class _QubitSeries:
    xs: list[float] = field(default_factory=list)
    probabilities: list[float] = field(default_factory=list)
    photon_histogram: dict[int, int] = field(default_factory=dict)
    photon_points: int = 0


class LivePointPanel(QWidget):
    """Three projections of typed per-qubit outcome and photon telemetry."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._series: dict[int, _QubitSeries] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.notice = QLabel(
            "Synthetic photon-count model only. These values are not measured by a "
            "physical PMT, camera, or ion."
        )
        self.notice.setWordWrap(True)
        self.notice.setObjectName("analysisNotice")
        layout.addWidget(self.notice)

        self.tabs = QTabWidget()
        self.tabs.setAccessibleName("LivePoint per-qubit analysis")

        mean_page = QWidget()
        mean_layout = QVBoxLayout(mean_page)
        mean_explanation = QLabel(
            "Mean synthetic photon count per shot, aggregated over received LivePoints."
        )
        mean_explanation.setWordWrap(True)
        mean_layout.addWidget(mean_explanation)
        self.mean_table = QTableWidget(0, 4)
        self.mean_table.setObjectName("per_qubit_mean_count")
        self.mean_table.setAccessibleName("Per-qubit mean count")
        self.mean_table.setHorizontalHeaderLabels(
            ["Qubit", "Points", "Photon samples", "Mean count"]
        )
        self.mean_table.horizontalHeader().setStretchLastSection(True)
        self.mean_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.mean_table.setMinimumHeight(150)
        mean_layout.addWidget(self.mean_table)
        self.tabs.addTab(mean_page, "Mean count")

        histogram_page = QWidget()
        histogram_layout = QVBoxLayout(histogram_page)
        histogram_explanation = QLabel(
            "Cumulative synthetic photon-count histogram across received LivePoints."
        )
        histogram_explanation.setWordWrap(True)
        histogram_layout.addWidget(histogram_explanation)
        self.histogram_chart = HistogramChart()
        self.histogram_chart.setObjectName("per_qubit_histogram")
        histogram_layout.addWidget(self.histogram_chart)
        self.tabs.addTab(histogram_page, "Photon histogram")

        probability_page = QWidget()
        probability_layout = QVBoxLayout(probability_page)
        probability_explanation = QLabel(
            "Per-point bright probability from the declared software discriminator."
        )
        probability_explanation.setWordWrap(True)
        probability_layout.addWidget(probability_explanation)
        self.probability_chart = CurveChart(
            empty_text="Waiting for per-qubit probabilities",
            fixed_y_range=(0.0, 1.0),
        )
        self.probability_chart.setObjectName("per_qubit_probability")
        self.probability_chart.setAccessibleName("Per-qubit probability")
        probability_layout.addWidget(self.probability_chart)
        self.tabs.addTab(probability_page, "Probability")

        layout.addWidget(self.tabs)

    def add_point(self, payload: dict[str, Any]) -> None:
        """Consume typed fields only; never infer photon counts from outcome data."""
        x = float(payload["x"])
        for item in payload.get("per_qubit") or []:
            qubit = int(item["qubit"])
            probability = float(item["probability"])
            series = self._series.setdefault(qubit, _QubitSeries())
            series.xs.append(x)
            series.probabilities.append(probability)
            photon_histogram = item.get("photon_histogram")
            if isinstance(photon_histogram, dict):
                for raw_bin, raw_frequency in photon_histogram.items():
                    photon_bin = int(raw_bin)
                    frequency = int(raw_frequency)
                    series.photon_histogram[photon_bin] = (
                        series.photon_histogram.get(photon_bin, 0) + frequency
                    )
                series.photon_points += 1
        self._refresh()

    def reset(self) -> None:
        self._series.clear()
        self.mean_table.setRowCount(0)
        self.histogram_chart.set_histograms(None)
        self.probability_chart.set_series(None)

    def statistics(self) -> dict[int, dict[str, float | int | None]]:
        """Stable, testable summary backing the three presentation tabs."""
        result: dict[int, dict[str, float | int | None]] = {}
        for qubit, series in sorted(self._series.items()):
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

    def _refresh(self) -> None:
        summary = self.statistics()
        self.mean_table.setRowCount(len(summary))
        for row, (qubit, values) in enumerate(summary.items()):
            mean_count = values["mean_count"]
            row_values = (
                qubit,
                values["points"],
                values["photon_samples"] or "Unavailable",
                f"{float(mean_count):.4f}" if mean_count is not None else "Unavailable",
            )
            for column, value in enumerate(row_values):
                cell = QTableWidgetItem(str(value))
                cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.mean_table.setItem(row, column, cell)

        histograms: dict[str, dict[int, float]] = {}
        probabilities: dict[str, list[dict[str, float]]] = {}
        for qubit, series in sorted(self._series.items()):
            histograms[f"q{qubit}"] = {
                photon_bin: float(frequency)
                for photon_bin, frequency in sorted(series.photon_histogram.items())
                if frequency
            }
            probabilities[f"q{qubit}"] = [
                {"x": x, "y": probability}
                for x, probability in zip(series.xs, series.probabilities, strict=True)
            ]
        self.histogram_chart.set_histograms(histograms)
        self.probability_chart.set_series(probabilities)


__all__ = ["LivePointPanel"]
