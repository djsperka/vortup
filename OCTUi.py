import importlib.metadata
import logging
import os
import sys
from datetime import datetime
from json import dumps
from pathlib import Path

import cupy  # noqa: F401  (kept deliberately: load CUDA/cupy before the engine is built)
import matplotlib as mpl
from git import Repo
from PyQt5.QtCore import QDateTime, QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import QApplication, QLabel, QMessageBox
from serial import SerialException
from vortex.engine import Engine
from vortex.storage import SimpleStackConfig, SimpleStackHeader

from LaserSource import LaserNotOnError, LaserSource
from OCTUiMainWindow import OCTUiMainWindow
from OCTUiParams import OCTUiParams
from ScanGUIHelper import ScanGUIHelper
from scanGUIHelperFactory import scanGUIHelperFactory
from VtupUtilities import python_log_level
from VtxEngine import VtxEngine
from VtxEngineParams import AcquisitionType
from VtxEngineParamsDialog import VtxEngineParamsDialog


class OCTUi(QObject):
    stopengine = pyqtSignal()

    def __init__(self):
        super().__init__()  # Call the inherited class' __init__ method

        # self._testlogger = get_console_logger("OCTUI-Main")
        self._logger = logging.getLogger("OCTUi")
        self._vtxengine : VtxEngine | None = None
        self._cross_widget = None
        self._trace_widget = None
        self._savingVolumesNow = False
        self._savingVolumesStopNow = False
        self._savingVolumesThisMany = 0
        self._savingVolumesThisManySaved = 0
        self._savingVolumesRequested = False
        self._timer = QTimer()
        self._timer.timeout.connect(self.showTime)
        self._guihelpers = []

        # check git tags and dump to screen
        repo_directory = Path(__file__).parent.resolve()
        repo = Repo(repo_directory)
        self._logger.info(
            "OCTUi {0:s} starting...".format(repo.git.describe(tags=True, always=True, dirty=True, long=True))
        )
        version = importlib.metadata.version("vortex-oct.cuda12x")
        self._logger.info("Using vortex %s", version)

        # load config file - default file only!
        # TODO - make it configurable, or be able to load a diff't config.
        self._params = OCTUiParams()
        self._applyLogLevel()

        self._octDialog = OCTUiMainWindow()

        # add permanent status widgets to the status bar. The clock is a permanent widget (not
        # showMessage) so the temporary message area stays free for the plots' key hints.
        self._labelClock = QLabel()
        self._octDialog.statusBar().addPermanentWidget(self._labelClock)
        self._labelEngineStatus = QLabel("Not started...")
        self._octDialog.statusBar().addPermanentWidget(self._labelEngineStatus)

        # remove this now. By default the stacked widget comes with a single page.
        self._octDialog.stackedWidgetDummy.removeWidget(self._octDialog.stackedWidgetDummyPage1)

        # Create and initialize GUI Helpers
        for number, (name, cfg) in enumerate(self._params.scn.scans.items()):
            flag = 1 << number
            self._logger.info("Found scan config {0:s},{1:x}".format(name, flag))
            # are there settings for this scan config?
            if name in self._params.settings:
                s = self._params.settings[name]
                self._logger.debug("Found settings: {0:s}".format(dumps(s)))
            else:
                s = {}

            self._guihelpers.append(scanGUIHelperFactory(name, flag, cfg, s, self))
            self._octDialog.widgetScanConfig.addScanType(name, self._guihelpers[-1].edit_widget)

        self._octDialog.widgetScanConfig.setCurrentIndex(self._params.scn.current_index)

        # must initialize dispersion widget. Scan config widgets are initialized on creation
        self._octDialog.widgetDispersion.setDispersion(self._params.vtx.dispersion)

        # connections.
        self._octDialog.widgetDispersion.valueChanged.connect(self.dispersionChanged)
        self._octDialog.widgetScanConfig.scanTypeChanged.connect(self.scanTypeChanged)
        self._octDialog.gbSaveVolumes.saveNVolumes.connect(self.saveNVolumes)
        self._octDialog.gbSaveVolumes.saveContVolumes.connect(self.saveContVolumes)
        self._octDialog.gbSaveVolumes.enableSaving(False)
        # restore the data folder. If it no longer exists the group box keeps its default for
        # this run, but the saved value is left alone so the config isn't changed silently.
        if self._params.data_root:
            self._octDialog.gbSaveVolumes.setDataRoot(self._params.data_root)
        self._octDialog.gbSaveVolumes.dataRootChanged.connect(self.dataRootChanged)
        self._octDialog.dialogClosing.connect(self.dialogClosing)
        self._octDialog.pbEtc.clicked.connect(self.etcClicked)
        self._octDialog.pbStart.clicked.connect(self.startClicked)
        self._octDialog.pbStop.clicked.connect(self.stopClicked)
        self._octDialog.pbStart.enabled = True
        self._octDialog.pbStop.enabled = False
        self._octDialog.resize(1600, 1200)
        self._octDialog.show()

    def scanTypeChanged(self, index: int):
        self._params.scn.current_index = index
        # only do this if the engine exists.
        # This isn't a clean way to test, as the existence of the engine might
        # not be the best test here.
        if self._vtxengine:
            self._octDialog.stackedWidgetDummy.setCurrentIndex(index)
        helper = self._guihelpers[index]
        self.connectCurrentScan(helper)

    def dispersionChanged(self, dispersion: tuple[float, float]):
        if self._vtxengine is not None:
            # set updated value in parameters
            # must do this here so the change will trigger "want to save?"
            self._params.dispersion = self._octDialog.widgetDispersion.getDispersion()

            # separately tell engine to update
            self._vtxengine.update_dispersion(dispersion)
            self._logger.info("Updated dispersion to ({:e},{:e})".format(*dispersion))

    def dataRootChanged(self, folder: str):
        # marks the params dirty, so the folder is saved if the user saves on exit
        self._params.data_root = folder
        self._logger.info("Data folder set to {0:s}".format(folder))

    def dialogClosing(self):
        self.stopClicked()
        self._getAllParams()
        self._getPlotSettings()
        if self._params.isdirty():
            dlg = QMessageBox(self._octDialog)
            dlg.setWindowTitle("OCTUi is exiting...")
            dlg.setText("Save engine parameters?")
            dlg.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
            dlg.setIcon(QMessageBox.Question)
            button = dlg.exec()
            if button == QMessageBox.Yes:
                self._logger.info("Saving engine parameters...")
                self._params.save()

    def etcClicked(self):
        self._cfgDialog = VtxEngineParamsDialog(self._params.vtx)
        self._cfgDialog.finished.connect(self.etcFinished)
        self._cfgDialog.show()

    def _applyLogLevel(self):
        # vortex-scale log_level (0=trace ... 3=warn) -> Python logging level for app loggers.
        # vortex components get cfg.log_level directly when the engine is built.
        logging.getLogger().setLevel(python_log_level(self._params.vtx.log_level))

    def etcFinished(self, v):
        if v == 1:
            self._params.vtx = self._cfgDialog.getEngineParameters()
            self._applyLogLevel()

    def _getAllParams(self):
        # fetch current configuration for acq and scan params. The items
        # in the engineConfig are updated when that dlg is accepted, so no
        # fetch here.
        self._params.scn = self._octDialog.widgetScanConfig.getScanParams()

        # get current dispersion parameters
        self._params.vtx.dispersion = self._octDialog.widgetDispersion.getDispersion()

    def _getPlotSettings(self):

        # get settings if components have been created.
        # If one of the helpers has no components, then they all probably do not.
        if all(helper.has_components() for helper in self._guihelpers):
            settings = {}
            for helper in self._guihelpers:
                settings[helper.name] = helper.getSettings()
            self._params.settings = settings

    def startClicked(self):

        # check if profiling was requested
        if self._params.vtx.save_profiler_data:
            os.environ["VORTEX_PROFILER_LOG"] = "profiler.log"
        elif os.environ.get("VORTEX_PROFILER_LOG") is not None:
            os.environ["VORTEX_PROFILER_LOG"] = ""

        # now build engine
        try:
            # update params with ui
            self._getAllParams()

            # get oct engine ready
            if self._vtxengine:
                if not self._vtxengine._engine.done:
                    self._logger.warning("engine is not stopped")
                    return
                del self._vtxengine
            self._vtxengine = None

            # check if laser source is present and on. If not, throw an error.
            if self._params.vtx.acquisition_type == AcquisitionType.ALAZAR_ACQUISITION and self._params.vtx.laser_port:
                with LaserSource(self._params.vtx.laser_port) as laser:
                    if not laser.is_on():
                        raise LaserNotOnError("Laser source is not on")
                    else:
                        self._logger.info(laser.info())

            # create engine
            self._logger.info("Setting up OCT engine...")
            self._vtxengine = VtxEngine(self._params, self._guihelpers)
            self._vtxengine._engine.event_callback = self.engineEventCallback
            self.stopengine.connect(self._engineErrorCallback, Qt.ConnectionType.QueuedConnection)

            # Clear out widgets previously located in the stacked widget, then add
            # newly-created plots.
            for _i in range(self._octDialog.stackedWidgetDummy.count()):
                self._octDialog.stackedWidgetDummy.removeWidget(self._octDialog.stackedWidgetDummy.widget(0))

            for helper in self._guihelpers:
                self._octDialog.stackedWidgetDummy.addWidget(helper.components.plot_widget)

            # make plots visible
            self._octDialog.stackedWidgetDummy.setCurrentIndex(self._params.scn.current_index)

            self._vtxengine._engine.scan_queue.clear()
            self.connectCurrentScan(self._guihelpers[self._params.scn.current_index])

            # now start the actual engine
            self._vtxengine._engine.start()

            # status timer
            self._timer.start(1000)

            # engine has started without error, so fix up buttons
            self._octDialog.pbEtc.setEnabled(False)
            self._octDialog.pbStart.setEnabled(False)
            self._octDialog.pbStop.setEnabled(True)

        # Problems the user can fix: log a clear message, no traceback.
        except LaserNotOnError as e:
            self._logger.error("Cannot start engine: %s. Turn on the laser source and press Start again.", e)
        except SerialException as e:
            self._logger.error(
                "Cannot connect to laser source on %s: %s. Check power and USB connection.",
                self._params.vtx.laser_port,
                e,
            )
        # Anything else (e.g. vortex failing to configure hardware): log with traceback.
        except RuntimeError:
            self._logger.exception("Failed to start the OCT engine")

    def connectCurrentScan(self, helper: ScanGUIHelper):

        if helper.has_components():
            helper.components.null_endpoint.volume_callback = self.volumeCallback
            helper.components.storage_endpoint.volume_callback = self.volumeCallback2

            # the engine might not yet be created, if this is initialization
            if self._vtxengine:
                self._logger.info("Connect scan '{0:s}' to engine.".format(helper.name))
                self._vtxengine._engine.scan_queue.interrupt(helper.getScan())
            else:
                self._logger.info("Cannot connect scan '{0:s}' to engine yet...".format(helper.name))

        else:
            self._logger.info("Cannot connect scan '{0:s}' to engine (no components yet)...".format(helper.name))

    def showTime(self):
        current_time = QDateTime.currentDateTime()
        formatted_time = current_time.toString("yyyy-MM-dd hh:mm:ss dddd")
        # self._logger.info(formatted_time)
        self._labelClock.setText(formatted_time)
        status = self._vtxengine._engine.status()
        if status.active:
            self._labelEngineStatus.setText(
                "Active: blk_util {0:f} disp_blks {1:d} inflight_blks {2:d}".format(
                    status.block_utilization, status.dispatched_blocks, status.inflight_blocks
                )
            )
        else:
            self._labelEngineStatus.setText("Not running.")

    def engineEventCallback(self, event, thingy):
        if event == Engine.Event.Start:
            self._octDialog.gbSaveVolumes.enableSaving(True)
        elif event == Engine.Event.Shutdown:
            self._octDialog.gbSaveVolumes.enableSaving(False)
        elif event == Engine.Event.Error:
            self._logger.error("Error event from engine.")
            self.stopengine.emit()

    # def printStatus(self, s):
    #     if self._vtxengine is not None:
    #         status = self._vtxengine._engine.status()
    #         self._logger.info(
    #             s
    #             + "\nactive? {0:d}\nblock_utilization {1:f}\ndispatch_completion {2:f}\ndispatched_blocks {3:d}\ninflight_blocks {4:d}\n".format(
    #                 status.active,
    #                 status.block_utilization,
    #                 status.dispatch_completion,
    #                 status.dispatched_blocks,
    #                 status.inflight_blocks,
    #             )
    #         )

    def _stopGUI(self, bStopEngineToo):
        self._timer.stop()
        if self._vtxengine is not None:
            self._octDialog.pbEtc.setEnabled(True)
            self._octDialog.pbStart.setEnabled(True)
            self._octDialog.pbStop.setEnabled(False)
            if bStopEngineToo:
                self._vtxengine.stop()

    def _engineErrorCallback(self):
        self._stopGUI(False)

    def stopClicked(self):
        self._stopGUI(True)

    def scanCallback(self, arg0, arg1):
        self._logger.info("scanCallback({0:d}, {1:d})".format(arg0, arg1))

    def segmentCallback(self, arg0, arg1, arg2, arg3):
        self._logger.info("segmentCallback({0:d}, {1:d}, {2:d}, {3:d})".format(arg0, arg1, arg2, arg3))

    def aggregateSegmentCallback(self, v):
        self._logger.info("aggregateSegmentCallback({0:s})".format(str(v)))

    def volumeCallback(self, sample_idx, scan_idx, volume_idx):
        """Volume callback of the null endpoint: lets the current helper handle the end of a volume.

        Saving is handled in volumeCallback2 (the storage endpoint's callback), not here. This
        callback runs before the storage endpoint has written the block that ended the volume, so
        storage opened here would receive the end of the volume just finished.

        Args:
            sample_idx (int): sample index
            scan_idx (int): scan index
            volume_idx (int): volume index
        """
        helper = self._guihelpers[self._params.scn.current_index]
        helper.volume(sample_idx, scan_idx, volume_idx)

    def volumeCallback2(self, sample_idx, scan_idx, volume_idx):
        """Volume callback of the storage endpoint: opens and closes the storage for saving volumes.

        vortex calls this at a volume boundary, after the storage endpoint has written the volume
        that just ended and before it writes the next one (also when one block holds the end of
        one volume and the start of the next). So:

        - If saving was requested, open the storage now: the first volume written to it is the
          next one, complete from its first A-scan.
        - If saving is in progress, the volume that just ended has been fully written: count it,
          and close the storage once enough volumes are saved (or Stop was pressed).

        The two cases are exclusive, so the volume end that opens the storage never counts.

        Args:
            sample_idx (int): sample index
            scan_idx (int): scan index
            volume_idx (int): volume index
        """
        helper = self._guihelpers[self._params.scn.current_index]
        if self._savingVolumesNow:
            self._savingVolumesThisManySaved += 1
            if self._savingVolumesStopNow or (
                self._savingVolumesThisMany > 0 and self._savingVolumesThisManySaved == self._savingVolumesThisMany
            ):
                self._closeStorage(helper)
        elif self._savingVolumesRequested:
            self._openStorage(helper, sample_idx, scan_idx, volume_idx)

    def _openStorage(self, helper: ScanGUIHelper, sample_idx: int, scan_idx: int, volume_idx: int) -> None:
        """Open the helper's storage, and write the current params next to it. Called from volumeCallback2."""
        shape = helper.components.spectra_endpoint.tensor.shape
        self._logger.info(
            "volumeCallback2(%d, %d, %d), helper=%s, shape=%s: open storage",
            sample_idx, scan_idx, volume_idx, helper.name, str(tuple(shape)),
        )

        (bOK, baseFilename) = self.checkFileSaveStuff()
        if not bOK:
            self._logger.warning("Cannot open file {0:s} for saving.".format(baseFilename))
            self._savingVolumesRequested = False
            return

        # # HACK: dump the spectra endpoint's buffer. This is the volume that just ended, not the
        # # first saved volume, which starts now.
        # import numpy as np

        # with helper.components.spectra_endpoint.tensor as volume:
        #     tmpFilename = baseFilename + ".dat"
        #     with open(tmpFilename, "wb") as f:
        #         np.save(f, volume)
        #         self._logger.info("Saved data to {0:s}".format(tmpFilename))

        # Create SimpleStackConfig to config storage
        npsc = SimpleStackConfig()

        # shape is a mystery. Let's just copy what the endpoint is.
        # TODO Must figure out why this volume doesn't match acq params (see esp. non-raster scan)
        npsc.shape = [shape[0], shape[1], shape[2], 1]
        npsc.header = SimpleStackHeader.NumPy
        npsc.path = baseFilename + ".npy"
        self._logger.info("Open storage at {0:s}.".format(baseFilename))
        helper.components.storage.open(npsc)
        self._savingVolumesNow = True
        self._savingVolumesRequested = False
        # self._savingVolumesThisMany was set when saving was requested (saveNVolumes / saveContVolumes)
        self._savingVolumesThisManySaved = 0
        self._octDialog.gbSaveVolumes.enableSaving(False, self._savingVolumesThisMany == 0)

        # now write metadata file (same as conf file)
        self._params.save(baseFilename + ".conf")

    def _closeStorage(self, helper: ScanGUIHelper) -> None:
        """Close the helper's storage and reset the saving state. Called from volumeCallback2."""
        self._logger.info("Saved {0:d} volumes.".format(self._savingVolumesThisManySaved))
        self._savingVolumesNow = False
        self._savingVolumesStopNow = False
        self._savingVolumesThisManySaved = 0
        self._savingVolumesThisMany = 0
        self._savingVolumesRequested = False
        helper.components.storage.close()
        self._octDialog.gbSaveVolumes.enableSaving(True)

    def checkFileSaveStuff(self) -> tuple[bool, str]:
        """This function will verify that the file save root folder is accessible. If so,
        a new folder with the name yyyy-MM-dd is created (if it doesn't already exist). A new
        filename WITHOUT EXTENSION is generated and returned.
        """

        # Try to create new folder
        now = datetime.now()
        sFolder = now.strftime("%Y-%m-%d")
        sFileBase = now.strftime("%Y-%m-%d-%H%M%S")
        p = self._octDialog.gbSaveVolumes.pathDataRoot / sFolder
        p.mkdir(parents=True, exist_ok=True)
        return (True, str(p / sFileBase))

    def saveNVolumes(self, n: int):
        self._savingVolumesRequested = True
        self._savingVolumesThisMany = n
        self._octDialog.gbSaveVolumes.enableSaving(False, False)

    def saveContVolumes(self):
        """This slot is called when the "Save Continuous" button is pushed. If not currently saving, then
        proceed to open the file and start saving. If already saving, though, this button is a toggle and
        should stop saving.
        """

        if not self._savingVolumesNow:
            self._savingVolumesRequested = True
            self._savingVolumesThisMany = 0
            self._octDialog.gbSaveVolumes.enableSaving(False, True)
        else:
            self._savingVolumesStopNow = True


