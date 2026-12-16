from math import radians
from typing import Any

import matplotlib as mpl
import numpy as np
from PyQt5.QtWidgets import QHBoxLayout, QTabWidget, QVBoxLayout, QWidget
from vortex import get_console_logger as get_logger
from vortex.engine import (
    NullEndpoint,
    SpectraStackEndpoint,
    SpectraStackHostTensorEndpointUInt16,
)
from vortex.format import (
    FormatPlanner,
    FormatPlannerConfig,
    SimpleSlice,
    StackFormatExecutor,
    StackFormatExecutorConfig,
)
from vortex.marker import Flags
from vortex.scan import RasterScan, RasterScanConfig
from vortex.storage import SimpleStackUInt16

from ImageContrastPanel import ImageContrastPanel
from MultiPlotSelectWidget import MPSW
from OCTUiParams import OCTUiParams
from ScanConfigWidget import RasterScanConfigWidget
from ScanGUIHelper import ScanGUIHelper, ScanGUIHelperComponents
from ScanParams import RasterScanParams
from TraceWidget import TraceWidget
from ucdplots.display import CrossSectionImageWidget, RasterEnFaceWidget
from VtxEngineParams import apply_scan_limits


class RasterScanGUIHelper(ScanGUIHelper):
    def __init__(self, name: str, flags: int, params: RasterScanParams, settings: dict[str, Any], octui):
        super().__init__(name, flags, params, settings, octui)

        self._edit_widget = RasterScanConfigWidget()
        self._edit_widget.setRasterScanParams(self.params)
        self._raster_widget = None
        self._cross_widget = None
        self._raster_panel = None
        self._cross_panel = None
        self._ascan_trace_widget = None
        self._spectra_trace_widget = None
        self._mpsw = None
        # self._plot_widget = self.rasterPlotWidget()

    def getSettings(self) -> dict[str, Any]:
        settings = {}
        settings.update(self._raster_panel.getSettings("enface"))
        settings.update(self._cross_panel.getSettings("cross"))
        # ascan.ylim.db: limits in dB. The old ascan.ylim key held scaled values and is ignored.
        settings["ascan.ylim.db"] = list(self._ascan_trace_widget.get_ylim())
        settings["spectra.ylim"] = list(self._spectra_trace_widget.get_ylim())
        return settings

    def getParams(self) -> RasterScanParams:
        params = self._edit_widget.getRasterScanParams()
        return params

    def getScan(self) -> RasterScan:

        params = self.getParams()
        cfg = RasterScanConfig()
        cfg.ascans_per_bscan = params.ascans_per_bscan
        cfg.bscans_per_volume = params.bscans_per_volume
        cfg.bidirectional_segments = params.bidirectional_segments
        cfg.segment_extent = params.segment_extent
        cfg.volume_extent = params.volume_extent
        cfg.angle = radians(params.angle)
        cfg.flags = Flags(self.flags)
        apply_scan_limits(cfg, self.octui._params.vtx)
        scan = RasterScan()
        scan.initialize(cfg)
        return scan

    def clear(self) -> None:
        self._cross_widget.notify_segments([0])
        self._raster_widget.notify_segments([0])
        self._ascan_trace_widget.flush()
        self._spectra_trace_widget.flush()

    def cb_ascan(self, v):
        if self._tabwidget.currentIndex() == 0:
            self._cross_widget.notify_segments(v)
            self._raster_widget.notify_segments(v)
            self._ascan_trace_widget.update_trace(v)

    def cb_spectra(self, v):
        if self._tabwidget.currentIndex() == 0:
            self._spectra_trace_widget.update_trace(v)

    def cb_volume(self, sample_idx, scan_idx, volume_idx):
        """volume callback that is (should be) called prior to other volume callbacks.
        Because of that arrangement, this callback will open storage. Same storage is closed
        in volumeCallback2

        Args:
            sample_idx (int): sample index
            scan_idx (int): scan index
            volume_idx (int): volume index
        """
        # self._logger.info("volumeCallback:({0:d}, {1:d}, {2:d}),helper={3:s})".format(sample_idx, scan_idx, volume_idx, self.name))


        # we only care if we are at index 1
        if self._tabwidget.currentIndex() == 1:
            # print("raster cb_volume({0:d},{1:d},{2:d})".format(sample_idx, scan_idx, volume_idx))
            # Spectra endpoint is a host endpoint: volume is a numpy array. Copy it, because the
            # data is used on the GUI thread after the endpoint lock is released.
            with self.components.spectra_endpoint.tensor as volume:
                spectra_data = volume.copy()
                # self._logger.info("spectra nbytes: {0:d}".format(spectra_data.nbytes))

            # ascan_data is a current en face image, as the default tab shows it.
            # Ascan endpoint is a device endpoint: volume is a cupy array. Run the reduction on
            # the endpoint's stream so it is ordered after vortex's writes. get() copies to host
            # and waits for the stream, so no extra copy() or synchronize() is needed.
            with self.components.ascan_endpoint.tensor as volume:
                with self.components.ascan_endpoint.stream:
                    ascan_data = self._enface(volume).get()
            # print("volume cb_volume() spectra shape ", spectra_data.shape, " ascan shape ", ascan_data.shape)
            # This callback runs on a vortex worker thread. post_data hands the (copied) arrays
            # to the GUI thread; calling add_data here would touch Qt widgets off-thread.
            self._mpsw.post_data(ascan_data, spectra_data)

    def _enface(self, volume):
        """En face of a volume (B-scans x A-scans x depth) as the default tab's en face shows it:
        max over the cross-section's depth slab if one is set, else over full depth. Rows are
        B-scans. Works on cupy or numpy arrays."""
        section = self._raster_widget.section  # read once: it is set on the GUI thread
        if section is not None:
            volume = volume[..., slice(*section)]
        return volume.max(axis=2)

    def _render_enface(self, data: np.ndarray) -> np.ndarray:
        """RGBA thumbnail of an en face with the default tab's current range and colormap (the
        same mapping as the en face widget)."""
        (lo, hi) = self._raster_widget.range
        scaled = (data.astype(np.float32) - lo) / (hi - lo) if hi != lo else np.zeros(data.shape, np.float32)
        return self._raster_widget.colormap(scaled, bytes=True)

    def volume(self, sample_idx: int, scan_idx: int, volume_idx: int) -> None:
        """volume callback for managing plots

        Args:
            sample_idx (int): sample index
            scan_idx (int): scan index
            volume_idx (int): volume index
        """
        pass

    def getStrobe(self):
        return super().getStrobe()

    def createEngineComponents(self, octuiparams: OCTUiParams, samples_per_record: int):

        # Create engine parts for this scan
        fc = FormatPlannerConfig()
        fc.segments_per_volume = self.params.bscans_per_volume
        fc.records_per_segment = self.params.ascans_per_bscan
        fc.adapt_shape = False
        fc.mask = Flags(self.flags)

        format_planner = FormatPlanner(get_logger("raster format", self.log_level))
        format_planner.initialize(fc)

        # For saving volumes, this NullEndpoint is used. The volume_callback for this
        # endpoint will be called before that of the other endpoints. If needed, we open
        # the storage in the volume_callback for this endpoint when needed. The storage
        # is closed in the volume_callback for the SpectraStackEndpoint, which does the
        # saving/writing of volumes.
        null_endpoint = NullEndpoint(get_logger("Traffic cop", self.log_level))

        # For DISPLAYING ascans (oct-processed data), slice away half the data.
        # This stack format executor isn't used with the other endpoints.
        sfec = StackFormatExecutorConfig()
        sfec.sample_slice = SimpleSlice(samples_per_record // 2)
        samples_to_save = sfec.sample_slice.count()
        sfe = StackFormatExecutor()
        sfe.initialize(sfec)

        # endpoint for display of ascans. Always a device endpoint (StackDeviceTensorEndpointInt8),
        # because OCT processing is done with CUDA for every acquisition type.
        vshape = (self.params.bscans_per_volume, self.params.ascans_per_bscan, samples_to_save)
        ascan_endpoint = self._createAscanEndpoint(sfe, vshape, octuiparams.vtx, get_logger('raster-ascan-endpoint-plot', self.log_level))


        sfec_spectra = StackFormatExecutorConfig()
        sfe_spectra = StackFormatExecutor()
        sfe_spectra.initialize(sfec_spectra)
        shape_spectra = (self.params.bscans_per_volume, self.params.ascans_per_bscan, samples_per_record)
        self._logger.info('Create SpectraStackHostTensorEndpointUInt16 with shape {0:s}'.format(str(shape_spectra)))
        spectra_endpoint = SpectraStackHostTensorEndpointUInt16(sfe_spectra, shape_spectra, get_logger('raster-spectra-endpoint-plot', self.log_level))

        # make an endpoint for saving spectra data
        spectra_storage = SimpleStackUInt16(get_logger('raster-spectra-storage', self.log_level))
        sfec = StackFormatExecutorConfig()
        sfe = StackFormatExecutor()
        sfe.initialize(sfec)
        storage_endpoint = SpectraStackEndpoint(sfe, spectra_storage, log=get_logger('raster-spectra-endpoint', self.log_level))


        self._components = ScanGUIHelperComponents(format_planner=format_planner, null_endpoint=null_endpoint, storage_endpoint=storage_endpoint, spectra_endpoint=spectra_endpoint, storage=spectra_storage, ascan_endpoint=ascan_endpoint, plot_widget=self.getPlotWidget(ascan_endpoint, spectra_endpoint))

        self._components = ScanGUIHelperComponents(
            format_planner=format_planner,
            null_endpoint=null_endpoint,
            storage_endpoint=storage_endpoint,
            spectra_endpoint=spectra_endpoint,
            storage=spectra_storage,
            ascan_endpoint=ascan_endpoint,
            plot_widget=self.getPlotWidget(ascan_endpoint, spectra_endpoint),
        )

    def getPlotWidget(self, ascan_endpoint, spectra_endpoint) -> QWidget:

        # callbacks
        ascan_endpoint.aggregate_segment_callback = self.cb_ascan
        spectra_endpoint.aggregate_segment_callback = self.cb_spectra
        spectra_endpoint.volume_callback = self.cb_volume

        # make all widgets
        self._tabwidget = QTabWidget()
        self._raster_widget = RasterEnFaceWidget(ascan_endpoint, cmap=mpl.colormaps["gray"])
        self._cross_widget = CrossSectionImageWidget(ascan_endpoint, cmap=mpl.colormaps["gray"])
        self._raster_panel = ImageContrastPanel(self._raster_widget)
        self._cross_panel = ImageContrastPanel(self._cross_widget)
        self._ascan_trace_widget = TraceWidget(
            ascan_endpoint,
            title="ascan",
            mode="mean",
            samples=slice(None),  # whole A-scan; a cross-section depth slab narrows it (new_slice)
            # vortex A-scans are 20*log10|IFFT|, i.e. dB; the index is depth
            xlabel="Depth (pixel)",
            ylabel="Intensity (dB)",
            ylim=(0, 80),  # typical A-scan dB range until saved limits or Y refit
        )
        self._spectra_trace_widget = TraceWidget(
            spectra_endpoint,
            title="raw spectra",
            mode="deviation",
            factor=800 / 2**16,
            xlabel="K-clock sample",
            ylabel="mV",
        )
        self._mpsw = MPSW(parent=None, columns=3, rows=3)
        self._mpsw.save.connect(self._savedata)
        # thumbnails use the default tab's en face range and colormap
        self._mpsw.set_renderer(self._render_enface)

        # apply settings
        self._raster_panel.applySettings(self.settings, "enface")
        self._cross_panel.applySettings(self.settings, "cross")

        if "ascan.ylim.db" in self.settings:
            self._ascan_trace_widget.set_ylim(self.settings["ascan.ylim.db"])

        if "spectra.ylim" in self.settings:
            self._spectra_trace_widget.set_ylim(self.settings["spectra.ylim"])

        # tab widget
        self._tabwidget.currentChanged.connect(self._tabCurrentChanged)

        # connect signals for cross section drawing widget
        self._cross_widget.new_slice.connect(self.new_slice)
        self._cross_widget.slice_cleared.connect(self.slice_cleared)

        # make first tab page
        tab0 = QWidget()
        vbox = QVBoxLayout()
        hbox_upper = QHBoxLayout()
        hbox_upper.addWidget(self._raster_panel)
        hbox_upper.addWidget(self._cross_panel)
        hbox_lower = QHBoxLayout()
        hbox_lower.addWidget(self._spectra_trace_widget)
        hbox_lower.addWidget(self._ascan_trace_widget)
        vbox.addLayout(hbox_upper)
        vbox.addLayout(hbox_lower)
        tab0.setLayout(vbox)

        tab0_index = self._tabwidget.addTab(tab0, "default")
        self._logger.info("tab 0 has index {:d}".format(tab0_index))

        # make second tab page
        tab1 = QWidget()
        hbox1 = QHBoxLayout()
        hbox1.addWidget(self._mpsw)
        tab1.setLayout(hbox1)
        tab1_index = self._tabwidget.addTab(tab1, "DAQ")
        self._logger.info("tab 1 has index {:d}".format(tab1_index))

        return self._tabwidget

    def new_slice(self, y0, y1):
        # the cross-section's depth slab (rows y0..y1, end exclusive) limits the en face and the
        # A-scan plot; the raw spectra plot is in k-space, where depth rows don't apply
        self._raster_widget.section = (int(y0), int(y1))
        self._ascan_trace_widget.set_samples(slice(int(y0), int(y1)))

    def slice_cleared(self):
        self._raster_widget.section = None
        self._ascan_trace_widget.set_samples(slice(None))

    def _savedata(self, r, c):
        self._logger.info("save data at r={:d} c={:d}".format(r, c))
        data = self._mpsw.get_data(r, c)
        self._logger.info("ASCAN shape {:s}, dtype {:s}".format(str(data.ascan_data.shape), str(data.ascan_data.dtype)))
        self._logger.info(
            "SPECTRA shape {:s}, dtype {:s}".format(str(data.spectra_data.shape), str(data.spectra_data.dtype))
        )
        (bOK, baseFilename) = self.octui.checkFileSaveStuff()
        if bOK:
            self._logger.info("saving to {0:s}".format(baseFilename))
            np.savez(baseFilename + ".npz", ascan=data.ascan_data, spectra=data.spectra_data)

        # self.components.storage.save(data)

    def _tabCurrentChanged(self, newindex):
        # The DAQ tab (index 1): redraw the thumbnails with the default tab's current range,
        # which may have changed since they were drawn. The en face doesn't repaint while
        # hidden, so its range can't change (e.g. by continuous auto-contrast) while here.
        if newindex == 1:
            self._mpsw.refresh()
