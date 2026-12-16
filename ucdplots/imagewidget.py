"""
`UCDNumpyImageWidget`: a Qt widget that displays a numpy array as a color-mapped image, with
keyboard contrast control, percentile auto-contrast, a depth slab, and key help.

Adapted from `vortex_tools/ui/backend/qt.py` in vortex-tools (BSD-3-Clause, Copyright (c) 2024,
University of Michigan; see LICENSE in this folder), via the UC Davis fork
(`vortex_tools/ui/backend/ucdqt.py`, commit c4050e4). It builds on `BaseImageWidget` from the
official vortex_oct_tools package.
"""

import logging
from collections.abc import Iterable
from enum import Enum, IntFlag
from math import ceil, floor
from pathlib import Path
from warnings import catch_warnings, simplefilter, warn

import numpy as np
from qtpy.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from qtpy.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontMetricsF,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
    QTransform,
    QWheelEvent,
)
from qtpy.QtWidgets import QFileDialog, QWidget
from vortex_tools.ui.backend.base import BaseImageWidget

from ucdplots.keyhelp import KeyHelp, KeyHelpMixin

_logger = logging.getLogger(__name__)

__all__ = ["UCDNumpyImageWidget", "image_histogram", "histogram_percentiles"]


def image_histogram(data: np.ndarray | None, bins: int = 256) -> tuple[np.ndarray, np.ndarray] | None:
    """
    Histogram of an image's values.

    For int8 data (the device A-scan endpoints) this is an exact one-bin-per-value histogram
    computed with `np.bincount`. For other dtypes it is `np.histogram` over the finite values.

    Returns `(edges, counts)`, where `edges` has one more element than `counts`, or `None`
    if there is no usable data.
    """
    if data is None or data.size == 0:
        return None

    if data.dtype == np.int8:
        counts = np.bincount(data.ravel().astype(np.int16) + 128, minlength=256)
        edges = np.arange(-128, 129, dtype=np.float64) - 0.5
        return (edges, counts)

    values = data.ravel()
    if np.issubdtype(values.dtype, np.floating):
        values = values[np.isfinite(values)]
    if values.size == 0:
        return None
    (counts, edges) = np.histogram(values, bins=bins)
    return (edges, counts)


def histogram_percentiles(edges: np.ndarray, counts: np.ndarray, lo: float, hi: float) -> tuple[float, float] | None:
    """
    Approximate the `lo` and `hi` percentiles (in [0, 100]) from a histogram.

    Each percentile is the center of the first bin at which the cumulative count reaches it.
    This is O(bins), much cheaper than `np.percentile` on the full image.

    Returns `None` if the histogram is empty.
    """
    total = counts.sum()
    if total <= 0:
        return None
    cdf = np.cumsum(counts) / total
    centers = 0.5 * (edges[:-1] + edges[1:])
    i_lo = int(np.searchsorted(cdf, lo / 100.0, side="left"))
    i_hi = int(np.searchsorted(cdf, hi / 100.0, side="left"))
    i_lo = min(max(i_lo, 0), len(centers) - 1)
    i_hi = min(max(i_hi, 0), len(centers) - 1)
    return (float(centers[i_lo]), float(centers[i_hi]))


class PlotCmdStates(Enum):
    NOTHING = 1
    PLACING_FIRST_SLICE = 2
    PLACING_SECOND_SLICE = 3
    MOVING_SLICE = 5


