"""Small reusable presentation widgets; no API or business rules live here."""

from __future__ import annotations

import math
from typing import Any

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QTreeWidget, QTreeWidgetItem, QWidget


class ProfileSummaryView(QTreeWidget):
    """Human-readable registered-profile summary without exposing raw JSON."""

    def __init__(self, placeholder: str = "Profile registry is loading…") -> None:
        super().__init__()
        self._placeholder = placeholder
        self.setColumnCount(2)
        self.setHeaderLabels(["Input group", "Registered value"])
        self.setAlternatingRowColors(True)
        self.setRootIsDecorated(True)
        self.setMinimumHeight(180)
        self.setAccessibleName("Selected profile summary")
        self.clear_profile()

    @staticmethod
    def _value(value: object) -> str:
        if isinstance(value, float):
            return f"{value:.12g}"
        return str(value)

    def clear_profile(self, message: str | None = None) -> None:
        self.clear()
        item = QTreeWidgetItem([message or self._placeholder, ""])
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        self.addTopLevelItem(item)

    def set_profile(self, profile: dict[str, Any]) -> None:
        self.clear()
        identity = QTreeWidgetItem(["Identity", str(profile.get("device_id", "—"))])
        for label, key in (
            ("Modality", "modality"),
            ("Addressing", "addressing"),
            ("Qubits", "n_qubits"),
            ("Content hash", "sha256"),
        ):
            identity.addChild(QTreeWidgetItem([label, self._value(profile.get(key, "—"))]))
        self.addTopLevelItem(identity)

        channels = QTreeWidgetItem(["Channels", str(len(profile.get("channels", [])))])
        for channel in profile.get("channels", []):
            channels.addChild(QTreeWidgetItem([
                str(channel.get("name", "unnamed")),
                f"{channel.get('role', '—')} · {self._value(channel.get('carrier_hz', 0.0))} Hz",
            ]))
        self.addTopLevelItem(channels)

        globals_item = QTreeWidgetItem(["Global parameters", str(len(profile.get("globals", {})))])
        for name, value in sorted(profile.get("globals", {}).items()):
            globals_item.addChild(QTreeWidgetItem([str(name), self._value(value)]))
        self.addTopLevelItem(globals_item)

        notes = QTreeWidgetItem(["Scope notes", str(len(profile.get("notes", [])))])
        for note in profile.get("notes", []):
            notes.addChild(QTreeWidgetItem(["Note", str(note)]))
        self.addTopLevelItem(notes)
        self.expandToDepth(0)
        self.resizeColumnToContents(0)


