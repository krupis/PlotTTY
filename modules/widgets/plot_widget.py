"""Live plot widget rendered directly with QPainter."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from html import escape
import math
from time import perf_counter

import numpy as np

from PySide6.QtCore import QByteArray, QDataStream, QEvent, QIODevice, QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QKeySequence, QMouseEvent, QPainter, QPainterPath, QPen, QPolygonF, QShortcut, QTransform, QWheelEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QScrollArea, QFrame, QSizePolicy, QVBoxLayout, QWidget

from ..core.extraction import CapturedValue, clean_label
from ..core.series_store import SeriesStore
from ..core.series_colors import default_series_color
from .plot_mode_button import PLOT_STYLES, PlotModeButton


PLOT_REFRESH_INTERVAL_MS = 16
SCROLL_HEADROOM_SECONDS = 0.05
PLOT_BACKGROUND = QColor("#151c20")
PLOT_SURFACE = QColor("#0f1417")
PLOT_BORDER = QColor("#45565f")
PLOT_GRID = QColor("#29343a")
PLOT_TEXT = QColor("#f3f6f7")
PLOT_SECONDARY = QColor("#bac5cb")
PLOT_LEFT_MARGIN = 68
PLOT_RIGHT_MARGIN = 12
PLOT_TOP_MARGIN = 42
PLOT_BOTTOM_MARGIN = 20
AUTO_SCROLL_TOOLTIP = "Keep the plot view following the newest incoming data."
FIT_CAPTURE_TOOLTIP = "Zoom the plot out to show all captured data."


@dataclass(slots=True)
class _CurveData:
    color: QColor
    style: str = "lines"
    latest: str = ""
    tip: tuple[float, float] | None = None
    xData: np.ndarray = field(default_factory=lambda: np.empty(0))
    yData: np.ndarray = field(default_factory=lambda: np.empty(0))
    path: QPainterPath = field(default_factory=QPainterPath)

    def set_data(self, x_values: np.ndarray, y_values: np.ndarray) -> None:
        self.xData = x_values
        self.yData = y_values
        path = QPainterPath()
        if len(x_values) and self.style != "dots":
            if self.style == "digital":
                x_values = np.repeat(x_values, 2)[1:]
                y_values = np.repeat(y_values, 2)[:-1]
                keep = np.r_[True, (x_values[1:] != x_values[:-1]) | (y_values[1:] != y_values[:-1])]
                x_values, y_values = x_values[keep], y_values[keep]
            if len(x_values) == 1:
                path.moveTo(x_values[0], y_values[0])
            else:
                path.addPolygon(_create_polygon(x_values, y_values))
        self.path = path


class _PlotCanvas(QWidget):
    """Draw stacked time-series panels and handle horizontal navigation."""

    timeRangeChanged = Signal(float, float)
    styleRequested = Signal(str, str)
    selectionStarted = Signal()
    rangeSelected = Signal(str, float, float)
    selectionCancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("PlotCanvas")
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self._hover_position: QPointF | None = None
        self._hover_text = ""
        self._hover_tip = QLabel(self, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint
                                 | Qt.WindowType.WindowDoesNotAcceptFocus | Qt.WindowType.WindowTransparentForInput)
        self._hover_tip.setObjectName("PlotHoverTooltip")
        self._hover_tip.setTextFormat(Qt.TextFormat.RichText)
        self._hover_tip.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._hover_tip.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._hover_tip.setMinimumWidth(170)
        self._hover_timer = QTimer(self)
        self._hover_timer.setInterval(33)
        self._hover_timer.timeout.connect(self._update_hover_tooltip)
        self.empty_message = "Waiting for series"
        self._curves: dict[str, _CurveData] = {}
        self.headers: dict[str, QLabel] = {}
        self.mode_buttons: dict[str, PlotModeButton] = {}
        self._panels: dict[str, QRectF] = {}
        self._y_ranges: dict[str, tuple[float, float]] = {}
        self.paint_seconds = 0.0
        self._time_range = (0.0, 10.0)
        self._drag_position: QPoint | None = None
        self._drag_range = self._time_range
        self._drag_label: str | None = None
        self._drag_y_range = (-1.0, 1.0)
        self._selection: tuple[str, float, float] | None = None
        self._selection_anchor: float | None = None
        self.selection_text = ""
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self,
                  context=Qt.ShortcutContext.WidgetShortcut, activated=self.selectionCancelled.emit)

    def set_curves(self, curves: dict[str, _CurveData], series_info) -> None:
        self._curves = curves
        series_info = [entry for entry in series_info if entry["visible"]]
        labels = {entry["label"] for entry in series_info}
        for label in list(self.headers):
            if label not in labels:
                header = self.headers.pop(label)
                header.hide()
                header.deleteLater()
                button = self.mode_buttons.pop(label)
                button.picker.hide()
                button.hide()
                button.deleteLater()
        ordered = {}
        for entry in series_info:
            label = entry["label"]
            header = self.headers.get(label)
            if header is None:
                header = QLabel(self)
                header.setTextFormat(Qt.TextFormat.PlainText)
                header.setObjectName("PlotHeader")
                header.installEventFilter(self)
                button = PlotModeButton(label, self)
                button.installEventFilter(self)
                button.modeSelected.connect(lambda mode, label=label: self.styleRequested.emit(label, mode))
                self.mode_buttons[label] = button
            button = self.mode_buttons[label]
            button.set_mode(entry["style"])
            button.show()
            self.set_header_color(header, entry["color"])
            header.setProperty("seriesTitle", label)
            header.setAccessibleName(label)
            header.setToolTip(label)
            header.show()
            ordered[label] = header
        self.headers = ordered
        self.setMinimumHeight(max(150, len(curves) * 150))
        self._layout_panels()
        self.update()

    @staticmethod
    def set_header_color(header: QLabel, color: QColor) -> None:
        style = f"QLabel#PlotHeader {{ color: {color.name()}; }}"
        if header.styleSheet() != style:
            header.setStyleSheet(style)

    def resizeEvent(self, event):
        self._layout_panels()
        super().resizeEvent(event)

    def _layout_panels(self):
        expanded_height = max(150, self.height() / max(1, len(self._curves)))
        top = 0
        self._panels = {}
        for label, header in self.headers.items():
            height = expanded_height
            self._panels[label] = QRectF(0, top, self.width(), height)
            button = self.mode_buttons[label]
            button_width = button.sizeHint().width()
            width = max(20, min(
                header.fontMetrics().horizontalAdvance(header.property("seriesTitle")) + 2,
                int(self.width() * .42) - 26,
                self.width() - button_width - 96,
            ))
            title = header.fontMetrics().elidedText(header.property("seriesTitle"), Qt.TextElideMode.ElideRight, width)
            header.setText(title)
            header.setGeometry(14, round(top + 7), width, 24)
            button.setGeometry(14 + width + 10, round(top + 7), button_width, 26)
            top += height

    def set_time_range(self, start_time: float, end_time: float) -> None:
        self._time_range = _nonnegative_time_range(start_time, end_time)
        self.update()

    @property
    def time_range(self) -> tuple[float, float]:
        return self._time_range

    def clear_y_ranges(self) -> None:
        self._y_ranges.clear()

    def plot_width(self) -> int:
        return max(1, self.width() - PLOT_LEFT_MARGIN - PLOT_RIGHT_MARGIN)

    def panel_geometry(self, row):
        panel = self._panels[list(self.headers)[row]]
        return panel, panel.adjusted(PLOT_LEFT_MARGIN, PLOT_TOP_MARGIN,
                                      -PLOT_RIGHT_MARGIN, -PLOT_BOTTOM_MARGIN)

    def _panel_at(self, position) -> tuple[str, QRectF, QRectF] | None:
        for row, label in enumerate(self.headers):
            panel, plot = self.panel_geometry(row)
            if label in self._curves and panel.contains(position) and position.y() >= plot.top():
                return label, panel, plot
        return None

    def _y_range(self, label: str) -> tuple[float, float]:
        limits = self._y_ranges.get(label)
        if limits is None:
            limits = _value_range(self._curves[label].yData)
        return limits

    def paintEvent(self, _event) -> None:
        start = perf_counter()
        painter = QPainter(self)
        painter.fillRect(self.rect(), PLOT_BACKGROUND)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        if not self.headers:
            painter.setPen(PLOT_TEXT)
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.empty_message)
            return

        for row, label in enumerate(self.headers):
            panel, plot = self.panel_geometry(row)
            if panel.intersects(QRectF(_event.rect())):
                self._draw_panel(painter, panel, plot, label, self._curves[label])
                if self._selection is not None and self._selection[0] == label:
                    self._draw_selection(painter, plot)
        self.paint_seconds = perf_counter() - start

    def _draw_selection(self, painter: QPainter, plot: QRectF) -> None:
        _, left, right = self._selection
        start, end = self._time_range
        x1 = plot.left() + (left - start) / (end - start) * plot.width()
        x2 = plot.left() + (right - start) / (end - start) * plot.width()
        painter.save()
        painter.setClipRect(plot)
        painter.fillRect(QRectF(x1, plot.top(), x2 - x1, plot.height()), QColor(65, 204, 195, 45))
        painter.setPen(QPen(QColor("#41ccc3"), 1))
        for x in (x1, x2):
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
        painter.setPen(PLOT_TEXT)
        painter.setBackground(PLOT_SURFACE)
        painter.setBackgroundMode(Qt.BGMode.OpaqueMode)
        painter.drawText(plot.adjusted(8, 6, -8, -6),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, self.selection_text)
        painter.restore()

    def _draw_panel(self, painter: QPainter, panel: QRectF, plot: QRectF, label: str, curve: _CurveData) -> None:
        if plot.width() <= 1 or plot.height() <= 1:
            return
        start_time, end_time = self._time_range
        if end_time <= start_time:
            end_time = start_time + 1.0
        minimum, maximum = self._y_range(label)

        painter.setPen(PLOT_BORDER)
        painter.setBrush(PLOT_SURFACE)
        painter.drawRoundedRect(panel.adjusted(1, 1, -1, -7), 5, 5)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(PLOT_TEXT)
        normal_font = painter.font()
        heading_font = painter.font()
        heading_font.setBold(True)
        painter.setFont(heading_font)
        header = QRectF(14, panel.top() + 7, self.width() - 28, 24)
        value_width = min(max(24, self.width() - self.mode_buttons[label].geometry().right() - 24),
                          painter.fontMetrics().horizontalAdvance(curve.latest) + 16)
        painter.setPen(curve.color)
        value_rect = QRectF(header.right() - value_width, header.top(), value_width, header.height())
        painter.drawText(value_rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                         painter.fontMetrics().elidedText(curve.latest, Qt.TextElideMode.ElideRight, int(value_width)))
        painter.setFont(normal_font)
        grid_pen = QPen(PLOT_GRID)
        grid_pen.setCosmetic(True)
        for fraction in _time_tick_fractions():
            x = plot.left() + fraction * plot.width()
            painter.setPen(grid_pen)
            painter.drawLine(x, plot.top(), x, plot.bottom())
        tick_count = 5 if plot.height() > 260 else 3
        for tick in range(tick_count):
            fraction = tick / (tick_count - 1)
            y = plot.bottom() - fraction * plot.height()
            painter.setPen(grid_pen)
            painter.drawLine(plot.left(), y, plot.right(), y)
            painter.setPen(PLOT_SECONDARY)
            painter.drawText(QRectF(0, y - 9, plot.left() - 8, 18),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                             _format_axis_value(minimum + fraction * (maximum - minimum)))
        if not len(curve.xData):
            return
        x_scale = plot.width() / (end_time - start_time)
        y_scale = plot.height() / (maximum - minimum)
        transform = QTransform(x_scale, 0, 0, -y_scale,
                               plot.left() - start_time * x_scale,
                               plot.bottom() + minimum * y_scale)
        curve_pen = QPen(curve.color)
        curve_pen.setWidth(1)
        curve_pen.setCosmetic(True)
        painter.save()
        if curve.style != "dots":
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setTransform(transform)
            painter.setClipRect(QRectF(start_time, minimum, end_time - start_time, maximum - minimum))
            painter.setPen(curve_pen)
            # Two thin strokes avoid Qt's expensive wide-path tessellation.
            # Dense paths already cover adjacent pixels and only need one pass.
            if curve.path.elementCount() <= 2 * plot.width():
                painter.translate(0, -0.35 / y_scale)
                painter.drawPath(curve.path)
                painter.translate(0, 0.7 / y_scale)
            painter.drawPath(curve.path)
            painter.resetTransform()
            if curve.tip is not None and start_time <= curve.tip[0] <= end_time and minimum <= curve.tip[1] <= maximum:
                tip = transform.map(QPointF(*curve.tip))
                painter.setClipRect(plot.adjusted(-3, 0, 3, 0))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(curve.color)
                painter.drawEllipse(tip, 3, 3)
        painter.restore()
        if curve.style == "dots":
            dot_color = QColor(curve.color)
            dot_color.setAlpha(170)
            painter.save()
            painter.setClipRect(plot)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            dot_pen = QPen(dot_color)
            dot_pen.setWidthF(3)
            dot_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(dot_pen)
            points = _create_polygon(
                plot.left() + (curve.xData - start_time) * x_scale,
                plot.bottom() - (curve.yData - minimum) * y_scale,
            )
            painter.drawPoints(points)
            painter.restore()

    def wheelEvent(self, event: QWheelEvent) -> None:
        selected = self._panel_at(event.position())
        if selected is not None and (
            event.position().x() < selected[2].left()
            or event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            label, _panel, plot = selected
            minimum, maximum = self._y_range(label)
            span = maximum - minimum
            fraction = min(1.0, max(0.0, (plot.bottom() - event.position().y()) / plot.height()))
            anchor = minimum + fraction * span
            new_span = max(1e-12, span * (0.8 if event.angleDelta().y() > 0 else 1.25))
            self._y_ranges[label] = (
                anchor - fraction * new_span,
                anchor + (1.0 - fraction) * new_span,
            )
            self.update()
            event.accept()
            return

        self.zoom_time(event.position().x(), event.angleDelta().y())
        event.accept()

    def zoom_time(self, x: float, delta: int) -> None:
        start, end = self.time_range
        fraction = min(1.0, max(0.0, (x - PLOT_LEFT_MARGIN) / self.plot_width()))
        span = max(1e-9, (end - start) * (0.8 if delta > 0 else 1.25))
        left = start + fraction * (end - start) - fraction * span
        self.timeRangeChanged.emit(*_nonnegative_time_range(left, left + span))

    def begin_drag(self, position, adjust_y=False) -> None:
        self._clear_hover()
        self._drag_position = position.toPoint()
        selected = self._panel_at(position) if adjust_y else None
        self._drag_label = selected[0] if selected and position.x() < selected[2].left() else None
        if self._drag_label is not None:
            self._drag_y_range = self._y_range(self._drag_label)
        else:
            self._drag_range = self._time_range

    def drag_to(self, position) -> None:
        if self._drag_position is None:
            return
        if self._drag_label is not None:
            selected = self._panel_at(self._drag_position)
            if selected is None:
                return
            minimum, maximum = self._drag_y_range
            delta = (position.y() - self._drag_position.y()) * (maximum - minimum) / max(1., selected[2].height())
            self._y_ranges[self._drag_label] = (minimum + delta, maximum + delta)
            self.update()
        else:
            start, end = self._drag_range
            delta = -(position.x() - self._drag_position.x()) * (end - start) / self.plot_width()
            self.timeRangeChanged.emit(*_nonnegative_time_range(start + delta, end + delta))

    def end_drag(self) -> None:
        self._drag_position = None
        self._drag_label = None

    def clear_selection(self) -> None:
        self._selection = None
        self._selection_anchor = None
        self.selection_text = ""
        self.unsetCursor()
        self.update()

    def _selection_time_at(self, position: QPointF) -> float:
        start, end = self._time_range
        fraction = min(1., max(0., (position.x() - PLOT_LEFT_MARGIN) / self.plot_width()))
        return start + fraction * (end - start)

    def _extend_selection(self, position: QPointF) -> None:
        time = self._selection_time_at(position)
        self._selection = (self._selection[0], min(self._selection_anchor, time),
                           max(self._selection_anchor, time))
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            selected = self._panel_at(event.position())
            if (event.button() == Qt.MouseButton.LeftButton
                    and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                    and selected is not None and selected[2].contains(event.position())):
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self._clear_hover()
                self.setCursor(Qt.CursorShape.CrossCursor)
                self._selection_anchor = self._selection_time_at(event.position())
                self._selection = (selected[0], self._selection_anchor, self._selection_anchor)
                self.selectionStarted.emit()
                self.update()
                event.accept()
                return
            self.begin_drag(event.position(), adjust_y=True)
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._selection_anchor is not None:
            self._extend_selection(event.position())
        elif self._drag_position is not None:
            self.drag_to(event.position())
        else:
            self._hover_position = event.position()
            selected = self._panel_at(self._hover_position)
            if selected is None or not selected[2].contains(self._hover_position):
                self._clear_hover()
            elif not self._hover_timer.isActive():
                self._update_hover_tooltip()
                if self._hover_position is not None:
                    self._hover_timer.start()
        event.accept()

    def _hover_coordinates(self, position):
        """Map the cursor through the current axes; never read captured samples."""
        selected = self._panel_at(position)
        if selected is None:
            return None
        label, _panel, plot = selected
        if not plot.contains(position) or not len(self._curves[label].xData):
            return None
        start, end = self._time_range
        minimum, maximum = self._y_range(label)
        x = start + (position.x()-plot.left()) / plot.width() * (end-start)
        y = maximum - (position.y()-plot.top()) / plot.height() * (maximum-minimum)
        return label, x, y, plot

    def _update_hover_tooltip(self):
        if self._hover_position is None or not self.isVisible():
            self._clear_hover()
            return
        coordinates = self._hover_coordinates(self._hover_position)
        if coordinates is None:
            self._clear_hover()
            return
        label, x, y, _plot = coordinates
        text = (f"<b>{escape(label)}</b><br>X: {x:.6f} s<br>Y: {y:.8g}"
                "<br><small>Drag to average<br>Shift-drag to pan</small>")
        if text != self._hover_text:
            self._hover_text = text
            self._hover_tip.setText(text)
            self._hover_tip.adjustSize()
        cursor = self.mapToGlobal(self._hover_position.toPoint())
        available = (QGuiApplication.screenAt(cursor) or self.screen()).availableGeometry()
        x = cursor.x() + 16
        y = cursor.y() + 16
        if x + self._hover_tip.width() > available.right() + 1:
            x = cursor.x() - self._hover_tip.width() - 16
        if y + self._hover_tip.height() > available.bottom() + 1:
            y = cursor.y() - self._hover_tip.height() - 16
        x = max(available.left(), min(x, available.right() - self._hover_tip.width() + 1))
        y = max(available.top(), min(y, available.bottom() - self._hover_tip.height() + 1))
        self._hover_tip.move(x, y)
        if not self._hover_tip.isVisible():
            self._hover_tip.show()

    def _clear_hover(self):
        self._hover_timer.stop()
        self._hover_position = None
        self._hover_tip.hide()
        self._hover_text = ""

    def leaveEvent(self, event):
        self._clear_hover()
        super().leaveEvent(event)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Enter:
            self._clear_hover()
        return super().eventFilter(watched, event)

    def hideEvent(self, event):
        self._clear_hover()
        if self._selection_anchor is not None:
            self.clear_selection()
            self.selectionCancelled.emit()
        self.end_drag()
        super().hideEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            if event.button() == Qt.MouseButton.LeftButton and self._selection_anchor is not None:
                self._extend_selection(event.position())
                self._selection_anchor = None
                label, start, end = self._selection
                if (end - start) / (self._time_range[1] - self._time_range[0]) * self.plot_width() >= 3:
                    self.rangeSelected.emit(label, start, end)
                else:
                    self.clear_selection()
                    self.selectionCancelled.emit()
            else:
                self.end_drag()
            self.unsetCursor()
            event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        selected = self._panel_at(event.position())
        if (event.button() == Qt.MouseButton.LeftButton and selected is not None
                and event.position().x() < selected[2].left()):
            self._y_ranges.pop(selected[0], None)
            self.update()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


def _time_tick_fractions():
    return (0.0, .25, .5, .75, 1.0)


class _TimeAxis(QWidget):
    """Fixed shared footer; its width follows the scrolling canvas viewport."""
    def __init__(self, graph, parent=None):
        super().__init__(parent)
        self.graph = graph
        self.setFixedHeight(34)
        self.setToolTip("Elapsed time (seconds). Wheel or drag to navigate time.")

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), PLOT_BACKGROUND)
        painter.setPen(PLOT_SECONDARY)
        start, end = self.graph.time_range
        for fraction in _time_tick_fractions():
            x = PLOT_LEFT_MARGIN + fraction * self.graph.plot_width()
            box = QRectF(x - 40, 5, 80, 24)
            alignment = Qt.AlignmentFlag.AlignHCenter
            if fraction == 0:
                box.moveLeft(x)
                alignment = Qt.AlignmentFlag.AlignLeft
            elif fraction == 1:
                box.moveRight(x)
                alignment = Qt.AlignmentFlag.AlignRight
            painter.drawText(box, alignment, _format_time_value(start + fraction * (end - start), end - start) + " s")

    def wheelEvent(self, event):
        self.graph.zoom_time(event.position().x(), event.angleDelta().y())
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.graph.begin_drag(event.position())
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()

    def mouseMoveEvent(self, event):
        self.graph.drag_to(event.position())
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.graph.end_drag()
            self.unsetCursor()
            event.accept()


class _CaptureTitle(QLabel):
    """Keep full capture names available while fitting the shared toolbar."""

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(self.palette().windowText().color())
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideMiddle, self.contentsRect().width())
        painter.drawText(self.contentsRect(), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)


class PlotWidget(QWidget):
    clearPlotRequested = Signal()

    def __init__(self, parent=None, time_window: float = 10.0):
        super().__init__(parent)
        self.setObjectName("LivePlot")
        self.setMinimumSize(320, 220)
        self._time_window = time_window
        self.raw_point_limits = {"lines": 32_000, "digital": 16_000, "dots": 2_000}
        self._last_time_range = (0.0, time_window)
        self._series: dict[str, SeriesStore] = {}
        self._series_colors: dict[str, str] = {}
        self._series_styles: dict[str, str] = {}
        self._named_values_color = ""
        self._curves: dict[str, _CurveData] = {}
        self._rule_visibility: dict[str, bool] = {}
        self._named_values_visible = True
        self._start_time: float | None = None
        self._has_pending_refresh = False

        self.graph = _PlotCanvas()
        self.graph.timeRangeChanged.connect(self.on_time_range_changed)
        self.graph.styleRequested.connect(self.set_series_style)
        self.graph.selectionStarted.connect(self._on_selection_started)
        self.graph.rangeSelected.connect(self._calculate_average)
        self.graph.selectionCancelled.connect(self.clear_selection)
        self.visible_points_label = QLabel("Points: 0")
        self.visible_points_label.setToolTip("Maximum number of data points currently visible in any shown series.")
        self.downsample_ratio_label = QLabel("Downsample: 1:1")
        self.downsample_ratio_label.setToolTip("Raw visible points compared to points drawn. 1:1 means every visible point is drawn.")
        self.time_axis_label = _TimeAxis(self.graph)
        self.scroll_area = QScrollArea()
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setWidget(self.graph)
        self.capture_title = _CaptureTitle("")
        self.capture_title.hide()
        self.capture_title.setObjectName("CaptureTitle")
        self.capture_title.setTextFormat(Qt.TextFormat.PlainText)
        self.capture_title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.capture_title.setMaximumWidth(240)
        self.auto_scroll_button = QPushButton("Auto scroll on")
        self.auto_scroll_button.setObjectName("PlotModeButton")
        self.auto_scroll_button.setMinimumWidth(130)
        self.auto_scroll_button.setCheckable(True)
        self.auto_scroll_button.setChecked(True)
        self.auto_scroll_button.toggled.connect(self._auto_scroll_changed)
        self.auto_scroll_button.setToolTip(AUTO_SCROLL_TOOLTIP)
        self.auto_scroll_button.clicked.connect(self.on_toggle_auto_scroll)
        self.fit_capture_button = QPushButton("Fit capture")
        self.fit_capture_button.setObjectName("PlotModeButton")
        self.fit_capture_button.setCheckable(True)
        self.fit_capture_button.setToolTip(FIT_CAPTURE_TOOLTIP)
        self.fit_capture_button.clicked.connect(self.on_toggle_fit_capture)
        self.clear_plot_button = QPushButton("Clear")
        self.clear_plot_button.setAccessibleName("Clear plot")
        self.clear_plot_button.setObjectName("ClearPlotButton")
        self.clear_plot_button.setToolTip("Clear all plotted data while keeping the console text.")
        self.clear_plot_button.clicked.connect(self.clearPlotRequested)

        toolbar = self.controls_layout = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.addWidget(self.capture_title)
        for widget in (self.fit_capture_button, self.auto_scroll_button, self.clear_plot_button):
            toolbar.addWidget(widget)
        for button, name in (
            (self.fit_capture_button, "fit-capture"),
            (self.auto_scroll_button, "auto-scroll"),
            (self.clear_plot_button, "clear"),
        ):
            icon = QIcon(f":/icons/{name}.svg")
            if button.isCheckable():
                icon.addFile(f":/icons/{name}-active.svg", QSize(), QIcon.Mode.Normal, QIcon.State.On)
            button.setIcon(icon)
            button.setIconSize(QSize(16, 16))
        self.visible_points_label.hide()
        self.downsample_ratio_label.hide()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(toolbar)
        layout.addWidget(self.scroll_area, 1)
        layout.addWidget(self.time_axis_label)
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(PLOT_REFRESH_INTERVAL_MS)
        self._last_frame_time: float | None = None
        self._timer.timeout.connect(self._refresh_frame)
        self._timer.start()
        self._average_job = None
        self._average_timer = QTimer(self)
        self._average_timer.setInterval(5)
        self._average_timer.timeout.connect(self._advance_average)

    def clear_selection(self) -> None:
        self._cancel_average()
        self.graph.clear_selection()

    def _cancel_average(self) -> None:
        self._average_timer.stop()
        self._average_job = None

    def _on_selection_started(self) -> None:
        self._cancel_average()
        self.auto_scroll_button.setChecked(False)
        self.fit_capture_button.setChecked(False)
        self.graph.selection_text = "Release to calculate the average"

    def _calculate_average(self, label: str, start: float, end: float) -> None:
        self._cancel_average()
        prefix = f"{label} · {start:.6g}–{end:.6g} s"
        self.graph.selection_text = f"{prefix}\nCalculating average…"
        try:
            chunks = self._series[label].iter_range_values(start, end)
        except (OSError, ValueError) as exc:
            self.graph.selection_text = f"Average unavailable: {exc}"
            return
        self._average_job = self._average_steps(chunks, prefix)
        self._average_timer.start()

    def _advance_average(self) -> None:
        if self._average_job is not None:
            try:
                next(self._average_job)
            except StopIteration:
                self._cancel_average()

    def _average_steps(self, chunks, prefix):
        count = skipped = 0
        total = 0.0
        try:
            for values in chunks:
                finite = values[np.isfinite(values)]
                count += len(finite)
                skipped += len(values) - len(finite)
                total += float(np.sum(finite))
                yield  # Return to Qt after each bounded read.
            if count:
                noun = "sample" if count == 1 else "samples"
                result = f"Average: {total / count:.8g} · {count:,} {noun}"
            else:
                result = "No finite samples in this range"
            if skipped:
                result += f" · {skipped:,} non-finite skipped"
        except (OSError, ValueError) as exc:
            result = f"Average unavailable: {exc}"
        self.graph.selection_text = f"{prefix}\n{result}"
        self.graph.update()

    @Slot(list)
    def append_values(self, values: Iterable[CapturedValue]) -> None:
        added_series = False
        for captured in values:
            if self._start_time is None:
                self._start_time = captured.timestamp
            if captured.label not in self._series:
                self._series[captured.label] = SeriesStore()
                added_series = True
            series = self._series[captured.label]
            series.add_sample(captured.timestamp - self._start_time, captured.value)
            self._has_pending_refresh = True
        if added_series:
            self._rebuild_plots()

    def clear_values(self) -> None:
        self.clear_selection()
        for series in self._series.values():
            series.close()
        self._series.clear()
        self._series_styles.clear()
        self._curves.clear()
        self._start_time = None
        self._last_frame_time = None
        self._has_pending_refresh = False
        self.graph.clear_y_ranges()
        self.graph.empty_message = "Waiting for series"
        self.capture_title.clear()
        self.capture_title.hide()
        self.capture_title.setToolTip("")
        self.graph.set_curves({}, [])
        self.visible_points_label.setText("Points: 0")
        self.downsample_ratio_label.setText("Downsample: 1:1")
        self.on_toggle_auto_scroll(True)

    def replace_series(self, series: dict[str, SeriesStore], start_time: float | None) -> None:
        self.clear_values()
        self._series = series
        self._start_time = start_time
        self.auto_scroll_button.setChecked(False)
        self.fit_capture_button.setChecked(True)
        self._rebuild_plots()
        self.fit_capture()
        self._has_pending_refresh = False

    @Slot()
    def _refresh_frame(self) -> None:
        if not self._has_pending_refresh:
            if self._last_frame_time is not None:
                self._advance_live_view()
            return
        start = perf_counter()
        self.on_refresh_pending_data()
        # Leave time for acquisition and input when a redraw costs half a frame.
        cost_ms = 1000 * (perf_counter() - start + self.graph.paint_seconds)
        if cost_ms >= 7 and self._timer.interval() == PLOT_REFRESH_INTERVAL_MS:
            self._timer.setInterval(33)
        elif cost_ms < 5 and self._timer.interval() != PLOT_REFRESH_INTERVAL_MS:
            self._timer.setInterval(PLOT_REFRESH_INTERVAL_MS)

    @Slot()
    def on_refresh_pending_data(self) -> None:
        if not self._has_pending_refresh:
            return
        if self.auto_scroll_button.isChecked():
            self._advance_live_view()
        else:
            self._has_pending_refresh = False
            if self.fit_capture_button.isChecked():
                self.fit_capture()
            else:
                self._update_visible_curve_data()

    def _advance_live_view(self) -> None:
        # Move the viewport between bursts, without changing sample values or timestamps.
        now = perf_counter()
        latest = self._latest_sample_time()
        end = max(self._time_window, latest)
        if latest >= self._time_window:
            limit = latest + SCROLL_HEADROOM_SECONDS
            elapsed = now - self._last_frame_time if self._last_frame_time is not None else 0
            end = min(max(latest, self._last_time_range[1] + elapsed), limit)
            self._last_frame_time = now if end < limit else None
        if self._has_pending_refresh:
            self._has_pending_refresh = False
            self._set_time_range(end - self._time_window, end)
        elif end != self._last_time_range[1]:
            # No new data: reuse the existing paths and only change the transform.
            self._move_view(end - self._time_window, end)

    def set_refresh_enabled(self, enabled: bool) -> None:
        """Hidden connection tabs collect samples without refreshing plots."""
        if enabled:
            self._timer.start()
            self.on_refresh_pending_data()
        else:
            self._timer.stop()

    @Slot(bool)
    def _auto_scroll_changed(self, checked: bool) -> None:
        self._last_frame_time = None
        self.auto_scroll_button.setText("Auto scroll on" if checked else "Auto scroll off")

    @Slot(bool)
    def on_toggle_auto_scroll(self, enabled: bool) -> None:
        self.auto_scroll_button.setChecked(enabled)
        if enabled:
            self.fit_capture_button.setChecked(False)
            self.show_recent_data()

    @Slot(bool)
    def on_toggle_fit_capture(self, enabled: bool) -> None:
        self.fit_capture_button.setChecked(enabled)
        if enabled:
            self.auto_scroll_button.setChecked(False)
            self.fit_capture()

    def show_recent_data(self) -> None:
        self._last_frame_time = None
        latest_time = self._latest_sample_time()
        self._set_time_range(max(0.0, latest_time - self._time_window), max(self._time_window, latest_time))

    def fit_capture(self) -> None:
        self._set_time_range(0.0, max(self._time_window, self._latest_sample_time()))

    def _set_time_range(self, start_time: float, end_time: float) -> None:
        start_time, end_time = _nonnegative_time_range(start_time, end_time)
        self._move_view(start_time, end_time)
        self._update_visible_curve_data(start_time, end_time)

    def _move_view(self, start_time: float, end_time: float) -> None:
        self._last_time_range = (start_time, end_time)
        self.graph.set_time_range(start_time, end_time)
        self.time_axis_label.update()

    @Slot(float, float)
    def on_time_range_changed(self, start_time: float, end_time: float) -> None:
        self.auto_scroll_button.setChecked(False)
        self.fit_capture_button.setChecked(False)
        self._set_time_range(start_time, end_time)

    def series_info(self):
        return [{"label": label, "color": self._series_color(label, row),
                 "style": self._series_styles.get(label, "lines"),
                 "visible": self._series_is_visible(label)}
                for row, (label, series) in enumerate(self._series.items())]

    def set_series_style(self, label: str, style: str) -> None:
        if style not in PLOT_STYLES:
            raise ValueError(f"Unknown graph type: {style}")
        if label not in self._series:
            raise KeyError(label)
        self._series_styles[label] = style
        curve = self._curves.get(label)
        if curve is not None:
            previous_style = curve.style
            curve.style = style
            if self.raw_point_limits[previous_style] != self.raw_point_limits[style]:
                self._update_visible_curve_data()
            else:
                curve.set_data(curve.xData, curve.yData)
            self.graph.mode_buttons[label].set_mode(style)
            self.graph._layout_panels()
            self.graph.update()

    def set_rules(self, rules):
        self._series_colors = {}
        self._rule_visibility = {}
        self._named_values_color = ""
        self._named_values_visible = True
        index = 0
        for rule in rules:
            if rule.is_time:
                continue
            if rule.method == "named_values":
                self._named_values_color = rule.color
                self._named_values_visible = rule.visible
            else:
                label = clean_label(rule.label)
                self._series_colors[label] = rule.color or default_series_color(index)
                self._rule_visibility[label] = rule.visible
            index += 1
        self._rebuild_plots()
        self._has_pending_refresh = True

    def _series_is_visible(self, label):
        return self._rule_visibility.get(label, self._named_values_visible)

    def _series_color(self, label, index):
        return QColor(self._series_colors.get(label) or self._named_values_color or default_series_color(index))

    def update_series_labels(self, labels: dict[str, str]) -> None:
        """Rename plotted rule-backed series while retaining their captured history."""
        labels = {old: new for old, new in labels.items() if old != new and old in self._series}
        if not labels:
            return
        renamed = {}
        for label, series in self._series.items():
            new_label = labels.get(label, label)
            # Two rules with the same new label intentionally share subsequent samples.
            # Keep the existing history rather than silently discarding it on a collision.
            if new_label not in renamed:
                renamed[new_label] = series
        self._series = renamed
        self._series_styles = {labels.get(label, label): style for label, style in self._series_styles.items()}
        self.graph._y_ranges = {
            labels.get(label, label): value for label, value in self.graph._y_ranges.items()
        }
        self._rebuild_plots()
        self._has_pending_refresh = True

    def _rebuild_plots(self) -> None:
        self.clear_selection()
        self._curves = {
            label: _CurveData(self._series_color(label, row), self._series_styles.get(label, "lines"))
            for row, label in enumerate(self._series) if self._series_is_visible(label)
        }
        self.graph.empty_message = "No series selected" if self._series else "Waiting for series"
        self.graph.set_curves(self._curves, self.series_info())
        self.graph.set_time_range(*self._last_time_range)

    def _latest_sample_time(self) -> float:
        latest = [value for series in self._series.values() if (value := series.latest_timestamp()) is not None]
        return max(latest, default=0.0)

    def _time_range(self) -> tuple[float, float]:
        return self._last_time_range

    def set_raw_point_limit(self, style: str, limit: int) -> None:
        self.raw_point_limits[style] = max(1, limit)
        self._has_pending_refresh = True

    def _update_visible_curve_data(self, start_time: float | None = None, end_time: float | None = None) -> None:
        if start_time is None or end_time is None:
            start_time, end_time = self._time_range()
        visible_counts = []
        downsample_ratios = []
        for label, curve in self._curves.items():
            series = self._series[label]
            latest = series.latest_value()
            timestamp = series.latest_timestamp()
            curve.tip = (timestamp, latest) if timestamp is not None and latest is not None else None
            curve.latest = _format_axis_value(latest) if latest is not None else "—"
            visible_samples = self._read_curve_data(label, start_time, end_time)
            visible_counts.append(visible_samples)
            downsample_ratios.append(_downsample_ratio(visible_samples, len(curve.xData)))
        self.visible_points_label.setText(f"Points: {max(visible_counts, default=0):,}")
        self.downsample_ratio_label.setText(
            f"Downsample: {_format_downsample_ratio(max(downsample_ratios, default=1.0))}"
        )
        self.graph.update()

    def _read_curve_data(self, label: str, start_time: float, end_time: float) -> int:
        curve = self._curves[label]
        visible_samples, x_values, y_values = self._series[label].read_visible_samples(
            start_time, end_time, self._bucket_count_for_series(label),
            raw_point_limit=self.raw_point_limits[curve.style],
        )
        curve.set_data(*_prepare_plot_arrays(x_values, y_values))
        return visible_samples

    def _bucket_count_for_series(self, _label: str) -> int:
        return max(1, self.graph.plot_width() // 4)

    def resizeEvent(self, event):
        self._has_pending_refresh = True
        self.time_axis_label.update()
        super().resizeEvent(event)

    def closeEvent(self, event) -> None:
        self._timer.stop()
        self.clear_selection()
        for series in self._series.values():
            series.close()
        self._series.clear()
        super().closeEvent(event)


def _value_range(values: np.ndarray) -> tuple[float, float]:
    if not len(values):
        return -1.0, 1.0
    minimum, maximum = float(values.min()), float(values.max())
    padding = max(0.5, abs(minimum) * 0.05) if minimum == maximum else (maximum - minimum) * 0.05
    return minimum - padding, maximum + padding


def _nonnegative_time_range(start_time: float, end_time: float) -> tuple[float, float]:
    span = max(1e-9, end_time - start_time)
    if start_time < 0:
        return 0.0, span
    return start_time, start_time + span


def _format_axis_value(value: float) -> str:
    if abs(value) < 1e-9:
        return "0"
    absolute = abs(value)
    return f"{value:.2e}" if absolute >= 100_000 or (absolute and absolute < 0.001) else f"{value:.4g}"


def _format_time_value(value: float, visible_span: float) -> str:
    """Format elapsed seconds without switching to scientific notation."""
    tick_step = abs(visible_span) / 4
    if tick_step >= 10:
        decimal_places = 0
    elif tick_step >= 1:
        decimal_places = 1
    elif tick_step >= 0.1:
        decimal_places = 2
    elif tick_step >= 0.01:
        decimal_places = 3
    else:
        decimal_places = 6
    text = f"{value:,.{decimal_places}f}"
    if decimal_places:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "-0.0") else text




def _create_polygon(x_values: np.ndarray, y_values: np.ndarray) -> QPolygonF:
    """Build a Qt-owned polygon through Qt's binary stream format."""
    # Qt's polygon stream encodes a count, then big-endian float64 (x, y) pairs.
    coordinates = np.empty((len(x_values), 2), dtype='>f8')
    coordinates[:, 0], coordinates[:, 1] = x_values, y_values
    data = QByteArray()
    stream = QDataStream(data, QIODevice.OpenModeFlag.ReadWrite)
    stream.writeUInt32(len(x_values))
    stream.writeRawData(coordinates.tobytes())
    stream.device().seek(0)
    points = QPolygonF()
    stream >> points
    return points


def _prepare_plot_arrays(x_values, y_values) -> tuple[np.ndarray, np.ndarray]:
    count = min(len(x_values), len(y_values))
    x = np.asarray(x_values, dtype=np.float64)[:count]
    y = np.asarray(y_values, dtype=np.float64)[:count]
    finite = np.isfinite(x) & np.isfinite(y)
    if not finite.all():
        x, y = x[finite], y[finite]
    return np.ascontiguousarray(x), np.ascontiguousarray(y)


def _downsample_ratio(raw_point_count: int, plotted_point_count: int) -> float:
    return max(1.0, raw_point_count / plotted_point_count) if raw_point_count > 0 and plotted_point_count > 0 else 1.0


def _format_downsample_ratio(value: float) -> str:
    if value <= 1:
        return "1:1"
    return f"{value:.1f}:1" if value < 10 else f"{value:,.0f}:1"
