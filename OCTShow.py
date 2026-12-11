"""
OCTShow: view a volume saved by OCTUi.

OCTUi saves raw spectra (uint16, shape (volumes, bscans, ascans, samples, 1)) to
<data root>/<date>/<timestamp>.npy, with the params used at the time in <timestamp>.conf. This
app processes one volume with the same vortex CUDAProcessor settings as the engine, so the images
match what OCTUi displayed, and shows the en face and a cross-section side by side using the same
widgets as OCTUi (RasterEnFaceWidget, CrossSectionImageWidget, ImageContrastPanel).

Choose the cross-section b-scan by clicking or dragging on the en face (a yellow cursor line marks
it), with Up/Down on the en face, or with the slider. Press ? on either image for all keys.

    python OCTShow.py [file.npy] [--volume N] [--bscan N] [--config PATH] [--dispersion A B]

Without a file, a file dialog opens in the data folder from the OCTUi config.
"""

import logging
import sys
from argparse import ArgumentParser
from collections.abc import Callable
from math import ceil
from pathlib import Path

import cupy as cp
import matplotlib as mpl
import numpy as np
from platformdirs import user_data_dir
from PyQt5.QtCore import QPointF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QKeyEvent, QMouseEvent, QPainter, QPen
from PyQt5.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
from vortex import get_console_logger
from vortex.process import CUDAProcessor, CUDAProcessorConfig
from vortex_tools.ui.backend.ucdqt import PlotCmdStates
from vortex_tools.ui.display import CrossSectionImageWidget, RasterEnFaceWidget
from vortex_tools.ui.keyhelp import KeyHelp

from ImageContrastPanel import ImageContrastPanel
from OCTUiParams import OCTUiParams, default_config_path
from VtxBaseEngine import spectral_filter
from VtxEngineParams import VtxEngineParams

_logger = logging.getLogger("OCTShow")

# vortex log level for the processor: 3 = warn
_VORTEX_LOG_LEVEL = 3


# ---------------------------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------------------------


def process_volume(
    spectra: np.ndarray,
    dispersion: tuple[float, float],
    average_window: int,
    progress: Callable[[int, int], bool] | None = None,
) -> np.ndarray | None:
    """Process one volume of raw spectra into A-scans, as the engine does.

    spectra: uint16, shape (bscans, ascans, samples, 1). May be a memory map.
    dispersion, average_window: as in the engine (VtxBaseEngine), from the volume's .conf.
    progress: called as progress(done, total); return False to cancel.

    Returns int8 A-scans, shape (bscans, ascans, samples // 2): the half of each A-scan the
    live display keeps. Returns None if cancelled.
    """
    (bscans, ascans, samples, _) = spectra.shape

    cfg = CUDAProcessorConfig()
    cfg.samples_per_record = samples
    cfg.ascans_per_block = ascans  # one b-scan per block
    cfg.spectral_filter = spectral_filter(dispersion, samples)
    cfg.average_window = average_window
    processor = CUDAProcessor(get_console_logger("process", _VORTEX_LOG_LEVEL))
    processor.initialize(cfg)

    inp = cp.empty(processor.config.input_shape, cp.uint16)
    out = cp.empty(processor.config.output_shape, cp.int8)
    depth = samples // 2
    result = np.empty((bscans, ascans, depth), np.int8)

    # The live engine always has a full rolling average. Fill it first, discarding the output,
    # so the first b-scans aren't processed against an empty average.
    warmup = min(bscans, ceil(average_window / ascans)) if average_window > 0 else 0
    total = warmup + bscans
    for i in range(warmup):
        inp.set(np.ascontiguousarray(spectra[i]))
        processor.next(inp, out)
        if progress is not None and not progress(i + 1, total):
            return None

    for b in range(bscans):
        inp.set(np.ascontiguousarray(spectra[b]))
        processor.next(inp, out)
        result[b] = out[:, :depth, 0].get()
        if progress is not None and not progress(warmup + b + 1, total):
            return None

    return result


# ---------------------------------------------------------------------------------------------
# Widgets
# ---------------------------------------------------------------------------------------------


class _HostTensor:
    """Stands in for an endpoint tensor: `with tensor as volume:` gives the numpy volume."""

    def __init__(self, volume: np.ndarray):
        self.volume = volume

    @property
    def shape(self):
        return self.volume.shape

    @property
    def dtype(self):
        return self.volume.dtype

    def __enter__(self) -> np.ndarray:
        return self.volume

    def __exit__(self, *args) -> None:
        pass


