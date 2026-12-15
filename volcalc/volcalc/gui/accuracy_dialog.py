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

from ..accuracy import (COVER_OPEN, COVER_VEGETATED, ORDERS, ROLE_CHECK, ROLE_CONTROL, AccuracySettings, CheckPoint,
                        auto_mark, default_target_size, find_target, make_points, read_points, residuals, statement,
                        statistics, summary_lines, window, write_csv)

Z_UNITS = [("same", "Same as the surface", None), ("m", "Metres", 1.0), ("usft", "US survey feet", 1200 / 3937),
           ("ft", "International feet", 0.3048)]
BACKDROPS = [("hillshade", "Hillshade"), ("intensity", "LiDAR intensity"), ("ortho", "Orthophoto")]
COLS = ["Use", "Name", "Role", "Cover", "Δz", "Δx", "Δy", "ΔH", "Mark", "Flags"]


# ============================================================================ import dialog
class PointImportDialog(QDialog):
    """Choose a point file, its column order, coordinate system and elevation units; preview the result."""

    def __init__(self, surface, units, parent=None, start_dir: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Load surveyed points")
        self.surface, self.units = surface, units
        self.points = []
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
        form.addRow("Column order", self.order)
        self.crs = QLineEdit()
        self.crs.setPlaceholderText("Same as the surface — or e.g. EPSG:6589")
        self.crs.setToolTip("Coordinate system of the points if it differs from the surface's. Horizontal "
                            "coordinates are reprojected; elevations are not changed (apart from units).")
        form.addRow("Coordinate system", self.crs)
        self.zunit = QComboBox()
        for k, label, _f in Z_UNITS:
            self.zunit.addItem(label, k)
        form.addRow("Elevation units", self.zunit)
        lay.addLayout(form)
        self.preview = QLabel("Choose a file (CSV or TXT: point, northing, easting, elevation, description).")
        self.preview.setWordWrap(True)
        self.preview.setTextFormat(Qt.RichText)
        self.preview.setMinimumHeight(90)
        lay.addWidget(self.preview)
        for w in (self.order, self.zunit):
            w.currentIndexChanged.connect(self._parse)
        self.crs.editingFinished.connect(self._parse)
        self.path.editingFinished.connect(self._parse)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Load")
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(560, 300)

    def _browse(self, start):
        p, _ = QFileDialog.getOpenFileName(self, "Surveyed points", start, "Point files (*.csv *.txt *.xyz *.pnt);;"
                                           "All files (*)")
        if p:
            self.path.setText(p)
            self._parse()

    def _z_factor(self) -> float:
        f = dict((k, f) for k, _l, f in Z_UNITS)[self.zunit.currentData()]
        if f is None:
            return 1.0
        z_to_m = getattr(self.units, "z_to_m", 1.0) or 1.0
        return f / z_to_m

    def _parse(self):
        self.points = []
        p = self.path.text().strip()
        if not p or not os.path.exists(p):
            return
        try:
            rows, used = read_points(p, self.order.currentData(), bounds=self.surface.bounds)
            src = self.crs.text().strip() or None
            pts = make_points(rows, src, self.surface.crs if src else None, self._z_factor())
        except Exception as e:  # noqa: BLE001
            self.preview.setText(f"<span style='color:#c0392b'>{e}</span>")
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
        self.preview.setText(
            f"<b>{len(pts)} points</b> read (columns {order_txt}); {inside} on the surface"
            + (f"; {n_ctrl} marked as control from their description" if n_ctrl else "") + "."
            + f"<br>First: {first.name} — x {first.x:,.3f}, y {first.y:,.3f}, z "
            + (f"{first.z:,.3f}" if first.z is not None else "(none)") + warn)
        self.points = pts

    def _ok(self):
        self._parse()
        if not self.points:
            QMessageBox.warning(self, "Load points", "No points to load.")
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
        f1.addRow("Horizontal", self.sh)
        f1.addRow("Vertical", self.sv)
        f1.addRow(QLabel("<small>ASPRS Edition 2 adds this in quadrature: RMSE = √(RMSE<sub>data</sub>² + "
                         "RMSE<sub>survey</sub>²).</small>"))
        g2 = QGroupBox("Target accuracy class (RMSE)")
        f2 = QFormLayout(g2)
        self.th, self.tv = spin(settings.target_h), spin(settings.target_v)
        f2.addRow("Horizontal (RMSEH)", self.th)
        f2.addRow("Vertical (RMSEV)", self.tv)
        f2.addRow(QLabel("<small>Used for pass/fail, the mean-error check (under 25% of the target) and blunders "
                         "(over 3× the target).</small>"))
        self.legacy = QCheckBox("Also report NSSDA 95% confidence values (legacy specifications)")
        self.legacy.setChecked(settings.legacy_95)
        lay.addWidget(g1)
        lay.addWidget(g2)
        lay.addWidget(self.legacy)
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
        self.ortho_path = d.get("ortho", "") if d.get("ortho") and os.path.exists(d.get("ortho")) else ""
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
                                     **({"ortho": self.ortho_path} if self.ortho_path else {})})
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
        if self.points and QMessageBox.question(self, "Load points", "Replace the current points (and their "
                                                "marks)?") != QMessageBox.Yes:
            return
        dlg = PointImportDialog(self.surface, self.main.units, self, self.main._last_dir())
        if dlg.exec() != QDialog.Accepted:
            return
        self.points = dlg.points
        self.current = 0
        self.store()
        self.recompute()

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
            write_csv(p, self.points, self.res, self.stats, self._unit(), self._to_cm())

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