def setup_logging():

    # format
    DATE_FORMAT = "%d-%b-%Y %H:%M:%S"
    # FORMAT = '%(asctime)s.%(msecs)03d [%(name)s] %(filename)s:%(lineno)d\t%(levelname)s:\t%(message)s'
    FORMAT = "[%(asctime)s.%(msecs)03d] %(name)s\t(%(levelname).1s) %(message)s"
    logging.basicConfig(format=FORMAT, datefmt=DATE_FORMAT, level=logging.DEBUG)

    # This was in  the examples, not sure why.
    logging.getLogger("matplotlib").setLevel(logging.WARNING)
    logging.getLogger("git.util").setLevel(logging.WARNING)
    logging.getLogger("git.cmd").setLevel(logging.WARNING)

    # # set up colored logging to console
    # formatter = logging.Formatter('%(asctime)s.%(msecs)03d [%(name)s] %(filename)s:%(lineno)d\t%(levelname)s:\t%(message)s')
    # console_handler = RainbowLoggingHandler(sys.stderr)
    # console_handler.setFormatter(formatter)
    # root_logger.addHandler(console_handler)


def setup_plotting():
    mpl.rcParams["axes.facecolor"] = "k"
    mpl.rcParams["lines.linewidth"] = 1


if __name__ == "__main__":
    setup_logging()
    setup_plotting()
    app = QApplication(sys.argv)
    octui = OCTUi()
    app.exec_()
