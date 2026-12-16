"""
Endpoint image widgets (en face and cross-section) built on `UCDNumpyImageWidget`.

Adapted from `vortex_tools/ui/display.py` in vortex-tools (BSD-3-Clause, Copyright (c) 2024,
University of Michigan; see LICENSE in this folder), via the UC Davis fork at commit c4050e4.
Upstream chooses the image backend at import time; here the base class is always
`UCDNumpyImageWidget`. `RasterEnFaceWidget` also draws a line at the leading edge of the scan.
"""

import numpy
from qtpy.QtCore import QLineF, QPointF
from qtpy.QtGui import QColor, QPen

from ucdplots.imagewidget import UCDNumpyImageWidget

try:
    import cupy
except ImportError:
    # allow CPU-only acquisitions to use widgets without installing CuPy
    class cupy:  # type: ignore[no-redef]
        ndarray: object


# kept under the upstream name: the endpoint widgets' base class
BackendImageWidget = UCDNumpyImageWidget
Scaling = BackendImageWidget.Scaling
Sizing = BackendImageWidget.Sizing

__all__ = [
    "BackendImageWidget",
    "EndpointImageWidget",
    "EnFaceImageWidget",
    "RasterEnFaceWidget",
    "RadialEnFaceWidget",
    "SpiralEnFaceWidget",
    "CrossSectionImageWidget",
    "Scaling",
    "Sizing",
]


class EndpointImageWidget(BackendImageWidget):
    def __init__(self, endpoint, *args, **kwargs):
        kwargs.setdefault("range", [0, 40])
        kwargs.setdefault("scaling", BackendImageWidget.Scaling.Absolute)
        self.section = kwargs.pop("section", None)

        super().__init__(*args, **kwargs)
        self._endpoint = endpoint

        self._bscan_idxs: set[int] = set()
        self._last_bscan_idx: int | None = None
        self._previous_last_bscan_idx: int | None = (
            None  # previous line drawn - for drawing leading edge in raster en face
        )

        # trigger first refresh
        if self._endpoint.tensor.shape:
            self.notify_all()

    def notify_all(self):
        self.notify_segments(list(range(self._endpoint.tensor.shape[0])))

    def notify_segments(self, bscan_idxs: list[int]):
        if bscan_idxs:
            self._bscan_idxs.update(bscan_idxs)
            self._previous_last_bscan_idx = self._last_bscan_idx
            self._last_bscan_idx = bscan_idxs[-1]
            self.update()


class EnFaceImageWidget(EndpointImageWidget):
    def paintEvent(self, e):
        # create a buffer for whole image
        if self.data is None or self.data.shape != self._image_shape():
            self.data = numpy.zeros(self._image_shape(), dtype=self._endpoint.tensor.dtype)

        # update the new segments
        if self._bscan_idxs:
            # consume update list
            idxs = sorted(self._bscan_idxs)
            self._bscan_idxs.clear()

            # perform the update
            self._update_image(idxs)
            self.invalidate()

        # actually draw
        super().paintEvent(e)

    def _image_shape(self):
        return tuple(self._endpoint.tensor.shape[:2])

    def _apply_sectioning(self, vol):
        if self.section is None:
            return vol
        else:
            return vol[..., slice(*self.section)]

    def _update_image(self, bscan_idxs):
        with self._endpoint.tensor as volume:
            if isinstance(volume, cupy.ndarray):
                with self._endpoint.stream:
                    self.data = self._apply_sectioning(volume).max(axis=2).get()
                self._endpoint.stream.synchronize()
            else:
                self.data = self._apply_sectioning(volume).max(axis=2)

    def _make_additional_stats(self) -> list[str]:
        lines = super()._make_additional_stats()
        lines.append(f"Section: {self.section}")
        return lines


