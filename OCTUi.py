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
from PyQt5.QtWidgets import QApplication, QFileDialog, QLabel, QMessageBox
from serial import SerialException
from vortex.engine import Engine
from vortex.storage import SimpleStackConfig, SimpleStackHeader
from vortex_tools.scan import active_intervals

from LaserSource import LaserNotOnError, LaserSource
from OCTUiMainWindow import OCTUiMainWindow
from OCTUiParams import OCTUiParams, default_config_path
from ScanGUIHelper import ScanGUIHelper
from scanGUIHelperFactory import scanGUIHelperFactory
from ScanPatternDialog import ScanPatternDialog
from VtupUtilities import python_log_level
from VtxEngine import VtxEngine
from VtxEngineParams import AcquisitionType, check_scan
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
        self._scanPatternDialog: ScanPatternDialog | None = None
        # set while the scan type selector is put back after a scan could not be built
        self._reverting_scan_type = False

        # check git tags and dump to screen
        repo_directory = Path(__file__).parent.resolve()
        repo = Repo(repo_directory)
        self._logger.info(
            "OCTUi {0:s} starting...".format(repo.git.describe(tags=True, always=True, dirty=True, long=True))
        )
        version = importlib.metadata.version("vortex-oct.cuda12x")
        self._logger.info("Using vortex %s", version)

        # load the default config file. Other config files can be loaded from the File menu.
        self._params = OCTUiParams()
        self._applyLogLevel()

        self._octDialog = OCTUiMainWindow()

        # add permanent status widgets to the status bar. The clock is a permanent widget (not
        # showMessage) so the temporary message area stays free for the plots' key hints.
        self._labelClock = QLabel()
        self._octDialog.statusBar().addPermanentWidget(self._labelClock)
        # timing of the scan being output (set when a scan is sent to the engine, cleared on stop)
        self._labelScanTiming = QLabel()
        self._octDialog.statusBar().addPermanentWidget(self._labelScanTiming)
        self._labelEngineStatus = QLabel("Not started...")
        self._octDialog.statusBar().addPermanentWidget(self._labelEngineStatus)

        # remove this now. By default the stacked widget comes with a single page.
        self._octDialog.stackedWidgetDummy.removeWidget(self._octDialog.stackedWidgetDummyPage1)

        # Create GUI helpers and initialize widgets from the params
        self._buildFromParams()

        # connections.
        self._octDialog.widgetDispersion.valueChanged.connect(self.dispersionChanged)
        self._octDialog.widgetScanConfig.scanTypeChanged.connect(self.scanTypeChanged)
        self._octDialog.gbSaveVolumes.saveNVolumes.connect(self.saveNVolumes)
        self._octDialog.gbSaveVolumes.saveContVolumes.connect(self.saveContVolumes)
        self._octDialog.gbSaveVolumes.enableSaving(False)
        self._octDialog.gbSaveVolumes.dataRootChanged.connect(self.dataRootChanged)
        self._octDialog.actionSaveSettings.triggered.connect(self.saveSettings)
        self._octDialog.actionSaveSettingsAs.triggered.connect(self.saveSettingsAs)
        self._octDialog.actionLoadSettings.triggered.connect(self.loadSettings)
        self._octDialog.actionShowScanPattern.triggered.connect(self.showScanPattern)
        self._octDialog.dialogClosing.connect(self.dialogClosing)
        self._octDialog.pbEtc.clicked.connect(self.etcClicked)
        self._octDialog.pbStart.clicked.connect(self.startClicked)
        self._octDialog.pbStop.clicked.connect(self.stopClicked)
        self._octDialog.pbStart.enabled = True
        self._octDialog.pbStop.enabled = False
        self._octDialog.resize(1600, 1200)
        self._octDialog.show()

    def scanTypeChanged(self, index: int):
        previous = self._params.scn.current_index
        self._params.scn.current_index = index
        # only do this if the engine exists.
        # This isn't a clean way to test, as the existence of the engine might
        # not be the best test here.
        if self._vtxengine:
            self._octDialog.stackedWidgetDummy.setCurrentIndex(index)
        if self._reverting_scan_type:
            # going back to the scan that is still running: it needs no new scan
            return
        helper = self._guihelpers[index]
        if not self.connectCurrentScan(helper) and self._engineRunning() and previous != index:
            # the new scan could not be built, so the previous one is still running: select it again
            self._reverting_scan_type = True
            try:
                self._octDialog.widgetScanConfig.setCurrentIndex(previous)
            finally:
                self._reverting_scan_type = False
        self._refreshScanPattern()

    def _currentHelper(self) -> ScanGUIHelper:
        return self._guihelpers[self._params.scn.current_index]

    def showScanPattern(self):
        """Show the window that plots the selected scan type's pattern."""
        if self._scanPatternDialog is None:
            self._scanPatternDialog = ScanPatternDialog(self._currentHelper, self._octDialog)
        self._scanPatternDialog.refresh()
        self._scanPatternDialog.show()
        self._scanPatternDialog.raise_()
        self._scanPatternDialog.activateWindow()

    def _refreshScanPattern(self):
        # the scan type or the helpers changed: redraw the pattern window if it is open
        if self._scanPatternDialog is not None and self._scanPatternDialog.isVisible():
            self._scanPatternDialog.refresh()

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

    def _buildFromParams(self):
        """Create the scan GUI helpers and initialize the widgets from self._params.

        Called at startup, and after loading settings from a file (when the old helpers and their
        widgets have been removed).
        """
        # Adding the first scan type changes the combo box index, and scanTypeChanged writes it
        # into self._params.scn.current_index, so remember the configured index first.
        current_index = self._params.scn.current_index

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

        self._params.scn.current_index = current_index
        self._octDialog.widgetScanConfig.setCurrentIndex(current_index)

        # must initialize dispersion widget. Scan config widgets are initialized on creation
        self._octDialog.widgetDispersion.setDispersion(self._params.vtx.dispersion)

        # restore the data folder. If it no longer exists the group box keeps its current value for
        # this run, but the saved value is left alone so the config isn't changed silently.
        if self._params.data_root:
            self._octDialog.gbSaveVolumes.setDataRoot(self._params.data_root)

    def _teardownScanHelpers(self):
        """Remove the scan GUI helpers, their edit widgets and plot widgets. The engine must be stopped."""
        # the old engine was built with the old helpers' endpoints
        self._vtxengine = None
        while self._octDialog.stackedWidgetDummy.count():
            w = self._octDialog.stackedWidgetDummy.widget(0)
            self._octDialog.stackedWidgetDummy.removeWidget(w)
            w.deleteLater()
        self._octDialog.widgetScanConfig.clearScanTypes()
        self._guihelpers = []

    def _engineRunning(self) -> bool:
        return self._vtxengine is not None and not self._vtxengine._engine.done

    def _collectParams(self):
        """Update self._params from the GUI (scan params, dispersion, plot settings)."""
        self._getAllParams()
        self._getPlotSettings()

    def saveSettings(self):
        """File > Save settings: write the current settings to the default config file."""
        self._collectParams()
        try:
            self._params.save()
        except OSError as e:
            self._logger.error("Cannot save settings to %s: %s", self._params.path, e)
            QMessageBox.critical(self._octDialog, "Save settings", "Cannot save settings:\n{0:s}".format(str(e)))
            return
        self._logger.info("Saved settings to %s", self._params.path)
        self._octDialog.statusBar().showMessage("Saved settings to {0:s}".format(str(self._params.path)), 5000)

    def saveSettingsAs(self):
        """File > Save settings as: write the current settings to a file the user chooses."""
        self._collectParams()
        default_file = default_config_path.parent / datetime.now().strftime("octui-saved-%Y-%m-%d-%H%M.conf")
        filename, _ = QFileDialog.getSaveFileName(
            self._octDialog, "Save settings as", str(default_file), "Config files (*.conf);;All files (*)"
        )
        if not filename:
            return
        try:
            self._params.save(filename)
        except OSError as e:
            self._logger.error("Cannot save settings to %s: %s", filename, e)
            QMessageBox.critical(self._octDialog, "Save settings as", "Cannot save settings:\n{0:s}".format(str(e)))
            return
        self._logger.info("Saved settings to %s", filename)
        self._octDialog.statusBar().showMessage("Saved settings to {0:s}".format(filename), 5000)

    def loadSettings(self):
        """File > Load settings from file: replace the current settings and rebuild the scan widgets."""
        if self._engineRunning():
            QMessageBox.information(self._octDialog, "Load settings", "Stop the engine before loading settings.")
            return

        # offer to save unsaved changes first
        self._collectParams()
        if self._params.isdirty():
            button = QMessageBox.question(
                self._octDialog,
                "Load settings",
                "Save current settings to {0:s} first?".format(str(self._params.path)),
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            )
            if button == QMessageBox.Cancel:
                return
            if button == QMessageBox.Save:
                self.saveSettings()

        filename, _ = QFileDialog.getOpenFileName(
            self._octDialog,
            "Load settings from file",
            str(default_config_path.parent),
            "Config files (*.conf);;All files (*)",
        )
        if not filename:
            return

        try:
            new_params = OCTUiParams(config_file=filename)
        except Exception as e:
            self._logger.exception("Cannot load settings from %s", filename)
            QMessageBox.critical(
                self._octDialog, "Load settings", "Cannot load settings from {0:s}:\n{1:s}".format(filename, str(e))
            )
            return

        # Save (and the prompt on exit) still write the default config file. The loaded settings
        # don't match that file, so they count as unsaved changes.
        new_params.path = self._params.path
        new_params.mark_dirty()
        self._params = new_params

        self._teardownScanHelpers()
        self._buildFromParams()
        self._refreshScanPattern()
        self._applyLogLevel()

        self._logger.info("Loaded settings from %s", filename)
        self._octDialog.statusBar().showMessage("Loaded settings from {0:s}".format(filename), 5000)

    def dialogClosing(self):
        self.stopClicked()
        self._collectParams()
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

            # check that the selected scan can be built with these settings and galvo limits
            current = self._guihelpers[self._params.scn.current_index]
            try:
                check_scan(current.getScan())
            except RuntimeError as e:
                self._logger.error(
                    "Cannot start: scan '%s' cannot be built: %s. Change its settings (smaller extent, more "
                    "A-scans per B-scan) or the galvo limits in the Engine Configuration.",
                    current.name,
                    e,
                )
                return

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
            self._octDialog.actionLoadSettings.setEnabled(False)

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

    def connectCurrentScan(self, helper: ScanGUIHelper) -> bool:
        """Send the helper's scan to the engine (if it exists). Returns False if the scan could not be built."""

        if helper.has_components():
            helper.components.null_endpoint.volume_callback = self.volumeCallback
            helper.components.storage_endpoint.volume_callback = self.volumeCallback2

            # the engine might not yet be created, if this is initialization
            if self._vtxengine:
                self._logger.info("Connect scan '{0:s}' to engine.".format(helper.name))
                try:
                    scan = check_scan(helper.getScan())
                except RuntimeError as e:
                    # e.g. the path does not fit the galvo limits: the running scan is left alone
                    self._logger.error(
                        "Cannot use scan '%s': %s. Change its settings (smaller extent, more A-scans per B-scan) "
                        "or the galvo limits in the Engine Configuration.",
                        helper.name,
                        e,
                    )
                    return False
                # read the scan's timing before the engine has it
                self._showScanTiming(helper.name, scan)
                self._vtxengine._engine.scan_queue.interrupt(scan)
            else:
                self._logger.info("Cannot connect scan '{0:s}' to engine yet...".format(helper.name))

        else:
            self._logger.info("Cannot connect scan '{0:s}' to engine (no components yet)...".format(helper.name))
        return True

    def _showScanTiming(self, name: str, scan) -> None:
        """Show the time per A-scan and per volume of the scan being sent to the engine.

        Scans are planned at the engine's sweep rate (apply_scan_limits), so one scan sample is one
        sweep. A volume's samples include the flyback between B-scans.
        """
        try:
            dt = scan.config.sampling_interval
            samples = len(scan.scan_buffer())
            acquired = sum(b - a + 1 for a, b, _ in active_intervals(scan.scan_markers(), last_sample=samples - 1))
        except Exception:
            self._logger.exception("Cannot read the timing of scan '%s'", name)
            self._labelScanTiming.clear()
            return
        volume = samples * dt
        self._labelScanTiming.setText(
            "{0:s}: {1:.2f} µs/A-scan · {2:.1f} ms/volume ({3:.2f} vol/s)".format(
                name, dt * 1e6, volume * 1e3, 1.0 / volume if volume > 0 else 0.0
            )
        )
        self._labelScanTiming.setToolTip(
            "{0:d} sweeps per volume, {1:d} of them acquired A-scans (the rest is flyback)".format(samples, acquired)
        )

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
        self._labelScanTiming.clear()
        self._labelScanTiming.setToolTip("")
        if self._vtxengine is not None:
            self._octDialog.pbEtc.setEnabled(True)
            self._octDialog.pbStart.setEnabled(True)
            self._octDialog.pbStop.setEnabled(False)
            self._octDialog.actionLoadSettings.setEnabled(True)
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
