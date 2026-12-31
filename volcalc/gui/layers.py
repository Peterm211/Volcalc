"""Layers panel: what the site holds and the map shows (point cloud and its surface, surface models, orthophoto,
volumes, contours, exclusion areas, cross-sections, checkpoints, measurement), each with its own visibility tick,
settings (⚙), and a way to add or remove layers. Groups list their members (each volume, each area...)."""
from __future__ import annotations

from dataclasses import dataclass, field

from PySide6.QtCore import QEvent, QItemSelectionModel, QPoint, QSize, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QToolButton, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)


@dataclass
class Layer:
    key: str  # "surface" | "pointcloud" | "volumes" | "contours" | "exclusions" | ... (children: the parent's key)
    name: str
    detail: str = ""
    checked: object = True  # True / False, or None for no tick box
    tooltip: str = ""
    removable: bool = False
    children: list = field(default_factory=list)  # [Layer], identified as (parent key, index)
    props: bool = False  # has a settings / symbology window (the ⚙ button, or double-click)
    editable: bool = False  # the name can be edited in place (F2)
    action: str = ""  # a one-click action in the last column (⟳), with this tooltip; "" = none
    icon: str = ""  # icon key ("" = the layer's key, or its parent's)
    group: bool = False  # a heading (Point Clouds, Surfaces…): its children are layers; its tick sets them all


