from math import radians
from typing import Any

import matplotlib as mpl
from PyQt5.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget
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
from vortex.scan import RadialScan, RadialScanConfig
from vortex.storage import SimpleStackUInt16

from ImageContrastPanel import ImageContrastPanel
from OCTUiParams import OCTUiParams
from ScanConfigWidget import AimingScanConfigWidget
from ScanGUIHelper import ScanGUIHelper, ScanGUIHelperComponents
from ScanParams import AimingScanParams
from TraceWidget import TraceWidget
from ucdplots.display import CrossSectionImageWidget
from VtxEngineParams import apply_scan_limits


class AimingScanGUIHelper(ScanGUIHelper):
    """
    GUIHelper for an aiming scan. The config for an aiming scan
    """

    def __init__(self, name: str, flags: int, params: AimingScanParams, settings: dict[str, Any], octui):
        super().__init__(name, flags, params, settings, octui)

        self._edit_widget = AimingScanConfigWidget()
        self._edit_widget.setAimingScanParams(self.params)
        self._cross_widget_1 = None
        self._cross_widget_2 = None
        self._cross_panel_1 = None
        self._cross_panel_2 = None
        self._ascan_trace_widget = None
        self._spectra_trace_widget = None
        # self._plot_widget = self.aimingPlotWidget()

    def cb_ascan(self, v):
        if v:
            if v[-1] % 2:
                self._cross_widget_1.notify_segments(v)
            else:
                self._cross_widget_2.notify_segments(v)
        else:
            self._cross_widget_1.notify_segments(v)
            self._cross_widget_2.notify_segments(v)
        self._ascan_trace_widget.update_trace(v)

    def cb_spectra(self, v):
        self._spectra_trace_widget.update_trace(v)

    def getParams(self) -> AimingScanParams:
        params = self._edit_widget.getAimingScanParams()
        return params

    def clear(self) -> None:
        self._logger.debug("clear")

    def getSettings(self) -> dict[str, Any]:
        settings = {}
        settings.update(self._cross_panel_1.getSettings("cross1"))
        settings.update(self._cross_panel_2.getSettings("cross2"))
        # ascan.ylim.db: limits in dB. The old ascan.ylim key held scaled values and is ignored.
        settings["ascan.ylim.db"] = list(self._ascan_trace_widget.get_ylim())
        settings["spectra.ylim"] = list(self._spectra_trace_widget.get_ylim())
        return settings

    def getScan(self) -> RadialScan:
        params = self.getParams()
        cfg = RadialScanConfig()
        cfg.ascans_per_bscan = params.ascans_per_bscan
        cfg.bscans_per_volume = params.bscans_per_volume
        cfg.bidirectional_segments = params.bidirectional_segments
        cfg.segment_extent = params.aim_extent
        cfg.volume_extent = params.aim_extent
        cfg.flags = Flags(self.flags)
        cfg.angle = radians(params.angle)
        cfg.set_aiming()
        apply_scan_limits(cfg, self.octui._params.vtx)
        scan = RadialScan()
        scan.initialize(cfg)
        return scan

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
        fc.segments_per_volume = self.params.bscans_per_volume  # TODO
        fc.records_per_segment = self.params.ascans_per_bscan
        fc.adapt_shape = False
        fc.mask = Flags(self.flags)

        format_planner = FormatPlanner(get_logger("aiming format", self.log_level))
        format_planner.initialize(fc)

        # For saving volumes, this NullEndpoint is used. The volume_callback for this
        # endpoint will be called before that of the other endpoints. If needed, we open
        # the storage in the volume_callback for this endpoint when needed. The storage
        # is closed in the volume_callback for the SpectraStackEndpoint, which does the
        # saving/writing of volumes.
        null_endpoint = NullEndpoint(get_logger("Traffic cop(aiming)", self.log_level))

        # For DISPLAYING ascans (oct-processed data), slice away half the data.
        # This stack format executor isn't used with the other endpoints.
        sfec = StackFormatExecutorConfig()
        sfec.sample_slice = SimpleSlice(samples_per_record // 2)
        samples_to_save = sfec.sample_slice.count()
        sfe = StackFormatExecutor()
        sfe.initialize(sfec)

        # endpoint for display of ascans
        vshape = (self.params.bscans_per_volume, self.params.ascans_per_bscan, samples_to_save)
        ascan_endpoint = self._createAscanEndpoint(sfe, vshape, octuiparams.vtx, get_logger('aim-ascan-endpoint-plot', self.log_level))

        sfec_spectra = StackFormatExecutorConfig()
        sfe_spectra = StackFormatExecutor()
        sfe_spectra.initialize(sfec_spectra)
        shape_spectra = (self.params.bscans_per_volume, self.params.ascans_per_bscan, samples_per_record)
        self._logger.info('Create SpectraStackHostTensorEndpointUInt16 with shape {0:s}'.format(str(shape_spectra)))
        spectra_endpoint = SpectraStackHostTensorEndpointUInt16(sfe_spectra, shape_spectra, get_logger('aim-spectra-endpoint-plot', self.log_level))

        # make an endpoint for saving spectra data
        spectra_storage = SimpleStackUInt16(get_logger('aim-spectra-storage', self.log_level))
        sfec = StackFormatExecutorConfig()
        sfe = StackFormatExecutor()
        sfe.initialize(sfec)
        storage_endpoint = SpectraStackEndpoint(sfe, spectra_storage, log=get_logger('aim-spectra-endpoint', self.log_level))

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

    def new_slice(self, y0, y1):
        # a cross-section's depth slab (rows y0..y1, end exclusive)
        self._ascan_trace_widget.set_samples(slice(int(y0), int(y1)))

    def slice_cleared(self):
        self._ascan_trace_widget.set_samples(slice(None))

    def getPlotWidget(self, ascan_endpoint, spectra_endpoint) -> QWidget:
        self._cross_widget_1 = CrossSectionImageWidget(ascan_endpoint, cmap=mpl.colormaps["gray"], title="horiz")
        self._cross_widget_2 = CrossSectionImageWidget(ascan_endpoint, cmap=mpl.colormaps["gray"], title="vert")
        self._cross_panel_1 = ImageContrastPanel(self._cross_widget_1)
        self._cross_panel_2 = ImageContrastPanel(self._cross_widget_2)
        self._ascan_trace_widget = TraceWidget(
            ascan_endpoint,
            title="ascan",
            mode="mean",
            ascans=slice(None),
            # vortex A-scans are 20*log10|IFFT|, i.e. dB (already logarithmic: linear axis); the
            # index is depth
            xlabel="Depth (pixel)",
            ylabel="Intensity (dB)",
            ylim=(0, 80),  # typical A-scan dB range until saved limits or Y refit
            color="r",
            grid=True,
        )
        self._spectra_trace_widget = TraceWidget(
            spectra_endpoint,
            title="raw spectra",
            mode="deviation",
            factor=800 / 2**16,
            xlabel="K-clock sample",
            ylabel="mV",
        )

        # apply settings
        self._cross_panel_1.applySettings(self.settings, "cross1")
        self._cross_panel_2.applySettings(self.settings, "cross2")

        if "ascan.ylim.db" in self.settings:
            self._ascan_trace_widget.set_ylim(self.settings["ascan.ylim.db"])

        if "spectra.ylim" in self.settings:
            self._spectra_trace_widget.set_ylim(self.settings["spectra.ylim"])

        # a depth slab on either cross-section limits the A-scan plot (the latest one wins); the
        # raw spectra plot is in k-space, where depth rows don't apply
        for cross in (self._cross_widget_1, self._cross_widget_2):
            cross.new_slice.connect(self.new_slice)
            cross.slice_cleared.connect(self.slice_cleared)

        # callbacks
        ascan_endpoint.aggregate_segment_callback = self.cb_ascan
        spectra_endpoint.aggregate_segment_callback = self.cb_spectra

        #
        vbox = QVBoxLayout()
        hbox_upper = QHBoxLayout()
        hbox_upper.addWidget(self._cross_panel_1)
        hbox_upper.addWidget(self._cross_panel_2)
        hbox_lower = QHBoxLayout()
        hbox_lower.addWidget(self._spectra_trace_widget)
        hbox_lower.addWidget(self._ascan_trace_widget)
        vbox.addLayout(hbox_upper)
        vbox.addLayout(hbox_lower)
        w = QWidget()
        w.setLayout(vbox)
        return w
