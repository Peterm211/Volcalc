"""The Surface layer's ⚙: how the surface is drawn (hillshade, elevation, intensity, RGB, orthophoto), its
palette and relief shading. Changes apply at once, in 2D and 3D."""
from __future__ import annotations

from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel

from ..symbology import (MAP_MODES, PALETTES, USES_PALETTE, USES_SHADE, available_map_modes,
                         map_style_with_defaults)


class SymbologyDialog(QDialog):
    def __init__(self, map_view, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Surface Symbology")
        self.map = map_view
        f = QFormLayout(self)
        self.mode = QComboBox()
        for k, label in MAP_MODES:
            self.mode.addItem(label, k)
        self.mode.setToolTip("What the surface shows: hillshade (grey or colour), elevation, LiDAR intensity, the "
                             "point cloud's RGB colours, or the orthophoto")
        self.palette = QComboBox()
        for k, label in PALETTES:
            self.palette.addItem(label, k)
        self.palette.setToolTip("Colour palette for elevation or intensity")
        self.shade = QCheckBox("Shade with the relief")
        self.shade.setToolTip("Shade the colours with the hillshade so the relief shows")
        self.note = QLabel("")
        self.note.setStyleSheet("color: palette(mid)")
        self.note.setWordWrap(True)
        f.addRow("Show", self.mode)
        f.addRow("Palette", self.palette)
        f.addRow("", self.shade)
        f.addRow("", self.note)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.hide)
        f.addRow(bb)
        self.sync()
        self.mode.currentIndexChanged.connect(self._changed)
        self.palette.currentIndexChanged.connect(self._changed)
        self.shade.toggled.connect(self._changed)

    def sync(self):
        """Show the map's current symbology."""
        st = map_style_with_defaults(self.map.symbology())
        mode = self.map.effective_mode() if self.map.surface is not None else st["mode"]
        for w in (self.mode, self.palette, self.shade):
            w.blockSignals(True)
        avail = available_map_modes(self.map.surface) if self.map.surface is not None else {k for k, _ in MAP_MODES}
        m = self.mode.model()
        for i in range(self.mode.count()):
            k = self.mode.itemData(i)
            m.item(i).setEnabled(k in avail)
            m.item(i).setToolTip("" if k in avail else {
                "intensity": "No intensity for this surface", "rgb": "No RGB colours in this point cloud",
                "ortho": "No orthophoto for this site: Site ▸ Add Orthophoto…"}.get(k, ""))
        self.mode.setCurrentIndex(max(self.mode.findData(mode), 0))
        self.palette.setEnabled(mode in USES_PALETTE)
        if mode in USES_PALETTE:
            self.palette.setCurrentIndex(max(self.palette.findData(st["palettes"][mode]), 0))
        self.shade.setEnabled(mode in USES_SHADE)
        self.shade.setChecked(bool(st["shade"].get(mode)) if mode in USES_SHADE else False)
        self.note.setText("The orthophoto's placement and colours: Orthophoto layer ⚙." if mode == "ortho" else "")
        for w in (self.mode, self.palette, self.shade):
            w.blockSignals(False)

    def _changed(self, *_):
        st = map_style_with_defaults(self.map.symbology())
        mode = self.mode.currentData()
        if mode == st["mode"]:  # palette or shading of the current mode
            if mode in USES_PALETTE:
                st["palettes"][mode] = self.palette.currentData()
            if mode in USES_SHADE:
                st["shade"][mode] = self.shade.isChecked()
        st["mode"] = mode
        self.map.set_symbology(st)
        self.map.symbologyChanged.emit(self.map.symbology())
        self.sync()