class HostVolumeEndpoint:
    """Lets the vortex-tools endpoint image widgets display a processed volume held in memory.

    The widgets only use `endpoint.tensor` (and `endpoint.stream` for cupy arrays, never needed
    here).
    """

    def __init__(self, volume: np.ndarray):
        self.tensor = _HostTensor(volume)
        self.stream = None

    def set_volume(self, volume: np.ndarray) -> None:
        self.tensor.volume = volume


class CursorEnFaceWidget(RasterEnFaceWidget):
    """En face with a cursor line marking the b-scan shown in the cross-section.

    Left-click or drag to move the cursor (unless a slice command is active); Up/Down move it by
    one b-scan, Shift+Up/Down by ten. D restores the full depth after an S slab selection on the
    cross-section.
    """

    bscanSelected = pyqtSignal(int)
    fullDepthRequested = pyqtSignal()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cursor = 0
        self._dragging = False

    @property
    def cursor(self) -> int:
        return self._cursor

    def setBscanCursor(self, bscan: int) -> None:
        self._cursor = bscan
        self.update()

    def _bscan_count(self) -> int:
        return self._endpoint.tensor.shape[0]

    def _select(self, bscan: int) -> None:
        bscan = int(np.clip(bscan, 0, self._bscan_count() - 1))
        if bscan != self._cursor:
            self.setBscanCursor(bscan)
            self.bscanSelected.emit(bscan)

    def _select_at(self, e: QMouseEvent) -> None:
        if self.data is None:
            return
        (row, _) = self._map_window_to_data(e.localPos())
        self._select(row)

    def _key_help(self) -> list[KeyHelp]:
        return super()._key_help() + [
            KeyHelp("Click / drag", "Choose the b-scan shown in the cross-section", "click b-scan"),
            KeyHelp("Up / Down", "Previous / next b-scan (Shift: by 10)", "Up/Down b-scan"),
            KeyHelp("D", "Clear the depth slab chosen with S on the cross-section (as Home there does)"),
        ]

    def keyPressEvent(self, e: QKeyEvent) -> None:
        if not self.key_help_visible():
            step = 10 if e.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1
            if e.key() == Qt.Key.Key_Up:
                self._select(self._cursor - step)
                e.accept()
                return
            if e.key() == Qt.Key.Key_Down:
                self._select(self._cursor + step)
                e.accept()
                return
            if e.key() == Qt.Key.Key_D:
                self.fullDepthRequested.emit()
                e.accept()
                return
        super().keyPressEvent(e)

    def mousePressEvent(self, e: QMouseEvent) -> None:
        # the slice placement states use left clicks; only take them when no command is active
        if e.button() == Qt.MouseButton.LeftButton and self._cmdstate == PlotCmdStates.NOTHING:
            self.setFocus()
            self._dragging = True
            self._select_at(e)
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        # the widget grabs the mouse while the button is down, so the release always ends the drag
        if self._dragging:
            self._select_at(e)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e: QMouseEvent) -> None:
        self._dragging = False
        super().mouseReleaseEvent(e)

    def _draw_extra_lines(self, painter: QPainter) -> None:
        # replaces RasterEnFaceWidget's leading-edge line, which means nothing for a saved volume
        if self.data is None:
            return
        row = self._cursor + 0.5  # center of the b-scan's row
        (y0, x0) = self._map_data_to_window(QPointF(0, row))
        (y1, x1) = self._map_data_to_window(QPointF(self.data.shape[1], row))
        painter.save()
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        pen = QPen(QColor(255, 220, 0))
        pen.setWidth(1)
        painter.setPen(pen)
        painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))
        painter.restore()


# ---------------------------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------------------------


