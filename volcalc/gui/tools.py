"""Measure panel and contour dialog."""
from __future__ import annotations

import numpy as np
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QDoubleSpinBox, QFormLayout, QHBoxLayout, QHeaderView, QLabel, QPushButton,
                               QSpinBox, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget)

from ..contours import SMOOTHING, ContourSettings
from ..measure import (area_report, line_report, measure_area, measure_line, points_report, spot,
                       z_to_xy_factor)
from .info import info_label

MEASURE_KINDS = [("measure_line", "Distance", "Click points along a path; double-click, right-click or Enter to finish"),
                 ("measure_area", "Area", "Click the corners of an area; double-click, right-click or Enter to finish"),
                 ("measure_point", "Point", "Click points for their elevation and the height difference between "
                                            "them; Enter when done")]


class MeasurePanel(QWidget):
    """Docked panel: choose what to measure; the numbers update while drawing."""
    kindChosen = Signal(str)  # "" = off
    clearRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        row = QHBoxLayout()
        self.group = QButtonGroup(self)
        self.group.setExclusive(False)
        self.buttons = {}
        for k, label, tip in MEASURE_KINDS:
            b = QToolButton()
            b.setText(label)
            b.setCheckable(True)
            b.setToolTip(tip)
            b.setToolButtonStyle(Qt.ToolButtonTextOnly)
            b.setMinimumWidth(70)
            self.group.addButton(b)
            self.buttons[k] = b
            row.addWidget(b)
            b.clicked.connect(lambda on, k=k: self._clicked(k, on))
        row.addStretch(1)
        lay.addLayout(row)
        self.hint = QLabel("Choose what to measure, then click on the map. Esc stops.")
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color: #888;")
        lay.addWidget(self.hint)
        self.table = QTableWidget(0, 2)
        self.table.horizontalHeader().setVisible(False)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        lay.addWidget(self.table, 1)
        brow = QHBoxLayout()
        self.btn_copy = QPushButton("Copy")
        self.btn_copy.setToolTip("Copy the results as tab-separated text")
        self.btn_clear = QPushButton("Clear")
        self.btn_copy.clicked.connect(self.copy)
        self.btn_clear.clicked.connect(self._clear)
        brow.addWidget(self.btn_copy)
        brow.addWidget(self.btn_clear)
        brow.addStretch(1)
        lay.addLayout(brow)
        self.surface = None
        self.units = None
        self._pending = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._compute_pending)
        self.rows = []

    def _clicked(self, kind, on):
        for k, b in self.buttons.items():
            if k != kind:
                b.setChecked(False)
        self.hint.setText(dict((k, t) for k, _l, t in MEASURE_KINDS)[kind] if on else
                          "Choose what to measure, then click on the map. Esc stops.")
        self.kindChosen.emit(kind if on else "")

    def set_kind(self, kind: str):
        """Reflect the map's state (e.g. the tool was left with Esc)."""
        for k, b in self.buttons.items():
            b.setChecked(k == kind)
        self.hint.setText(dict((k, t) for k, _l, t in MEASURE_KINDS)[kind] if kind else
                          "Choose what to measure, then click on the map. Esc stops.")

    def current_kind(self) -> str:
        return next((k for k, b in self.buttons.items() if b.isChecked()), "")

    def _clear(self):
        self.show_rows([])
        self.clearRequested.emit()

    def set_context(self, surface, units):
        self.surface, self.units = surface, units

    def update_measure(self, kind, pts, finished):
        """Called on every click / mouse move while measuring; heavy work is throttled."""
        self._pending = (kind, np.asarray(pts, float).reshape(-1, 2), finished)
        if finished or kind == "measure_point":
            self._timer.stop()
            self._compute_pending()
        elif not self._timer.isActive():
            self._timer.start(60)

    def _compute_pending(self):
        if self._pending is None or self.surface is None:
            return
        kind, pts, _fin = self._pending
        self._pending = None
        u = self.units
        xyn, zn = (u.xy_name, u.z_name) if u is not None else ("", "")
        f = z_to_xy_factor(u)
        try:
            if kind == "measure_line" and len(pts) >= 2:
                rows = line_report(measure_line(self.surface, pts, f), xyn, zn)
            elif kind == "measure_area" and len(pts) >= 3:
                rows = area_report(measure_area(self.surface, pts, f), xyn, zn)
            elif kind == "measure_point" and len(pts) >= 1:
                rows = points_report(spot(self.surface, pts), xyn, zn, f)
            else:
                rows = []
        except ValueError as e:
            rows = [("", str(e))]
        self.show_rows(rows)

    def show_rows(self, rows):
        self.rows = list(rows)
        self.table.setRowCount(len(rows))
        for i, (a, b) in enumerate(rows):
            for j, t in enumerate((a, b)):
                it = QTableWidgetItem(t)
                if j == 0 and not a.startswith("  "):
                    fnt = it.font()
                    fnt.setBold(True)
                    it.setFont(fnt)
                self.table.setItem(i, j, it)

    def copy(self):
        QApplication.clipboard().setText("\n".join(f"{a.strip()}\t{b}" for a, b in self.rows))


