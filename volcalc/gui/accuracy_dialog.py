"""Accuracy assessment window: surveyed GCPs / checkpoints against the active site's surface.

Vertical residuals are computed automatically. For horizontal residuals, each target is marked in a zoomed
view on a hillshade, LiDAR intensity or orthophoto backdrop; with "Snap to target" on, a click near a
target is moved to its centre (bright square/disc, or checkerboard).
"""
from __future__ import annotations

import math
import os
from typing import Optional

import numpy as np
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.colors import LightSource
from matplotlib.figure import Figure
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QKeySequence
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                               QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from .. import vdatum as vd
from ..accuracy import (COVER_OPEN, COVER_VEGETATED, ORDERS, ROLE_AUTO, ROLE_CHECK, ROLE_CONTROL, AccuracySettings,
                        CheckPoint,
                        auto_mark, default_target_size, find_target, make_points, read_points, residuals, statement,
                        statistics, summary_lines, window, write_csv)
from .info import InfoIcon, info_label, with_info

Z_UNITS = [("same", "Same as the surface", None), ("m", "Metres", 1.0), ("usft", "US survey feet", 1200 / 3937),
           ("ft", "International feet", 0.3048)]
ELLIPSOID, SAME = vd.ELLIPSOID, vd.SAME
POINT_VERTICAL_CHOICES, SURFACE_VERTICAL_CHOICES = vd.POINT_VERTICAL_CHOICES, vd.SURFACE_VERTICAL_CHOICES
BACKDROPS = [("hillshade", "Hillshade"), ("intensity", "LiDAR intensity"), ("ortho", "Orthophoto")]
COLS = ["Use", "Name", "Role", "Cover", "Δz", "Δx", "Δy", "ΔH", "Mark", "Flags"]


# ============================================================================ import dialog
ROLE_CHOICES = [(ROLE_AUTO, "Auto — control if the description says GCP / CONTROL"),
                (ROLE_CHECK, "Checkpoints (independent, counted in the statistics)"),
                (ROLE_CONTROL, "Control points / GCPs (used in processing, listed but not counted)")]


def _vertical_combo(choices, current: str, editable_hint: str) -> QComboBox:
    cb = QComboBox()
    cb.setEditable(True)
    cb.setInsertPolicy(QComboBox.NoInsert)
    for k, label in choices:
        cb.addItem(label, k)
    cb.lineEdit().setPlaceholderText(editable_hint)
    _set_vertical(cb, current)
    return cb


def _set_vertical(cb: QComboBox, key: str):
    i = cb.findData(key or "")
    if i >= 0:
        cb.setCurrentIndex(i)
    else:  # a datum typed earlier (EPSG code / WKT)
        cb.setEditText(key)


def _vertical_key(cb: QComboBox) -> str:
    """The choice's key: one of the listed keys, or the typed EPSG code / WKT."""
    text = cb.currentText().strip()
    i = cb.findText(text)
    if i >= 0:
        return cb.itemData(i) or ""
    return text


