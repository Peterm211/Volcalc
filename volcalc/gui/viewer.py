"""The window's central area: a Home page and one viewer that shows the site in 2D or 3D, switched with the
2D / 3D buttons at the top right. Both are the same 3D scene: 2D looks straight down without perspective. The
older 2D map is the viewer only where the 3D engine can't start (``use_3d_for_2d = False``).

The rest of the app still speaks in three "pages" (Home = 0, 2D = 1, 3D = 2): ``setCurrentIndex`` /
``currentIndex`` / ``currentChanged`` use those numbers, so going to the 2D or 3D page is one call either way.
"""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (QButtonGroup, QHBoxLayout, QStackedWidget, QTabWidget, QToolButton, QVBoxLayout,
                               QWidget)

HOME, VIEW_2D, VIEW_3D = 0, 1, 2


class CentralTabs(QWidget):
    currentChanged = Signal(int)  # HOME, VIEW_2D or VIEW_3D
    modeChanged = Signal(str)  # "2d" / "3d" (also while the Home page is showing)

    def __init__(self, home: QWidget, view2d: QWidget, view3d: QWidget, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(False)
        lay.addWidget(self.tabs)
        self.stack = QStackedWidget()
        self.stack.addWidget(view2d)
        self.stack.addWidget(view3d)
        self.tabs.addTab(home, "Home")
        self.tabs.addTab(self.stack, "Viewer")
        self.tabs.setTabToolTip(1, "The site in 2D (map) or 3D: switch with the 2D / 3D buttons on the right (F3)")

        corner = QWidget()
        cl = QHBoxLayout(corner)
        cl.setContentsMargins(0, 0, 4, 0)
        cl.setSpacing(0)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.btn = {}
        for key, text, tip in (("2d", "2D", "Map view from above (F3 switches)"),
                               ("3d", "3D", "3D view of the points and the surface (F3 switches)")):
            b = QToolButton()
            b.setText(text)
            b.setCheckable(True)
            b.setToolTip(tip)
            b.setMinimumWidth(40)
            b.setStyleSheet("QToolButton { padding: 2px 10px; font-weight: 600 }"
                            "QToolButton:checked { background: palette(highlight); color: palette(highlighted-text);"
                            " border-radius: 3px }")
            self.group.addButton(b)
            cl.addWidget(b)
            self.btn[key] = b
            b.clicked.connect(lambda _c=False, k=key: self.setCurrentIndex(VIEW_2D if k == "2d" else VIEW_3D))
        self.btn["2d"].setChecked(True)
        self.tabs.setCornerWidget(corner)
        self.use_3d_for_2d = True
        self._mode = "2d"
        self._index = HOME
        self.tabs.currentChanged.connect(self._tab_changed)

    # -- the three pages
    def mode(self) -> str:
        return self._mode

    def currentIndex(self) -> int:  # noqa: N802 - Qt naming
        if self.tabs.currentIndex() == 0:
            return HOME
        return VIEW_3D if self._mode == "3d" else VIEW_2D

    def _place(self):
        self.stack.setCurrentIndex(1 if (self._mode == "3d" or self.use_3d_for_2d) else 0)

    def setCurrentIndex(self, i: int):  # noqa: N802 - Qt naming
        if i in (VIEW_2D, VIEW_3D):
            mode = "3d" if i == VIEW_3D else "2d"
            changed_mode = mode != self._mode
            self._mode = mode
            self._place()
            self.btn[mode].setChecked(True)
            self.tabs.blockSignals(True)
            self.tabs.setCurrentIndex(1)
            self.tabs.blockSignals(False)
            if changed_mode:
                self.modeChanged.emit(self.mode())
        else:
            self.tabs.blockSignals(True)
            self.tabs.setCurrentIndex(0)
            self.tabs.blockSignals(False)
        self._emit()

    def toggle_mode(self):
        self.setCurrentIndex(VIEW_2D if self.mode() == "3d" else VIEW_3D)

    def show_viewer(self):
        """The viewer, in whichever mode it was last in."""
        self.setCurrentIndex(VIEW_3D if self.mode() == "3d" else VIEW_2D)

    def _tab_changed(self, _k):
        self._emit()

    def _emit(self):
        i = self.currentIndex()
        if i != self._index:
            self._index = i
            self.currentChanged.emit(i)

    # QTabWidget-like helpers the app and tests use
    def count(self) -> int:
        return 3

    def tabText(self, i: int) -> str:  # noqa: N802 - Qt naming
        return ("Home", "2D", "3D")[i]
