"""A window that plots the scan pattern of the selected scan type.

The pattern comes from the helper's getScan(), which reads the values shown in the scan's edit
widget, so the plot is the waveform vortex would be given if the scan were started now. Plotting
uses vortex-tools' helpers (vortex_tools.scan), as in testing/scan_explorer.py.
"""

import logging
from collections.abc import Callable

import numpy as np
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QDialog, QDialogButtonBox, QLabel, QTabWidget, QVBoxLayout, QWidget
from vortex_tools.scan import partition_segments_by_activity, plot_annotated_waveforms_time

from ScanGUIHelper import ScanGUIHelper

# Most points drawn as markers in the space plot. Larger scans are drawn with a stride.
_MAX_POINTS = 20000

# The galvo output channel order, as set up in VtxBaseEngine.
_X_LABEL = "x: galvo slow channel (AO 0), scan units"
_Y_LABEL = "y: galvo fast channel (AO 1), scan units"


class _FigurePage(QWidget):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.figure = Figure(constrained_layout=True)
        self.canvas = FigureCanvasQTAgg(self.figure)
        layout = QVBoxLayout(self)
        layout.addWidget(NavigationToolbar2QT(self.canvas, self))
        layout.addWidget(self.canvas)


class ScanPatternDialog(QDialog):
    def __init__(self, get_helper: Callable[[], ScanGUIHelper], parent: QWidget | None = None):
        super().__init__(parent)
        self._logger = logging.getLogger("ScanPatternDialog")
        self._get_helper = get_helper
        self.setWindowTitle("Scan pattern")
        self.setModal(False)
        self.resize(800, 800)

        self._label = QLabel()
        self._label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._space = _FigurePage()
        self._time = _FigurePage()
        tabs = QTabWidget()
        tabs.addTab(self._space, "Space")
        tabs.addTab(self._time, "Time")

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        refresh = buttons.addButton("Refresh", QDialogButtonBox.ActionRole)
        refresh.clicked.connect(self.refresh)
        buttons.rejected.connect(self.close)

        layout = QVBoxLayout(self)
        layout.addWidget(self._label)
        layout.addWidget(tabs)
        layout.addWidget(buttons)

    def refresh(self) -> None:
        """Redraw the pattern from the current scan type's settings."""
        self._space.figure.clear()
        self._time.figure.clear()
        try:
            helper = self._get_helper()
            scan = helper.getScan()
            buffer = np.asarray(scan.scan_buffer())
            markers = scan.scan_markers()
            dt = scan.config.sampling_interval
            angle = getattr(helper.getParams(), "angle", None)
            title = "{0:s} ({1:s})".format(helper.name, type(scan).__name__)
            if angle is not None:
                title += ", angle {0:g}°".format(angle)
            self._label.setText(
                "{0:s}: {1:d} samples, {2:.4g} s at {3:.4g} s/sample".format(title, len(buffer), len(buffer) * dt, dt)
            )
            self._drawSpace(buffer, markers, title)
            self._drawTime(buffer, markers, dt, title)
        except Exception as e:
            self._logger.exception("Cannot plot the scan pattern")
            self._label.setText("Cannot plot the scan pattern: {0}".format(e))
        self._space.canvas.draw_idle()
        self._time.canvas.draw_idle()

    def _drawSpace(self, buffer: np.ndarray, markers, title: str) -> None:
        ax = self._space.figure.add_subplot()
        ax.plot(buffer[:, 0], buffer[:, 1], "-", color="0.75", linewidth=0.5)
        active, inactive = partition_segments_by_activity(markers, buffer)
        stride = max(1, len(buffer) // _MAX_POINTS)
        if inactive:
            pts = np.vstack(inactive)[::stride]
            ax.plot(pts[:, 0], pts[:, 1], "kx", markersize=3, label="inactive")
        if active:
            pts = np.vstack(active)[::stride]
            # colour runs from the start (dark) to the end (yellow) of the volume
            ax.scatter(pts[:, 0], pts[:, 1], c=np.linspace(0, 1, len(pts)), cmap="viridis", marker="x", s=9, zorder=10)
            # mark where the volume starts
            ax.plot(pts[0, 0], pts[0, 1], "o", color="C3", markersize=8, zorder=11, label="start")
        ax.set_xlabel(_X_LABEL)
        ax.set_ylabel(_Y_LABEL)
        ax.set_aspect("equal", adjustable="datalim")
        ax.grid(True)
        ax.legend(loc="upper right")
        ax.set_title(title if stride == 1 else "{0:s}\n(1 in {1:d} samples shown)".format(title, stride))

    def _drawTime(self, buffer: np.ndarray, markers, dt: float, title: str) -> None:
        axes = self._time.figure.subplots(3, sharex=True)
        plot_annotated_waveforms_time(dt, buffer, markers, linestyle="-", axes=axes)
        axes[0].legend(["x (slow)", "y (fast)"], loc="upper right")
        self._time.figure.suptitle(title)
