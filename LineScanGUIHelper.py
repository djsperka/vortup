from math import radians
from typing import Any

import matplotlib as mpl
from PyQt5.QtWidgets import QHBoxLayout, QWidget
from vortex import Range
from vortex import get_console_logger as get_logger
from vortex.engine import (
    EventStrobe,
    NullEndpoint,
    ScanQueue,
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
from vortex.marker import Event, Flags
from vortex.scan import FreeformScan, FreeformScanConfig, RasterScanConfig
from vortex.storage import SimpleStackUInt16

from ImageContrastPanel import ImageContrastPanel
from OCTUiParams import OCTUiParams
from ScanConfigWidget import LineScanConfigWidget
from ScanGUIHelper import ScanGUIHelper, ScanGUIHelperComponents
from ScanParams import LineScanParams
from TraceWidget import TraceWidget
from ucdplots.display import CrossSectionImageWidget


class LineScanGUIHelper(ScanGUIHelper):
    """
    GUIHelper for a line scan.
    """

    def __init__(self, name: str, number: int, params: LineScanParams, settings: dict[str, Any], octui):
        super().__init__(name, number, params, settings, octui)

        self._edit_widget = LineScanConfigWidget()
        self._edit_widget.setLineScanParams(self.params)
        self._edit_widget.pbTriggerAndSave.clicked.connect(self.triggerAndSave)

        # These are saved here (they are also in _components, as part of the plot_widget)
        # for convenience
        self._cross_widget = None
        self._cross_panel = None
        self._ascan_trace_widget = None

        # self._plot_widget = self.linePlotWidget()

    def cbScan1(self, i, scanEvent):
        self._logger.info("LineScanGUIHelper::cbScan1: scanEvent {0:d}, {1:s}".format(i, str(scanEvent)))
        if scanEvent == ScanQueue.Event.Start:
            self._logger.info("LineScanGUIHelper::cbScan1: scan started, trigger storage open")
            self.octui.saveNVolumes(1)

    def cbScan2(self, i, scanEvent):
        self._logger.info("LineScanGUIHelper::cbScan2: scanEvent {0:d}, {1:s}".format(i, str(scanEvent)))

    def triggerAndSave(self):
        self._logger.info("LineScanGUIHelper::triggerAndSave")
        scan1 = self.getScan(doStrobe=True)
        scan2 = self.getScan(doStrobe=False)
        self.octui._vtxengine._engine.scan_queue.interrupt(scan1, callback=self.cbScan1)
        self.octui._vtxengine._engine.scan_queue.append(scan2, callback=self.cbScan2)

    def cb_ascan(self, v):
        # with self.spectra_endpoint.tensor as volume:
        #     print("{0:d}, ({1:d},{2:d},{3:d})".format(v[-1], volume.shape[0], volume.shape[1], volume.shape[2]))
        if v:
            self._cross_widget.notify_segments(v)
            self._ascan_trace_widget.update_trace(v)

    def volume(self, sample_idx, scan_idx, volume_idx):
        """volume callback for managing plots

        Args:
            sample_idx (int): sample index
            scan_idx (int): scan index
            volume_idx (int): volume index
        """
        pass

    def getParams(self) -> LineScanParams:
        params = self._edit_widget.getLineScanParams()
        return params

    def clear(self) -> None:
        self._logger.debug("clear")

    def getSettings(self) -> dict[str, Any]:
        settings: dict[str, Any] = {}
        settings.update(self._cross_panel.getSettings('cross'))
        # ascan.ylim.db: limits in dB. The old ascan.ylim key held scaled values and is ignored.
        settings['ascan.ylim.db'] = list(self._ascan_trace_widget.get_ylim())
        return settings

    def getScan(self, doStrobe: bool = False) -> FreeformScan:
        params = self.getParams()
        cfg = RasterScanConfig()
        cfg.bscans_per_volume = params.lines_per_volume
        cfg.ascans_per_bscan = params.ascans_per_bscan
        cfg.bscan_extent = params.line_extent
        cfg.angle = radians(params.angle)
        cfg.volume_extent = Range(0, 0)
        cfg.bidirectional_segments = params.bidirectional_segments

        # not sure what loop means here, as we are only fetching the segments.
        if doStrobe:
            cfg.loop = False
        else:
            cfg.loop = True
        cfg.flags = Flags(self.flags)

        # now, for grins, let's get the segments for this scan
        segments = cfg.to_segments()

        # if strobe needed, put marker into correct segment
        if doStrobe:
            if params.strobe_bscan_index < 0 or params.strobe_bscan_index > (params.lines_per_volume - 1):
                # TODO: should do this check in the edit widget, and disallow setting strobe index to an invalid value
                self._logger.warning(
                    "Cannot add strobe trigger at bscan index {0:d}: must be in less than lines per volume ({1:d})".format(
                        params.strobe_bscan_index, params.lines_per_volume
                    )
                )
            else:
                e = Event()
                e.flags = Flags(self.flags)
                e.id = 1
                e.sample = 0
                segments[params.strobe_bscan_index].markers.append(e)

        # now make scan
        ffsc = FreeformScanConfig()
        ffsc.pattern = segments
        if doStrobe:
            ffsc.loop = False
        else:
            ffsc.loop = True

        scan = FreeformScan()
        scan.initialize(ffsc)
        return scan

    def getStrobe(self):
        if self.params.strobe_enabled:
            return EventStrobe(line=self.params.strobe_output_line, flags=Flags(self.flags), duration=100)
            #return EventStrobe(line=self.params.strobe_output_line, flags=Flags(self.flags), duration=1)
        else:
            return None

    def createEngineComponents(self, octuiparams: OCTUiParams, samples_per_record: int):

        fc = FormatPlannerConfig()
        fc.segments_per_volume = self.params.lines_per_volume
        fc.records_per_segment = self.params.ascans_per_bscan
        fc.adapt_shape = False
        fc.mask = Flags(self.flags)

        format_planner = FormatPlanner(get_logger("line format", self.log_level))
        format_planner.initialize(fc)

        # For saving volumes, this NullEndpoint is used. The volume_callback for this
        # endpoint will be called before that of the other endpoints. If needed, we open
        # the storage in the volume_callback for this endpoint when needed. The storage
        # is closed in the volume_callback for the SpectraStackEndpoint, which does the
        # saving/writing of volumes.
        null_endpoint = NullEndpoint(get_logger("Traffic cop(line)", self.log_level))

        # For DISPLAYING ascans (oct-processed data), slice away half the data.
        # This stack format executor isn't used with the other endpoints.
        sfec = StackFormatExecutorConfig()
        sfec.sample_slice = SimpleSlice(samples_per_record // 2)
        samples_to_save = sfec.sample_slice.count()
        sfe = StackFormatExecutor()
        sfe.initialize(sfec)

        # endpoint for display of ascans
        vshape = (self.params.lines_per_volume, self.params.ascans_per_bscan, samples_to_save)
        self._logger.info('Create StackDeviceTensorEndpointInt8 with shape {0:s}'.format(str(vshape)))
        ascan_endpoint = self._createAscanEndpoint(sfe, vshape, octuiparams.vtx, get_logger('line-ascan-endpoint-plot', self.log_level))

        sfec_spectra = StackFormatExecutorConfig()
        sfe_spectra = StackFormatExecutor()
        sfe_spectra.initialize(sfec_spectra)
        shape_spectra = (self.params.lines_per_volume, self.params.ascans_per_bscan, samples_per_record)
        self._logger.info("Create SpectraStackHostTensorEndpointUInt16 with shape {0:s}".format(str(shape_spectra)))
        spectra_endpoint = SpectraStackHostTensorEndpointUInt16(
            sfe_spectra, shape_spectra, get_logger("stack", self.log_level)
        )

        # make an endpoint for saving spectra data
        spectra_storage = SimpleStackUInt16(get_logger("line-spectra-storage", self.log_level))
        sfec = StackFormatExecutorConfig()
        sfe = StackFormatExecutor()
        sfe.initialize(sfec)
        storage_endpoint = SpectraStackEndpoint(sfe, spectra_storage, log=get_logger("line-spectra-endpoint", self.log_level))

        self._components = ScanGUIHelperComponents(
            format_planner=format_planner,
            null_endpoint=null_endpoint,
            storage_endpoint=storage_endpoint,
            spectra_endpoint=spectra_endpoint,
            storage=spectra_storage,
            ascan_endpoint=ascan_endpoint,
            plot_widget=self.getPlotWidget(ascan_endpoint),
        )

    def new_slice(self, y0, y1):
        # the cross-section's depth slab (rows y0..y1, end exclusive)
        self._ascan_trace_widget.set_samples(slice(int(y0), int(y1)))

    def slice_cleared(self):
        self._ascan_trace_widget.set_samples(slice(None))

    def getPlotWidget(self, ascan_endpoint) -> QWidget:
        # self._mpsw = MPSW()
        self._cross_widget = CrossSectionImageWidget(ascan_endpoint, cmap=mpl.colormaps["gray"], title="Cross section")
        self._cross_panel = ImageContrastPanel(self._cross_widget)
        self._ascan_trace_widget = TraceWidget(
            ascan_endpoint,
            title="Ascan",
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

        # apply settings
        self._cross_panel.applySettings(self.settings, "cross")

        if "ascan.ylim.db" in self.settings:
            self._ascan_trace_widget.set_ylim(self.settings["ascan.ylim.db"])

        # the cross-section's depth slab limits the A-scan plot
        self._cross_widget.new_slice.connect(self.new_slice)
        self._cross_widget.slice_cleared.connect(self.slice_cleared)

        # callbacks
        ascan_endpoint.aggregate_segment_callback = self.cb_ascan

        #
        hbox = QHBoxLayout()
        hbox.addWidget(self._cross_panel)
        hbox.addWidget(self._ascan_trace_widget)
        w = QWidget()
        w.setLayout(hbox)
        # return self._mpsw
        return w
