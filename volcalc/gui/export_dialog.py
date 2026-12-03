"""Export Perimeters & Contours dialog."""
from __future__ import annotations

from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
                               QHBoxLayout, QLabel, QVBoxLayout)

from ..exports import FORMATS

SCOPES = (("all", "All computed volumes"), ("visible", "Visible volumes only"), ("selected", "Selected volume only"))

HINTS = {
    "dxf": "3D perimeters draped on the terrain, labels with volumes, and contours at their elevation "
           "(index contours every 5th on their own layer). Drawing units are set from the data.",
    "kml": "Perimeters for Google Earth, with volumes in each balloon. Contours are not included in KML.",
    "shp": "Volumes as polygons with attributes; contours go to <name>_contours.shp.",
    "gpkg": "One file with a 'volumes' layer (polygons + attributes) and a 'contours' layer.",
    "geojson": "Volumes as polygons with attributes; contours go to <name>_contours.geojson.",
}


class ExportDialog(QDialog):
    def __init__(self, default_interval: float, z_unit: str, fmt: str = "dxf", contours: bool = True,
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle("Export Perimeters & Contours")
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.fmt = QComboBox()
        for key, (label, _ext) in FORMATS.items():
            self.fmt.addItem(label, key)
        self.fmt.setCurrentIndex(max(0, self.fmt.findData(fmt)))
        self.scope = QComboBox()
        for key, label in SCOPES:
            self.scope.addItem(label, key)
        self.contours = QCheckBox("Include contours of the piles")
        self.contours.setChecked(contours)
        self.interval = QDoubleSpinBox()
        self.interval.setDecimals(3)
        self.interval.setRange(0.001, 1000)
        self.interval.setValue(default_interval)
        row = QHBoxLayout()
        row.addWidget(self.interval)
        row.addWidget(QLabel(z_unit))
        form.addRow("Format", self.fmt)
        form.addRow("Volumes", self.scope)
        form.addRow(self.contours)
        form.addRow("Contour interval", row)
        lay.addLayout(form)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color:#666")
        lay.addWidget(self.hint)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Export…")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.fmt.currentIndexChanged.connect(self._update)
        self.contours.toggled.connect(self._update)
        self._update()

    def _update(self):
        key = self.fmt.currentData()
        self.hint.setText(HINTS[key])
        kml = key == "kml"
        self.contours.setEnabled(not kml)
        self.interval.setEnabled(not kml and self.contours.isChecked())

    def values(self) -> dict:
        key = self.fmt.currentData()
        return {"format": key, "scope": self.scope.currentData(),
                "contour_interval": self.interval.value() if self.contours.isChecked() and key != "kml" else None,
                "contours": self.contours.isChecked()}
