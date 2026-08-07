"""Small reusable presentation widgets; no API or business rules live here."""

from __future__ import annotations

import math
from typing import Any

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QTreeWidget, QTreeWidgetItem, QWidget


def safe_integer_text(value: int) -> str:
    """Format an int without tripping Python's decimal conversion safety limit."""
    try:
        return str(value)
    except ValueError:
        return f"<{value.bit_length()}-bit non-negative integer>"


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
        connect_points: bool = True,
        show_points: bool = False,
    ) -> None:
        super().__init__(parent)
        if not connect_points and not show_points:
            raise ValueError("a curve chart must draw lines, points, or both")
        self._series: dict[str, list[dict[str, float]]] = {}
        self._empty_text = empty_text
        self._fixed_y_range = fixed_y_range
        self._connect_points = connect_points
        self._show_points = show_points
        self.setMinimumHeight(220)
        self.setAccessibleName("Simulation curve")

    def set_series(self, series: dict[str, list[dict[str, float]]] | None) -> None:
        self._series = series or {}
        self.update()

    @staticmethod
    def _wrapped_legend_positions(
        item_widths: list[float],
        *,
        left: float,
        right: float,
        row_height: float = 18.0,
    ) -> list[tuple[float, float]]:
        """Pack legend items into visible rows without knowing their labels."""
        positions: list[tuple[float, float]] = []
        x = left
        y = 0.0
        for item_width in item_widths:
            if positions and x > left and x + item_width > right:
                x = left
                y += row_height
            positions.append((x, y))
            x += item_width
        return positions

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        points = [point for values in self._series.values() for point in values]
        if not points:
            painter.setPen(QColor("#64748b"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._empty_text)
            return

        font = painter.font()
        font.setPointSize(9)
        painter.setFont(font)
        series_items = [
            (
                series_index,
                name,
                values,
                self.COLORS.get(
                    name, self.PALETTE[series_index % len(self.PALETTE)]
                ),
                max(42.0, painter.fontMetrics().horizontalAdvance(name) + 24.0),
            )
            for series_index, (name, values) in enumerate(self._series.items())
            if values
        ]
        legend_positions = self._wrapped_legend_positions(
            [label_width + 18.0 for *_, label_width in series_items],
            left=54.0,
            right=max(64.0, self.width() - 18.0),
        )
        legend_height = max(
            (y + 18.0 for _x, y in legend_positions), default=18.0
        )
        plot = QRectF(
            54.0,
            legend_height,
            max(10.0, self.width() - 72.0),
            max(10.0, self.height() - legend_height - 36.0),
        )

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

        for fraction in (0.0, 0.5, 1.0):
            y = plot.bottom() - fraction * plot.height()
            painter.setPen(QPen(QColor("#e2e8f0"), 1.0))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(QColor("#64748b"))
            painter.drawText(QRectF(2.0, y - 9.0, 48.0, 18.0), Qt.AlignmentFlag.AlignRight,
                             f"{y0 + fraction * (y1 - y0):.4g}")

        for (
            (_series_index, name, values, color, label_width),
            (legend_x, legend_y),
        ) in zip(series_items, legend_positions, strict=True):
            if self._connect_points:
                path = QPainterPath(mapped(values[0]))
                for point in values[1:]:
                    path.lineTo(mapped(point))
                painter.setPen(QPen(color, 2.2))
                painter.drawPath(path)
                painter.setPen(QPen(color, 3.0))
                painter.drawLine(
                    QPointF(legend_x, legend_y + 9.0),
                    QPointF(legend_x + 14.0, legend_y + 9.0),
                )
            if self._show_points:
                painter.setPen(QPen(color, 1.0))
                painter.setBrush(color)
                for point in values:
                    painter.drawEllipse(mapped(point), 3.6, 3.6)
                painter.drawEllipse(
                    QPointF(legend_x + 7.0, legend_y + 9.0), 3.6, 3.6
                )
                painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QColor("#475569"))
            painter.drawText(
                QRectF(legend_x + 18.0, legend_y, label_width, 18.0), name
            )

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
    """Numeric grouped-bar histogram with a shared photon-count x axis.

    ``BarChart`` is deliberately categorical and prints every category label.
    Photon counts are numeric bins, so treating ``q0:12`` as a category makes
    dense telemetry unreadable.  This widget keeps photon count on one shared
    axis and draws one bar per populated qubit/bin pair from the zero baseline.
    """

    PALETTE = CurveChart.PALETTE
    DARK_COLOR = QColor("#2563eb")
    BRIGHT_COLOR = QColor("#dc2626")

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        empty_text: str = "No photon histogram yet",
    ) -> None:
        super().__init__(parent)
        self._histograms: dict[str, dict[int, float]] = {}
        self._threshold: int | None = None
        self._render_mode = "bars"
        self._bar_order_text = ""
        self._empty_text = empty_text
        self.setMinimumHeight(220)
        self.setAccessibleName("Per-qubit photon-count histogram")

    def set_histograms(
        self,
        values: dict[str, dict[int, float]] | None,
    ) -> None:
        self._histograms = values or {}
        self._bar_order_text = (
            "Bar order within each photon bin: "
            + " → ".join(self._histograms)
            + " (left to right)"
            if len(self._histograms) > 1
            else ""
        )
        self.setToolTip(self._bar_order_text)
        self.setAccessibleDescription(self._bar_order_text)
        self.update()

    def set_threshold(self, threshold: int | None) -> None:
        self._threshold = threshold
        self.update()

    @staticmethod
    def _bar_geometry(
        plot_left: float,
        plot_bottom: float,
        plot_height: float,
        slot: float,
        bin_index: int,
        series_index: int,
        series_count: int,
        frequency: float,
        maximum: float,
    ) -> QRectF:
        group_width = slot * 0.82
        gap = min(1.5, slot * 0.04)
        available_width = group_width - gap * max(0, series_count - 1)
        if available_width <= 0.0:
            gap = 0.0
            available_width = group_width
        bar_width = available_width / max(1, series_count)
        group_left = (
            plot_left + bin_index * slot + (slot - group_width) / 2.0
        )
        left = group_left + series_index * (bar_width + gap)
        height = frequency / maximum * plot_height if maximum > 0.0 else 0.0
        return QRectF(left, plot_bottom - height, bar_width, height)

    def _bar_color(self, photon_bin: int, series_index: int) -> QColor:
        if self._threshold is None:
            return self.PALETTE[series_index % len(self.PALETTE)]
        return self.DARK_COLOR if photon_bin < self._threshold else self.BRIGHT_COLOR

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
        series_count = len(populated)
        shows_bar_order = self._threshold is not None and series_count > 1
        # With multiple series the header carries three distinct semantics:
        # threshold colors, left-to-right qubit order, and the threshold line
        # label.  Reserve separate rows so no label can overwrite another.
        plot_top = 66.0 if shows_bar_order else 30.0
        plot = QRectF(
            48.0, plot_top, max(10.0, self.width() - 62.0),
            max(10.0, self.height() - plot_top - 46.0),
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
        for series_index, (_name, histogram) in enumerate(populated.items()):
            for photon_bin in range(first_bin, last_bin + 1):
                frequency = float(histogram.get(photon_bin, 0.0))
                if frequency <= 0.0:
                    continue
                color = self._bar_color(photon_bin, series_index)
                bar = self._bar_geometry(
                    plot.left(), plot.bottom(), plot.height(), slot,
                    photon_bin - first_bin, series_index, series_count,
                    frequency, maximum,
                )
                painter.fillRect(bar, color)
                painter.setPen(QPen(color.darker(112), 0.8))
                painter.drawRect(bar)

        if self._threshold is not None and first_bin <= self._threshold <= last_bin + 1:
            threshold_x = plot.left() + (self._threshold - first_bin) * slot
            painter.setPen(QPen(QColor("#dc2626"), 1.5, Qt.PenStyle.DashLine))
            painter.drawLine(
                QPointF(threshold_x, plot.top()), QPointF(threshold_x, plot.bottom())
            )
            painter.setPen(QColor("#b91c1c"))
            painter.drawText(
                QRectF(max(plot.left(), threshold_x - 58.0), plot.top() - 23.0, 116.0, 18.0),
                Qt.AlignmentFlag.AlignCenter,
                f"bright ≥ {safe_integer_text(self._threshold)}",
            )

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
        legend = (
            ((self.DARK_COLOR, f"dark < {safe_integer_text(self._threshold)}"),
             (self.BRIGHT_COLOR, f"bright ≥ {safe_integer_text(self._threshold)}"))
            if self._threshold is not None
            else tuple(
                (self.PALETTE[index % len(self.PALETTE)], name)
                for index, name in enumerate(populated)
            )
        )
        for color, name in legend:
            swatch = QRectF(legend_x + 1.5, 9.5, 9.0, 9.0)
            painter.fillRect(swatch, color)
            painter.setPen(QPen(color.darker(112), 0.8))
            painter.drawRect(swatch)
            painter.setPen(QColor("#475569"))
            label_width = painter.fontMetrics().horizontalAdvance(name) + 8.0
            painter.drawText(QRectF(legend_x + 15.0, 4.0, label_width, 18.0), name)
            legend_x += 15.0 + label_width + 12.0

        if shows_bar_order:
            painter.setPen(QColor("#475569"))
            order_text = painter.fontMetrics().elidedText(
                self._bar_order_text,
                Qt.TextElideMode.ElideRight,
                max(10, int(plot.width())),
            )
            painter.drawText(
                QRectF(plot.left(), 23.0, plot.width(), 18.0), order_text
            )


__all__ = [
    "BarChart", "CurveChart", "HistogramChart", "ProfileSummaryView",
    "safe_integer_text",
]