class PointImportDialog(QDialog):
    """Choose a point file, what the points are, their horizontal and vertical coordinate system and units,
    and (when the datum changes) the transformation; preview the result."""

    def __init__(self, surface, units, parent=None, start_dir: str = "", settings: Optional[AccuracySettings] = None,
                 appending: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Add surveyed points" if appending else "Load surveyed points")
        self.surface, self.units = surface, units
        self.settings = settings or AccuracySettings()
        self.points = []
        self.plan = None
        self._ops_key = None
        st = self.settings
        lay = QVBoxLayout(self)
        form = QFormLayout()
        row = QHBoxLayout()
        self.path = QLineEdit()
        b = QPushButton("Browse…")
        b.clicked.connect(lambda: self._browse(start_dir))
        row.addWidget(self.path, 1)
        row.addWidget(b)
        form.addRow("Point file", row)
        self.order = QComboBox()
        for k, v in ORDERS.items():
            self.order.addItem(v, k)
        form.addRow(info_label("Column order", "The order of the columns in the file. Surveyors' files are often "
                               "point, northing, easting, elevation, description (PNEZD); the preview below shows "
                               "how the first rows are read."), self.order)
        self.role = QComboBox()
        for k, v in ROLE_CHOICES:
            self.role.addItem(v, k)
        form.addRow(info_label("Points are", "Checkpoints are independent of the processing: they are counted in "
                               "the accuracy statistics (RMSE, σz).\n\nControl points (GCPs) were used to "
                               "process or adjust the data, so they would make it look better than it is: they "
                               "are listed but not counted.\n\nAuto marks points whose description contains GCP, "
                               "CONTROL or CTRL as control and the rest as checkpoints."), self.role)
        lay.addLayout(form)

        g1 = QGroupBox("Coordinate system of the points")
        f1 = QFormLayout(g1)
        self.crs = QLineEdit(st.points_crs)
        self.crs.setPlaceholderText("Same as the surface — or an EPSG code, e.g. 6427, or 6318 for NAD83(2011) lat/long")
        self.crs.setToolTip("Horizontal coordinate system of the points if it differs from the surface's: an EPSG "
                            "code, or WKT. Latitude/longitude files: a geographic system such as 6318 (NAD83(2011)) "
                            "or 4326 (WGS 84).")
        hrow = QHBoxLayout()
        hrow.addWidget(self.crs, 1)
        b_crs = QPushButton("Define…")
        b_crs.setToolTip("Search for the points' coordinate system, or copy it from another file")
        b_crs.clicked.connect(self._define_points_crs)
        hrow.addWidget(b_crs)
        f1.addRow(info_label("Horizontal", "The points' horizontal coordinate system, if it isn't the surface's: an "
                             "EPSG code (e.g. 6427) or WKT. For latitude/longitude files use a geographic system "
                             "such as 6318 (NAD83(2011)) or 4326 (WGS 84). The points are reprojected onto the "
                             "surface."), hrow)
        self.crs_name = QLabel("")
        self.crs_name.setStyleSheet("color:#666")
        f1.addRow("", self.crs_name)
        self.vcrs = _vertical_combo(POINT_VERTICAL_CHOICES, st.points_vcrs or SAME,
                                    "or type an EPSG code of a vertical datum")
        self.vcrs.setToolTip("Vertical datum of the points' elevations. Ellipsoidal heights are what GNSS "
                             "receivers measure before a geoid model is applied.")
        f1.addRow(info_label("Vertical", "The vertical datum of the points' elevations.\n\nGNSS receivers measure "
                             "ellipsoidal heights; orthometric heights (e.g. NAVD88) have a geoid model applied. "
                             "If the points and the surface are on different datums, the points are converted "
                             "(see Vertical datum change)."), self.vcrs)
        self.zunit = QComboBox()
        for k, label, _f in Z_UNITS:
            self.zunit.addItem(label, k)
        self.zunit.setCurrentIndex(max(0, self.zunit.findData(st.z_units or "same")))
        f1.addRow("Elevation units", self.zunit)
        lay.addWidget(g1)

        g2 = QGroupBox("Surface")
        f2 = QFormLayout(g2)
        h = vd.horizontal_part(surface.crs) if surface is not None and surface.crs is not None else None
        f2.addRow("Horizontal", QLabel(h.name if h is not None else "not set"))
        self.surface_v_fixed = vd.vertical_part(surface.crs) if surface is not None and surface.crs is not None \
            else None
        if self.surface_v_fixed is not None:
            self.svcrs = None
            f2.addRow("Vertical", QLabel(vd.vertical_name(self.surface_v_fixed) + " (from the surface file)"))
        else:
            self.svcrs = _vertical_combo(SURFACE_VERTICAL_CHOICES, st.surface_vcrs,
                                         "or type an EPSG code of a vertical datum")
            self.svcrs.setToolTip("The surface file doesn't say which vertical datum its elevations are on. Set it to "
                                  "convert the points' elevations onto it (needed for ellipsoidal heights).")
            f2.addRow("Vertical", self.svcrs)
        zname = getattr(units, "z_name", "") or "?"
        f2.addRow("Elevation units", QLabel(zname + (" (assumed — change in Settings ▸ Advanced)"
                                                     if getattr(units, "z_assumed", False) else "")))
        lay.addWidget(g2)

        self.g3 = QGroupBox("Vertical datum change")
        f3 = QFormLayout(self.g3)
        self.op = QComboBox()
        self.op.setToolTip("How PROJ converts between the two systems. The most accurate one whose geoid model is "
                           "installed is chosen automatically.")
        self.op.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.op.setMinimumContentsLength(40)
        f3.addRow(info_label("Transformation", "How PROJ converts the points' elevations to the surface's datum. "
                             "The most accurate transformation whose geoid model is installed is chosen "
                             "automatically; download the model if the best one is missing."), self.op)
        gb = QHBoxLayout()
        self.grid_msg = QLabel("")
        self.grid_msg.setWordWrap(True)
        gb.addWidget(self.grid_msg, 1)
        self.b_download = QPushButton("Download geoid model")
        self.b_download.setToolTip("Download the grid from the PROJ data server (cdn.proj.org) into "
                                   + vd.grid_directory())
        self.b_download.clicked.connect(self._download)
        self.b_addgrid = QPushButton("Add grid file…")
        self.b_addgrid.setToolTip("Use a geoid grid you already have (GeoTIFF or GTX, e.g. us_noaa_g2018u0.tif)")
        self.b_addgrid.clicked.connect(self._add_grid)
        gb.addWidget(self.b_download)
        gb.addWidget(self.b_addgrid)
        f3.addRow(gb)
        lay.addWidget(self.g3)

        f4 = QFormLayout()
        self.zoff = QDoubleSpinBox()
        self.zoff.setDecimals(3)
        self.zoff.setRange(-10000, 10000)
        self.zoff.setValue(st.z_offset)
        self.zoff.setSuffix(f" {zname}")
        self.zoff.setToolTip("Added to every imported elevation after conversion, e.g. a known local offset. "
                             "Normally 0.")
        f4.addRow(info_label("Extra vertical offset", "Added to every imported elevation after the datum "
                             "conversion, e.g. a known local offset between two benchmarks. Normally 0."),
                  self.zoff)
        lay.addLayout(f4)

        self.preview = QLabel("Choose a file (CSV or TXT: point, northing, easting, elevation, description).")
        self.preview.setWordWrap(True)
        self.preview.setTextFormat(Qt.RichText)
        self.preview.setMinimumHeight(90)
        lay.addWidget(self.preview)
        for w in (self.order, self.zunit, self.role):
            w.currentIndexChanged.connect(self._parse)
        self.op.activated.connect(self._parse)
        for cb in (self.vcrs, self.svcrs):
            if cb is not None:
                cb.activated.connect(self._parse)
                cb.lineEdit().editingFinished.connect(self._parse)
        self.zoff.editingFinished.connect(self._parse)
        self.crs.editingFinished.connect(self._parse)
        self.path.editingFinished.connect(self._parse)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Add" if appending else "Load")
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(720, 560)
        self._update_plan()

    def _define_points_crs(self):
        from .. import crs as C
        from .crs_dialog import define_crs

        try:
            cur = C.parse(self.crs.text()) if self.crs.text().strip() else None
        except ValueError:
            cur = None
        ok, new = define_crs(self, "survey points", cur, None, None, vertical=False, what="the survey points")
        if ok:
            self.crs.setText(C.to_text(new) if new is not None else "")
            self._parse()

    def _browse(self, start):
        p, _ = QFileDialog.getOpenFileName(self, "Surveyed points", start, "Point files (*.csv *.txt *.xyz *.pnt);;"
                                           "All files (*)")
        if p:
            self.path.setText(p)
            self._parse()

    def _file_z_to_m(self) -> Optional[float]:
        f = dict((k, f) for k, _l, f in Z_UNITS)[self.zunit.currentData()]
        return f  # None = the surface's unit

    def _surface_v(self):
        return self.surface_v_fixed if self.surface_v_fixed is not None else _vertical_key(self.svcrs)

    def _update_plan(self) -> bool:
        """Re-plan from the controls; fills the transformation list and grid status. False on an error."""
        self.plan = None
        src_v = _vertical_key(self.vcrs)
        # units: only meaningful where the datum doesn't define them
        self.zunit.setEnabled(src_v in (SAME, ELLIPSOID))
        try:
            h = self.crs.text().strip()
            hc = vd.to_crs(h) if h else None
            self.crs_name.setText(hc.name if hc is not None else "")
            z_to_m = getattr(self.units, "z_to_m", 1.0) or 1.0
            fz = self._file_z_to_m()
            if src_v == ELLIPSOID and fz is None:
                fz = z_to_m  # "same as the surface" units for ellipsoidal heights
            sv = self._surface_v()
            key = (h, src_v, str(sv))
            keep = self.op.currentData() if self._ops_key == key else self.settings.vertical_op
            p = vd.plan(hc, src_v, self.surface.crs if self.surface is not None else None,
                        sv if self.surface_v_fixed is None else vd.UNKNOWN, file_z_to_m=fz, surface_z_to_m=z_to_m,
                        operation=keep or None, z_offset=self.zoff.value())
        except Exception as e:  # noqa: BLE001
            self.crs_name.setText("")
            self.g3.setVisible(False)
            self.preview.setText(f"<span style='color:#c0392b'>{e}</span>")
            return False
        self.plan = p
        full = p.mode == "full"
        self.g3.setVisible(full)
        if full:
            self.op.blockSignals(True)
            self.op.clear()
            for o in p.operations:
                self.op.addItem(o.label(), o.description)
                k = self.op.count() - 1
                self.op.model().item(k).setEnabled(o.available)
                self.op.setItemData(k, o.label(), Qt.ToolTipRole)
            if p.chosen >= 0:
                self.op.setCurrentIndex(p.chosen)
            self.op.blockSignals(False)
            self._ops_key = key
            miss = p.missing_grids
            self.b_download.setVisible(bool(miss))
            self.b_addgrid.setVisible(bool(miss))
            if miss:
                self.grid_msg.setText(("<span style='color:#c0392b'>" if not p.ok else "") +
                                      f"Geoid model not installed: {', '.join(miss)}." + ("</span>" if not p.ok else ""))
            else:
                self.grid_msg.setText("Geoid model installed." if p.operation and p.operation.grids else "")
        return True

    def _parse(self, *_):
        self.points = []
        if not self._update_plan():
            return
        p = self.plan
        msgs = []
        if not p.ok:
            msgs.append(f"<span style='color:#c0392b'><b>{p.error}</b></span>")
        else:
            if p.message:
                msgs.append(p.message)
            for w in p.warnings:
                msgs.append(f"<span style='color:#c77700'>{w}</span>")
            mism = self._unit_mismatch()
            if mism:
                msgs.append(f"<span style='color:#c77700'>{mism}</span>")
        path = self.path.text().strip()
        if not path or not os.path.exists(path):
            self.preview.setText("<br>".join(msgs) or "Choose a file (CSV or TXT: point, northing, easting, "
                                 "elevation, description).")
            return
        if not p.ok:
            self.preview.setText("<br>".join(msgs))
            return
        try:
            bounds = self.surface.bounds if p.src_h is None else None
            rows, used = read_points(path, self.order.currentData(), bounds=bounds)
            pts = make_points(rows, plan=p, role=self.role.currentData())
        except Exception as e:  # noqa: BLE001
            self.preview.setText("<br>".join(msgs + [f"<span style='color:#c0392b'>{e}</span>"]))
            return
        xmin, ymin, xmax, ymax = self.surface.bounds
        inside = sum(xmin <= q.x <= xmax and ymin <= q.y <= ymax for q in pts)
        n_ctrl = sum(q.role == ROLE_CONTROL for q in pts)
        order_txt = {"header": "from the header", "pnezd": "P,N,E,Z,D", "penzd": "P,E,N,Z,D"}.get(used, used)
        first = pts[0]
        warn = ""
        if inside < len(pts):
            warn = (f"<br><span style='color:#c0392b'><b>{len(pts) - inside} of {len(pts)} points fall outside the "
                    "surface</b> — check the column order and coordinate system.</span>")
        src = first.src
        conv = ""
        if p.mode != "none" and src.get("z") is not None and first.z is not None:
            conv = f" (file: {src['x']:,.3f}, {src['y']:,.3f}, {src['z']:,.3f})"
        zt = self._z_check(pts)
        self.preview.setText(
            "<br>".join(msgs) + ("<br>" if msgs else "")
            + f"<b>{len(pts)} points</b> read (columns {order_txt}); {inside} on the surface"
            + (f"; {n_ctrl} control" if n_ctrl else "") + "."
            + f"<br>First: {first.name} — x {first.x:,.3f}, y {first.y:,.3f}, z "
            + (f"{first.z:,.3f}" if first.z is not None else "(none)") + conv + zt + warn)
        self.points = pts

    def _unit_mismatch(self) -> str:
        """Surface datum unit differs from the unit the surface's elevations are treated as."""
        sv = self.surface_v_fixed if self.surface_v_fixed is not None else None
        if sv is None:
            try:
                sv = vd.vertical_spec(self._surface_v())
            except Exception:  # noqa: BLE001
                return ""
        f = vd.vertical_to_m(sv) if sv not in (vd.UNKNOWN, None) else None
        z_to_m = getattr(self.units, "z_to_m", None)
        if f and z_to_m and abs(f - z_to_m) > 1e-9 * f:
            return (f"The surface's vertical datum is in {sv.axis_info[0].unit_name if sv != ELLIPSOID else 'metres'}"
                    f" but its elevations are treated as {getattr(self.units, 'z_name', '?')} — check Settings ▸ "
                    "Advanced, or the datum.")
        return ""

    def _z_check(self, pts) -> str:
        """Typical surface-minus-point difference: a sign of a wrong datum when it is large."""
        if self.surface is None:
            return ""
        zs = np.array([q.z for q in pts if q.z is not None], float)
        if not len(zs):
            return ""
        xs = np.array([q.x for q in pts if q.z is not None])
        ys = np.array([q.y for q in pts if q.z is not None])
        try:
            sz = self.surface.sample_fast(xs, ys)
        except Exception:  # noqa: BLE001
            return ""
        d = sz - zs
        d = d[np.isfinite(d)]
        if not len(d):
            return ""
        med = float(np.median(d))
        z_to_m = getattr(self.units, "z_to_m", 1.0) or 1.0
        txt = f"<br>Median surface − point: {med:+,.3f} {getattr(self.units, 'z_name', '')}"
        if abs(med) * z_to_m > 2.0:
            txt += (" <span style='color:#c0392b'><b>— large: check the vertical datums and units</b> (a geoid "
                    "height is typically 10–50 m).</span>")
        return txt

    def _download(self):
        import threading
        import time

        from PySide6.QtWidgets import QProgressDialog

        if self.plan is None:
            return
        prog = QProgressDialog("Downloading the geoid model from cdn.proj.org…", None, 0, 0, self)
        prog.setWindowTitle("Geoid model")
        prog.setWindowModality(Qt.WindowModal)
        prog.setMinimumDuration(0)
        prog.show()
        out = {}

        def work():
            try:
                out["got"] = vd.download_grids(self.plan)
            except Exception as e:  # noqa: BLE001
                out["err"] = e

        th = threading.Thread(target=work, daemon=True)
        th.start()
        while th.is_alive():
            QApplication.processEvents()
            time.sleep(0.05)
        prog.close()
        vd.refresh_grids()
        if "err" in out:
            QMessageBox.warning(self, "Geoid model", f"The download failed: {out['err']}\n\nWithout internet "
                                "access, download the file on another computer from https://cdn.proj.org and "
                                "use “Add grid file…”.")
        self._parse()

    def _add_grid(self):
        miss = self.plan.missing_grids if self.plan else []
        p, _ = QFileDialog.getOpenFileName(self, "Geoid grid file" + (f" ({', '.join(miss)})" if miss else ""), "",
                                           "Grids (*.tif *.tiff *.gtx *.gsb);;All files (*)")
        if not p:
            return
        try:
            vd.add_grid_file(p)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Geoid model", f"Couldn't copy the grid: {e}")
            return
        self._parse()
        if self.plan is not None and self.plan.missing_grids:
            QMessageBox.information(self, "Geoid model", "The grid was added, but PROJ still needs "
                                    f"{', '.join(self.plan.missing_grids)}. The file name has to match.")

    def store_settings(self, st: AccuracySettings):
        """Remember the choices for the next import (and the conversion used for these points)."""
        st.points_crs = self.crs.text().strip()
        st.points_vcrs = _vertical_key(self.vcrs) or SAME
        if self.svcrs is not None:
            st.surface_vcrs = _vertical_key(self.svcrs)
        st.z_units = self.zunit.currentData()
        st.vertical_op = (self.op.currentData() or "") if self.plan is not None and self.plan.mode == "full" else ""
        st.z_offset = self.zoff.value()
        st.datum_note = self.plan.describe() if self.plan is not None else ""

    def _ok(self):
        self._parse()
        if not self.points:
            QMessageBox.warning(self, "Load points", self.plan.error if self.plan is not None and not self.plan.ok
                                else "No points to load.")
            return
        self.accept()


# ============================================================================ settings dialog
class AccuracySettingsDialog(QDialog):
    def __init__(self, settings: AccuracySettings, unit: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Accuracy settings")
        lay = QVBoxLayout(self)
        intro = QLabel("Values in the surface's units (" + unit + "). Leave 0 to omit.")
        lay.addWidget(intro)

        def spin(v):
            w = QDoubleSpinBox()
            w.setDecimals(4)
            w.setRange(0, 1000)
            w.setSingleStep(0.005)
            w.setValue(v)
            return w

        g1 = QGroupBox("Checkpoint survey accuracy (RMSE)")
        f1 = QFormLayout(g1)
        self.sh, self.sv = spin(settings.survey_rmse_h), spin(settings.survey_rmse_v)
        survey_tip = ("How accurate the checkpoints themselves are (RMSE of the survey: GNSS RTK is typically "
                      "1-2 cm horizontally and 2-3 cm vertically). ASPRS Edition 2 adds it to the data's RMSE "
                      "so the reported accuracy covers both. 0 leaves it out.")
        f1.addRow(info_label("Horizontal", survey_tip), self.sh)
        f1.addRow(info_label("Vertical", survey_tip), self.sv)
        f1.addRow(QLabel("<small>ASPRS Edition 2 adds this in quadrature: RMSE = √(RMSE<sub>data</sub>² + "
                         "RMSE<sub>survey</sub>²).</small>"))
        g2 = QGroupBox("Target accuracy class (RMSE)")
        f2 = QFormLayout(g2)
        self.th, self.tv = spin(settings.target_h), spin(settings.target_v)
        f2.addRow(info_label("Horizontal (RMSEH)", "The horizontal accuracy class the data should meet. RMSEH "
                             "combines the x and y errors: √(RMSEx² + RMSEy²). 0: no pass/fail."), self.th)
        f2.addRow(info_label("Vertical (RMSEV)", "The vertical accuracy class the data should meet (RMSE of the "
                             "elevation differences at the checkpoints). 0: no pass/fail."), self.tv)
        f2.addRow(QLabel("<small>Used for pass/fail, the mean-error check (under 25% of the target) and blunders "
                         "(over 3× the target).</small>"))
        self.legacy = QCheckBox("Also report NSSDA 95% confidence values (legacy specifications)")
        self.legacy.setChecked(settings.legacy_95)
        lay.addWidget(g1)
        lay.addWidget(g2)
        lay.addWidget(with_info(self.legacy, "Older specifications (NSSDA, ASPRS 2014 and earlier) quote accuracy at "
                                "95% confidence: 1.96 × RMSEz vertically (NVA in open terrain) and 1.7308 × "
                                "RMSEH horizontally. Ticked, these are reported alongside the RMSE values."))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def apply(self, s: AccuracySettings):
        s.survey_rmse_h, s.survey_rmse_v = self.sh.value(), self.sv.value()
        s.target_h, s.target_v = self.th.value(), self.tv.value()
        s.legacy_95 = self.legacy.isChecked()


# ============================================================================ main window
class AccuracyDialog(QDialog):
    """Non-modal. The main window supplies the active site's surface and stores the result per site."""
    changed = Signal()  # points, marks or settings changed (the project needs saving)

    def __init__(self, main, parent=None):
        super().__init__(parent or main)
        self.main = main
        self.setWindowTitle("Accuracy assessment")
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
        self.points: list = []
        self.settings = AccuracySettings()
        self.res: list = []
        self.stats: dict = {}
        self.current = -1
        self.ortho_path = ""
        self._ortho_cache = {}
        self._building = False

        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        b_load = QPushButton("Load points…")
        b_load.setToolTip("Load a file of surveyed checkpoints / GCPs, or add another file's points to these. Set "
                          "the points' horizontal and vertical coordinate system there.")
        b_load.clicked.connect(self.load_points)
        top.addWidget(b_load)
        top.addWidget(QLabel("Backdrop:"))
        self.backdrop = QComboBox()
        for k, label in BACKDROPS:
            self.backdrop.addItem(label, k)
        self.backdrop.currentIndexChanged.connect(self._backdrop_changed)
        top.addWidget(self.backdrop)
        self.b_ortho = QPushButton("Orthophoto…")
        self.b_ortho.setToolTip("Load an orthophoto (GeoTIFF) to mark targets on")
        self.b_ortho.clicked.connect(self.load_ortho)
        top.addWidget(self.b_ortho)
        top.addWidget(QLabel("Target:"))
        self.ttype = QComboBox()
        for k, label in (("auto", "Auto"), ("bright", "Bright square / disc"), ("checker", "Checkerboard")):
            self.ttype.addItem(label, k)
        self.ttype.currentIndexChanged.connect(self._settings_from_controls)
        top.addWidget(self.ttype)
        self.tsize = QDoubleSpinBox()
        self.tsize.setDecimals(2)
        self.tsize.setRange(0.05, 100)
        self.tsize.setToolTip("Target width, in the surface's units")
        self.tsize.valueChanged.connect(self._settings_from_controls)
        top.addWidget(self.tsize)
        self.snap = QCheckBox("Snap to target")
        self.snap.setChecked(True)
        self.snap.setToolTip("Move a click to the centre of the target near it (intensity or orthophoto backdrop)")
        top.addWidget(self.snap)
        top.addWidget(InfoIcon("A click moves to the centre of the nearest target (a bright or contrasting "
                               "square or circle about the Target size wide) in the intensity or orthophoto "
                               "backdrop. Untick it to place marks exactly where you click."))
        b_find = QPushButton("Find all")
        b_find.setToolTip("Look for every unmarked target near its surveyed position in the intensity or "
                          "orthophoto backdrop")
        b_find.clicked.connect(self.find_all)
        top.addWidget(b_find)
        top.addStretch()
        b_set = QPushButton("Settings…")
        b_set.clicked.connect(self.edit_settings)
        top.addWidget(b_set)
        b_csv = QPushButton("Export CSV…")
        b_csv.clicked.connect(self.export_csv)
        top.addWidget(b_csv)
        lay.addLayout(top)

        split = QSplitter(Qt.Horizontal)
        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.horizontalHeader().setSectionResizeMode(len(COLS) - 1, QHeaderView.Stretch)
        self.table.currentCellChanged.connect(lambda r, *_: self._goto(r))
        self.table.itemChanged.connect(self._item_changed)
        split.addWidget(self.table)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        self.fig = Figure(figsize=(5, 5), dpi=100)
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.ax = self.fig.add_axes([0.1, 0.08, 0.86, 0.86])
        self.canvas.mpl_connect("button_press_event", self._click)
        rl.addWidget(self.canvas, 1)
        nav = QHBoxLayout()
        self.b_prev = QPushButton("◀ Previous")
        self.b_prev.setShortcut(QKeySequence("PgUp"))
        self.b_prev.clicked.connect(lambda: self._step(-1))
        self.b_next = QPushButton("Next ▶")
        self.b_next.setShortcut(QKeySequence("PgDown"))
        self.b_next.clicked.connect(lambda: self._step(1))
        self.b_clear = QPushButton("Clear mark")
        self.b_clear.clicked.connect(self.clear_mark)
        self.advance = QCheckBox("Next after marking")
        self.advance.setChecked(True)
        for w in (self.b_prev, self.b_next, self.b_clear, self.advance):
            nav.addWidget(w)
        nav.addStretch()
        rl.addLayout(nav)
        self.hint = QLabel("Click the centre of the target. Red + = surveyed position, green ○ = target in the data.")
        self.hint.setWordWrap(True)
        rl.addWidget(self.hint)
        split.addWidget(right)
        split.setSizes([620, 520])
        lay.addWidget(split, 1)

        bottom = QHBoxLayout()
        self.summary = QPlainTextEdit()
        self.summary.setReadOnly(True)
        self.summary.setMaximumHeight(170)
        bottom.addWidget(self.summary, 1)
        b_copy = QPushButton("Copy\nstatement")
        b_copy.setToolTip("Copy the ASPRS accuracy statement")
        b_copy.clicked.connect(lambda: QApplication.clipboard().setText(self._statement()))
        bottom.addWidget(b_copy)
        lay.addLayout(bottom)
        self.resize(1250, 820)
        self.reload()

    # ------------------------------------------------------------------ data in / out
    @property
    def surface(self):
        return self.main.surface

    def _unit(self) -> str:
        u = getattr(self.main, "units", None)
        return getattr(u, "xy_name", "") or ""

    def _to_cm(self) -> Optional[float]:
        u = getattr(self.main, "units", None)
        f = getattr(u, "xy_to_m", None)
        return f * 100 if f and math.isfinite(f) else None

    def reload(self):
        """Read the active site's points (after opening, switching site or changing surface)."""
        d = self.main.accuracy_data()
        self.points = [CheckPoint.from_dict(p) for p in d.get("points", [])]
        self.settings = AccuracySettings.from_dict(d.get("settings"))
        own = d.get("ortho") or getattr(self.main.sites[self.main.active], "ortho_path", None) or ""
        self.ortho_path = own if own and os.path.exists(own) else ""  # its own, else the site's orthophoto
        self._ortho_cache = {}
        self._building = True
        if self.surface is not None:
            size = self.settings.target_size or default_target_size(self.main.units)
            self.tsize.setValue(size)
        self.ttype.setCurrentIndex(max(0, self.ttype.findData(self.settings.target_type)))
        has_int = self.surface is not None and self.surface.intensity is not None
        m = self.backdrop.model()
        m.item(1).setEnabled(has_int)
        m.item(2).setEnabled(bool(self.ortho_path))
        want = "ortho" if self.ortho_path else ("intensity" if has_int else "hillshade")
        self.backdrop.setCurrentIndex(self.backdrop.findData(want))
        self._building = False
        site = self.main.sites[self.main.active].name if len(self.main.sites) > 1 else ""
        self.setWindowTitle("Accuracy assessment" + (f" — {site}" if site else ""))
        self.current = 0 if self.points else -1
        self.recompute()

    def store(self):
        self.main.set_accuracy_data({"points": [p.to_dict() for p in self.points],
                                     "settings": self.settings.__dict__.copy(),
                                     **({"ortho": self.ortho_path} if self.ortho_path and self.ortho_path !=
                                        getattr(self.main.sites[self.main.active], "ortho_path", None) else {})})
        self.changed.emit()

    def _settings_from_controls(self):
        if self._building:
            return
        self.settings.target_type = self.ttype.currentData()
        self.settings.target_size = self.tsize.value()
        self.store()
        self.draw_zoom()

    def load_points(self):
        if self.surface is None:
            QMessageBox.information(self, "Load points", "This site has no surface loaded.")
            return
        append = False
        if self.points:
            box = QMessageBox(QMessageBox.Question, "Load points",
                              f"This site already has {len(self.points)} points. Add the new file's points to them "
                              "(e.g. GCPs to checkpoints), or replace them (and their marks)?", parent=self)
            b_add = box.addButton("Add to them", QMessageBox.AcceptRole)
            b_rep = box.addButton("Replace", QMessageBox.DestructiveRole)
            box.addButton(QMessageBox.Cancel)
            box.exec()
            if box.clickedButton() not in (b_add, b_rep):
                return
            append = box.clickedButton() is b_add
        dlg = PointImportDialog(self.surface, self.main.units, self, self.main._last_dir(), settings=self.settings,
                                appending=append)
        if dlg.exec() != QDialog.Accepted:
            return
        note_before = self.settings.datum_note
        dlg.store_settings(self.settings)
        self.add_points(dlg.points, append, note_before)

    def add_points(self, new: list, append: bool, note_before: str = ""):
        """Replace the points, or add `new` to them (names kept unique, the conversion notes combined)."""
        if append:
            names = {p.name for p in self.points}
            for p in new:
                base, k = p.name, 2
                while p.name in names:
                    p.name = f"{base} ({k})"
                    k += 1
                names.add(p.name)
            if note_before and note_before != self.settings.datum_note:
                self.settings.datum_note = "; ".join(x for x in (note_before, self.settings.datum_note) if x)
            first = len(self.points)
            self.points = self.points + list(new)
            self.current = first
        else:
            self.points = list(new)
            self.current = 0
        self.store()
        self.recompute()
        if append and self.points:
            self.table.selectRow(self.current)

    def load_ortho(self):
        p, _ = QFileDialog.getOpenFileName(self, "Orthophoto", self.main._last_dir(), "GeoTIFF (*.tif *.tiff);;"
                                           "All files (*)")
        if not p:
            return
        try:
            import rasterio

            with rasterio.open(p) as ds:
                if ds.crs is None:
                    raise ValueError("The orthophoto has no coordinate system.")
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Orthophoto", str(e))
            return
        self.ortho_path = p
        self._ortho_cache = {}
        self.backdrop.model().item(2).setEnabled(True)
        self.backdrop.setCurrentIndex(self.backdrop.findData("ortho"))
        self.store()

    def edit_settings(self):
        dlg = AccuracySettingsDialog(self.settings, self._unit(), self)
        if dlg.exec() == QDialog.Accepted:
            dlg.apply(self.settings)
            self.store()
            self.recompute()

    def export_csv(self):
        if not self.points:
            return
        base = os.path.splitext(os.path.basename(self.main.project_path or "accuracy"))[0]
        p, _ = QFileDialog.getSaveFileName(self, "Export accuracy CSV",
                                           os.path.join(self.main._last_dir(), f"{base}_accuracy.csv"), "CSV (*.csv)")
        if p:
            write_csv(p, self.points, self.res, self.stats, self._unit(), self._to_cm(), note=self.settings.datum_note)

    # ------------------------------------------------------------------ computing
    def recompute(self):
        if self.surface is not None and self.points:
            self.res = residuals(self.surface, self.points)
            to_cm = self._to_cm()
            self.stats = statistics(self.points, self.res, self.settings,
                                    fmt=(lambda x: f"{x * to_cm:.1f} cm") if to_cm else None)
        else:
            self.res, self.stats = [], {}
        self._fill_table()
        self._fill_summary()
        self.draw_zoom()
        self.main.update_checkpoint_overlay(self.points, self.res)

    def _z_to_cm(self) -> Optional[float]:
        u = getattr(self.main, "units", None)
        f = getattr(u, "z_to_m", None)
        return f * 100 if f and math.isfinite(f) else None

    def _fmt(self, v, cm=True, z=False):
        if v is None:
            return ""
        to_cm = self._z_to_cm() if z else self._to_cm()
        return f"{v * to_cm:+.1f} cm" if (cm and to_cm) else f"{v:+.3f}"

    def _fill_table(self):
        self._building = True
        self.table.setRowCount(len(self.points))
        for i, (p, r) in enumerate(zip(self.points, self.res or [None] * len(self.points))):
            use = QTableWidgetItem()
            use.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            use.setCheckState(Qt.Checked if p.use else Qt.Unchecked)
            self.table.setItem(i, 0, use)
            vals = [p.name, "", "", self._fmt(r.dz, z=True) if r else "", self._fmt(r.dx) if r else "",
                    self._fmt(r.dy) if r else "", self._fmt(r.dh) if r and r.dh is not None else "",
                    {"snap": "snapped", "auto": "found", "click": "clicked"}.get(p.mark, ""),
                    "; ".join(r.flags) if r else ""]
            for c, v in enumerate(vals, start=1):
                if c in (2, 3):
                    continue
                it = QTableWidgetItem(v)
                it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                if 4 <= c <= 7:
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if p.role == ROLE_CONTROL or not p.use:
                    it.setForeground(QColor("#888888"))
                self.table.setItem(i, c, it)
            role = QComboBox()
            role.addItem("Checkpoint", ROLE_CHECK)
            role.addItem("Control", ROLE_CONTROL)
            role.setCurrentIndex(role.findData(p.role))
            role.setToolTip("Control = used in processing; listed but not counted (checkpoints must be independent)")
            role.currentIndexChanged.connect(lambda _k, i=i, w=role: self._set_field(i, "role", w.currentData()))
            self.table.setCellWidget(i, 2, role)
            cover = QComboBox()
            cover.addItem("Open (NVA)", COVER_OPEN)
            cover.addItem("Vegetated (VVA)", COVER_VEGETATED)
            cover.setCurrentIndex(cover.findData(p.cover))
            cover.currentIndexChanged.connect(lambda _k, i=i, w=cover: self._set_field(i, "cover", w.currentData()))
            self.table.setCellWidget(i, 3, cover)
        self.table.resizeColumnsToContents()
        if 0 <= self.current < len(self.points):
            self.table.setCurrentCell(self.current, 1)
        self._building = False

    def _set_field(self, i, name, value):
        if self._building:
            return
        setattr(self.points[i], name, value)
        self.store()
        self.recompute()

    def _item_changed(self, it):
        if self._building or it.column() != 0:
            return
        self.points[it.row()].use = it.checkState() == Qt.Checked
        self.store()
        self.recompute()

    def _statement(self) -> str:
        to_cm = self._to_cm()
        if not self.stats or not to_cm:
            return ""
        return statement(self.stats, to_cm, self.settings)

    def _fill_summary(self):
        if not self.points:
            self.summary.setPlainText("Load the surveyed points (CSV/TXT). Mark points used as control in "
                                      "processing as “Control”: only independent checkpoints count.")
            return
        lines = summary_lines(self.stats, self._unit(), self._to_cm())
        if self.settings.datum_note:
            lines.append(self.settings.datum_note + ".")
        st = self._statement()
        n_unmarked = sum(p.obs_x is None for p in self.points if p.use and p.role == ROLE_CHECK)
        if n_unmarked:
            lines.append(f"{n_unmarked} checkpoint(s) not marked yet: horizontal accuracy uses the marked ones only.")
        self.summary.setPlainText("\n".join(lines) + ("\n\n" + st if st else ""))

    # ------------------------------------------------------------------ marking
    def _goto(self, row):
        if 0 <= row < len(self.points) and row != self.current:
            self.current = row
            self.draw_zoom()

    def _step(self, d):
        if self.points:
            self.current = (self.current + d) % len(self.points)
            self.table.setCurrentCell(self.current, 1)
            self.draw_zoom()

    def clear_mark(self):
        if 0 <= self.current < len(self.points):
            p = self.points[self.current]
            p.obs_x = p.obs_y = None
            p.mark = ""
            self.store()
            self.recompute()

    def _half(self) -> float:
        return 4 * self.tsize.value()

    def _backdrop_changed(self):
        if not self._building:
            self.draw_zoom()

    def _image(self, p):
        """(greyscale or RGB image, transform, can snap) around point p for the current backdrop."""
        half = self._half()
        kind = self.backdrop.currentData()
        s = self.surface
        if kind == "intensity" and s.intensity is not None:
            img, tr = window(s.intensity, s.transform, p.x, p.y, half)
            return img, tr, True
        if kind == "ortho" and self.ortho_path:
            img, tr = self._ortho_window(p.x, p.y, half)
            if img is not None:
                return img, tr, True
        z, tr = window(s.z, s.transform, p.x, p.y, half)
        if z is None:
            return None, None, False
        zf = np.where(np.isfinite(z), z, np.nanmean(z) if np.isfinite(z).any() else 0)
        hs = LightSource(azdeg=315, altdeg=45).hillshade(zf, vert_exag=3, dx=s.dx, dy=s.dy)
        return hs, tr, False

    def _ortho_window(self, x, y, half):
        import rasterio
        from rasterio.vrt import WarpedVRT
        from rasterio.windows import from_bounds

        key = (round(x, 3), round(y, 3), round(half, 3))
        if key in self._ortho_cache:
            return self._ortho_cache[key]
        try:
            with rasterio.open(self.ortho_path) as src:
                same = self.surface.crs is None or src.crs == self.surface.crs
                ds = src if same else WarpedVRT(src, crs=self.surface.crs)
                try:
                    win = from_bounds(x - half, y - half, x + half, y + half, ds.transform)
                    px = abs(ds.transform.a)
                    n = int(min(max(2 * half / px, 16), 800))
                    bands = [1, 2, 3] if ds.count >= 3 else [1]
                    arr = ds.read(bands, window=win, out_shape=(len(bands), n, n), boundless=True,
                                  fill_value=0).astype(float)
                finally:
                    if not same:
                        ds.close()
        except Exception as e:  # noqa: BLE001
            self.hint.setText(f"Orthophoto: {e}")
            return None, None
        from affine import Affine

        tr = Affine(2 * half / n, 0, x - half, 0, -2 * half / n, y + half)
        img = np.moveaxis(arr, 0, -1) if arr.shape[0] == 3 else arr[0]
        self._ortho_cache[key] = (img, tr)
        return img, tr

    def draw_zoom(self):
        ax = self.ax
        ax.cla()
        if not (0 <= self.current < len(self.points)) or self.surface is None:
            ax.set_axis_off()
            ax.text(0.5, 0.5, "No points" if self.surface is not None else "No surface", ha="center",
                    transform=ax.transAxes, color="#888")
            self.canvas.draw_idle()
            return
        p = self.points[self.current]
        img, tr, _snap = self._image(p)
        half = self._half()
        if img is not None:
            h, w = img.shape[:2]
            ext = (tr.c - p.x, tr.c + w * tr.a - p.x, tr.f + h * tr.e - p.y, tr.f - p.y)
            if img.ndim == 3:
                lo, hi = np.nanpercentile(img, [1, 99])
                ax.imshow(np.clip((img - lo) / max(hi - lo, 1e-9), 0, 1), extent=ext, interpolation="nearest")
            else:
                fin = img[np.isfinite(img)]
                lo, hi = (np.percentile(fin, [2, 98]) if fin.size else (0, 1))
                ax.imshow(img, extent=ext, cmap="gray", vmin=lo, vmax=hi, interpolation="nearest")
        s = self.tsize.value()
        ax.plot([-s / 2, s / 2], [0, 0], "-", color="#e74c3c", lw=1.4)
        ax.plot([0, 0], [-s / 2, s / 2], "-", color="#e74c3c", lw=1.4)
        if p.obs_x is not None:
            ox, oy = p.obs_x - p.x, p.obs_y - p.y
            ax.plot([0, ox], [0, oy], "-", color="#2ecc71", lw=1)
            ax.plot(ox, oy, "o", mfc="none", mec="#2ecc71", ms=14, mew=2)
            ax.plot(ox, oy, "+", color="#2ecc71", ms=8)
        ax.set_xlim(-half, half)
        ax.set_ylim(-half, half)
        ax.set_aspect("equal")
        ax.tick_params(labelsize=7)
        u = self._unit()
        ax.set_xlabel(f"Δx from surveyed position ({u})", fontsize=8)
        ax.set_ylabel(f"Δy ({u})", fontsize=8)
        r = self.res[self.current] if self.current < len(self.res) else None
        title = f"{p.name}" + (" (control)" if p.role == ROLE_CONTROL else "")
        if r is not None and r.dh is not None:
            title += f" — ΔH {self._fmt(r.dh).lstrip('+')}"
        if r is not None and r.dz is not None:
            title += f", Δz {self._fmt(r.dz, z=True)}"
        ax.set_title(title, fontsize=9)
        self.canvas.draw_idle()

    def _click(self, ev):
        if ev.inaxes is not self.ax or ev.xdata is None or not (0 <= self.current < len(self.points)):
            return
        if ev.button != 1 or self.canvas.toolbar is not None and getattr(self.canvas.toolbar, "mode", ""):
            return
        p = self.points[self.current]
        x, y = p.x + ev.xdata, p.y + ev.ydata
        mark = "click"
        img, tr, can_snap = self._image(p)
        if self.snap.isChecked() and can_snap and img is not None:
            grey = img.mean(axis=2) if img.ndim == 3 else img
            hit = find_target(grey, tr, x, y, radius=self.tsize.value(), size=self.tsize.value(),
                              kind=self.ttype.currentData())
            if hit:
                x, y, mark = hit["x"], hit["y"], "snap"
                self.hint.setText(f"Snapped to the target centre ({'checkerboard' if hit['method'] == 'checker' else 'bright target'}).")
            else:
                self.hint.setText("No clear target near the click — placed where you clicked.")
        elif self.snap.isChecked() and not can_snap:
            self.hint.setText("Placed where you clicked (snapping needs the intensity or orthophoto backdrop).")
        p.obs_x, p.obs_y, p.mark = float(x), float(y), mark
        self.store()
        if self.advance.isChecked():
            nxt = next((k for k in list(range(self.current + 1, len(self.points))) + list(range(0, self.current))
                        if self.points[k].obs_x is None and self.points[k].use), None)
            if nxt is not None:
                self.current = nxt
        self.recompute()

    def find_all(self):
        if self.surface is None or not self.points:
            return
        kind = self.backdrop.currentData()
        img = tr = None
        if kind == "ortho" and self.ortho_path:
            # per-point windows from the orthophoto
            found = 0
            for p in self.points:
                if p.obs_x is not None:
                    continue
                im, t = self._ortho_window(p.x, p.y, 3 * self.tsize.value())
                if im is None:
                    continue
                grey = im.mean(axis=2) if im.ndim == 3 else im
                hit = find_target(grey, t, p.x, p.y, 1.5 * self.tsize.value(), self.tsize.value(),
                                  self.ttype.currentData())
                if hit:
                    p.obs_x, p.obs_y, p.mark = hit["x"], hit["y"], "auto"
                    found += 1
        elif self.surface.intensity is not None:
            try:
                found = auto_mark(self.surface, self.points, img, tr, self.tsize.value(), self.ttype.currentData())
            except ValueError as e:
                QMessageBox.information(self, "Find all", str(e))
                return
        else:
            QMessageBox.information(self, "Find all", "Automatic search needs LiDAR intensity or an orthophoto. "
                                    "Load an orthophoto, or click each target.")
            return
        left = sum(p.obs_x is None for p in self.points)
        self.hint.setText(f"Found {found} target(s)." + (f" {left} still to mark by hand — check each one." if left
                                                          else " Check each one, and correct any by clicking."))
        self.store()
        self.recompute()
