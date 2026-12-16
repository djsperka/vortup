"""A window that plots the scan pattern of the selected scan type.

The pattern comes from the helper's getScan(), which reads the values shown in the scan's edit
widget, so the plot is the waveform vortex would be given if the scan were started now. Plotting
uses vortex-tools' helpers (vortex_tools.scan), as in testing/scan_explorer.py. The Time tab is
like vortex_tools.scan.plot_annotated_waveforms_time, but draws each kind of annotation as one
collection and plots long waveforms as a min/max envelope, so scans with thousands of segments
draw quickly.
"""

import logging
from collections.abc import Callable

import numpy as np
from matplotlib import colormaps, rc_context
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.collections import PolyCollection
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QDialog, QDialogButtonBox, QLabel, QTabWidget, QVBoxLayout, QWidget
from vortex.marker import SegmentBoundary, VolumeBoundary
from vortex_tools.scan import active_intervals

from ScanGUIHelper import ScanGUIHelper

# Most A-scans drawn as marks in the Space tab. Larger scans show only every k-th B-scan (all its A-scans).
_MAX_POINTS = 20000

# In the Time tab, each sample is marked with + when the visible range holds at most this many samples.
_MAX_MARKED_SAMPLES = 2000

# Waveforms longer than this are drawn in the Time tab as a min/max envelope of about this many points.
_MAX_TIME_POINTS = 20000

# Segment boundaries are labelled (sequence:index) only when there are at most this many.
_MAX_BOUNDARY_LABELS = 40

# This window's style. OCTUi.setup_plotting() makes axes black for the live plots; these settings
# are applied only while this window's figures are built (they are read when axes, legends and
# colorbars are created), so the live plots are not affected.
_STYLE = {
    "axes.facecolor": "white",
    "figure.facecolor": "white",
    "legend.facecolor": "white",
    "grid.color": "0.85",
    "grid.linewidth": 0.5,
}

