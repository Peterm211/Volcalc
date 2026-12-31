"""Define Coordinate System: pick the system a surface's or an orthophoto's coordinates are in.

Search the EPSG database by name, place or code, use the UTM helper, type an EPSG code / WKT, or copy the
system of another file. The vertical datum is chosen separately. The data's coordinates are checked against
the system's area of use, which catches feet / metres mix-ups. Nothing is reprojected: defining a system says
what the coordinates already are.
"""
from __future__ import annotations

import json
import os
from typing import Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton,
                               QSpinBox, QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from .. import crs as C
from .. import vdatum as vd
from .info import InfoIcon, info_label
from .prefs import settings as _prefs

FAV_KEY, RECENT_KEY = "crs_favourites", "crs_recent"
OTHER_V = "__other__"


def _load_list(key: str) -> list:
    try:
        v = json.loads(_prefs().value(key, "[]") or "[]")
        return [x for x in v if isinstance(x, str)]
    except (TypeError, ValueError):
        return []


def _save_list(key: str, items: list, n: int = 12):
    _prefs().setValue(key, json.dumps(list(dict.fromkeys(items))[:n]))


def remember(crs) -> None:
    """Put a system at the top of the recent list."""
    t = C.to_text(crs) if crs is not None else None
    if t:
        _save_list(RECENT_KEY, [t] + _load_list(RECENT_KEY), 8)