class LayersPanel(QWidget):
    toggled = Signal(str, int, bool)  # key, child index (-1 = the layer itself), on
    activated = Signal(str, int)  # double-click
    menuRequested = Signal(str, int, QPoint)  # right-click (global position)
    removeRequested = Signal(str, int)
    propertiesRequested = Signal(str, int)
    selectionChanged = Signal(list)  # [(key, index)] of the selected rows
    renamed = Signal(str, int, str)  # key, index, new name
    actionRequested = Signal(str, int)  # the ⟳ column

    ACTION_COL = 2

    def __init__(self, parent=None, fill: bool = False):
        """fill: take all the height it is given (a panel of its own) instead of sizing to its rows."""
        super().__init__(parent)
        self._fill = fill
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        self.title = QLabel("" if fill else "<b>Layers</b>")
        self.title.setTextFormat(Qt.RichText)
        head.addWidget(self.title, 1)
        self.btn_props = QToolButton()
        self.btn_props.setText("⚙")
        self.btn_props.setToolTip("Properties / symbology of the selected layer (or double-click it)")
        self.btn_props.clicked.connect(self._props_current)
        self.btn_add = QToolButton()
        self.btn_add.setText("+")
        self.btn_add.setToolTip("Add a layer: a surface model, contours, an exclusion area, a volume…")
        self.btn_add.setPopupMode(QToolButton.InstantPopup)
        self.btn_remove = QToolButton()
        self.btn_remove.setText("−")
        self.btn_remove.setToolTip("Remove the selected layer (Delete)")
        self.btn_remove.clicked.connect(self._remove_current)
        head.addWidget(self.btn_props)
        head.addWidget(self.btn_add)
        head.addWidget(self.btn_remove)
        lay.addLayout(head)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setColumnCount(3)
        hd = self.tree.header()
        hd.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hd.setSectionResizeMode(1, QHeaderView.Stretch if fill else QHeaderView.Interactive)
        hd.setSectionResizeMode(2, QHeaderView.Fixed)
        hd.setStretchLastSection(False)
        hd.setMinimumSectionSize(18)
        hd.resizeSection(2, 22)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setIndentation(14)
        self.tree.setTextElideMode(Qt.ElideRight)
        if fill:  # a panel of its own: details are cut short (full text on hover) rather than scrolled
            self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tree.setIconSize(QSize(16, 16))
        self.tree.setEditTriggers(QAbstractItemView.EditKeyPressed)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.itemChanged.connect(self._changed)
        self.tree.itemDoubleClicked.connect(self._double)
        self.tree.itemClicked.connect(self._clicked)
        self.tree.currentItemChanged.connect(lambda *_: self._update_buttons())
        self.tree.itemSelectionChanged.connect(self._selection)
        self.tree.installEventFilter(self)
        self._collapsed = set()  # groups the user folded away
        self.tree.itemCollapsed.connect(lambda it: self._building or self._collapsed.add(it.data(0, Qt.UserRole)))
        self.tree.itemExpanded.connect(lambda it: self._building or self._collapsed.discard(it.data(0, Qt.UserRole)))
        lay.addWidget(self.tree)
        self._building = False
        self.layers = []
        self._update_buttons()

    # ------------------------------------------------------------------ building
    def set_layers(self, layers: list):
        """Rebuild the list (keeps the selection and which groups are expanded)."""
        cur = self._ident(self.tree.currentItem()) if self.tree.currentItem() else None
        sel = {self._ident(it) for it in self.tree.selectedItems()}
        self._building = True
        self.tree.clear()
        self.layers = layers
        for ly in layers:
            if ly.group:
                g = self._group_item(ly)
                self.tree.addTopLevelItem(g)
                for sub in ly.children:
                    g.addChild(self._layer_item(sub))
                g.setExpanded(ly.key not in self._collapsed)
                for j in range(g.childCount()):
                    g.child(j).setExpanded(g.child(j).data(0, Qt.UserRole) not in self._collapsed)
            else:
                it = self._layer_item(ly)
                self.tree.addTopLevelItem(it)
                it.setExpanded(ly.key not in self._collapsed)
        for it in self._all_items():
            ident = self._ident(it)
            if ident == cur:
                self.tree.setCurrentItem(it, 0, QItemSelectionModel.NoUpdate)
            if ident in sel:
                it.setSelected(True)
        self._building = False
        rows = sum(1 for _ in self._all_items())
        if not self._fill:
            self.tree.setFixedHeight(min(max(rows, 3), 9) * 22 + 6)
        self._update_buttons()

    def set_title(self, site: str = ""):
        if self._fill:  # the dock already says "Layers": show which site's layers these are
            self.title.setText(f"<span style='color:#666'>Site: {site}</span>" if site else "")
        else:
            self.title.setText("<b>Layers</b>" + (f" <span style='color:#777'>— {site}</span>" if site else ""))

    def _layer_item(self, ly: Layer):
        it = self._item(ly, -1)
        for k, ch in enumerate(ly.children):
            it.addChild(self._item(ch, k, parent_key=ly.key, parent_icon=ly.icon or ly.key))
        return it

    def _group_item(self, ly: Layer):
        """A heading: bold, a tick that shows / hides every layer in it (partly ticked when some are hidden)."""
        it = QTreeWidgetItem([ly.name, ly.detail, ""])
        it.setFlags((it.flags() | Qt.ItemIsUserCheckable) & ~Qt.ItemIsEditable)
        ticks = [c.checked for c in ly.children if c.checked is not None]
        state = Qt.Checked if ticks and all(ticks) else Qt.Unchecked if not any(ticks) else Qt.PartiallyChecked
        it.setCheckState(0, state)
        it.setData(0, Qt.UserRole, ly.key)
        it.setData(1, Qt.UserRole, -1)
        it.setData(0, Qt.UserRole + 1, False)
        it.setData(0, Qt.UserRole + 2, False)
        it.setData(0, Qt.UserRole + 3, ly.name)
        it.setData(0, Qt.UserRole + 4, False)
        f = it.font(0)
        f.setBold(True)
        it.setFont(0, f)
        from .icons import layer_icon

        it.setIcon(0, layer_icon(ly.icon or ly.key))
        if ly.tooltip:
            it.setToolTip(0, ly.tooltip)
        it.setForeground(1, self.palette().placeholderText())
        return it

    def _item(self, ly: Layer, k: int, parent_key: str = "", parent_icon: str = ""):
        it = QTreeWidgetItem([ly.name, ly.detail, "⟳" if ly.action else ""])
        flags = it.flags()
        if ly.checked is not None:  # None: no tick box (e.g. a cross-section: the group's tick shows them all)
            flags |= Qt.ItemIsUserCheckable
        if ly.editable:
            flags |= Qt.ItemIsEditable
        it.setFlags(flags)
        if ly.checked is not None:
            it.setCheckState(0, Qt.Checked if ly.checked else Qt.Unchecked)
        it.setData(0, Qt.UserRole, parent_key or ly.key)
        it.setData(1, Qt.UserRole, k)
        it.setData(0, Qt.UserRole + 1, ly.removable)
        it.setData(0, Qt.UserRole + 2, ly.props)
        it.setData(0, Qt.UserRole + 3, ly.name)
        it.setData(0, Qt.UserRole + 4, bool(ly.action))
        from .icons import layer_icon

        it.setIcon(0, layer_icon(ly.icon or parent_icon or ly.key))
        tip = ly.tooltip
        if ly.detail:  # the detail may be cut short in a narrow panel
            tip = f"{ly.name}: {ly.detail}" + (f"\n\n{tip}" if tip else "")
        if tip:
            it.setToolTip(0, tip)
            it.setToolTip(1, tip)
        if ly.action:
            it.setToolTip(2, ly.action)
            it.setForeground(2, self.palette().link())
            it.setTextAlignment(2, Qt.AlignCenter)
        it.setForeground(1, self.palette().placeholderText())
        return it

    def _all_items(self):
        def walk(it):
            yield it
            for j in range(it.childCount()):
                yield from walk(it.child(j))

        for i in range(self.tree.topLevelItemCount()):
            yield from walk(self.tree.topLevelItem(i))

    def layer_list(self) -> list:
        """Every layer (groups opened up), in order."""
        out = []
        for ly in self.layers:
            out.extend(ly.children if ly.group else [ly])
        return out

    def item(self, key: str, k: int = -1):
        return next((it for it in self._all_items() if self._ident(it) == (key, k)), None)

    @staticmethod
    def _ident(it):
        if it is None:
            return ("", -1)
        return (it.data(0, Qt.UserRole), int(it.data(1, Qt.UserRole)))

    # ------------------------------------------------------------------ selection and editing (from the app)
    def select(self, idents: list, current=None):
        """Select these rows (without signalling); current: the row to make current."""
        self._building = True
        want = set(idents)
        for it in self._all_items():
            it.setSelected(self._ident(it) in want)
        if current is not None:
            it = self.item(*current)
            if it is not None:
                self.tree.setCurrentItem(it, 0, QItemSelectionModel.NoUpdate)
                self.tree.scrollToItem(it)
        self._building = False
        self._update_buttons()

    def edit(self, key: str, k: int):
        it = self.item(key, k)
        if it is not None and it.flags() & Qt.ItemIsEditable:
            self.tree.setFocus()
            self.tree.setCurrentItem(it)
            self.tree.editItem(it, 0)

    def selected(self) -> list:
        return [self._ident(it) for it in self.tree.selectedItems()]

    # ------------------------------------------------------------------ signals
    def _changed(self, it, col):
        if self._building or col != 0:
            return
        key, k = self._ident(it)
        if it.text(0) != it.data(0, Qt.UserRole + 3):  # renamed in place
            old = it.data(0, Qt.UserRole + 3)
            self._building = True
            it.setData(0, Qt.UserRole + 3, it.text(0))
            self._building = False
            if it.text(0).strip():
                self.renamed.emit(key, k, it.text(0).strip())
            else:
                self._building = True
                it.setText(0, old)
                it.setData(0, Qt.UserRole + 3, old)
                self._building = False
            return
        if str(key).startswith("group:"):  # a heading's tick: every layer in it
            on = it.checkState(0) != Qt.Unchecked
            todo = []
            self._building = True
            it.setCheckState(0, Qt.Checked if on else Qt.Unchecked)
            for j in range(it.childCount()):
                c = it.child(j)
                if c.flags() & Qt.ItemIsUserCheckable and (c.checkState(0) == Qt.Checked) != on:
                    c.setCheckState(0, Qt.Checked if on else Qt.Unchecked)
                    todo.append(self._ident(c))
            self._building = False
            for ck, cn in todo:
                self.toggled.emit(ck, cn, on)
            return
        if it.flags() & Qt.ItemIsUserCheckable:
            par = it.parent()
            if par is not None and str(par.data(0, Qt.UserRole)).startswith("group:"):
                self._building = True
                ticks = [par.child(j).checkState(0) == Qt.Checked for j in range(par.childCount())
                         if par.child(j).flags() & Qt.ItemIsUserCheckable]
                par.setCheckState(0, Qt.Checked if ticks and all(ticks) else
                                  Qt.Unchecked if not any(ticks) else Qt.PartiallyChecked)
                self._building = False
            self.toggled.emit(key, k, it.checkState(0) == Qt.Checked)

    def _selection(self):
        if not self._building:
            self.selectionChanged.emit(self.selected())
        self._update_buttons()

    def _clicked(self, it, col):
        if col == self.ACTION_COL and it.data(0, Qt.UserRole + 4):
            self.actionRequested.emit(*self._ident(it))

    def _double(self, it, col):
        if col == self.ACTION_COL and it.data(0, Qt.UserRole + 4):
            return
        self.activated.emit(*self._ident(it))

    def _menu(self, pos):
        it = self.tree.itemAt(pos)
        if it is not None:
            if not it.isSelected():
                self.tree.setCurrentItem(it)
            else:
                self.tree.setCurrentItem(it, 0, QItemSelectionModel.NoUpdate)
            self.menuRequested.emit(*self._ident(it), self.tree.viewport().mapToGlobal(pos))

    def _update_buttons(self):
        it = self.tree.currentItem()
        self.btn_remove.setEnabled(bool(it is not None and it.data(0, Qt.UserRole + 1)))
        self.btn_props.setEnabled(bool(it is not None and it.data(0, Qt.UserRole + 2)))

    def _props_current(self):
        it = self.tree.currentItem()
        if it is not None and it.data(0, Qt.UserRole + 2):
            self.propertiesRequested.emit(*self._ident(it))

    def _remove_current(self):
        it = self.tree.currentItem()
        if it is not None and it.data(0, Qt.UserRole + 1):
            self.removeRequested.emit(*self._ident(it))

    def eventFilter(self, obj, ev):  # noqa: N802 - Qt override
        if obj is self.tree and ev.type() == QEvent.KeyPress and ev.key() in (Qt.Key_Delete, Qt.Key_Backspace) \
                and self.tree.state() != QAbstractItemView.EditingState:
            self._remove_current()
            return True
        return super().eventFilter(obj, ev)
