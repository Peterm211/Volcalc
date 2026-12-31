"""Choosing the coordinate system an export is written in: the site's own, or another one (reprojected, with the
elevations converted when the vertical datum changes too).

ExportCrsBox is a group box for export dialogs; ask_export_crs() shows it on its own before a save dialog. The
last system chosen is offered again (for the session)."""

from __future__ import annotations

from typing import Optional

from PySide6.QtWidgets import (QButtonGroup, QDialog, QDialogButtonBox, QGroupBox, QHBoxLayout, QLabel,
                               QMessageBox, QPushButton, QRadioButton, QVBoxLayout)

from .. import vdatum as vd
from ..reproject import Reprojection, plan_export

_LAST: dict = {"crs": None}  # the last other system chosen (text), offered again


def _crs_text(c) -> str:
    from .. import crs as C

    return C.to_text(c) if c is not None else ""


def _crs_name(c) -> str:
    from .crs_dialog import short_name

    if c is None:
        return "none"
    h, v = vd.horizontal_part(c), vd.vertical_part(c)
    return short_name(h) + (f" + {vd.vertical_name(v)}" if v is not None else "")


class ExportCrsBox(QGroupBox):
    """Same as the site / another system [Choose…]; reprojection() → Reprojection, None (site's) or raises."""

    def __init__(self, site_crs, what: str = "the export", parent=None, raster: bool = False):
        super().__init__("Coordinate system", parent)
        self.site_crs = site_crs
        self.what = what
        self.target = None
        lay = QVBoxLayout(self)
        self.r_same = QRadioButton(f"Same as the site — {_crs_name(site_crs)}")
        self.r_other = QRadioButton("Another coordinate system (reprojected):")
        g = QButtonGroup(self)
        g.addButton(self.r_same)
        g.addButton(self.r_other)
        lay.addWidget(self.r_same)
        row = QHBoxLayout()
        row.addWidget(self.r_other)
        self.other_name = QLabel("<i>none chosen</i>")
        self.other_name.setWordWrap(True)
        row.addWidget(self.other_name, 1)
        self.b_choose = QPushButton("Choose…")
        self.b_choose.clicked.connect(self._choose)
        row.addWidget(self.b_choose)
        lay.addLayout(row)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setStyleSheet("color: palette(mid);")
        lay.addWidget(self.note)
        self.r_same.setChecked(True)
        if site_crs is None:
            self.r_other.setEnabled(False)
            self.b_choose.setEnabled(False)
            self.note.setText("The site has no coordinate system, so its data can't be reprojected "
                              "(Site ▸ Define Coordinate System…).")
        elif _LAST["crs"]:
            try:
                self.target = vd.to_crs(_LAST["crs"])
                self.other_name.setText(_crs_name(self.target))
                self.r_other.setChecked(True)
            except Exception:  # noqa: BLE001
                self.target = None
        self.raster = raster
        g.buttonToggled.connect(lambda *_: self._update())
        self._update()

    def _choose(self):
        from .crs_dialog import define_crs

        ok, c = define_crs(self, self.what, self.target or self.site_crs, None, None, vertical=True,
                           intro=f"Choose the coordinate system to write {self.what} in. The coordinates are "
                                 "reprojected; with a vertical datum other than the site's, the elevations are "
                                 "converted too (leave the vertical datum 'Not set' to keep them as they are).",
                           window_title="Export in another coordinate system")
        if ok and c is not None:
            self.target = c
            self.other_name.setText(_crs_name(c))
            self.r_other.setChecked(True)
        self._update()

    def _update(self):
        if self.site_crs is None:
            return
        if not self.r_other.isChecked():
            self.note.setText("Written in the site's coordinates, unchanged.")
            self.note.setStyleSheet("color: palette(mid);")
            return
        if self.target is None:
            self.note.setText("Choose the coordinate system.")
            return
        try:
            rp = plan_export(self.site_crs, self.target)
        except ValueError as e:
            self.note.setText("⚠ " + str(e))
            self.note.setStyleSheet("color:#c77700")
            return
        txt = rp.describe()
        if rp.warnings:
            txt += "<br>⚠ " + "<br>⚠ ".join(rp.warnings)
        if self.raster and rp._xy is not None:
            txt += "<br>The raster is resampled onto a grid in the new system (bilinear)."
        self.note.setText(txt)
        self.note.setStyleSheet("color: palette(mid);" if not rp.warnings else "color:#c77700")

    def reprojection(self) -> Optional[Reprojection]:
        """None: the site's system. Raises ValueError when the chosen system can't be used."""
        if not self.r_other.isChecked() or self.site_crs is None:
            return None
        if self.target is None:
            raise ValueError("Choose the coordinate system to export in (or keep the site's).")
        rp = plan_export(self.site_crs, self.target)
        _LAST["crs"] = _crs_text(self.target)
        if rp._xy is None and not rp.changes_z:
            return None  # same as the site's
        return rp

    def missing_grids_plan(self):
        """The vertical datum plan when the geoid grid it needs isn't installed (for a download offer)."""
        if self.target is None or self.site_crs is None:
            return None
        sv, tv = vd.vertical_part(self.site_crs), vd.vertical_part(self.target)
        if sv is None or tv is None:
            return None
        p = vd.plan(vd.horizontal_part(self.site_crs), sv, vd.horizontal_part(self.target), surface_v=tv)
        return p if p.missing_grids else None


def ask_export_crs(parent, site_crs, what: str, raster: bool = False):
    """(True, Reprojection or None) to go on, (False, None) when cancelled."""
    d = QDialog(parent)
    d.setWindowTitle(f"Export {what}")
    d.setMinimumWidth(520)
    lay = QVBoxLayout(d)
    box = ExportCrsBox(site_crs, what, d, raster=raster)
    lay.addWidget(box)
    bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    bb.button(QDialogButtonBox.Ok).setText("Next…")
    lay.addWidget(bb)
    out = {}

    def accept():
        try:
            out["rp"] = box.reprojection()
        except ValueError as e:
            p = box.missing_grids_plan()
            if p is not None and QMessageBox.question(
                    d, "Geoid model needed", f"{e}\n\nDownload {', '.join(p.missing_grids)} now (internet)?") \
                    == QMessageBox.Yes:
                try:
                    vd.download_grids(p)
                    vd.refresh_grids()
                    box._update()
                except Exception as e2:  # noqa: BLE001
                    QMessageBox.warning(d, "Geoid model", f"Download failed: {e2}")
                return
            QMessageBox.warning(d, "Coordinate system", str(e))
            return
        d.accept()

    bb.accepted.connect(accept)
    bb.rejected.connect(d.reject)
    if d.exec() != QDialog.Accepted:
        return False, None
    return True, out.get("rp")