class OCTShowWindow(QMainWindow):
    def __init__(
        self,
        path: Path,
        spectra: np.ndarray,
        vtx: VtxEngineParams,
        settings: dict,
        scan_name: str,
        dispersion: tuple[float, float],
    ):
        """
        path: the .npy file (for the title).
        spectra: uint16, shape (volumes, bscans, ascans, samples, 1).
        vtx: engine params the volume was saved with (or a fallback).
        settings: plot settings for the volume's scan from its .conf ({} if none).
        scan_name: name of the scan the volume was saved with, for display.
        dispersion: dispersion to process with.
        """
        super().__init__()
        self._path = path
        self._spectra = spectra
        self._dispersion = dispersion
        self._average_window = 2 * vtx.ascans_per_block  # as in VtxBaseEngine
        self._settings = settings
        self._scan_name = scan_name
        self._volume_index = -1
        (volumes, bscans, ascans, samples, _) = spectra.shape

        self.setWindowTitle(f"OCTShow - {path.name}")

        # widgets display an (initially empty) processed volume
        self._endpoint = HostVolumeEndpoint(np.zeros((bscans, ascans, samples // 2), np.int8))
        gray = mpl.colormaps["gray"]
        self._enface = CursorEnFaceWidget(self._endpoint, cmap=gray, title="En face")
        self._cross = CrossSectionImageWidget(self._endpoint, cmap=gray, title="Cross-section")
        self._enface_panel = ImageContrastPanel(self._enface)
        self._cross_panel = ImageContrastPanel(self._cross)

        self._enface.bscanSelected.connect(self.setBscan)
        self._enface.fullDepthRequested.connect(self._clearSlab)
        self._cross.new_slice.connect(self._depthSlab)
        self._cross.slice_cleared.connect(self._fullDepth)

        # controls
        self._volume_spin = QSpinBox()
        self._volume_spin.setRange(0, volumes - 1)
        self._volume_spin.valueChanged.connect(self.loadVolume)
        self._bscan_slider = QSlider(Qt.Orientation.Horizontal)
        self._bscan_slider.setRange(0, bscans - 1)
        self._bscan_slider.valueChanged.connect(self.setBscan)
        self._bscan_spin = QSpinBox()
        self._bscan_spin.setRange(0, bscans - 1)
        self._bscan_spin.valueChanged.connect(self.setBscan)

        controls = QHBoxLayout()
        volume_label = QLabel(f"Volume (of {volumes})")
        controls.addWidget(volume_label)
        controls.addWidget(self._volume_spin)
        controls.addSpacing(20)
        controls.addWidget(QLabel(f"B-scan (of {bscans})"))
        controls.addWidget(self._bscan_slider, stretch=1)
        controls.addWidget(self._bscan_spin)
        if volumes == 1:
            volume_label.hide()
            self._volume_spin.hide()

        images = QHBoxLayout()
        images.addWidget(self._enface_panel)
        images.addWidget(self._cross_panel)

        layout = QVBoxLayout()
        layout.addLayout(images, stretch=1)
        layout.addLayout(controls)
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)

        # status bar: key hints from the images use the temporary area, file info is permanent
        self._info = QLabel()
        self.statusBar().addPermanentWidget(self._info)

        self.resize(1400, 800)

    def loadVolume(self, index: int) -> bool:
        """Process and show volume `index`. Returns False if processing was cancelled."""
        if index == self._volume_index:
            return True
        dialog = QProgressDialog(f"Processing volume {index}...", "Cancel", 0, 1, self)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumDuration(300)

        def progress(done: int, total: int) -> bool:
            dialog.setMaximum(total)
            dialog.setValue(done)
            return not dialog.wasCanceled()

        volume = process_volume(self._spectra[index], self._dispersion, self._average_window, progress)
        dialog.close()
        if volume is None:
            _logger.info("Processing volume %d cancelled", index)
            self._volume_spin.blockSignals(True)
            self._volume_spin.setValue(max(self._volume_index, 0))
            self._volume_spin.blockSignals(False)
            return False

        first = self._volume_index < 0
        self._volume_index = index
        self._volume_spin.blockSignals(True)
        self._volume_spin.setValue(index)
        self._volume_spin.blockSignals(False)
        self._endpoint.set_volume(volume)
        self._enface.notify_all()
        self._cross.notify_segments([self._enface.cursor])
        if first:
            self._initialContrast()
        self._updateInfo()
        return True

    def setBscan(self, bscan: int) -> None:
        bscan = int(np.clip(bscan, 0, self._spectra.shape[1] - 1))
        for w in (self._bscan_slider, self._bscan_spin):
            w.blockSignals(True)
            w.setValue(bscan)
            w.blockSignals(False)
        self._enface.setBscanCursor(bscan)
        self._cross.setWindowTitle(f"B-scan {bscan}")
        self._cross.notify_segments([bscan])

    def _initialContrast(self) -> None:
        # display settings saved with the volume, if its scan had these plots; otherwise fit
        # percentiles of this volume
        for panel, prefix in ((self._enface_panel, "enface"), (self._cross_panel, "cross")):
            if f"{prefix}.range" in self._settings:
                panel.applySettings(self._settings, prefix)
            else:
                # the widgets render on paint; process the data now so the percentiles see it
                panel.image.repaint()
                panel.image.autorange_percentile()

    def _depthSlab(self, y0: float, y1: float) -> None:
        # S on the cross-section chooses a depth slab for the en face (as in OCTUi)
        self._enface.section = (int(y0), int(y1))
        self._enface.notify_all()
        self._updateInfo()

    def _clearSlab(self) -> None:
        # D on the en face: remove the slab on the cross-section too (its slice_cleared signal
        # then restores the full depth), so the lines and the en face always agree
        if self._cross.slab is not None:
            self._cross.clear_slab()
        else:
            self._fullDepth()

    def _fullDepth(self) -> None:
        self._enface.section = None
        self._enface.notify_all()
        self._updateInfo()

    def _updateInfo(self) -> None:
        (volumes, bscans, ascans, samples, _) = self._spectra.shape
        slab = f" | depth {self._enface.section[0]}-{self._enface.section[1]}" if self._enface.section else ""
        self._info.setText(
            f"{self._path.name} | scan '{self._scan_name}' | volume {self._volume_index} (of {volumes}) | "
            f"{bscans} x {ascans} x {samples // 2} | dispersion {self._dispersion[0]:.4g}, "
            f"{self._dispersion[1]:.4g}{slab}"
        )


# ---------------------------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------------------------


def _load_params(config_file: Path) -> OCTUiParams | None:
    try:
        return OCTUiParams(config_file=str(config_file))
    except Exception as e:  # a missing or unreadable config is reported, not fatal
        _logger.warning("Cannot read config %s: %s", config_file, e)
        return None


def _start_folder(params: OCTUiParams | None) -> str:
    """Folder for the file dialog: OCTUi's data folder, else its default, else home."""
    candidates = []
    if params is not None and params.data_root:
        candidates.append(Path(params.data_root))
    candidates += [Path(user_data_dir()), Path.home()]
    for c in candidates:
        if c.is_dir():
            return str(c)
    return ""


def _load_spectra(path: Path) -> np.ndarray:
    """Memory-map the saved spectra as (volumes, bscans, ascans, samples, 1)."""
    spectra = np.load(path, mmap_mode="r")
    if spectra.dtype != np.uint16:
        raise ValueError(f"expected uint16 spectra, found {spectra.dtype}")
    if spectra.ndim == 4:
        spectra = spectra[np.newaxis]
    if spectra.ndim != 5 or spectra.shape[-1] != 1:
        raise ValueError(f"expected shape (volumes, bscans, ascans, samples, 1), found {spectra.shape}")
    return spectra


def main() -> int:
    parser = ArgumentParser(description="View a volume saved by OCTUi.")
    parser.add_argument("file", nargs="?", help="volume file (.npy); if omitted, choose one in a dialog")
    parser.add_argument("--volume", type=int, default=0, help="volume to show, for files with several (default 0)")
    parser.add_argument("--bscan", type=int, default=None, help="b-scan to show first (default: the middle one)")
    parser.add_argument(
        "--config",
        default=str(default_config_path),
        help="OCTUi config, for the dialog's start folder and when the volume has no .conf (default %(default)s)",
    )
    parser.add_argument(
        "--dispersion", type=float, nargs=2, metavar=("A", "B"), help="dispersion to use instead of the saved one"
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    app = QApplication(sys.argv)

    octui_params = _load_params(Path(args.config))

    # the file
    if args.file:
        path = Path(args.file)
    else:
        (name, _) = QFileDialog.getOpenFileName(
            None, "Open saved volume", _start_folder(octui_params), "Volume spectra (*.npy)"
        )
        if not name:
            return 0
        path = Path(name)

    try:
        spectra = _load_spectra(path)
    except Exception as e:
        QMessageBox.critical(None, "OCTShow", f"Cannot open {path}:\n{e}")
        return 1
    _logger.info("Opened %s, shape %s", path, spectra.shape)

    # params saved with the volume, or the OCTUi config, or defaults
    conf = path.with_suffix(".conf")
    params = _load_params(conf) if conf.exists() else None
    if params is None:
        _logger.warning("No usable %s; using %s for dispersion and averaging", conf.name, args.config)
        params = octui_params
    vtx = params.vtx if params is not None else VtxEngineParams()
    scan_name = "?"
    settings: dict = {}
    if params is not None and params is not octui_params:
        names = list(params.scn.scans)
        if 0 <= params.scn.current_index < len(names):
            scan_name = names[params.scn.current_index]
            settings = params.settings.get(scan_name, {})
    dispersion = tuple(args.dispersion) if args.dispersion else tuple(vtx.dispersion)

    volumes = spectra.shape[0]
    bscans = spectra.shape[1]
    if not 0 <= args.volume < volumes:
        QMessageBox.critical(None, "OCTShow", f"--volume {args.volume}: the file has {volumes} volume(s)")
        return 1

    window = OCTShowWindow(path, spectra, vtx, settings, scan_name, dispersion)
    window.setBscan(bscans // 2 if args.bscan is None else args.bscan)
    window.show()
    if not window.loadVolume(args.volume):
        return 0
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
