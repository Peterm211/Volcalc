"""Point cloud import options."""
from __future__ import annotations

from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
                               QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout)

from ..surface import GRID_STATISTICS, estimate_resolution
from .cleanup_dialog import CleanupWidget
from .info import InfoIcon, info_label, with_info


class PointCloudDialog(QDialog):
    def __init__(self, path: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Point Cloud Import")
        lay = QVBoxLayout(self)
        info = "?"
        auto = 0.5
        z_range, z_unit = None, ""
        self._file_crs, self._crs, self._bounds = None, None, None  # _crs: defined in VolCalc (text)
        try:
            import laspy

            with laspy.open(path) as f:
                h = f.header
                n = int(h.point_count)
                b = (h.mins[0], h.mins[1], h.maxs[0], h.maxs[1])
                crs = h.parse_crs()
                from ..surface import local_projected

                lp = local_projected(crs, b)
                bm = tuple(lp[1].transform_bounds(*b, densify_pts=21)) if lp is not None else b
                auto = estimate_resolution(n, bm)  # lat/long: in metres (gridded in the local UTM zone)
                info = f"{n:,} points<br>extent {bm[2] - bm[0]:,.1f} × {bm[3] - bm[1]:,.1f}" + (" m" if lp else "")
                self._file_crs, self._bounds = crs, b
                z_range = (float(h.mins[2]), float(h.maxs[2]))
                from ..units import units_from_crs

                z_unit = units_from_crs(crs).z_name
        except Exception as e:  # noqa: BLE001
            info = f"Could not read header: {e}"
        lay.addWidget(QLabel(info))
        crow = QHBoxLayout()
        self.crs_txt = QLabel()
        self.crs_warn = QLabel()
        self.crs_warn.setWordWrap(True)
        self.crs_warn.setStyleSheet("color:#c77700")
        b_def = QPushButton("Define…")
        b_def.clicked.connect(self._define)
        crow.addWidget(self.crs_txt, 1)
        crow.addWidget(b_def)
        crow.addWidget(InfoIcon("The coordinate system of the point cloud's coordinates, read from its file. "
                                "Define it when the file has none or the wrong one (e.g. feet read as metres): "
                                "it sets the units of areas, volumes and the cleanup distances. Nothing is "
                                "reprojected."))
        form0 = QFormLayout()
        form0.addRow("Coordinate system", crow)
        form0.addRow("", self.crs_warn)
        lay.addLayout(form0)
        self._show_crs()
        form = QFormLayout()
        self.res = QDoubleSpinBox()
        self.res.setDecimals(3)
        self.res.setRange(0.01, 1000)
        self.res.setValue(auto)
        self.stat = QComboBox()
        labels = {"mean": "Mean (recommended)", "max": "Max (top of surface)", "min": "Min",
                  "median": "Median (robust to noise)", "tin": "TIN (slow, all points)"}
        for s in GRID_STATISTICS:
            self.stat.addItem(labels[s], s)
        self.exclude = QLineEdit("7,18")
        self.include = QLineEdit("")
        self.include.setPlaceholderText("all classes")
        self.fill = QCheckBox("Fill enclosed gaps by interpolation")
        self.fill.setChecked(True)
        form.addRow(info_label("Grid cell size", "Size of the surface's square cells, in the point cloud's units.\n\n"
                               "The default is about 1.5 × the average point spacing, so most cells get a few "
                               "points. Smaller cells show more detail but leave more empty cells (filled by "
                               "interpolation); larger cells smooth edges and small features."), self.res)
        form.addRow(info_label("Cell elevation", "How the points in each cell become one elevation.\n\n"
                               "Mean: the usual choice for stockpiles. Max: the top of everything (vegetation, "
                               "machines). Min: the lowest point, closest to bare ground. Median: like the mean "
                               "but ignores a few stray points. TIN: a triangulated surface through every point, "
                               "slowest."), self.stat)
        form.addRow(info_label("Exclude classes", "LAS classification codes to leave out, separated by commas.\n\n"
                               "7 (low noise) and 18 (high noise) are left out by default. Other common codes: "
                               "1 unclassified, 2 ground, 3-5 vegetation, 6 building."), self.exclude)
        form.addRow(info_label("Only classes", "Use only these classification codes (comma-separated); empty "
                               "uses every class not excluded.\n\nFor example 1,2 keeps unclassified and ground: "
                               "stockpiles are often left unclassified, so don't restrict to ground (2) alone."),
                    self.include)
        form.addRow(with_info(self.fill, "Empty cells surrounded by data (gaps between points, shadows behind "
                              "piles) are filled by linear interpolation. The open area outside the survey is "
                              "never filled."))
        lay.addLayout(form)
        self.cleanup_w = CleanupWidget(None, True, z_range, z_unit, self)
        lay.addWidget(self.cleanup_w)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def showEvent(self, e):  # noqa: N802
        """Open at full height: Qt caps a new window at 2/3 of the screen, which squashes the wrapped texts."""
        super().showEvent(e)
        if not getattr(self, "_sized", False):
            self._sized = True
            scr = self.screen().availableGeometry() if self.screen() is not None else None
            h = self.sizeHint().height()
            if scr is not None:
                h = min(h, scr.height() - 60)
            self.resize(max(self.width(), 560), max(self.height(), h))

    @staticmethod
    def _ints(text):
        return [int(t) for t in text.replace(" ", "").split(",") if t]

    def kwargs(self) -> dict:
        kw = dict(resolution=self.res.value(), statistic=self.stat.currentData(),
                  exclude_classes=self._ints(self.exclude.text()),
                  include_classes=self._ints(self.include.text()) or None, fill_gaps=self.fill.isChecked())
        c = self.cleanup_w.cleanup()
        if c:
            kw["cleanup"] = c
        if self._crs:
            kw["crs"] = self._crs
        return kw

    def _show_crs(self):
        from .. import crs as C
        from .crs_dialog import short_name

        warn = ""
        from ..surface import local_projected

        cur = (None if self._crs == C.NONE else C.parse(self._crs)) if self._crs else self._file_crs
        lp = local_projected(cur, self._bounds) if cur is not None and self._bounds else None
        if self._crs:
            c = None if self._crs == C.NONE else C.parse(self._crs)
            self.crs_txt.setText(f"<b>{short_name(c)}</b> <i>(defined)</i>")
            self.crs_txt.setToolTip(f"The file says {short_name(self._file_crs)}")
        elif self._file_crs is not None:
            chk = C.check_area(self._file_crs, self._bounds)
            warn = f"⚠ {chk.message.split(' (')[0].rstrip('.:')}." if chk.ok is False else ""
            if chk.ok is False and chk.suggestion:
                warn = f"⚠ {chk.message}"
            self.crs_txt.setText(short_name(self._file_crs))
        else:
            self.crs_txt.setText("none in the file")
            warn = "⚠ Define it, or areas and volumes are in the file's unknown units."
        if lp is not None:
            warn = (f"ⓘ Latitude / longitude: the points will be reprojected to <b>{lp[0].name}</b> so distances, "
                    "areas and volumes are in metres (the resolution too). The file itself isn't changed; "
                    "exports can be reprojected back.")
        self.crs_warn.setText(warn)
        self.crs_warn.setVisible(bool(warn))

    def _define(self):
        from .. import crs as C
        from .crs_dialog import define_crs

        cur = (None if self._crs == C.NONE else C.parse(self._crs)) if self._crs else self._file_crs
        ok, new = define_crs(self, "point cloud", cur, self._file_crs, self._bounds, vertical=True,
                             what="the point cloud")
        if not ok:
            return
        if new is None:
            self._crs = C.NONE if self._file_crs is not None else None
        else:
            self._crs = None if C.same(new, self._file_crs) else C.to_text(new)
        self._show_crs()