# Colour of the scan path line in the Space tab: not used by the marks (viridis, black, red) or the grid.
_PATH_COLOR = "tab:pink"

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
            with rc_context(_STYLE):
                self._drawSpace(buffer, markers, title)
                self._drawTime(buffer, markers, dt, title)
        except RuntimeError as e:
            # from vortex, e.g. the scan does not fit the galvo limits
            self._logger.error("Cannot plot the scan pattern: %s", e)
            self._label.setText("Cannot plot the scan pattern: {0}".format(e))
        except Exception as e:
            self._logger.exception("Cannot plot the scan pattern")
            self._label.setText("Cannot plot the scan pattern: {0}".format(e))
        self._space.canvas.draw_idle()
        self._time.canvas.draw_idle()

    def _drawSpace(self, buffer: np.ndarray, markers, title: str) -> None:
        ax = self._space.figure.add_subplot()
        n = len(buffer)
        # each active interval (first, last sample, reversed) is one B-scan
        bscans = active_intervals(markers, last_sample=n - 1)
        total = sum(b - a + 1 for a, b, _ in bscans)
        k = max(1, -(-total // _MAX_POINTS))  # keep every k-th B-scan
        kept = list(range(0, len(bscans), k))
        if bscans and kept[-1] != len(bscans) - 1:
            kept.append(len(bscans) - 1)

        # the full path, under the marks
        ax.plot(buffer[:, 0], buffer[:, 1], "-", color=_PATH_COLOR, linewidth=0.8, alpha=0.7, zorder=1)

        handles = [Line2D([], [], color=_PATH_COLOR, linewidth=0.8, alpha=0.7, label="scan path")]
        if bscans:
            # flyback: from the end of each kept B-scan to the start of the next one
            flyback = []
            for i in kept:
                end = bscans[i + 1][0] if i + 1 < len(bscans) else n
                flyback.append(np.arange(bscans[i][1] + 1, end))
            fb = np.concatenate(flyback)
            if len(fb):
                ax.plot(buffer[fb, 0], buffer[fb, 1], ".", color="k", markersize=3, zorder=2)
                handles.append(Line2D([], [], color="k", marker=".", linestyle="", label="flyback (no acquisition)"))

            idx = np.concatenate([np.arange(bscans[i][0], bscans[i][1] + 1) for i in kept])
            sc = ax.scatter(
                buffer[idx, 0],
                buffer[idx, 1],
                c=idx / max(1, n - 1),
                cmap="viridis",
                vmin=0,
                vmax=1,
                marker="x",
                s=12,
                linewidths=0.8,
                zorder=3,
            )
            handles.append(
                Line2D(
                    [],
                    [],
                    color=colormaps["viridis"](0.5),
                    marker="x",
                    linestyle="",
                    label="A-scan (colour: time in volume)",
                )
            )
            first = bscans[0][0]
            ax.plot(buffer[first, 0], buffer[first, 1], "o", color="C3", markersize=8, zorder=4)
            handles.append(Line2D([], [], color="C3", marker="o", linestyle="", label="start (first A-scan)"))
            cbar = self._space.figure.colorbar(sc, ax=ax, shrink=0.8)
            cbar.set_label("fraction of volume (0 = start, 1 = end)")

        ax.set_xlabel(_X_LABEL)
        ax.set_ylabel(_Y_LABEL)
        ax.set_aspect("equal", adjustable="box")
        ax.grid(True)
        ax.legend(handles=handles, loc="upper right", fontsize="small")
        if k > 1:
            title = "{0:s}\n(1 in {1:d} B-scans shown, with all their A-scans)".format(title, k)
        ax.set_title(title)

    def _drawTime(self, buffer: np.ndarray, markers, dt: float, title: str) -> None:
        axes = self._time.figure.subplots(3, sharex=True)
        n = len(buffer)
        ts = dt * np.arange(n)
        velocity = np.diff(buffer, 1, axis=0) / dt
        acceleration = np.diff(buffer, 2, axis=0) / dt**2
        # kept on the dialog so the xlim callbacks stay alive until the next refresh
        self._envelopes = [
            _EnvelopeLines(ax, t, q)
            for ax, (t, q) in zip(axes, ((ts, buffer), (ts[1:], velocity), (ts[2:], acceleration)), strict=True)
        ]

        segments = [m for m in markers if isinstance(m, SegmentBoundary)]
        volumes = [m for m in markers if isinstance(m, VolumeBoundary)]
        spans = active_intervals(markers, last_sample=n - 1)
        for ax in axes:
            # x in data units, y in axes units (0 to 1), so the lines and spans fill the height
            xaxis = ax.get_xaxis_transform()
            if segments:
                ax.vlines([dt * m.sample for m in segments], 0, 1, transform=xaxis, color="C2", linestyle=":")
            if volumes:
                ax.vlines([dt * m.sample for m in volumes], 0, 1, transform=xaxis, color="C3", linewidth=3)
            if spans:
                verts = [[(dt * a, 0), (dt * a, 1), (dt * b, 1), (dt * b, 0)] for a, b, _ in spans]
                colors = ["C3" if r else "C2" for _, _, r in spans]
                ax.add_collection(PolyCollection(verts, transform=xaxis, facecolors=colors, alpha=0.25))
            ax.grid(True)
            ax.set_xlim(0, dt * (n - 1))
        if len(segments) <= _MAX_BOUNDARY_LABELS:
            xaxis = axes[0].get_xaxis_transform()
            for m in segments:
                axes[0].text(
                    dt * m.sample, 1, f"{m.sequence}:{m.index_in_volume}", ha="center", va="bottom", transform=xaxis
                )

        axes[0].set_ylabel("q (au)")
        axes[1].set_ylabel("dq/dt (au/s)")
        axes[2].set_ylabel("d²q/dt² (au/s²)")
        axes[2].set_xlabel("t (s)")
        for ax in axes[1:]:
            limit = max(abs(y) for y in ax.get_ylim())
            ax.set_ylim(-limit, limit)
        axes[0].legend(["x (slow)", "y (fast)"], loc="upper right")
        note = "" if n <= _MAX_TIME_POINTS else "\n(long waveforms are drawn as a min/max envelope until zoomed in)"
        self._time.figure.suptitle(title + note)


class _EnvelopeLines:
    """Lines (one per column of q) that draw at most about _MAX_TIME_POINTS points of the visible range.

    When the visible range holds more samples than that, each bucket of samples is drawn as its min
    and max, in time order, so peaks are kept. The lines are redrawn when the x range changes (zoom
    or pan), so zooming in shows every sample.
    """

    def __init__(self, ax, t: np.ndarray, q: np.ndarray):
        self._t = t
        self._q = q
        self._lines = ax.plot(t[:1], q[:1], "-", linewidth=0.8)
        self._update(t[0], t[-1])
        # set the y limits from the whole waveform (the envelope keeps the extremes)
        ax.relim()
        ax.autoscale_view()
        ax.callbacks.connect("xlim_changed", lambda a: self._update(*a.get_xlim()))

    def _update(self, x0: float, x1: float) -> None:
        i0 = max(0, int(np.searchsorted(self._t, x0)) - 1)
        i1 = min(len(self._t), int(np.searchsorted(self._t, x1)) + 1)
        t = self._t[i0:i1]
        # mark each sample once there are few enough to tell apart
        marker = "+" if len(t) <= _MAX_MARKED_SAMPLES else ""
        for column, line in enumerate(self._lines):
            line.set_data(*_envelope(t, self._q[i0:i1, column], _MAX_TIME_POINTS))
            line.set_marker(marker)


def _envelope(t: np.ndarray, q: np.ndarray, max_points: int) -> tuple[np.ndarray, np.ndarray]:
    """Reduce a waveform to the min and max of each bucket of samples, in time order."""
    n = len(t)
    k = 2 * n // max_points
    if k < 2:
        return t, q
    m = n // k
    qb = q[: m * k].reshape(m, k)
    first = np.minimum(qb.argmin(axis=1), qb.argmax(axis=1))
    last = np.maximum(qb.argmin(axis=1), qb.argmax(axis=1))
    base = np.arange(m) * k
    idx = np.empty(2 * m, dtype=np.int64)
    idx[0::2] = base + first
    idx[1::2] = base + last
    # the samples after the last full bucket
    idx = np.concatenate((idx, np.arange(m * k, n)))
    return t[idx], q[idx]