class CrsDialog(QDialog):
    """current: the system in use; file_crs: the file's own (offered back when they differ); bounds: the
    data's extent, checked against the system's area of use; vertical: offer a vertical datum."""

    def __init__(self, title: str, current=None, file_crs=None, bounds=None, vertical: bool = True,
                 what: str = "the surface", parent=None, intro: str = ""):
        super().__init__(parent)
        self.setWindowTitle(f"Define Coordinate System — {title}")
        self.setMinimumWidth(640)
        self._bounds = bounds
        self._file_crs = file_crs
        self._vertical = vertical
        self._h = vd.horizontal_part(C.parse(current)) if current is not None else None
        self._cleared = False
        lay = QVBoxLayout(self)
        intro = QLabel(intro or f"Say which coordinate system {what}'s coordinates are in. Nothing is moved or "
                       "reprojected.")
        intro.setWordWrap(True)
        lay.addWidget(intro)

        # ---- find
        g = QGroupBox("Find a coordinate system")
        gl = QVBoxLayout(g)
        srow = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search by name, place or EPSG code, e.g. colorado ftus, utm 18n, 6428")
        self.search.setClearButtonEnabled(True)
        srow.addWidget(self.search, 1)
        srow.addWidget(InfoIcon("Every word must appear in the system's name, EPSG code or area of use.\n\n"
                                "With an empty search the list shows your favourites (★) and recently used "
                                "systems. Picking a compound system (e.g. 'NAD83(2011) / Colorado Central (ftUS) + NAVD88 "
                                "height (ftUS)') sets the vertical datum too."))
        gl.addLayout(srow)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["EPSG", "Name", "Type"])
        self.tree.setRootIsDecorated(False)
        self.tree.setMinimumHeight(170)
        self.tree.header().setSectionResizeMode(1, QHeaderView.Stretch)
        self.tree.header().setStretchLastSection(False)
        gl.addWidget(self.tree)
        urow = QHBoxLayout()
        urow.addWidget(QLabel("UTM zone"))
        self.utm_zone = QSpinBox()
        self.utm_zone.setRange(1, 60)
        guess = C.utm_zone_for(current if current is not None else file_crs, bounds)
        self.utm_zone.setValue(guess[0] if guess else 1)
        urow.addWidget(self.utm_zone)
        self.utm_hemi = QComboBox()
        self.utm_hemi.addItems(["North", "South"])
        if guess and not guess[1]:
            self.utm_hemi.setCurrentIndex(1)
        urow.addWidget(self.utm_hemi)
        self.utm_datum = QComboBox()
        for label, _p in C.UTM_DATUMS:
            self.utm_datum.addItem(label)
        urow.addWidget(self.utm_datum)
        b_utm = QPushButton("Use UTM")
        b_utm.clicked.connect(self._use_utm)
        urow.addWidget(b_utm)
        urow.addStretch(1)
        gl.addLayout(urow)
        brow = QHBoxLayout()
        b_text = QPushButton("Enter EPSG / WKT…")
        b_text.setToolTip("Type an EPSG code (6428, or 6428+6360 for horizontal + vertical), WKT or a PROJ string")
        b_text.clicked.connect(self._enter_text)
        b_file = QPushButton("From another file…")
        b_file.setToolTip("Copy the system of a .prj file, a GeoTIFF, a LAS/LAZ point cloud, a vector file or a "
                          "VolCalc project")
        b_file.clicked.connect(self._from_file)
        self.b_fav = QPushButton("★ Add to favourites")
        self.b_fav.clicked.connect(self._toggle_fav)
        for b in (b_text, b_file, self.b_fav):
            brow.addWidget(b)
        brow.addStretch(1)
        gl.addLayout(brow)
        lay.addWidget(g)

        # ---- result
        r = QGroupBox("Coordinate system")
        rf = QFormLayout(r)
        self.h_label = QLabel()
        self.h_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.h_label.setWordWrap(True)
        rf.addRow(info_label("Horizontal", "The system of the x and y coordinates, and their unit. It sets the "
                             "units of areas and volumes."), self.h_label)
        self.v_combo = QComboBox()
        self.v_combo.addItem("Not set (elevations in the horizontal unit)", vd.UNKNOWN)
        self.v_combo.addItem("Ellipsoidal heights (GNSS, metres)", vd.ELLIPSOID)
        for code, label in vd.VERTICAL_PRESETS:
            self.v_combo.addItem(label, code)
        self.v_combo.addItem("Other (EPSG code)…", OTHER_V)
        self.v_unit = QLabel()
        vrow = QHBoxLayout()
        vrow.addWidget(self.v_combo, 1)
        vrow.addWidget(self.v_unit)
        if vertical:
            rf.addRow(info_label("Vertical", "The vertical datum of the elevations, and so their unit. Needed to "
                                 "compare with survey points on another datum (Tools ▸ Accuracy Assessment). "
                                 "'Not set' takes the elevations to be in the horizontal unit."), vrow)
        self.file_row = QHBoxLayout()
        self.file_label = QLabel()
        self.file_label.setWordWrap(True)
        self.file_label.setStyleSheet("color:#666")
        self.b_file_crs = QPushButton("Use the file's")
        self.b_file_crs.clicked.connect(self._use_file_crs)
        self.file_row.addWidget(self.file_label, 1)
        self.file_row.addWidget(self.b_file_crs)
        rf.addRow("File's own", self.file_row)
        if intro:  # choosing a system to export in: there's no file of its own
            rf.setRowVisible(self.file_row, False)
        self.check = QLabel()
        self.check.setWordWrap(True)
        self.check.setMinimumHeight(self.check.fontMetrics().lineSpacing() * 3 + 4)
        self.b_suggest = QPushButton()
        self.b_suggest.clicked.connect(self._use_suggestion)
        crow = QHBoxLayout()
        crow.addWidget(self.check, 1)
        crow.addWidget(self.b_suggest)
        rf.addRow(info_label("Check", "Whether the data's coordinates fall in the system's area of use. A "
                             "system in the wrong unit (US survey feet read as metres, or the other way round) "
                             "puts the data somewhere else entirely; then the same system in the right unit is "
                             "offered."), crow)
        lay.addWidget(r)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.b_clear = bb.addButton("No coordinate system", QDialogButtonBox.ResetRole)
        self.b_clear.setToolTip("Use the data without a coordinate system (local coordinates; units from Settings)")
        self.b_clear.clicked.connect(self._clear)
        self.b_clear.setVisible(not intro)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        # current vertical
        v = vd.vertical_part(C.parse(current)) if current is not None else None
        self._set_vertical(v)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._run_search)
        self.search.textChanged.connect(lambda *_: self._timer.start())
        self.tree.currentItemChanged.connect(self._picked)
        self.tree.itemDoubleClicked.connect(lambda *_: self._accept())
        self.v_combo.activated.connect(self._v_chosen)
        self._run_search()
        self._update()

    # ------------------------------------------------------------------ list
    def _add_item(self, text: str, prefix: str = ""):
        try:
            c = C.parse(text)
        except ValueError:
            return
        code = C.code(c).replace("EPSG:", "")
        kind = ("Compound" if c.is_compound else "Vertical" if c.is_vertical else
                "Geographic" if c.is_geographic else "Projected")
        it = QTreeWidgetItem([code, prefix + c.name, kind])
        it.setData(0, Qt.UserRole, text)
        self.tree.addTopLevelItem(it)

    def _run_search(self):
        self.tree.blockSignals(True)
        self.tree.clear()
        q = self.search.text().strip()
        if not q:
            favs = _load_list(FAV_KEY)
            for t in favs:
                self._add_item(t, "★ ")
            for t in _load_list(RECENT_KEY):
                if t not in favs:
                    self._add_item(t, "")
        else:
            for e in C.search(q):
                it = QTreeWidgetItem([e.code, e.name, e.kind])
                it.setData(0, Qt.UserRole, f"EPSG:{e.code}")
                it.setToolTip(1, e.area)
                self.tree.addTopLevelItem(it)
            if not self.tree.topLevelItemCount():
                it = QTreeWidgetItem(["", "No matching coordinate system", ""])
                it.setFlags(Qt.NoItemFlags)
                self.tree.addTopLevelItem(it)
        self.tree.resizeColumnToContents(0)
        self.tree.resizeColumnToContents(2)
        self.tree.blockSignals(False)

    def _picked(self, item, _prev=None):
        if item is None or not item.data(0, Qt.UserRole):
            return
        self._set(C.parse(item.data(0, Qt.UserRole)))

    # ------------------------------------------------------------------ setting
    def _set(self, crs, keep_vertical: bool = True):
        """Take a system: its horizontal part, and its vertical datum if it has one."""
        self._cleared = crs is None
        if crs is None:
            self._h = None
            self._set_vertical(None)
        else:
            self._h = vd.horizontal_part(crs)
            v = vd.vertical_part(crs)
            if v is not None or not keep_vertical:
                self._set_vertical(v)
        self._update()

    def _set_vertical(self, v):
        if v is None or v == vd.UNKNOWN:
            self.v_combo.setCurrentIndex(0)
            return
        if v == vd.ELLIPSOID:
            self.v_combo.setCurrentIndex(1)
            return
        t = C.to_text(v)
        i = self.v_combo.findData(t)
        if i < 0:
            self.v_combo.insertItem(self.v_combo.count() - 1, v.name, t)
            i = self.v_combo.findData(t)
        self.v_combo.setCurrentIndex(i)

    def _v_chosen(self, *_):
        if self.v_combo.currentData() != OTHER_V:
            self._update()
            return
        text, ok = QInputDialog.getText(self, "Vertical datum", "EPSG code of a vertical datum (e.g. 5703):")
        if ok and text.strip():
            try:
                self._set_vertical(vd.vertical_spec(C.parse(text.strip())))
            except ValueError as e:
                QMessageBox.warning(self, "Vertical datum", str(e))
                self.v_combo.setCurrentIndex(0)
        else:
            self.v_combo.setCurrentIndex(0)
        self._update()

    def _use_utm(self):
        try:
            self._set(C.utm(self.utm_zone.value(), self.utm_hemi.currentIndex() == 0, self.utm_datum.currentText()))
        except ValueError as e:
            QMessageBox.warning(self, "UTM", str(e))

    def _enter_text(self):
        text, ok = QInputDialog.getMultiLineText(self, "Enter a coordinate system",
                                                 "EPSG code (6428, or 6428+6360 with a vertical datum), WKT or "
                                                 "PROJ string:", C.to_text(self.crs()) or "")
        if ok and text.strip():
            try:
                self._set(C.parse(text.strip()), keep_vertical=False)
            except ValueError as e:
                QMessageBox.warning(self, "Coordinate system", str(e))

    def _from_file(self):
        pat = " ".join("*" + e for e in C.CRS_FILE_EXT)
        p, _ = QFileDialog.getOpenFileName(self, "Copy the coordinate system of", "",
                                           f"Files with a coordinate system ({pat});;All files (*)")
        if not p:
            return
        try:
            c = C.from_file(p)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Coordinate system", f"Could not read {os.path.basename(p)}:\n{e}")
            return
        if c is None:
            QMessageBox.information(self, "Coordinate system", f"{os.path.basename(p)} has no coordinate system.")
            return
        self._set(c, keep_vertical=False)

    def _use_file_crs(self):
        self._set(self._file_crs, keep_vertical=False)

    def _use_suggestion(self):
        s = self.b_suggest.property("crs")
        if s:
            self._set(C.parse(s))

    def _clear(self):
        self._set(None)
        self._cleared = True
        self.accept()

    def _toggle_fav(self):
        t = C.to_text(self.crs())
        if not t:
            return
        favs = _load_list(FAV_KEY)
        favs = [x for x in favs if x != t] if t in favs else [t] + favs
        _save_list(FAV_KEY, favs, 30)
        self._update()
        if not self.search.text().strip():
            self._run_search()

    # ------------------------------------------------------------------ result
    def crs(self):
        """The chosen system (horizontal + vertical), or None for no system."""
        if self._h is None:
            return None
        v = self.v_combo.currentData() if self._vertical else vd.UNKNOWN
        if v in (vd.UNKNOWN, None, OTHER_V):
            return self._h
        if v == vd.ELLIPSOID:
            return vd.make_3d(self._h, vd.ELLIPSOID)
        return vd.make_3d(self._h, vd.vertical_spec(C.parse(v)))

    def _update(self):
        c = self.crs()
        if c is None:
            self.h_label.setText("<i>none</i>")
            self.v_unit.setText("")
        else:
            d = C.describe(c)
            code = C.code(vd.horizontal_part(c))
            self.h_label.setText(f"<b>{d.horizontal}</b>" + (f"  ({code})" if code else "") +
                                 f"  —  unit: {d.horizontal_unit}")
            self.v_unit.setText(f"unit: {d.vertical_unit}" if self.v_combo.currentData() not in (vd.UNKNOWN,)
                                else "")
        t = C.to_text(c) if c is not None else None
        self.b_fav.setText("★ Remove from favourites" if t and t in _load_list(FAV_KEY) else "★ Add to favourites")
        self.b_fav.setEnabled(c is not None)
        fc = self._file_crs
        self.file_label.setText(fc.name if fc is not None else "none (the file has no coordinate system)")
        self.b_file_crs.setVisible(fc is not None and not C.same(fc, c))
        chk = C.check_area(c, self._bounds) if c is not None and self._bounds is not None else None
        if chk is None or chk.ok is None:
            self.check.setText(chk.message if chk else "")
            self.check.setStyleSheet("color:#666")
        else:
            self.check.setText(("✓ " if chk.ok else "⚠ ") + chk.message)
            self.check.setStyleSheet("color:#2e7d32" if chk.ok else "color:#c77700")
        sug = chk.suggestion if chk is not None else None
        self.b_suggest.setVisible(bool(sug))
        if sug:
            self.b_suggest.setText(f"Use {sug}")
            self.b_suggest.setProperty("crs", sug)

    def _accept(self):
        c = self.crs()
        if c is not None:
            chk = C.check_area(c, self._bounds) if self._bounds is not None else None
            if chk is not None and chk.ok is False:
                r = QMessageBox.question(self, "Coordinate system", chk.message + "\n\nUse it anyway?",
                                         QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if r != QMessageBox.Yes:
                    return
            remember(c)
        self.accept()

    @property
    def cleared(self) -> bool:
        return self._cleared


def define_crs(parent, title: str, current=None, file_crs=None, bounds=None, vertical: bool = True,
               what: str = "the surface", intro: str = "", window_title: str = ""):
    """Run the dialog. Returns (True, crs or None) when accepted, (False, None) when cancelled."""
    d = CrsDialog(title, current, file_crs, bounds, vertical, what, parent, intro=intro)
    if window_title:
        d.setWindowTitle(window_title)
    if d.exec() != QDialog.Accepted:
        return False, None
    return True, (None if d.cleared else d.crs())


def short_name(crs: Optional[object]) -> str:
    if crs is None:
        return "none"
    c = C.code(crs)
    return crs.name + (f" ({c})" if c else "")