class UCDNumpyImageWidget(KeyHelpMixin, BaseImageWidget, QWidget):
    class Scaling(Enum):
        Absolute = 0
        Relative = 1
        Percentile = 2

    class Sizing(Enum):
        Fixed = 0
        Fit = 1
        Stretch = 2

    class Flip(IntFlag):
        Horizontal = 2**0
        Vertical = 2**1

    # display range, set by BaseImageWidget; kept as a list so it can be modified in place
    _range: list[float]

    __safe_update = Signal(bool, name="request_update")
    # emitted with the depth slab's data rows (r0, r1), end exclusive, when it is placed or moved
    __new_slice_signal = Signal(float, float, name="new_slice")
    # emitted when the slab is removed (Home, or clear_slab())
    __slice_cleared_signal = Signal(name="slice_cleared")

    def __init__(self, *args, **kwargs):
        """
        Efficiently display a Numpy array as a color-mapped image.

        Set the displayed array using the `data` property.
        The array may be edited in-place.
        Call `invalidate()` to request regeneration of the display image when editing the array in place.

        transform `QTransform`: `None`
            Transformation to apply to the displayed image.
            The origin is the center of the display.
            This transformation is applied after the image has been initially scaled.
        scaling `Scaling`: `Relative`
            Interpretation of range.
            `Absolute` indicates fixed values.
            `Relative` indicates values relative to the range of the input data as a ratio in [0, 1].
            `Percentile` indicates percentiles of the input data as a ratio in [0, 1].
        sizing `Iterable[Sizing]`: [`Fit`, `Fit`]
            Control sizing of image within widget in the horizontal and vertical directions, respectively.
            `Fixed` does not scale with the display.
            `Stretch` fills the direction with the image.
            `Fit` uses the largest length of that dimension while respecting the other settings.
        pan `Tuple[float, float]`: `(0, 0)`
            Offset in pixels of the image center from the center of the widget.
        angle `float`: `0`
            Angle in degrees of rotation about the image center.
        zoom `float`: `1`
            Scale factor of the image.
        flip `Flip`: 0
            Flags to control horizontal or vertical flipping of the image.
        cursor_width_hint `int`: `16`
            The assumed size of the cursor in pixels if it cannot be obtained programmatically.
        angle_key_step `float`: `30`
            Degrees to rotate per key press.
        angle_mouse_step `float`: `0.2`
            Degrees per pixel of mouse movement.
        zoom_key_step `float`: `0.1`
            Relative zoom factor per key press.
        zoom_mouse_step `float`: `0.001`
            Relative zoom factor per wheel step.
        range_step `int`: `1`
            Value to adjust range bounds per key press.
        auto_percentiles `Tuple[float, float]`: `(1.0, 99.5)`
            Lower and upper percentiles (in [0, 100]) used by percentile auto-contrast.
        auto_contrast `bool`: `False`
            Continuous auto-contrast: set the range to `auto_percentiles` of the current image
            every time the image is redrawn. Only applies with `Scaling.Absolute`. Note that an
            en face image starts as zeros, so the percentiles are biased until a full volume
            has been displayed.

        Keys for contrast: `[ -` lower/raise the minimum, `] =` lower/raise the maximum,
        `Y`/`A` fit min/max, `P` fit percentiles once, `C` toggle continuous auto-contrast.
        Any manual range change turns continuous auto-contrast off.
        """

        self._transform = kwargs.pop("transform", None)
        if not self._transform:
            self._transform = QTransform()

        self._range_mode: UCDNumpyImageWidget.Scaling = kwargs.pop("scaling", UCDNumpyImageWidget.Scaling.Absolute)
        self._size_mode: Iterable[UCDNumpyImageWidget.Sizing] = kwargs.pop(
            "sizing", [UCDNumpyImageWidget.Sizing.Fit, UCDNumpyImageWidget.Sizing.Fit]
        )

        self._statistics: bool = kwargs.pop("statistics", False)

        self._pan: list[float] = list(kwargs.pop("pan", (0, 0)))
        self._angle: float = kwargs.pop("angle", 0)
        self._zoom: float = kwargs.pop("zoom", 1)
        self._flip: int = kwargs.pop("flip", 0)

        self._cursor_width_hint: int = kwargs.pop("cursor_width_hint", 16)

        self._enable_keyboard: bool = kwargs.pop("enable_keyboard", True)

        self._angle_key_step: float = kwargs.pop("angle_key_step", 30)
        self._angle_mouse_step: float = kwargs.pop("angle_mouse_step", 0.2)
        self._zoom_key_step: float = kwargs.pop("zoom_key_step", 0.1)
        self._zoom_mouse_step: float = kwargs.pop("zoom_mouse_step", 0.001)

        self._range_step: int = kwargs.pop("range_step", 1)

        self._auto_percentiles: tuple[float, float] = tuple(kwargs.pop("auto_percentiles", (1.0, 99.5)))
        self._auto_contrast: bool = kwargs.pop("auto_contrast", False)

        self._vmin = 0
        self._vmax = 0

        self.__pixmap: QPixmap | None = None
        self.__pixmap_draw_rect: QRectF | None = None

        super().__init__(*args, **kwargs)

        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

        self.__safe_update.connect(self.update)
        self.update(safe=True)

        self._mouse_down_position: QPoint | None = None
        self._mouse_down_pan: tuple[float, float] | None = None
        self._mouse_down_angle: float | None = None

        self._cmdstate = PlotCmdStates.NOTHING
        # The depth slab, as data rows [r0, r1) with r0 < r1. Stored in data rows, not window
        # pixels, so the lines stay on the slab when the view is zoomed, panned or resized.
        self._slice_rows: list[int] = []
        self._has_slice = False
        self._maybe_slice_first_y = 0  # window y of the first click while placing
        self._editslice_index = 0
        self._placing_slice_color = QColor(255, 0, 0)
        self._placed_slice_color = QColor(0, 255, 0)

        self.setMouseTracking(True)

    def paintEvent(self, e: QPaintEvent) -> None:

        mouse: QPoint = QPoint(self.mapFromGlobal(QCursor.pos()))

        painter = QPainter(self)

        # background
        super().paintEvent(e)

        # foreground
        if self.pixmap:
            self._draw_image(painter)

        self._draw_extra_lines(painter)

        if self._debug or self._statistics:
            self._draw_stats(painter)

        # slice lines: lines being placed or moved follow the mouse (window coordinates); placed
        # lines are drawn from their data rows
        if self._cmdstate == PlotCmdStates.PLACING_FIRST_SLICE:
            self._draw_window_line(painter, mouse.y(), self._placing_slice_color)
        elif self._cmdstate == PlotCmdStates.PLACING_SECOND_SLICE:
            self._draw_window_line(painter, mouse.y(), self._placing_slice_color)
            self._draw_window_line(painter, self._maybe_slice_first_y, self._placing_slice_color)
        elif self._cmdstate == PlotCmdStates.MOVING_SLICE:
            # the line that isn't being moved, then the moving one
            self._draw_row_line(painter, self._slice_rows[1 - self._editslice_index], self._placed_slice_color)
            self._draw_window_line(painter, mouse.y(), self._placing_slice_color)
        elif self._cmdstate == PlotCmdStates.NOTHING and self._has_slice:
            for row in self._slice_rows:
                self._draw_row_line(painter, row, self._placed_slice_color)

        badges = []
        if self._auto_contrast and self._range_mode == UCDNumpyImageWidget.Scaling.Absolute:
            badges.append("AUTO")
        if self._has_slice:
            badges.append(f"depth {self._slice_rows[0]}-{self._slice_rows[1]}")
        self._draw_badges(painter, badges)

        painter.end()

    def _draw_window_line(self, painter: QPainter, y: float, color: QColor) -> None:
        """Horizontal line across the widget at window y."""
        painter.save()
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.setPen(QPen(color))
        painter.drawLine(QPointF(0, y), QPointF(self.width(), y))
        painter.restore()

    def _draw_row_line(self, painter: QPainter, row: float, color: QColor) -> None:
        """Line along data row `row` (its top edge) across the image, through the current view."""
        if self.data is None:
            return
        (y0, x0) = self._map_data_to_window(QPointF(0, row))
        (y1, x1) = self._map_data_to_window(QPointF(self.data.shape[1], row))
        painter.save()
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.setPen(QPen(color))
        painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))
        painter.restore()

    def _row_window_y(self, row: float) -> float:
        """Window y of data row `row` at the image's horizontal center."""
        (y, _) = self._map_data_to_window(QPointF(self.data.shape[1] / 2, row))
        return y

    def _window_y_row(self, y: float) -> int:
        """Data row at window y (at the widget's horizontal center), clamped to the image rows."""
        (row, _) = self._map_window_to_data(QPointF(self.width() / 2, y))
        return int(np.clip(row, 0, self.data.shape[0]))

    def _set_slab(self, a: int, b: int) -> None:
        """Set the slab from two rows in either order, and emit new_slice."""
        (r0, r1) = (min(a, b), max(a, b))
        if r1 == r0:
            # a zero-height slab: widen by one row, staying inside the image
            if r1 < self.data.shape[0]:
                r1 += 1
            else:
                r0 -= 1
        self._slice_rows = [r0, r1]
        self._has_slice = True
        _logger.debug("slab set to rows %d-%d", r0, r1)
        self.__new_slice_signal.emit(r0, r1)

    @property
    def slab(self) -> tuple[int, int] | None:
        """The depth slab as data rows `(r0, r1)` (end exclusive), or `None`."""
        if not self._has_slice:
            return None
        return (self._slice_rows[0], self._slice_rows[1])

    def clear_slab(self) -> None:
        """Remove the slab (and its lines), emitting slice_cleared if there was one."""
        had = self._has_slice
        self._has_slice = False
        self._slice_rows = []
        self._cmdstate = PlotCmdStates.NOTHING
        self.update()
        if had:
            self.__slice_cleared_signal.emit()

    def _draw_badges(self, painter: QPainter, texts: list[str]) -> None:
        """Draw small labels stacked in the top-right corner (e.g. AUTO, the depth slab)."""
        if not texts:
            return
        painter.save()
        # the slice lines switch to Source composition; badges must blend normally
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

        font = QFont(self._overlay_font)
        font.setBold(True)
        painter.setFont(font)
        metrics = QFontMetricsF(font)

        (pad, margin, gap) = (4, 6, 4)
        top = margin
        for text in texts:
            width = metrics.horizontalAdvance(text) + 2 * pad
            height = metrics.height() + 2 * pad
            rect = QRectF(self.width() - margin - width, top, width, height)

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(0, 0, 0, 160))
            painter.drawRoundedRect(rect, 3, 3)
            painter.setPen(QPen(QColor(255, 200, 0)))
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), text)
            top += height + gap

        painter.restore()

    def _key_help(self) -> list[KeyHelp]:
        """Keys handled by `keyPressEvent`, for the key help overlay and status-bar summary."""
        if not self._enable_keyboard:
            return []
        step = f"{self._range_step:g}"
        (plo, phi) = self._auto_percentiles
        return [
            KeyHelp("[ / -", f"Lower / raise the display minimum by {step}", "[ - ] = range"),
            KeyHelp("] / =", f"Lower / raise the display maximum by {step}"),
            KeyHelp("Y or A", "Fit the range to the image minimum and maximum"),
            KeyHelp("P", f"Fit the range to the p{plo:g}-p{phi:g} percentiles of the image", "P auto"),
            KeyHelp("C", "Continuous auto-contrast on/off (manual range changes turn it off)", "C continuous"),
            KeyHelp("Z / Shift+Z", "Zoom in / out (mouse wheel also zooms)", "Z zoom"),
            KeyHelp("R / Shift+R", f"Rotate by +/- {self._angle_key_step:g} degrees"),
            KeyHelp("F / Shift+F", "Cycle image flips"),
            KeyHelp("Home", "Reset zoom, rotation and flip, and clear the depth slab"),
            KeyHelp(
                "S",
                "Choose a depth slab: left-click its two edges; click near an edge, then click again, to move it; right-click cancels",
                "S slab",
            ),
            KeyHelp("E", "Export the displayed image to a file"),
        ]

    def keyPressEvent(self, e: QKeyEvent) -> None:
        if self.handle_key_help(e):
            # the key showed or hid the help; don't also act on it or pass it to the parent
            self.update(safe=True)
            return

        if self._enable_keyboard:
            shift = (e.modifiers() & Qt.KeyboardModifier.ShiftModifier) == Qt.KeyboardModifier.ShiftModifier
            sign = 1 if not shift else -1

            # display transform
            if e.key() == Qt.Key.Key_R:
                self._angle += sign * self._angle_key_step
                self.invalidate()
            elif e.key() == Qt.Key.Key_F:
                self._flip += sign
                self.invalidate()
            elif e.key() == Qt.Key.Key_Z:
                if shift:
                    factor = 1 - self._zoom_key_step
                else:
                    factor = 1 + self._zoom_key_step
                self._zoom *= factor
                self._pan = [self._pan[0] * factor, self._pan[1] * factor]
                self.invalidate()

            # display range (manual changes turn continuous auto-contrast off)
            elif e.key() == Qt.Key.Key_BracketLeft:
                self._auto_contrast = False
                self._ensure_mutable_range()
                self._range[0] -= self._range_step
                self.invalidate()
            elif e.key() == Qt.Key.Key_Minus:
                self._auto_contrast = False
                self._ensure_mutable_range()
                self._range[0] += self._range_step
                self.invalidate()
            elif e.key() == Qt.Key.Key_BracketRight:
                self._auto_contrast = False
                self._ensure_mutable_range()
                self._range[1] -= self._range_step
                self.invalidate()
            elif e.key() == Qt.Key.Key_Equal:
                self._auto_contrast = False
                self._ensure_mutable_range()
                self._range[1] += self._range_step
                self.invalidate()
            elif e.key() in (Qt.Key.Key_Y, Qt.Key.Key_A):
                # fit the range to the current image (sets range, invalidates and updates)
                self._auto_contrast = False
                self.autorange()
            elif e.key() == Qt.Key.Key_P:
                # fit the range to percentiles of the current image, once
                self._auto_contrast = False
                self.autorange_percentile()
            elif e.key() == Qt.Key.Key_C:
                # toggle continuous percentile auto-contrast
                self.auto_contrast = not self._auto_contrast

            # export image
            elif e.key() == Qt.Key.Key_E:
                if self.pixmap:
                    (path, _) = QFileDialog.getSaveFileName(
                        self,
                        f"Export {self.windowTitle()}...",
                        Path().as_posix(),
                        "Images (*.png *.jpg *.gif *.bmp *.tiff *.webp)",
                    )
                    if path:
                        self.pixmap.save(path, quality=100)

            # display reset
            elif e.key() == Qt.Key.Key_Home:
                self._angle = 0
                self._flip = 0
                self._zoom = 1
                self._pan = [0, 0]
                # also removes the depth slab, telling listeners (en face, traces) to drop it
                self.clear_slab()

                self.invalidate()

            elif e.key() == Qt.Key.Key_S:
                if self._cmdstate == PlotCmdStates.NOTHING:
                    self._cmdstate = PlotCmdStates.PLACING_FIRST_SLICE
                    _logger.debug("keyPress - slice placement started")

            e.accept()

        super().keyPressEvent(e)
        self.update(safe=True)

    def mousePressEvent(self, e: QMouseEvent) -> None:
        # right button is reset/quit command
        if e.buttons() & Qt.MouseButton.RightButton:
            _logger.debug("mousePressEvent = right button")
            self._cmdstate = PlotCmdStates.NOTHING
        elif e.buttons() & Qt.MouseButton.LeftButton and self.data is not None:
            y = e.position().y()
            if self._cmdstate == PlotCmdStates.PLACING_FIRST_SLICE:
                _logger.debug("mousePressEvent = placing first slice")
                self._cmdstate = PlotCmdStates.PLACING_SECOND_SLICE
                self._maybe_slice_first_y = y
            elif self._cmdstate == PlotCmdStates.PLACING_SECOND_SLICE:
                # second line placed: the command is done
                self._cmdstate = PlotCmdStates.NOTHING
                self._set_slab(self._window_y_row(self._maybe_slice_first_y), self._window_y_row(y))
            elif self._cmdstate == PlotCmdStates.MOVING_SLICE:
                self._cmdstate = PlotCmdStates.NOTHING
                self._set_slab(self._slice_rows[1 - self._editslice_index], self._window_y_row(y))
            elif self._cmdstate == PlotCmdStates.NOTHING and self._has_slice:
                # clicking near a placed line starts moving it; the next click places it
                distances = [abs(y - self._row_window_y(row)) for row in self._slice_rows]
                nearest = int(np.argmin(distances))
                if distances[nearest] < 10:
                    _logger.debug("mousePressEvent = starting slice move")
                    self._editslice_index = nearest
                    self._cmdstate = PlotCmdStates.MOVING_SLICE

        e.accept()

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        if self._mouse_down_position:
            delta = e.position() - self._mouse_down_position

            if self._mouse_down_pan is not None:
                self._pan = [self._mouse_down_pan[0] + delta.x(), self._mouse_down_pan[1] + delta.y()]
                self.invalidate()
            if self._mouse_down_angle is not None:
                self._angle = self._mouse_down_angle + delta.y() * self._angle_mouse_step
                self.invalidate()

            e.accept()

        super().mouseMoveEvent(e)
        self.update(safe=True)

    def wheelEvent(self, e: QWheelEvent) -> None:
        delta = e.angleDelta().y()

        if delta >= 0:
            factor = (1 + self._zoom_mouse_step) ** delta
        else:
            factor = (1 - self._zoom_mouse_step) ** -delta
        self._zoom *= factor
        self._pan = [self._pan[0] * factor, self._pan[1] * factor]
        self.invalidate()

        e.accept()

        super().wheelEvent(e)
        self.update(safe=True)

    def invalidate(self) -> None:
        """
        Clear the cached image.
        This is required for changes to the underlying data buffer to display.
        """
        self.__pixmap = None
        self.__pixmap_draw_rect = None

    def update(self, safe=False) -> None:
        """
        Call `update()` through the signal/slot mechanism by default.
        This simplifies calling update from background threads.
        """
        if safe:
            super().update()
        else:
            self.__safe_update.emit(True)

    def autorange(self, margin: float = 0.1) -> tuple[float, float] | None:
        """
        Fit the display range to the current image.

        The new range is `[min - m, max + m]`, where `m = margin * (max - min)`. For a flat image
        (max == min), `m = margin * max(abs(max), 1)` so the range never has zero width.

        The range is used only when scaling is `Scaling.Absolute` (the default for the endpoint
        image widgets); `Relative` and `Percentile` scaling ignore it.

        Safe to call from any thread: the redraw is requested through the signal/slot mechanism.
        Pressing Y or A on the plot calls this with the default margin (when the keyboard is enabled).

        margin `float`: `0.1`
            Fraction of the data span added below the minimum and above the maximum.

        Returns the new `(min, max)` range, or `None` if there is no usable data yet.
        """
        data = self.data
        if data is None or data.size == 0:
            return None

        with catch_warnings():
            # all-NaN data warns and returns NaN; handled just below
            simplefilter("ignore", RuntimeWarning)
            lo = float(np.nanmin(data))
            hi = float(np.nanmax(data))
        if not (np.isfinite(lo) and np.isfinite(hi)):
            return None

        span = hi - lo
        pad = margin * span if span > 0 else margin * max(abs(hi), 1.0)

        # Plain floats in a list: _range is saved to JSON by applications and the range keys
        # ([ - ] =) modify _range[0] and _range[1] in place. The property setter invalidates
        # the cached pixmap.
        self.range = [lo - pad, hi + pad]
        self.update()
        return (self._range[0], self._range[1])

    def autorange_percentile(self, lo: float | None = None, hi: float | None = None) -> tuple[float, float] | None:
        """
        Fit the display range to percentiles of the current image.

        This is more robust than `autorange()` against speckle and hot pixels. The percentiles
        default to `auto_percentiles`. Like `autorange()`, the range is used only with
        `Scaling.Absolute`, and this is safe to call from any thread.
        Pressing P on the plot calls this with the default percentiles.

        lo, hi `float`: `None`
            Percentiles in [0, 100]. `None` uses the corresponding `auto_percentiles` value.

        Returns the new `(min, max)` range, or `None` if there is no usable data yet.
        """
        bounds = self._percentile_bounds(lo, hi)
        if bounds is None:
            return None
        self.range = [bounds[0], bounds[1]]
        self.update()
        return bounds

    def _percentile_bounds(self, lo: float | None = None, hi: float | None = None) -> tuple[float, float] | None:
        """Percentile bounds of the current image, widened so the range never has zero width."""
        if lo is None:
            lo = self._auto_percentiles[0]
        if hi is None:
            hi = self._auto_percentiles[1]

        hist = image_histogram(self.data)
        if hist is None:
            return None
        bounds = histogram_percentiles(hist[0], hist[1], lo, hi)
        if bounds is None:
            return None

        (vlo, vhi) = bounds
        if vhi <= vlo:
            # flat image (or percentiles in one bin): widen by one bin on each side
            width = float(hist[0][1] - hist[0][0]) if len(hist[0]) > 1 else 1.0
            (vlo, vhi) = (vlo - width, vhi + width)
        return (vlo, vhi)

    def _ensure_mutable_range(self) -> None:
        # the range keys and continuous auto-contrast modify _range in place; applications keep
        # a reference to it for saving settings, so only replace it when it can't be modified
        if not isinstance(self._range, list):
            self._range = [float(v) for v in self._range]

    @property
    def auto_contrast(self) -> bool:
        """Continuous percentile auto-contrast (see `auto_percentiles`)."""
        return self._auto_contrast

    @auto_contrast.setter
    def auto_contrast(self, value: bool):
        self._auto_contrast = bool(value)
        self.invalidate()
        self.update()

    @property
    def auto_percentiles(self) -> tuple[float, float]:
        """Lower and upper percentiles (in [0, 100]) used by `autorange_percentile()` and continuous auto-contrast."""
        return self._auto_percentiles

    @auto_percentiles.setter
    def auto_percentiles(self, value: Iterable[float]):
        (lo, hi) = (float(v) for v in value)
        if not (0 <= lo < hi <= 100):
            raise ValueError(f"invalid percentiles: {lo}, {hi}")
        self._auto_percentiles = (lo, hi)
        self.invalidate()
        self.update()

    @property
    def pixmap(self) -> QPixmap:
        """QPixmap representation of drawn image"""
        if self.__pixmap is None:
            self._make_and_cache_image()

        # get from cache
        return self.__pixmap

    def _draw_image(self, painter: QPainter) -> None:
        painter.save()
        painter.setTransform(self._make_draw_transform())
        try:
            painter.drawPixmap(self.__pixmap_draw_rect, self.pixmap, QRectF(self.pixmap.rect()))
        except TypeError:
            warn("unable to draw pixmap due to strange TypeError", stacklevel=2)
        painter.restore()

    def _draw_inverted_lines(self, painter: QPainter, point: QPointF, style: Qt.PenStyle | None = None) -> None:
        painter.save()
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Exclusion)
        pen = QPen(QColor(255, 255, 255))
        if style is not None:
            pen.setStyle(style)
        painter.setPen(pen)
        painter.drawLine(QPointF(0, point.y()), QPointF(self.width(), point.y()))
        painter.drawLine(QPointF(point.x(), 0), QPointF(point.x(), self.height()))
        painter.restore()

    def _draw_extra_lines(self, painter: QPainter) -> None:
        pass

    def _make_and_cache_image(self) -> None:
        if self.data is None:
            return

        shape = self.data.shape
        xform = self._make_draw_transform(shape)
        img_rect = QRectF(-shape[1] / 2, -shape[0] / 2, shape[1], shape[0])
        wnd_rect = xform.mapRect(img_rect)

        # clip to displayed region
        tl = wnd_rect.topLeft()
        br = wnd_rect.bottomRight()

        tl.setX(np.clip(tl.x(), 0, self.width()))
        tl.setY(np.clip(tl.y(), 0, self.height()))
        br.setX(np.clip(br.x(), 0, self.width()))
        br.setY(np.clip(br.y(), 0, self.height()))

        win_roi_rect = QRectF(tl, br)

        img_roi_rect = xform.inverted()[0].mapRect(win_roi_rect)
        img_roi_rect.translate(shape[1] / 2.0, shape[0] / 2.0)

        start = np.asanyarray(
            [
                np.clip(floor(img_roi_rect.topLeft().y()), 0, shape[0]),
                np.clip(floor(img_roi_rect.topLeft().x()), 0, shape[1]),
            ]
        )
        end = np.asanyarray(
            [
                np.clip(ceil(img_roi_rect.bottomRight().y()), 0, shape[0]),
                np.clip(ceil(img_roi_rect.bottomRight().x()), 0, shape[1]),
            ]
        )

        # check if nothing to draw
        if (end - start).min() <= 0 or win_roi_rect.width() <= 0 or win_roi_rect.width() <= 0:
            return

        # extract region of interest
        step = (end - start + 1) // np.asanyarray([win_roi_rect.height(), win_roi_rect.width()]).round().astype(int)
        step = np.where(step < 1, 1, step)
        data = self.data[start[0] : end[0] : step[0], start[1] : end[1] : step[1], ...]

        # determine scale bounds on full data
        if self._range_mode == UCDNumpyImageWidget.Scaling.Absolute:
            if self._auto_contrast:
                bounds = self._percentile_bounds()
                if bounds is not None:
                    # in place, so references held for saving settings see the new range
                    self._ensure_mutable_range()
                    (self._range[0], self._range[1]) = bounds
            (self._vmin, self._vmax) = self._range
        elif self._range_mode == UCDNumpyImageWidget.Scaling.Relative:
            self._vmin = self.data.min()
            self._vmax = self.data.max()
        elif self._range_mode == UCDNumpyImageWidget.Scaling.Percentile:
            (self._vmin, self._vmax) = np.percentile(self.data, self._range)
        else:
            raise ValueError(f"unknown data range mode: {self._range_mode}")

        # apply scale and colormap
        data = (data.astype(np.float32) - self._vmin) / (self._vmax - self._vmin)
        data = self._colormap(data, bytes=True)

        # determine image format
        data = np.squeeze(data)
        if data.ndim in [1, 2]:
            color = False
            alpha = False
        elif data.ndim == 3:
            color = data.shape[2] >= 3
            alpha = data.shape[2] in [2, 4]
        else:
            raise ValueError(f"invalid image dimensions: {data.ndim}")

        # match Qt optimized image format
        data = np.atleast_3d(data)
        if color:
            if alpha:
                # native format already
                pass
            else:
                data = np.concatenate((data, np.full(data.shape[:2], 255)))
        else:
            if alpha:
                data = np.take(data, [0, 0, 0, 1], axis=2)
            else:
                data = np.concatenate((data, data, data, np.full(data.shape[:2], 255)[..., None]))

        # convert to QImage
        self.__pixmap = QPixmap.fromImage(QImage(data, data.shape[1], data.shape[0], QImage.Format_RGBA8888))
        self.__pixmap_draw_rect = QRectF(QPointF(start[1], start[0]), QPointF(end[1], end[0])).translated(
            -shape[1] / 2, -shape[0] / 2
        )

    def _get_drawn_image_dimensions(self, shape: Iterable[int] | None = None) -> tuple[float, float]:
        """Determine the size of the image that will be drawn, given current widget
        size (self.width(), self.height()), sizing mode (self._size_mode), and image aspect ratio (self._aspect).
        If shape passed is None, then the current data shape is used.

        Args:
            shape (Optional[Iterable[int]], optional): _ription_. Defaults to None.

        Raises:
            ValueError: _description_
            ValueError: _description_

        Returns:
            Tuple[float, float]: (width, height) dimensions of the image that will be drawn in the widget, in pixels.
        """

        if shape is None:
            shape = self.data.shape
        (image_height, image_width) = shape

        (xs, ys) = self._size_mode

        if xs == UCDNumpyImageWidget.Sizing.Fixed:
            width = image_width
        elif xs == UCDNumpyImageWidget.Sizing.Stretch:
            width = self.width()
        elif xs == UCDNumpyImageWidget.Sizing.Fit:
            width = None
        else:
            raise ValueError(f"unknown size mode: {xs}")

        if ys == UCDNumpyImageWidget.Sizing.Fixed:
            height = image_height
        elif ys == UCDNumpyImageWidget.Sizing.Stretch:
            height = self.height()
        elif ys == UCDNumpyImageWidget.Sizing.Fit:
            height = None
        else:
            raise ValueError(f"unknown size mode: {ys}")

        if height and width:
            pass
        elif height:
            width = self._aspect * height
        elif width:
            height = width / self._aspect
        else:
            # fit image into widget
            s = min([self.width() / (image_height * self._aspect), self.height() / image_height])
            height = s * image_height
            width = self._aspect * height

        return (width, height)

    def _make_draw_transform(self, shape: Iterable[int] | None = None) -> QTransform:
        if shape is None:
            shape = self.data.shape
        (image_height, image_width) = shape

        xform = QTransform()

        def _sign(bit):
            return -1 if (self._flip & bit) else 1

        # start by drawing a 1x1 image in the widget center
        xform.translate(self.width() / 2 + self._pan[0], self.height() / 2 + self._pan[1])
        xform.rotate(self._angle)
        xform.scale(
            self._zoom * _sign(UCDNumpyImageWidget.Flip.Horizontal) / image_width,
            self._zoom * _sign(UCDNumpyImageWidget.Flip.Vertical) / image_height,
        )

        (width, height) = self._get_drawn_image_dimensions(shape)

        # scale up to actual display size
        xform.scale(width, height)

        # return composed with user transform
        return xform * self._transform

    def _make_additional_stats(self) -> list[str]:
        lines = []
        if self.__pixmap is None:
            lines += ["Image: None"]
        else:
            lines += [f"Image: {self.__pixmap.height()} x {self.__pixmap.width()}"]
        lines += [""]
        lines += [f"Range: {self._vmin} - {self._vmax}"]
        if self._auto_contrast:
            lines += [f"Auto: on (p{self._auto_percentiles[0]:g} - p{self._auto_percentiles[1]:g})"]
        else:
            lines += ["Auto: off"]
        lines += [f"Pan: ({self._pan[0]}, {self._pan[1]})"]
        lines += [f"Angle: {self._angle}"]
        lines += [f"Flip: {self._flip % 4}"]
        lines += [f"Zoom: {self._zoom:.2g}"]
        return lines

    def _make_window_transform(self) -> QTransform:
        xform = self._make_draw_transform()
        xform.translate(-self.data.shape[1] / 2, -self.data.shape[0] / 2)
        xform = xform.inverted()[0]
        return xform

    def _map_window_to_data(self, window_point: QPointF) -> QPointF:
        """Given a point in window coordinates, returns same point in data coordinates.

        Args:
            window_point (QPointF): Data point in window coordinates, where (0, 0) is the top-left of the widget and (width, height) is the bottom-right.

        Returns:
            QPointF: Data point in data coordinates.
        """
        image_point = self._make_window_transform().map(window_point)
        row = int(floor(image_point.y()))
        col = int(floor(image_point.x()))
        return (row, col)

    def _map_data_to_window(self, data_point: QPointF) -> tuple[float, float]:
        """Given a point in data coordinates, return the point in current window (widget, really) coords

        Args:
            data_point (QPointF): Point in data coordinates

        Returns:
            QPointF: Point in widget coords
        """

        # translate to data center before rotation and scaling, so that those operations are about the image center.
        shape = self.data.shape
        tr1 = QTransform()
        tr1.translate(-shape[1] / 2, -shape[0] / 2)

        # Rotation and scale
        (drawn_width, drawn_height) = self._get_drawn_image_dimensions(shape)
        tr2 = QTransform()
        tr2.rotate(self._angle)
        tr2.scale(
            self._zoom * (-1 if (self._flip & UCDNumpyImageWidget.Flip.Horizontal) else 1) * drawn_width / shape[1],
            self._zoom * (-1 if (self._flip & UCDNumpyImageWidget.Flip.Vertical) else 1) * drawn_height / shape[0],
        )

        # and translate to widget center
        tr3 = QTransform()
        tr3.translate(self.width() / 2 + self._pan[0], self.height() / 2 + self._pan[1])

        # Now build full transform.
        xf = tr1 * tr2 * tr3
        window_point = xf.map(data_point)
        return (window_point.y(), window_point.x())

    @property
    def flip(self) -> int:
        return self._flip

    @flip.setter
    def flip(self, value: Flip):
        self._flip = value
        self.update()

    @property
    def angle(self) -> float:
        return self._angle

    @angle.setter
    def angle(self, value: float):
        self._angle = value
        self.update()
