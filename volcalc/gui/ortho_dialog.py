"""Orthophoto Properties: how the site's orthophoto is placed (its coordinate system, a registration shift)
and shown (black edges cleared, contrast), with a check of where it lands on the surface."""
from __future__ import annotations

import os

from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
                               QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox,
                               QVBoxLayout)

from .. import crs as C
from ..ortho import ORTHO_EXT, OrthoOptions, file_info, placement
from .crs_dialog import define_crs, short_name
from .info import InfoIcon, info_label, with_info


class OrthoDialog(QDialog):
    """apply_cb(path, options) is called by Apply and OK."""

    def __init__(self, path: str, options: OrthoOptions, surface, units, apply_cb=None, export_cb=None,
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle("Orthophoto Properties")
        self.setMinimumWidth(660)
        self.surface = surface
        self.units = units
        self._apply_cb = apply_cb
        self._crs = options.crs
        lay = QVBoxLayout(self)

        row = QHBoxLayout()
        self.path = QLineEdit(path)
        self.path.setReadOnly(True)
        b = QPushButton("Change…")
        b.clicked.connect(self._change)
        row.addWidget(self.path, 1)
        row.addWidget(b)
        f = QFormLayout()
        f.addRow("Image", row)
        self.file_txt = QLabel()
        self.file_txt.setStyleSheet("color:#666")
        self.file_txt.setWordWrap(True)
        f.addRow("", self.file_txt)
        lay.addLayout(f)

        g = QGroupBox("Registration")
        gf = QFormLayout(g)
        crow = QHBoxLayout()
        self.crs_txt = QLabel()
        b_def = QPushButton("Define…")
        b_def.clicked.connect(self._define)
        self.b_native = QPushButton("Use the file's")
        self.b_native.setToolTip("Go back to the coordinate system stored in the image file")
        self.b_native.clicked.connect(self._native)
        crow.addWidget(self.crs_txt, 1)
        crow.addWidget(b_def)
        crow.addWidget(self.b_native)
        gf.addRow(info_label("Coordinate system", "The system the image's corner coordinates are in. Normally read "
                             "from the file (GeoTIFF, or a world file with a .prj); define it when the file has "
                             "none or the wrong one. The image is reprojected onto the surface's system for "
                             "display."), crow)
        self.corner_txt = QLabel()
        gf.addRow("Upper-left corner", self.corner_txt)
        self.size_txt = QLabel()
        gf.addRow("Size", self.size_txt)
        srow = QHBoxLayout()
        self.dx, self.dy = QDoubleSpinBox(), QDoubleSpinBox()
        for sp, v in ((self.dx, options.shift_x), (self.dy, options.shift_y)):
            sp.setRange(-1e6, 1e6)
            sp.setDecimals(3)
            sp.setValue(v)
            sp.valueChanged.connect(self._update)
        srow.addWidget(QLabel("east"))
        srow.addWidget(self.dx, 1)
        srow.addWidget(QLabel("north"))
        srow.addWidget(self.dy, 1)
        self.shift_unit = QLabel()
        srow.addWidget(self.shift_unit)
        gf.addRow(info_label("Shift", "Moves the image east and north (negative: west and south), in its "
                             "coordinate system's units, to line it up with the surface. For a small offset "
                             "between an orthophoto and a LiDAR survey; a wrong coordinate system or unit "
                             "needs Define instead."), srow)
        self.check = QLabel()
        self.check.setWordWrap(True)
        gf.addRow(info_label("Check", "How much of the surface the image covers once placed. 0% means it lands "
                             "somewhere else: usually a wrong coordinate system or unit (feet read as metres)."),
                  self.check)
        lay.addWidget(g)

        a = QGroupBox("Appearance")
        al = QVBoxLayout(a)
        brow = QHBoxLayout()
        self.black = QCheckBox("Clear black edges")
        self.black.setChecked(options.clear_black)
        self.level = QSpinBox()
        self.level.setRange(0, 80)
        self.level.setValue(options.black_level)
        self.level.setPrefix("darker than ")
        brow.addWidget(self.black)
        brow.addWidget(self.level)
        brow.addWidget(InfoIcon("Makes the black collar around an orthophoto (the no-data area outside the "
                                "mosaic) transparent, so the map and 3D view show through it. Only black areas "
                                "that touch the image's edge are cleared; dark shadows inside the image are "
                                "kept.\n\nRaise the level if a dark-grey fringe remains (0-255)."))
        brow.addStretch(1)
        al.addLayout(brow)
        self.contrast = QCheckBox("Enhance contrast")
        self.contrast.setChecked(options.contrast)
        al.addWidget(with_info(self.contrast, "Stretches each colour band so its darkest 2% and brightest 2% of "
                               "pixels reach black and white. Helps flat, hazy or snowy images; the image file "
                               "is not changed."))
        lay.addWidget(a)
        self.black.toggled.connect(self.level.setEnabled)
        self.level.setEnabled(options.clear_black)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Apply | QDialogButtonBox.Cancel)
        self.b_export = bb.addButton("Export GeoTIFF…", QDialogButtonBox.ActionRole)
        self.b_export.setToolTip("Save the orthophoto as VolCalc shows it (cut to the site, in the surface's "
                                 "coordinate system, with these settings) as a GeoTIFF")
        self.b_export.setEnabled(export_cb is not None)
        if export_cb is not None:
            self.b_export.clicked.connect(lambda: export_cb(self.path.text(), self.options()))
        bb.button(QDialogButtonBox.Apply).clicked.connect(self._apply)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self._load_file()

    # ------------------------------------------------------------------
    def options(self) -> OrthoOptions:
        return OrthoOptions(crs=self._crs, shift_x=self.dx.value(), shift_y=self.dy.value(),
                            clear_black=self.black.isChecked(), black_level=self.level.value(),
                            contrast=self.contrast.isChecked())

    def _load_file(self):
        p = self.path.text()
        try:
            self._info = file_info(p)
        except Exception as e:  # noqa: BLE001
            self._info = None
            self.file_txt.setText(f"Could not read the image: {e}")
            self._update()
            return
        i = self._info
        self._file_crs = C.parse(i["crs"]) if i["crs"] else None
        self.file_txt.setText(f"{i['width']:,} × {i['height']:,} pixels, {i['bands']} band"
                              f"{'s' if i['bands'] != 1 else ''} ({i['dtype']})"
                              + (", rotated (the rotation is kept)" if i["rotated"] else ""))
        self._update()

    def _units(self):
        c = C.parse(self._crs) if self._crs else getattr(self, "_file_crs", None)
        return C.describe(c).horizontal_unit if c is not None else "units"

    def _update(self, *_):
        i = self._info
        fc = getattr(self, "_file_crs", None)
        if self._crs:
            self.crs_txt.setText(f"<b>{short_name(C.parse(self._crs))}</b> <i>(defined)</i>")
        else:
            self.crs_txt.setText(f"{short_name(fc)} <i>(from the file)</i>" if fc is not None else
                                 "<span style='color:#c77700'>none: the file has no coordinate system</span>")
        self.b_native.setVisible(bool(self._crs) and fc is not None)
        u = self._units()
        self.shift_unit.setText(u)
        if i is None:
            self.corner_txt.setText("")
            self.size_txt.setText("")
            self.check.setText("")
            return
        left, bottom, right, top = i["bounds"]
        dx, dy = self.dx.value(), self.dy.value()
        self.corner_txt.setText(f"x {left + dx:,.3f}   y {top + dy:,.3f}  {u}"
                                + ("  (shifted)" if dx or dy else ""))
        self.size_txt.setText(f"{right - left:,.2f} × {top - bottom:,.2f} {u}  (pixel {i['pixel'][0]:.4g} {u})")
        if self.surface is None:
            self.check.setText("")
            return
        try:
            pl = placement(self.path.text(), self.surface, self.options())
        except Exception as e:  # noqa: BLE001
            self.check.setText(f"⚠ {e}")
            self.check.setStyleSheet("color:#c77700")
            return
        cov = pl["cover"]
        if cov <= 0:
            msg = "⚠ The image doesn't overlap the surface: check its coordinate system and unit."
            chk = C.check_area(pl["crs"], (left + dx, bottom + dy, right + dx, top + dy)) if pl["crs"] else None
            if chk is not None and chk.ok is False:
                msg += " " + chk.message
            self.check.setText(msg)
            self.check.setStyleSheet("color:#c77700")
        else:
            self.check.setText(f"✓ Covers {100 * cov:.0f}% of the surface's extent.")
            self.check.setStyleSheet("color:#2e7d32" if cov > 0.2 else "color:#c77700")

    def _define(self):
        cur = C.parse(self._crs) if self._crs else getattr(self, "_file_crs", None)
        bounds = self._info["bounds"] if self._info else None
        ok, new = define_crs(self, os.path.basename(self.path.text()), cur, getattr(self, "_file_crs", None), bounds,
                             vertical=False, what="the orthophoto")
        if not ok:
            return
        fc = getattr(self, "_file_crs", None)
        self._crs = None if (new is None or C.same(new, fc)) else C.to_text(new)
        self._update()

    def _native(self):
        self._crs = None
        self._update()

    def _change(self):
        pat = " ".join(f"*{e}" for e in ORTHO_EXT)
        p, _ = QFileDialog.getOpenFileName(self, "Orthophoto", os.path.dirname(self.path.text()),
                                           f"Orthophotos ({pat});;All files (*)")
        if p:
            self.path.setText(os.path.abspath(p))
            self._crs = None
            self.dx.setValue(0)
            self.dy.setValue(0)
            self._load_file()

    def _apply(self):
        if self._apply_cb is not None:
            self._apply_cb(self.path.text(), self.options())

    def _ok(self):
        if self._info is None:
            QMessageBox.warning(self, "Orthophoto", "The image can't be read.")
            return
        self._apply()
        self.accept()
