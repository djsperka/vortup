import logging
from datetime import datetime
from pathlib import Path

from platformdirs import user_data_dir
from PyQt5.QtCore import pyqtSignal
from PyQt5.QtWidgets import QApplication, QFileDialog, QGroupBox, QWidget

from Ui_SaveVolumeGroupBox import Ui_SaveVolumeGroupBox

logger = logging.getLogger("SaveVolumeGroupBox")

class SaveVolumeGroupBox(QGroupBox, Ui_SaveVolumeGroupBox):
    # signal emitted with dialog is closing
    saveContVolumes = pyqtSignal()
    saveNVolumes = pyqtSignal(int)
    # emitted with the new folder when the user picks a data folder
    dataRootChanged = pyqtSignal(str)
    saveContText = "Save Continuous"
    stopContText = "STOP Save Continuous"

    def __init__(self, parent: QWidget = None, root_folder: str = None):
        """Instantiate class

        Args:
        """
        super().__init__(parent)
        self.setupUi(self)
        self.pbSelectFolder.clicked.connect(self.__getFolder)
        self.pathDataRoot = Path(user_data_dir())
        if root_folder is not None:
            self.setDataRoot(root_folder)
        self.__updateLabels()
        self.pbSaveContinuous.clicked.connect(self.saveContVolumes)
        self.pbSaveFixedN.clicked.connect(self.__saveFixedN)

    def __saveFixedN(self):
        self.saveNVolumes.emit(self.sbN.value())

    # def getFileSaveConfig(self):
    #     cfg = FileSaveConfig(self._saveDataType)
    #     cfg.save = self._cb.isChecked()
    #     cfg.filename = self._filename
    #     cfg.extension = self._extension
    #     return cfg

    # def __enableDisable(self):
    #     if self._cb.isChecked():
    #         if self._filename:
    #             self._pb.setEnabled(True)
    #             self._label.setText(self._filename)
    #         else:
    #             self._cb.setChecked(False)
    #             self._label.setText("not saving data")
    #     else:
    #         self._pb.setEnabled(False)
    #         self._label.setText("not saving data")

    # def __cbToggled(self, bChecked):
    #     print("Checked: ", str(bChecked))
    #     if bChecked:
    #         # See if filename selected. If not, open dialog.
    #         if not self._filename:
    #             filename, extension = self.__getFileNameExt(self._filename)
    #             if filename:
    #                 self._filename = filename
    #                 self._extension = extension
    #     self.__enableDisable()

    def setDataRoot(self, folder: str) -> bool:
        """Use `folder` as the data root if it is an existing folder.

        Otherwise log a warning and keep the current folder. Returns True if the folder was used.
        Does not emit dataRootChanged, which is only for the user's choices.
        """
        p = Path(folder)
        if not p.is_dir():
            logger.warning("Data folder {0:s} is not an existing folder, using {1:s}".format(folder, str(self.pathDataRoot)))
            return False
        self.pathDataRoot = p
        self.__updateLabels()
        return True

    def __getFolder(self, folder: str = ""):
        # start the picker at the current folder
        selected_folder = QFileDialog.getExistingDirectory(self, "Select folder", str(self.pathDataRoot))
        if len(selected_folder) > 0:
            self.pathDataRoot = Path(selected_folder)
            self.dataRootChanged.emit(str(self.pathDataRoot))
        self.__updateLabels()

    def __updateLabels(self):
        self.labelFolder.setText(str(self.pathDataRoot))
        self.pathDataActual = self.pathDataRoot / datetime.today().strftime("%Y-%m-%d")
        # self.labelStatus.setText("Data will be saved to folder {0:s}".format(str(self.pathDataActual)))

    def enableSaving(self, bEnable: bool = True, bEnableStop=False):
        self.sbN.setEnabled(bEnable)
        self.pbSaveFixedN.setEnabled(bEnable)
        self.pbSaveContinuous.setEnabled(bEnable)
        if bEnable:
            self.pbSaveContinuous.setText(self.saveContText)
        elif bEnableStop:
            self.pbSaveContinuous.setEnabled(bEnableStop)
            self.pbSaveContinuous.setText(self.stopContText)


if __name__ == "__main__":
    import sys

    app = QApplication(sys.argv)
    w = SaveVolumeGroupBox(None)
    w.show()
    app.exec()
    sys.exit()