class CurveChart(QWidget):
    """Dependency-free two-series chart rendered directly with QPainter."""

    COLORS = {"initial": QColor("#8796aa"), "optimized": QColor("#0f9f8f"),
              "scan": QColor("#2563eb")}
    PALETTE = (
        QColor("#2563eb"), QColor("#0f9f8f"), QColor("#d97706"),
        QColor("#7c3aed"), QColor("#dc2626"), QColor("#0891b2"),
    )

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        empty_text: str = "No curve yet",
        fixed_y_range: tuple[float, float] | None = None,
    ) -> None:
        super().__init__(parent)
        self._series: dict[str, list[dict[str, float]]] = {}
        self._empty_text = empty_text
        self._fixed_y_range = fixed_y_range
        self.setMinimumHeight(220)
        self.setAccessibleName("Simulation curve")

    def set_series(self, series: dict[str, list[dict[str, float]]] | None) -> None:
        self._series = series or {}
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        plot = QRectF(54.0, 18.0, max(10.0, self.width() - 72.0), max(10.0, self.height() - 54.0))
        points = [point for values in self._series.values() for point in values]
        if not points:
            painter.setPen(QColor("#64748b"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._empty_text)
            return

        xs = [float(point["x"]) for point in points]
        ys = [float(point["y"]) for point in points]
        x0, x1 = min(xs), max(xs)
        if self._fixed_y_range is None:
            y0, y1 = min(0.0, min(ys)), max(ys)
        else:
            y0, y1 = self._fixed_y_range
        if x0 == x1:
            x0, x1 = x0 - 0.5, x1 + 0.5
        if y0 == y1:
            y0, y1 = y0 - 0.5, y1 + 0.5

        def mapped(point: dict[str, float]) -> QPointF:
            x = plot.left() + (float(point["x"]) - x0) / (x1 - x0) * plot.width()
            y = plot.bottom() - (float(point["y"]) - y0) / (y1 - y0) * plot.height()
            return QPointF(x, y)

        font = painter.font()
        font.setPointSize(9)
        painter.setFont(font)
        for fraction in (0.0, 0.5, 1.0):
            y = plot.bottom() - fraction * plot.height()
            painter.setPen(QPen(QColor("#e2e8f0"), 1.0))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(QColor("#64748b"))
            painter.drawText(QRectF(2.0, y - 9.0, 48.0, 18.0), Qt.AlignmentFlag.AlignRight,
                             f"{y0 + fraction * (y1 - y0):.4g}")

        legend_x = plot.left()
        for series_index, (name, values) in enumerate(self._series.items()):
            if not values:
                continue
            color = self.COLORS.get(name, self.PALETTE[series_index % len(self.PALETTE)])
            path = QPainterPath(mapped(values[0]))
            for point in values[1:]:
                path.lineTo(mapped(point))
            painter.setPen(QPen(color, 2.2))
            painter.drawPath(path)
            painter.setPen(QPen(color, 3.0))
            painter.drawLine(QPointF(legend_x, 9.0), QPointF(legend_x + 14.0, 9.0))
            painter.setPen(QColor("#475569"))
            width = max(42.0, painter.fontMetrics().horizontalAdvance(name) + 24.0)
            painter.drawText(QRectF(legend_x + 18.0, 0.0, width, 18.0), name)
            legend_x += width + 18.0

        painter.setPen(QColor("#64748b"))
        painter.drawText(QRectF(plot.left(), plot.bottom() + 8.0, plot.width(), 20.0),
                         Qt.AlignmentFlag.AlignCenter,
                         f"x: {x0:.4g} … {x1:.4g}")


class BarChart(QWidget):
    """Compact categorical bar chart for live outcome histograms."""

    PALETTE = CurveChart.PALETTE

    def __init__(self, parent: QWidget | None = None, *, empty_text: str = "No histogram yet") -> None:
        super().__init__(parent)
        self._bars: list[tuple[str, float]] = []
        self._empty_text = empty_text
        self.setMinimumHeight(190)
        self.setAccessibleName("Per-qubit outcome histogram")

    def set_bars(self, values: list[tuple[str, float]] | None) -> None:
        self._bars = values or []
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        if not self._bars:
            painter.setPen(QColor("#64748b"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._empty_text)
            return

        plot = QRectF(46.0, 22.0, max(10.0, self.width() - 58.0), max(10.0, self.height() - 62.0))
        maximum = max(value for _label, value in self._bars) or 1.0
        painter.setPen(QPen(QColor("#cbd5e1"), 1.0))
        painter.drawLine(plot.bottomLeft(), plot.bottomRight())
        slot = plot.width() / max(1, len(self._bars))
        width = min(56.0, slot * 0.62)
        for index, (label, value) in enumerate(self._bars):
            height = value / maximum * plot.height()
            left = plot.left() + index * slot + (slot - width) / 2.0
            rect = QRectF(left, plot.bottom() - height, width, height)
            painter.fillRect(rect, self.PALETTE[index % len(self.PALETTE)])
            painter.setPen(QColor("#334155"))
            painter.drawText(
                QRectF(left - slot * 0.2, max(0.0, rect.top() - 20.0), width + slot * 0.4, 18.0),
                Qt.AlignmentFlag.AlignCenter,
                f"{value:.0f}",
            )
            painter.drawText(
                QRectF(plot.left() + index * slot, plot.bottom() + 7.0, slot, 22.0),
                Qt.AlignmentFlag.AlignCenter,
                label,
            )
        painter.setPen(QColor("#64748b"))
        painter.drawText(QRectF(1.0, plot.top(), 40.0, 18.0), Qt.AlignmentFlag.AlignRight, f"{maximum:.0f}")


class HistogramChart(QWidget):
    """Numeric histogram with a shared x axis and one color per series.

    ``BarChart`` is deliberately categorical and prints every category label.
    Photon counts are numeric bins, so treating ``q0:12`` as a category makes
    dense telemetry unreadable.  This widget keeps photon count on one shared
    axis and groups qubit bars within each numeric bin.
    """

    PALETTE = CurveChart.PALETTE

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        empty_text: str = "No photon histogram yet",
    ) -> None:
        super().__init__(parent)
        self._histograms: dict[str, dict[int, float]] = {}
        self._empty_text = empty_text
        self.setMinimumHeight(220)
        self.setAccessibleName("Per-qubit photon-count histogram")

    def set_histograms(
        self,
        values: dict[str, dict[int, float]] | None,
    ) -> None:
        self._histograms = values or {}
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        populated = {
            name: histogram for name, histogram in self._histograms.items()
            if any(value > 0 for value in histogram.values())
        }
        if not populated:
            painter.setPen(QColor("#64748b"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._empty_text)
            return

        occupied_bins = sorted({
            photon_bin
            for histogram in populated.values()
            for photon_bin, frequency in histogram.items()
            if frequency > 0
        })
        first_bin, last_bin = min(0, occupied_bins[0]), occupied_bins[-1]
        bin_count = last_bin - first_bin + 1
        maximum = max(
            frequency for histogram in populated.values()
            for frequency in histogram.values()
        ) or 1.0
        plot = QRectF(
            48.0, 30.0, max(10.0, self.width() - 62.0),
            max(10.0, self.height() - 76.0),
        )

        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)
        for fraction in (0.0, 0.5, 1.0):
            y = plot.bottom() - fraction * plot.height()
            painter.setPen(QPen(QColor("#e2e8f0"), 1.0))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(QColor("#64748b"))
            painter.drawText(
                QRectF(1.0, y - 9.0, 42.0, 18.0),
                Qt.AlignmentFlag.AlignRight,
                f"{fraction * maximum:.0f}",
            )

        slot = plot.width() / max(1, bin_count)
        series_count = len(populated)
        group_width = min(slot * 0.82, 44.0)
        bar_width = max(1.0, group_width / series_count)
        for series_index, (_name, histogram) in enumerate(populated.items()):
            color = self.PALETTE[series_index % len(self.PALETTE)]
            for photon_bin in range(first_bin, last_bin + 1):
                frequency = float(histogram.get(photon_bin, 0.0))
                if frequency <= 0.0:
                    continue
                height = frequency / maximum * plot.height()
                group_left = (
                    plot.left() + (photon_bin - first_bin) * slot
                    + (slot - group_width) / 2.0
                )
                rect = QRectF(
                    group_left + series_index * bar_width,
                    plot.bottom() - height,
                    bar_width,
                    height,
                )
                painter.fillRect(rect, color)

        painter.setPen(QPen(QColor("#94a3b8"), 1.0))
        painter.drawLine(plot.bottomLeft(), plot.bottomRight())
        tick_step = max(1, math.ceil(bin_count / 7))
        for photon_bin in range(first_bin, last_bin + 1, tick_step):
            x = plot.left() + (photon_bin - first_bin + 0.5) * slot
            painter.drawLine(QPointF(x, plot.bottom()), QPointF(x, plot.bottom() + 4.0))
            painter.drawText(
                QRectF(x - 18.0, plot.bottom() + 5.0, 36.0, 16.0),
                Qt.AlignmentFlag.AlignCenter,
                str(photon_bin),
            )
        painter.setPen(QColor("#64748b"))
        painter.drawText(
            QRectF(plot.left(), plot.bottom() + 24.0, plot.width(), 18.0),
            Qt.AlignmentFlag.AlignCenter,
            "Synthetic photon count",
        )

        legend_x = plot.left()
        for series_index, name in enumerate(populated):
            color = self.PALETTE[series_index % len(self.PALETTE)]
            painter.fillRect(QRectF(legend_x, 8.0, 11.0, 11.0), color)
            painter.setPen(QColor("#475569"))
            label_width = painter.fontMetrics().horizontalAdvance(name) + 8.0
            painter.drawText(QRectF(legend_x + 15.0, 4.0, label_width, 18.0), name)
            legend_x += 15.0 + label_width + 12.0


__all__ = ["BarChart", "CurveChart", "HistogramChart", "ProfileSummaryView"]
