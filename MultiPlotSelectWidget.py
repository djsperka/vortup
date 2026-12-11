import logging
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from PIL import Image
from qtpy.QtCore import Qt, QTimer, Signal
from qtpy.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from qtpy.QtWidgets import QApplication, QGridLayout, QLabel, QMainWindow, QWidget

logger = logging.getLogger(__name__)
COLOR_WHITE = QColor(255, 255, 255)


def _default_render(data: np.ndarray) -> np.ndarray:
    """Default thumbnail: uint8 2-D data shown as is; anything else scaled min..max to gray."""
    if data.dtype == np.uint8 and data.ndim == 2:
        return data
    d = data.astype(np.float32)
    (lo, hi) = (float(np.nanmin(d)), float(np.nanmax(d)))
    scaled = (d - lo) / (hi - lo) if hi > lo else np.zeros_like(d)
    return (np.nan_to_num(scaled) * 255).astype(np.uint8)

class MyImageWidget(QLabel):
    __clicked_signal = Signal(int, int, name="clicked")
    __doubleclicked_signal = Signal(int, int, name="doubleclicked")
    #  __selected_color = QColor(102, 255, 51)
    __selected_color = QColor(0, 255, 0)
    __selected_width = 8
    __latest_color = QColor(255, 0, 0)
    __latest_width = 8

    def __init__(self, parent=None):
        super().__init__(parent)
        # self.setStyleSheet("background-color: gray;")
        self.setScaledContents(False)
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumSize(256, 256)
        self._userdata = None
        self._selected = False
        self._latest = False
        self._original_pixmap = None
        self._image: np.ndarray | None = None  # buffer behind the last QImage
        self._first_show = False

    @property
    def userdata(self):
        return self._userdata

    @userdata.setter
    def userdata(self, value):
        self._userdata = value

    @property
    def latest(self):
        return self._latest

    @latest.setter
    def latest(self, value: bool):
        self._latest = bool(value)

    def set_image(self, image: np.ndarray):
        """Show an image: RGBA uint8 (H, W, 4), or grayscale uint8 (H, W)."""
        # QImage doesn't copy the buffer, so keep a reference while the QImage exists
        self._image = np.ascontiguousarray(image, dtype=np.uint8)
        (h, w) = self._image.shape[:2]
        if self._image.ndim == 3 and self._image.shape[2] == 4:
            img = QImage(self._image.data, w, h, 4 * w, QImage.Format_RGBA8888)
        elif self._image.ndim == 2:
            img = QImage(self._image.data, w, h, w, QImage.Format_Grayscale8)
        else:
            raise ValueError(f"set_image needs (H, W, 4) RGBA or (H, W) grayscale uint8, not {image.shape}")
        # QPixmap.fromImage copies the pixels, so the pixmap doesn't depend on the buffer
        self._original_pixmap = QPixmap.fromImage(img)
        self._scaleAndSetPixmap()
        self.update()

    def mousePressEvent(self, ev):
        if self._original_pixmap is not None:
            d = self.userdata
            self.__clicked_signal.emit(*d)

    def mouseDoubleClickEvent(self, ev):
        (r, c) = self.userdata
        logger.info("double click at {:d},{:d}".format(r, c))
        self.__doubleclicked_signal.emit(r, c)

    def paintEvent(self, ev):
        super().paintEvent(ev)

        painter = QPainter()
        painter.begin(self)
        if self._selected:
            # draw box at edge
            self._drawOutlineBox(painter, self.__selected_color, self.__selected_width)
        elif self._latest:
            self._drawOutlineBox(painter, self.__latest_color, self.__latest_width)
        painter.end()

    def _drawOutlineBox(self, painter: QPainter, color: QColor = COLOR_WHITE, width: int = 8):
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        pen = QPen(color)
        pen.setWidth(width)
        painter.setPen(pen)
        W = self.pixmap().width()
        H = self.pixmap().height()
        hpw = width // 2  # half pen width
        x0 = (self.width() - W) // 2
        y0 = (self.height() - H) // 2
        painter.drawRect(x0, y0, W - hpw + 1, H - hpw + 1)

    def _scaleAndSetPixmap(self):
        if self._original_pixmap:
            scaled = self._original_pixmap.scaled(self.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.setPixmap(scaled)

    def showEvent(self, event):
        if not self._first_show:
            self._first_show = True
            self._scaleAndSetPixmap()
        super().showEvent(event)

    def resizeEvent(self, event):
        self._scaleAndSetPixmap()
        super().resizeEvent(event)


@dataclass
class MPSWData:
    ascan_data: None | np.ndarray = None
    spectra_data: None | np.ndarray = None


class MPSW(QWidget):
    """
    This is a widget that will display images in an MxN grid. After images fill the grid, new images replace the oldest ones.
    User can select an image with a mouse click - the image is outlined, and will not be replaced while it is outlined. A double-click on an image
    causes the save(row,col) signal to be emitted. Calling get_data(row,col) will get the data passed when the image was added. The first
    object returned is the image that was displayed. The second is the data passed along with the image - presumaby the data you want to save.
    """

    __save_signal = Signal(int, int, name="save")

    # Carries data from post_data() (any thread) to add_data() (GUI thread).
    _post_data_signal = Signal(object, object)

    def __init__(self, parent=None, columns=2, rows=2):
        super().__init__(parent)
        # QueuedConnection: add_data always runs later on this widget's (GUI) thread,
        # even when post_data is called from a vortex callback thread.
        self._post_data_signal.connect(self.add_data, Qt.ConnectionType.QueuedConnection)
        self._rows = rows
        self._columns = columns
        self._last_position = (0, 0)  # this will keep track of the last position that was updated
        # draws a thumbnail from the stored ascan_data; see set_renderer()
        self._renderer: Callable[[np.ndarray], np.ndarray] = _default_render

        layout = QGridLayout()

        # a word of warning: the widgets in QGridLayout are specified (0-based) ROW,COL
        # Naming of each element in _data and _widgets
        self._data = [[None for _ in range(self._columns)] for _ in range(self._rows)]
        self._widgets = [[0 for _ in range(self._columns)] for _ in range(self._rows)]
        self._count = -1  # this will keep track of the next position to be replaced
        for i in range(self._columns):
            layout.setColumnStretch(i, 1)  # add column stretch once to each column
            for j in range(self._rows):
                if i == 0:
                    layout.setRowStretch(j, 1)  # add row stretch to each row, only at column 0
                self._widgets[j][i] = MyImageWidget()
                self._widgets[j][i].userdata = (j, i)
                self._widgets[j][i].clicked.connect(self.image_clicked)
                self._widgets[j][i].doubleclicked.connect(self.image_doubleclicked)
                layout.addWidget(self._widgets[j][i], j, i)

        self.setLayout(layout)

    def set_renderer(self, renderer: Callable[[np.ndarray], np.ndarray] | None) -> None:
        """Set how thumbnails are drawn: renderer(ascan_data) returns an RGBA (H, W, 4) or
        grayscale (H, W) uint8 image. None restores the default (see _default_render).
        Existing thumbnails are redrawn."""
        self._renderer = renderer if renderer is not None else _default_render
        self.refresh()

    def refresh(self) -> None:
        """Redraw every thumbnail from its stored data, e.g. after the renderer's display
        range changed."""
        for r in range(self._rows):
            for c in range(self._columns):
                if self._data[r][c] is not None:
                    self._widgets[r][c].set_image(self._renderer(self._data[r][c].ascan_data))

    def get_data(self, r, c) -> MPSWData:
        if r < self._rows and c < self._columns:
            return self._data[r][c]
        else:
            raise RuntimeError("Indices out of range for this widget.")

    def _update_selected(self, r, c):
        for i in range(self._columns):
            for j in range(self._rows):
                if self._widgets[j][i]._selected:
                    self._widgets[j][i]._selected = False
                    self._widgets[j][i].update()
        self._widgets[r][c]._selected = True
        self._widgets[r][c].update()

    def image_clicked(self, r, c):
        self._update_selected(r, c)
        #logger.info("Image clicked r={:d} c={:d}, width={:d} height={:d}".format(r, c, self._widgets[r][c].width(), self._widgets[r][c].height()))

    def image_doubleclicked(self, r, c):
        # logger.info("Image doubleclicked r={:d} c={:d}, width={:d} height={:d}".format(r, c, self._widgets[r][c].width(), self._widgets[r][c].height()))
        self.__save_signal.emit(r, c)

    def _ind2sub(self, ind):
        i = ind % (self._rows * self._columns)
        r = i // self._columns
        c = i % self._columns
        return (r, c)

    def _next_position(self):
        while True:
            self._count += 1
            (r, c) = self._ind2sub(self._count)
            if self._data[r][c] is None or not self._widgets[r][c]._selected:
                return (r, c)

    def post_data(self, ascan_data, spectra_data):
        """Thread-safe version of add_data. Safe to call from vortex callbacks, which run
        on a vortex worker thread. The arrays must be copies the caller no longer uses.
        """
        self._post_data_signal.emit(ascan_data, spectra_data)

    def add_data(self, ascan_data, spectra_data):
        """Add an image and its data to the grid. Must be called on the GUI thread; use
        post_data from any other thread.
        """
        (r, c) = self._next_position()
        # keep the raw data (it is what gets saved); draw the thumbnail through the renderer
        self._data[r][c] = MPSWData(ascan_data, spectra_data)
        self._widgets[r][c].set_image(self._renderer(ascan_data))
        self._widgets[self._last_position[0]][self._last_position[1]].latest = False
        self._widgets[r][c].latest = True
        self._last_position = (r, c)


class MainWindow(QMainWindow):
    def __init__(self, list=None):
        super().__init__()
        self._image_list = list if list is not None else []
        self._image_index = 0
        self.setWindowTitle("PyQt5 Matplotlib 2D Image Example")
        self.plot = MPSW(self, rows=3, columns=5)
        self.plot.save.connect(self.savedata)
        self.setCentralWidget(self.plot)
        self.timer = QTimer()
        self.timer.timeout.connect(self.timeout)
        self.timer.start(1000)  # might not actually start until event loop starts

    def savedata(self, r, c):
        logger.info("save data {:d},{:d}".format(r, c))

    def timeout(self):
        if len(self._image_list) > 0:
            image = Image.open(self._image_list[self._image_index])
            # convert image to numpy array
            data = np.asarray(image)
            self.plot.add_data(data, data.shape)  # the data.shape is dummy - should be spectra_data that might be saved
            self._image_index += 1
            if self._image_index >= len(self._image_list):
                self._image_index = 0
        else:
            logger.info("no images")


import sys

if __name__ == "__main__":
    # load image filenames
    with open("images.txt") as f:
        image_list = [line.rstrip() for line in f]

    app = QApplication(sys.argv)
    window = MainWindow(image_list)
    window.show()
    sys.exit(app.exec())
