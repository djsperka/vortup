"""
Keyboard help for plot widgets.

A widget class describes its keys once, in `_key_help()`, next to its `keyPressEvent`. Two
things are generated from that list:

- an overlay listing all of the keys, shown over the plot with `?` or `F1` (any key or a click
  on the overlay hides it), and
- a one-line summary sent as a status tip when the plot gains focus. Status tips propagate to
  the enclosing `QMainWindow`, which shows them in its status bar; the summary is cleared when
  the plot loses focus.

Usage::

    class MyPlot(KeyHelpMixin, QWidget):        # mixin first
        def _key_help(self):
            return [KeyHelp('L', 'Toggle log/linear y-axis', 'L log/linear')]

        def keyPressEvent(self, e):
            if self.handle_key_help(e):
                return
            ...

Code that wraps a plot can add its own keys with `plot.extra_key_help.append(KeyHelp(...))`.

From the UC Davis fork of vortex-tools (`vortex_tools/ui/keyhelp.py`, commit c4050e4).
vortex-tools is BSD-3-Clause, Copyright (c) 2024, University of Michigan; see LICENSE in this folder.
"""

from dataclasses import dataclass
from html import escape
from typing import TYPE_CHECKING

from qtpy.QtCore import QEvent, QObject, Qt
from qtpy.QtGui import QFocusEvent, QKeyEvent, QMouseEvent, QStatusTipEvent
from qtpy.QtWidgets import QApplication, QLabel, QWidget

__all__ = ["KeyHelp", "KeyHelpMixin", "KeyHelpOverlay"]

# The mixin is always combined with a QWidget; tell the type checker so, without changing the MRO.
if TYPE_CHECKING:
    from qtpy.QtWidgets import QWidget as _MixinBase
else:
    _MixinBase = object


@dataclass
class KeyHelp:
    """
    keys `str`
        The key or keys, as shown to the user (e.g. `'[ / -'`).
    text `str`
        What the key does, for the overlay.
    summary `Optional[str]`
        Short label for the status-bar line (e.g. `'P auto'`). `None` leaves the key out of the
        status line; it is still listed in the overlay.
    """

    keys: str
    text: str
    summary: str | None = None


_HELP_KEY_HELP = KeyHelp("? / F1", "Show this help (any key or a click hides it)")


class KeyHelpOverlay(QLabel):
    """Semi-transparent list of keys drawn over its parent widget."""

    _MARGIN = 8

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.RichText)
        # wrap long descriptions when the plot is narrower than the help
        self.setWordWrap(True)
        self.setStyleSheet(
            "QLabel { color: white; background-color: rgba(0, 0, 0, 190); border-radius: 6px; padding: 8px; }"
        )
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.hide()
        parent.installEventFilter(self)

    def show_help(self, title: str, items: list[KeyHelp]) -> None:
        rows = "".join(
            f'<tr><td style="padding-right:12px;" nowrap><b>{escape(item.keys)}</b></td>'
            f"<td>{escape(item.text)}</td></tr>"
            for item in items
        )
        self.setText(f'<b>{escape(title)} keys</b><table style="margin-top:4px;">{rows}</table>')
        self._place()
        self.show()
        self.raise_()

    def _place(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        # natural (unwrapped) width, limited to the parent; then the height the text needs at that width
        self.setWordWrap(False)
        natural = self.sizeHint().width()
        self.setWordWrap(True)
        width = min(natural, max(parent.width() - 2 * self._MARGIN, 1))
        needed = self.heightForWidth(width)
        if needed <= 0:
            needed = self.sizeHint().height()
        height = min(needed, max(parent.height() - 2 * self._MARGIN, 1))
        self.setGeometry((parent.width() - width) // 2, (parent.height() - height) // 2, width, height)

    def eventFilter(self, obj: QObject, e: QEvent) -> bool:
        if e.type() == QEvent.Type.Resize and self.isVisible():
            self._place()
        return False

    def mousePressEvent(self, e: QMouseEvent) -> None:
        self.hide()
        e.accept()


class KeyHelpMixin(_MixinBase):
    """
    Adds key help to a QWidget subclass. List it before the Qt base class.

    Subclasses override `_key_help()`, and call `handle_key_help(e)` first in `keyPressEvent`.
    """

    @property
    def extra_key_help(self) -> list[KeyHelp]:
        """Keys added by code that wraps this widget. Shown after the widget's own keys."""
        extra = getattr(self, "_extra_key_help", None)
        if extra is None:
            extra = []
            self._extra_key_help = extra
        return extra

    def _key_help(self) -> list[KeyHelp]:
        """The widget's own keys. Override in subclasses."""
        return []

    def _key_help_title(self) -> str:
        return self.windowTitle() or type(self).__name__

    def key_help_items(self) -> list[KeyHelp]:
        """All keys: the widget's own, then extra ones, then the help key."""
        return self._key_help() + list(self.extra_key_help) + [_HELP_KEY_HELP]

    def key_help_summary(self) -> str:
        """One-line summary for the status bar."""
        parts = [item.summary for item in self._key_help() + list(self.extra_key_help) if item.summary]
        parts.append("? all keys")
        return f"{self._key_help_title()}: " + " · ".join(parts)

    def _key_help_overlay(self) -> KeyHelpOverlay:
        overlay = getattr(self, "_key_help_overlay_widget", None)
        if overlay is None:
            overlay = KeyHelpOverlay(self)
            self._key_help_overlay_widget = overlay
        return overlay

    def show_key_help(self) -> None:
        self._key_help_overlay().show_help(self._key_help_title(), self.key_help_items())

    def hide_key_help(self) -> None:
        overlay = getattr(self, "_key_help_overlay_widget", None)
        if overlay is not None:
            overlay.hide()

    def key_help_visible(self) -> bool:
        overlay = getattr(self, "_key_help_overlay_widget", None)
        return overlay is not None and overlay.isVisible()

    def handle_key_help(self, e: QKeyEvent) -> bool:
        """
        Handle the help keys. Call first in `keyPressEvent`; when it returns True the key was
        used (to show or hide the help) and has been accepted, so return without handling it.
        """
        if self.key_help_visible():
            # any key just dismisses the help, so it can't also change the plot by surprise
            self.hide_key_help()
            e.accept()
            return True
        if e.key() in (Qt.Key.Key_Question, Qt.Key.Key_F1):
            self.show_key_help()
            e.accept()
            return True
        return False

    def _send_status_tip(self, text: str) -> None:
        # propagates up the parent chain to the QMainWindow, which shows it in its status bar
        QApplication.sendEvent(self, QStatusTipEvent(text))

    def focusInEvent(self, e: QFocusEvent) -> None:
        self._send_status_tip(self.key_help_summary())
        super().focusInEvent(e)

    def focusOutEvent(self, e: QFocusEvent) -> None:
        self.hide_key_help()
        self._send_status_tip("")
        super().focusOutEvent(e)