class RasterEnFaceWidget(EnFaceImageWidget):
    def __init__(self, *args, **kwargs):
        title = kwargs.pop("title", "Raster En Face")

        super().__init__(*args, **kwargs)

        self.setWindowTitle(title)

    def _update_image(self, bscan_idxs):
        with self._endpoint.tensor as volume:
            bscan_idxs = [i for i in bscan_idxs if i < volume.shape[0]]
            if isinstance(volume, cupy.ndarray):
                with self._endpoint.stream:
                    self.data[bscan_idxs, ...] = self._apply_sectioning(volume)[bscan_idxs, ...].max(axis=2).get()
                self._endpoint.stream.synchronize()
            else:
                self.data[bscan_idxs, ...] = self._apply_sectioning(volume)[bscan_idxs, ...].max(axis=2)

    def _draw_extra_lines(self, painter):
        super()._draw_extra_lines(painter)
        # line along the previously drawn B-scan: the leading edge of the scan
        if self._previous_last_bscan_idx is not None:
            p0 = QPointF(0, self._previous_last_bscan_idx)
            p1 = QPointF(self._image_shape()[1] - 1, self._previous_last_bscan_idx)
            (pp0y, pp0x) = self._map_data_to_window(p0)
            (pp1y, pp1x) = self._map_data_to_window(p1)
            painter.setPen(QPen(QColor(255, 255, 255)))
            painter.drawLine(QLineF(pp0x, pp0y, pp1x, pp1y))


class RadialEnFaceWidget(EnFaceImageWidget):
    def __init__(self, *args, **kwargs):
        title = kwargs.pop("title", "Radial En Face")

        super().__init__(*args, **kwargs)

        self.setWindowTitle(title)


class SpiralEnFaceWidget(EnFaceImageWidget):
    def __init__(self, *args, **kwargs):
        title = kwargs.pop("title", "Spiral En Face")

        super().__init__(*args, **kwargs)

        self.setWindowTitle(title)


class CrossSectionImageWidget(EndpointImageWidget):
    def __init__(self, *args, **kwargs):
        self.fixed = kwargs.pop("fixed", None)

        self._downsample = kwargs.pop("downsample", None)
        if self._downsample is not None:
            self._downsample = numpy.asanyarray(self._downsample, int)

        title = kwargs.pop("title", "Cross-Section")

        super().__init__(*args, **kwargs)

        self.setWindowTitle(title)

    def _image_shape(self):
        shape = super()._image_shape()

        if self._downsample is not None:
            shape = list(shape / self._downsample)

        if self.section is not None:
            # TODO: there is likely a faster way to compute this but this is robust
            shape = [list(range(shape[0]))[slice(*self.section)]] + shape[1:]

        return tuple(shape)

    def _apply_sectioning(self, bscan):
        if self.section is None:
            return bscan
        else:
            return bscan[slice(*self.section)]

    def _apply_downsampling(self, a):
        if self._downsample is None:
            return a
        else:
            ds = self._downsample
            return (
                a.reshape((a.shape[0] // ds[0], ds[0], a.shape[1] // ds[1], ds[1]))
                .swapaxes(1, 2)
                .reshape((a.shape[0] // ds[0], a.shape[1] // ds[1], -1))
                .mean(axis=-1)
            )

    def paintEvent(self, e):
        idx = None

        # check if a new segment is ready to display
        if self.fixed is None:
            idx = self._last_bscan_idx
        elif self.fixed in self._bscan_idxs:
            idx = self.fixed

        # reset for next update
        self._bscan_idxs.clear()
        self._last_bscan_idx = None

        # update the new segment
        if idx is not None:
            with self._endpoint.tensor as volume:
                if isinstance(volume, cupy.ndarray):
                    # asynchronous on GPU
                    with self._endpoint.stream:
                        self.data = self._apply_sectioning(self._apply_downsampling(volume[idx].T)).get()
                    self._endpoint.stream.synchronize()
                else:
                    self.data = self._apply_sectioning(self._apply_downsampling(volume[idx].T))

        # actually draw
        super().paintEvent(e)

    def _make_additional_stats(self) -> list[str]:
        lines = super()._make_additional_stats()
        lines.append(f"Downsample: {self._downsample}")
        lines.append(f"Section: {self.section}")
        return lines
