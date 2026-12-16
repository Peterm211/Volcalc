"""Layers panel: what the map shows (surface, volumes, contours, exclusion areas, checkpoints, measurement), each with
its own visibility tick, and a way to add or remove layers."""
from __future__ import annotations

from dataclasses import dataclass, field

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QToolButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)


@dataclass
class Layer:
    key: str  # "surface" | "volumes" | "contours" | "exclusions" | "checkpoints" | "measurement"
    name: str
    detail: str = ""
    checked: object = True  # True / False, or None for no tick box
    tooltip: str = ""
    removable: bool = False
    children: list = field(default_factory=list)  # [Layer] (key "exclusion", one per area)


class LayersPanel(QWidget):
    toggled = Signal(str, int, bool)  # key, child index (-1 = the layer itself), on
    activated = Signal(str, int)  # double-click
    menuRequested = Signal(str, int, QPoint)  # right-click (global position)
    removeRequested = Signal(str, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        t = QLabel("<b>Layers</b>")
        head.addWidget(t)
        head.addStretch(1)
        self.btn_add = QToolButton()
        self.btn_add.setText("+")
        self.btn_add.setToolTip("Add a layer: contours, an exclusion area, a measurement…")
        self.btn_add.setPopupMode(QToolButton.InstantPopup)
        self.btn_remove = QToolButton()
        self.btn_remove.setText("−")
        self.btn_remove.setToolTip("Remove the selected layer (Delete)")
        self.btn_remove.clicked.connect(self._remove_current)
        head.addWidget(self.btn_add)
        head.addWidget(self.btn_remove)
        lay.addLayout(head)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setColumnCount(2)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.tree.header().setStretchLastSection(True)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setIndentation(14)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.itemChanged.connect(self._changed)
        self.tree.itemDoubleClicked.connect(lambda it, _c: self.activated.emit(*self._ident(it)))
        self.tree.currentItemChanged.connect(lambda *_: self._update_buttons())
        self.tree.installEventFilter(self)
        self._collapsed = set()  # groups the user folded away
        self.tree.itemCollapsed.connect(lambda it: self._building or self._collapsed.add(it.data(0, Qt.UserRole)))
        self.tree.itemExpanded.connect(lambda it: self._building or self._collapsed.discard(it.data(0, Qt.UserRole)))
        lay.addWidget(self.tree)
        self._building = False
        self.layers = []
        self._update_buttons()

    # ------------------------------------------------------------------
    def set_layers(self, layers: list):
        """Rebuild the list (keeps the selection and which groups are expanded)."""
        cur = self._ident(self.tree.currentItem()) if self.tree.currentItem() else None
        self._building = True
        self.tree.clear()
        self.layers = layers
        for ly in layers:
            it = self._item(ly, -1)
            self.tree.addTopLevelItem(it)
            for k, ch in enumerate(ly.children):
                it.addChild(self._item(ch, k, parent_key=ly.key))
            it.setExpanded(ly.key not in self._collapsed)
        if cur is not None:
            for it in self._all_items():
                if self._ident(it) == cur:
                    self.tree.setCurrentItem(it)
        self._building = False
        rows = sum(1 + (len(ly.children) if ly.children else 0) for ly in layers)
        self.tree.setFixedHeight(min(max(rows, 3), 9) * 22 + 6)
        self._update_buttons()

    def _item(self, ly: Layer, k: int, parent_key: str = ""):
        it = QTreeWidgetItem([ly.name, ly.detail])
        if ly.checked is not None:  # None: no tick box (e.g. a cross-section: the group's tick shows them all)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(0, Qt.Checked if ly.checked else Qt.Unchecked)
        it.setData(0, Qt.UserRole, parent_key or ly.key)
        it.setData(1, Qt.UserRole, k)
        it.setData(0, Qt.UserRole + 1, ly.removable)
        if ly.tooltip:
            it.setToolTip(0, ly.tooltip)
            it.setToolTip(1, ly.tooltip)
        it.setForeground(1, self.palette().placeholderText())
        return it

    def _all_items(self):
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            yield top
            for j in range(top.childCount()):
                yield top.child(j)

    @staticmethod
    def _ident(it):
        if it is None:
            return ("", -1)
        return (it.data(0, Qt.UserRole), int(it.data(1, Qt.UserRole)))

    def _changed(self, it, col):
        if self._building or col != 0:
            return
        key, k = self._ident(it)
        self.toggled.emit(key, k, it.checkState(0) == Qt.Checked)

    def _menu(self, pos):
        it = self.tree.itemAt(pos)
        if it is not None:
            self.tree.setCurrentItem(it)
            self.menuRequested.emit(*self._ident(it), self.tree.viewport().mapToGlobal(pos))

    def _update_buttons(self):
        it = self.tree.currentItem()
        self.btn_remove.setEnabled(bool(it is not None and it.data(0, Qt.UserRole + 1)))

    def _remove_current(self):
        it = self.tree.currentItem()
        if it is not None and it.data(0, Qt.UserRole + 1):
            self.removeRequested.emit(*self._ident(it))

    def eventFilter(self, obj, ev):  # noqa: N802 - Qt override
        from PySide6.QtCore import QEvent

        if obj is self.tree and ev.type() == QEvent.KeyPress and ev.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self._remove_current()
            return True
        return super().eventFilter(obj, ev)