class ContourDialog(QDialog):
    """Contour settings, show on the map, export."""
    applied = Signal(object, bool)  # ContourSettings, show on map
    exportRequested = Signal(object)  # ContourSettings

    def __init__(self, settings: ContourSettings, show: bool, z_unit: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Contours")
        form = QFormLayout()
        self.sp_interval = QDoubleSpinBox()
        self.sp_interval.setDecimals(3)
        self.sp_interval.setRange(0.0, 10000.0)
        self.sp_interval.setSingleStep(0.5)
        self.sp_interval.setSpecialValueText("Automatic")
        self.sp_interval.setSuffix(f" {z_unit}" if z_unit else "")
        self.sp_interval.setValue(settings.interval or 0.0)
        self.sp_interval.setToolTip("Vertical spacing between contours. Automatic picks a round value giving about 25 "
                                    "contours over the site's relief.")
        form.addRow(info_label("Interval", self.sp_interval.toolTip()), self.sp_interval)
        self.sp_index = QSpinBox()
        self.sp_index.setRange(0, 50)
        self.sp_index.setSpecialValueText("None")
        self.sp_index.setValue(settings.index_every)
        self.sp_index.setToolTip("Every Nth contour is an index contour: drawn thicker and labelled")
        form.addRow(info_label("Index contour every", self.sp_index.toolTip() + ". For example 5 with a 1 m interval "
                               "makes every 5 m contour an index contour."), self.sp_index)
        self.sp_base = QDoubleSpinBox()
        self.sp_base.setDecimals(3)
        self.sp_base.setRange(-1e6, 1e6)
        self.sp_base.setValue(settings.base)
        self.sp_base.setToolTip("Contours are at base + k × interval (normally 0)")
        form.addRow(info_label("Base elevation", "Contours are drawn at base + k × interval. Normally 0; set it to "
                               "line contours up with a design or a benchmark elevation (e.g. 0.5 for 100.5, "
                               "101.5…)."), self.sp_base)
        self.cmb_smooth = QComboBox()
        for k in SMOOTHING:
            self.cmb_smooth.addItem(k.capitalize(), k)
        self.cmb_smooth.setCurrentIndex(max(self.cmb_smooth.findData(settings.smoothing), 0))
        self.cmb_smooth.setToolTip("Smooths the surface before contouring, so LiDAR noise doesn't make jagged lines. "
                                   "Volumes are not affected.")
        form.addRow(info_label("Smoothing", self.cmb_smooth.toolTip()), self.cmb_smooth)
        self.chk_labels = QCheckBox("Label index contours")
        self.chk_labels.setChecked(settings.labels)
        form.addRow("", self.chk_labels)
        self.chk_show = QCheckBox("Show on the map")
        self.chk_show.setChecked(show)
        form.addRow("", self.chk_show)
        self.info = QLabel("")
        self.info.setStyleSheet("color: #888;")
        self.info.setWordWrap(True)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self.info)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        self.btn_apply = bb.addButton("Apply", QDialogButtonBox.ApplyRole)
        self.btn_export = bb.addButton("Export…", QDialogButtonBox.ActionRole)
        self.btn_export.setToolTip("Save the contours as DXF (CAD), GeoPackage, Shapefile or GeoJSON")
        bb.rejected.connect(self.reject)
        self.btn_apply.clicked.connect(lambda: self.applied.emit(self.settings(), self.chk_show.isChecked()))
        self.btn_export.clicked.connect(lambda: self.exportRequested.emit(self.settings()))
        lay.addWidget(bb)
        self._base = settings

    def settings(self) -> ContourSettings:
        st = ContourSettings.from_dict(self._base.to_dict())
        st.interval = float(self.sp_interval.value())
        st.index_every = int(self.sp_index.value())
        st.base = float(self.sp_base.value())
        st.smoothing = self.cmb_smooth.currentData()
        st.labels = self.chk_labels.isChecked()
        return st

    def set_info(self, text: str):
        self.info.setText(text)
