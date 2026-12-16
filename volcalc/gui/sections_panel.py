"""Cross-section panel: the profile of the surface along a section line, with the base surface of every
volume it crosses (cut red, fill green between them). Hovering shows chainage, elevation and depth, with a
marker on the map."""
from __future__ import annotations

import math

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QComboBox, QDoubleSpinBox, QFileDialog, QHBoxLayout, QLabel, QMenu, QMessageBox,
                               QPushButton, QToolButton, QVBoxLayout, QWidget)

from ..sections import cut_fill_area, profile, save_profile_png, write_profile_csv

# colours for a light (default) or dark plot background; View ▸ Dark Map Background switches
PALETTES = {
    "light": {"bg": "#ffffff", "text": "#444444", "axis": "#9a9a9a", "surface": "#1f6fb2", "base": "#b8860b",
              "name": "#7a5c00", "bend": "#9a9a9a"},
    "dark": {"bg": "#20242a", "text": "#bbbbbb", "axis": "#666666", "surface": "#9fd3ff", "base": "#ffd400",
             "name": "#ffe680", "bend": "#666666"},
}
CUT = (224, 82, 82, 110)
FILL = (63, 174, 90, 110)


class SectionPanel(QWidget):
    hovered = Signal(object)  # (x, y) on the map, or None
    currentChanged = Signal(int)

    def __init__(self, main, parent=None):
        super().__init__(parent)
        self.main = main
        self.prof = None
        self._key = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        row = QHBoxLayout()
        self.b_new = QPushButton("Draw section")
        self.b_new.setToolTip("Click points on the map along the section, double-click (or Enter) to finish. Esc "
                              "cancels.")
        self.b_new.clicked.connect(lambda: self.main.new_section())
        self.combo = QComboBox()
        self.combo.setMinimumContentsLength(10)
        self.combo.currentIndexChanged.connect(self._picked)
        self.b_ren = QPushButton("Rename…")
        self.b_ren.clicked.connect(lambda: self.main.rename_section(self.combo.currentIndex()))
        self.b_del = QPushButton("Delete")
        self.b_del.clicked.connect(lambda: self.main.delete_section(self.combo.currentIndex()))
        self.b_exp = QToolButton()
        self.b_exp.setText("Export")
        self.b_exp.setPopupMode(QToolButton.InstantPopup)
        m = QMenu(self.b_exp)
        m.addAction("Profile as CSV…", self.export_csv)
        m.addAction("Profile as PNG image…", self.export_png)
        self.b_exp.setMenu(m)
        row.addWidget(self.b_new)
        row.addWidget(self.combo, 1)
        row.addWidget(self.b_ren)
        row.addWidget(self.b_del)
        row.addWidget(self.b_exp)
        lay.addLayout(row)
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Vertical exaggeration"))
        self.ve = QDoubleSpinBox()
        self.ve.setRange(0, 100)
        self.ve.setDecimals(1)
        self.ve.setSingleStep(1)
        self.ve.setSpecialValueText("fit")
        self.ve.setSuffix("×")
        self.ve.setToolTip("Fit: fill the panel. A number keeps that ratio of vertical to horizontal scale "
                           "(1× = true shape).")
        self.ve.valueChanged.connect(self._apply_ve)
        row2.addWidget(self.ve)
        self.info = QLabel("")
        self.info.setStyleSheet("color:#888")
        row2.addWidget(self.info, 1)
        lay.addLayout(row2)
        self._pal = PALETTES["light"]
        self.plot = pg.PlotWidget(background=self._pal["bg"])
        self.plot.setMenuEnabled(False)
        self.plot.showGrid(x=True, y=True, alpha=0.18)
        for ax in ("left", "bottom"):
            a = self.plot.getAxis(ax)
            a.setTextPen(self._pal["text"])
            a.setPen(self._pal["axis"])
            a.enableAutoSIPrefix(False)
        self.vb = self.plot.getViewBox()
        lay.addWidget(self.plot, 1)
        self.readout = QLabel("")
        self.readout.setTextFormat(Qt.RichText)
        lay.addWidget(self.readout)
        self.vline = pg.InfiniteLine(angle=90, pen=pg.mkPen("#ff9f43", width=1, style=Qt.DashLine))
        self.dot = pg.ScatterPlotItem(size=8, brush=pg.mkBrush("#ff9f43"), pen=pg.mkPen("black"))
        self.plot.scene().sigMouseMoved.connect(self._moved)
        self.empty = QLabel("No cross-sections yet. Draw one across the piles on the map.", self.plot)
        self.empty.setStyleSheet(f"color:{self._pal['text']}; background: transparent;")
        self.empty.move(20, 20)
        self.refresh()

    # ------------------------------------------------------------------ data
    def _sections(self):
        return self.main.section_list()

    def set_current(self, i: int):
        self.combo.setCurrentIndex(i)

    def current(self) -> int:
        return self.combo.currentIndex()

    def set_dark(self, dark: bool):
        """Dark or light plot background (and colours that read on it)."""
        self._pal = PALETTES["dark" if dark else "light"]
        self.plot.setBackground(self._pal["bg"])
        for ax in ("left", "bottom"):
            a = self.plot.getAxis(ax)
            a.setTextPen(self._pal["text"])
            a.setPen(self._pal["axis"])
        self.empty.setStyleSheet(f"color:{self._pal['text']}; background: transparent;")
        self._key = None  # redraw with the new colours
        self._draw()

    def refresh(self, keep: bool = True):
        """Re-read the sections (and the volumes and surface) and redraw the current profile."""
        secs = self._sections()
        cur = self.combo.currentIndex() if keep else -1
        self.combo.blockSignals(True)
        self.combo.clear()
        for sec in secs:
            self.combo.addItem(f"{sec.name}  ({sec.length:,.1f} {self._xy_unit()})")
        self.combo.setCurrentIndex(min(max(cur, 0), len(secs) - 1) if secs else -1)
        self.combo.blockSignals(False)
        have = bool(secs)
        for b in (self.b_ren, self.b_del, self.b_exp):
            b.setEnabled(have)
        self.empty.setVisible(not have)
        self._key = None
        self._draw()
        self.currentChanged.emit(self.combo.currentIndex())

    def _xy_unit(self) -> str:
        return getattr(getattr(self.main, "units", None), "xy_name", "")

    def _picked(self, i):
        self._key = None
        self._draw()
        self.currentChanged.emit(i)

    def _volumes(self):
        return [(it.name, it.polygon, it.result) for it in self.main.items if it.visible and it.result is not None]

    def _draw(self):
        secs = self._sections()
        i = self.combo.currentIndex()
        surf = self.main.surface
        if not (0 <= i < len(secs)) or surf is None:
            self.plot.clear()
            self.prof = None
            self.info.setText("" if surf is not None else "Load a surface first.")
            self.readout.setText("")
            return
        sec = secs[i]
        vols = self._volumes()
        key = (sec.name, tuple(map(tuple, sec.coords)), id(surf), tuple((n, id(r)) for n, _p, r in vols))
        if key == self._key:
            return
        self._key = key
        try:
            self.prof = profile(surf, sec, vols)
        except Exception as e:  # noqa: BLE001
            self.plot.clear()
            self.prof = None
            self.info.setText(str(e))
            return
        p = self.prof
        self.plot.clear()
        # cut / fill between the surface and each base
        for _name, zb in p.bases:
            d = p.z - zb
            ok = np.isfinite(d)
            for lo, hi, colour, sel in ((zb, np.maximum(p.z, zb), CUT, d > 0), (np.minimum(p.z, zb), zb, FILL, d < 0)):
                for a, b in _runs(ok & sel):
                    sl = slice(max(a - 1, 0), min(b + 1, len(p.s)))
                    c1 = pg.PlotCurveItem(p.s[sl], np.where(ok[sl], lo[sl], zb[sl]))
                    c2 = pg.PlotCurveItem(p.s[sl], np.where(ok[sl], hi[sl], zb[sl]))
                    self.plot.addItem(pg.FillBetweenItem(c1, c2, brush=pg.mkBrush(*colour)))
            self.plot.addItem(pg.PlotCurveItem(p.s, zb, pen=pg.mkPen(self._pal["base"], width=1.6, style=Qt.DashLine),
                                               connect="finite"))
        self.plot.addItem(pg.PlotCurveItem(p.s, p.z, pen=pg.mkPen(self._pal["surface"], width=2),
                                           connect="finite"))
        for v in p.vertex_s[1:-1]:  # bends in the section line
            self.plot.addItem(pg.InfiniteLine(v, angle=90, pen=pg.mkPen(self._pal["bend"], width=1,
                                                                                    style=Qt.DotLine)))
        a, b = sec.end_labels()
        for lab, s0, anchor in ((a, 0.0, (0, 1)), (b, p.length, (1, 1))):
            t = pg.TextItem(lab, color="#ffffff", anchor=anchor, fill=pg.mkBrush(170, 90, 20, 220))
            t.setPos(s0, _top(p))
            self.plot.addItem(t)
        for name, zb in p.bases:
            ok = np.where(np.isfinite(zb))[0]
            if len(ok):
                mid = ok[len(ok) // 2]
                t = pg.TextItem(name, color=self._pal["name"], anchor=(0.5, 1))
                t.setPos(p.s[mid], np.nanmax(np.r_[p.z[ok], zb[ok]]))
                self.plot.addItem(t)
        self.plot.addItem(self.vline, ignoreBounds=True)
        self.plot.addItem(self.dot)
        self.vline.hide()
        self.plot.setLabel("bottom", f"Chainage ({p.units.get('xy', '')})", color=self._pal["text"])
        self.plot.setLabel("left", f"Elevation ({p.units.get('z', '')})", color=self._pal["text"])
        areas = cut_fill_area(p)
        xyu, zu = p.units.get("xy", ""), p.units.get("z", "")
        au = f"{xyu}·{zu}" if xyu != zu else f"{xyu}²"
        txt = f"{p.length:,.1f} {xyu} long"
        if areas:
            txt += " — " + "; ".join(f"{n}: cut {c:,.1f}, fill {f:,.1f} {au}" for n, c, f in areas)
        self.info.setText(txt)
        self.readout.setText("")
        self._apply_ve()

    def _apply_ve(self, *_):
        if self.prof is None:
            return
        ve = self.ve.value()
        if ve > 0:
            u = getattr(self.main, "units", None)
            xy_to_m = getattr(u, "xy_to_m", 1.0) or 1.0
            z_to_m = getattr(u, "z_to_m", 1.0) or 1.0
            self.vb.setAspectLocked(True, ratio=(xy_to_m / z_to_m) / ve)
        else:
            self.vb.setAspectLocked(False)
        self.vb.autoRange(padding=0.06)

    # ------------------------------------------------------------------ hover
    def _moved(self, pos):
        p = self.prof
        if p is None or not self.plot.sceneBoundingRect().contains(pos):
            self._leave()
            return
        s = self.vb.mapSceneToView(pos).x()
        if s < 0 or s > p.length:
            self._leave()
            return
        v = p.at(s)
        self.vline.setPos(v["s"])
        self.vline.show()
        self.dot.setData([v["s"]], [v["z"]] if math.isfinite(v["z"]) else [])
        zu = p.units.get("z", "")
        txt = (f"<b>{v['s']:,.2f}</b> {p.units.get('xy', '')} along — surface "
               + (f"<b>{v['z']:,.3f}</b> {zu}" if math.isfinite(v["z"]) else "no data"))
        for name, zb, dz in v["bases"]:
            txt += f"; {name}: base {zb:,.3f}, {'cut' if dz >= 0 else 'fill'} <b>{abs(dz):,.3f}</b> {zu}"
        self.readout.setText(txt)
        self.hovered.emit((v["x"], v["y"]))

    def _leave(self):
        if self.vline.isVisible():
            self.vline.hide()
            self.dot.setData([], [])
            self.hovered.emit(None)

    def leaveEvent(self, ev):
        self._leave()
        super().leaveEvent(ev)

    # ------------------------------------------------------------------ export
    def _name(self) -> str:
        secs = self._sections()
        i = self.combo.currentIndex()
        return secs[i].name if 0 <= i < len(secs) else "section"

    def _safe(self) -> str:
        return "".join(c if c.isalnum() or c in "-_" else "_" for c in self._name().replace("′", "p"))

    def export_csv(self):
        if self.prof is None:
            return
        import os

        path, _ = QFileDialog.getSaveFileName(self, "Export profile",
                                              os.path.join(self.main._out_dir("exports"), f"section_{self._safe()}.csv"),
                                              "CSV (*.csv)")
        if path:
            write_profile_csv(path, self.prof, self._name())
            self.main.statusBar().showMessage(f"Wrote {path}", 5000)

    def export_png(self):
        if self.prof is None:
            return
        import os

        path, _ = QFileDialog.getSaveFileName(self, "Save profile image",
                                              os.path.join(self.main._out_dir("exports"), f"section_{self._safe()}.png"),
                                              "PNG (*.png)")
        if not path:
            return
        try:
            save_profile_png(path, self.prof, self._name(), self.ve.value() or None)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Save image", str(e))
            return
        self.main.statusBar().showMessage(f"Wrote {path}", 5000)


def _runs(mask: np.ndarray):
    """(start, stop) of each run of True."""
    m = np.r_[False, np.asarray(mask, bool), False]
    d = np.diff(m.astype(np.int8))
    return list(zip(np.where(d == 1)[0], np.where(d == -1)[0]))


def _top(p) -> float:
    zs = np.concatenate([p.z, *[zb for _n, zb in p.bases]]) if p.bases else p.z
    zs = zs[np.isfinite(zs)]
    return float(zs.max()) if len(zs) else 0.0
