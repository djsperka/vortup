"""
Histogram contrast panel for the vortex-tools image widgets.

`ImageContrastPanel` wraps a `RasterEnFaceWidget` or `CrossSectionImageWidget` (any
`UCDNumpyImageWidget`) and adds a histogram strip beside it. The strip shows the histogram of
the displayed image with the current display range as a draggable region.

Keys, with the image (or the histogram) focused:
- H: show or hide the histogram.
- P: set the range to the percentiles of the current image, once.
- C: turn continuous percentile auto-contrast on or off.
- [ - ] = and Y/A: the existing manual range keys. These turn continuous auto-contrast off.
- ? or F1: list all of the image's keys, including H, over the image.

Dragging the region (or either edge) sets the range and turns continuous auto-contrast off.
The image widget handles P, C and the range keys. Unhandled keys propagate to this panel,
which handles H.
"""

import logging
from typing import Any

import numpy as np
import pyqtgraph as pg
from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QKeyEvent
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget
from vortex_tools.ui.backend.ucdqt import image_histogram
from vortex_tools.ui.keyhelp import KeyHelp

_HISTOGRAM_WIDTH = 140
_REFRESH_MS = 200


class ImageContrastPanel(QWidget):
    def __init__(self, image, parent: QWidget | None = None, histogram_visible: bool = False):
        """
        image: the image widget to wrap (`UCDNumpyImageWidget` subclass). It is reparented into this panel.
        histogram_visible: whether the histogram strip is shown initially.
        """
        super().__init__(parent)
        self._logger = logging.getLogger("ImageContrastPanel")
        self._image = image
        # H is handled here (it propagates from the image); list it in the image's key help
        self._image.extra_key_help.append(KeyHelp("H", "Show/hide the histogram beside the image", "H histogram"))

        # histogram plot: value on y (same axis direction as the range), log count on x
        self._plot = pg.PlotWidget()
        self._plot.setMenuEnabled(False)
        self._plot.hideButtons()
        self._plot.setMouseEnabled(x=False, y=True)
        self._plot.getPlotItem().hideAxis("bottom")
        self._plot.setToolTip(
            "Drag the shaded region or its edges to set the display range.\n"
            "Keys: H hide/show histogram, P percentile auto (once), C continuous auto,\n"
            "[ - ] = adjust min/max, Y/A fit min/max. Press ? on the image for all keys."
        )
        self._bars = pg.BarGraphItem(x0=[0], y=[0], height=[1], width=[0], brush=(150, 150, 200), pen=None)
        self._plot.addItem(self._bars)

        (lo, hi) = self._image_range()
        self._region = pg.LinearRegionItem(values=(lo, hi), orientation="horizontal", brush=(255, 200, 0, 50))
        self._region.setZValue(10)
        self._region.sigRegionChanged.connect(self._regionChanged)
        self._plot.addItem(self._region)

        self._label = QLabel()
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._side = QWidget()
        side_layout = QVBoxLayout()
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.addWidget(self._plot)
        side_layout.addWidget(self._label)
        self._side.setLayout(side_layout)
        self._side.setFixedWidth(_HISTOGRAM_WIDTH)
        self._side.setVisible(histogram_visible)

        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._image, stretch=1)
        layout.addWidget(self._side)
        self.setLayout(layout)

        # poll the image: the range is changed in place by keys, replaced by autorange and by
        # continuous auto-contrast, and assigned directly when settings are restored
        self._timer = QTimer(self)
        self._timer.setInterval(_REFRESH_MS)
        self._timer.timeout.connect(self._refresh)
        self._timer.start()

    @property
    def image(self):
        return self._image

    @property
    def histogram_visible(self) -> bool:
        return not self._side.isHidden()

    @histogram_visible.setter
    def histogram_visible(self, value: bool):
        self._side.setVisible(bool(value))
        if value:
            self._refresh()

    def getSettings(self, prefix: str) -> dict[str, Any]:
        """Settings for this panel and its image, keyed '<prefix>.range' etc."""
        return {
            f"{prefix}.range": [float(v) for v in self._image.range],
            f"{prefix}.auto": bool(self._image.auto_contrast),
            f"{prefix}.percentiles": list(self._image.auto_percentiles),
            f"{prefix}.hist": self.histogram_visible,
        }

    def applySettings(self, settings: dict[str, Any], prefix: str) -> None:
        """Restore settings saved by `getSettings` (missing keys are left at their defaults)."""
        if f"{prefix}.range" in settings:
            self._image.range = list(settings[f"{prefix}.range"])
        if f"{prefix}.percentiles" in settings:
            try:
                self._image.auto_percentiles = settings[f"{prefix}.percentiles"]
            except (TypeError, ValueError) as e:
                self._logger.warning("ignoring bad %s.percentiles setting: %s", prefix, e)
        if f"{prefix}.auto" in settings:
            self._image.auto_contrast = bool(settings[f"{prefix}.auto"])
        if f"{prefix}.hist" in settings:
            self.histogram_visible = bool(settings[f"{prefix}.hist"])
        self._refresh()

    def keyPressEvent(self, e: QKeyEvent) -> None:
        if e.key() == Qt.Key.Key_H:
            self.histogram_visible = not self.histogram_visible
            self._image.setFocus()
            e.accept()
        else:
            super().keyPressEvent(e)

    def _image_range(self) -> tuple[float, float]:
        r = self._image.range
        return (float(r[0]), float(r[1]))

    def _dragging(self) -> bool:
        return bool(self._region.moving or any(line.moving for line in self._region.lines))

    def _regionChanged(self) -> None:
        # only reached for user changes: programmatic updates block signals
        (lo, hi) = self._region.getRegion()
        self._image.auto_contrast = False
        self._image.range = [float(lo), float(hi)]
        self._image.update()
        self._updateLabel()

    def _refresh(self) -> None:
        if not self.histogram_visible or not self.isVisible():
            return

        (lo, hi) = self._image_range()
        dragging = self._dragging()

        # follow range changes made elsewhere (keys, auto-contrast, settings)
        if not dragging and not np.allclose(self._region.getRegion(), (lo, hi)):
            self._region.blockSignals(True)
            self._region.setRegion((lo, hi))
            self._region.blockSignals(False)

        hist = image_histogram(self._image.data)
        if hist is not None:
            (edges, counts) = hist
            widths = np.log10(counts.astype(np.float64) + 1)
            centers = 0.5 * (edges[:-1] + edges[1:])
            self._bars.setOpts(x0=np.zeros_like(centers), y=centers, height=np.diff(edges), width=widths)

            if not dragging:
                # show the occupied part of the histogram plus the range
                nz = np.nonzero(counts)[0]
                if nz.size:
                    ylo = min(edges[nz[0]], lo)
                    yhi = max(edges[nz[-1] + 1], hi)
                    self._plot.setYRange(ylo, yhi, padding=0.05)
                self._plot.setXRange(0, max(float(widths.max()), 1.0), padding=0)

        self._updateLabel()

    def _updateLabel(self) -> None:
        (lo, hi) = self._image_range()
        text = f"{lo:.4g} / {hi:.4g}"
        if self._image.auto_contrast:
            (plo, phi) = self._image.auto_percentiles
            text += f"\nAUTO p{plo:g}-p{phi:g}"
        self._label.setText(text)
