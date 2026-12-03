"""Point cloud import options."""
from __future__ import annotations

from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
                               QLabel, QLineEdit, QVBoxLayout)

from ..surface import GRID_STATISTICS, estimate_resolution


class PointCloudDialog(QDialog):
    def __init__(self, path: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Point Cloud Import")
        lay = QVBoxLayout(self)
        info = "?"
        auto = 0.5
        try:
            import laspy

            with laspy.open(path) as f:
                h = f.header
                n = int(h.point_count)
                b = (h.mins[0], h.mins[1], h.maxs[0], h.maxs[1])
                auto = estimate_resolution(n, b)
                crs = h.parse_crs()
                info = (f"{n:,} points<br>extent {b[2] - b[0]:,.1f} × {b[3] - b[1]:,.1f}<br>"
                        f"CRS: {crs.name if crs else 'none'}")
        except Exception as e:  # noqa: BLE001
            info = f"Could not read header: {e}"
        lay.addWidget(QLabel(info))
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
        form.addRow("Grid cell size", self.res)
        form.addRow("Cell elevation", self.stat)
        form.addRow("Exclude classes", self.exclude)
        form.addRow("Only classes", self.include)
        form.addRow(self.fill)
        lay.addLayout(form)
        hint = QLabel("Cell size ≈ 1.5× point spacing by default. Use 'Only classes' to restrict to e.g. 1,2 "
                      "for unclassified + ground (stockpile surfaces are often left unclassified).")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#666")
        lay.addWidget(hint)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    @staticmethod
    def _ints(text):
        return [int(t) for t in text.replace(" ", "").split(",") if t]

    def kwargs(self) -> dict:
        return dict(resolution=self.res.value(), statistic=self.stat.currentData(),
                    exclude_classes=self._ints(self.exclude.text()),
                    include_classes=self._ints(self.include.text()) or None, fill_gaps=self.fill.isChecked())
