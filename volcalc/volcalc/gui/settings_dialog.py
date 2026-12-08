"""Volume Settings dialog (Base Surface / Display / Advanced)."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QColorDialog, QComboBox, QDialog, QDialogButtonBox, QLineEdit,
                               QDoubleSpinBox, QFormLayout, QHBoxLayout, QLabel, QPushButton, QRadioButton,
                               QSlider, QTabWidget, QVBoxLayout, QWidget)

from ..base import BASE_LABELS, BaseMethod
from ..display import DisplaySettings  # noqa: F401 (re-exported)
from ..volume import VolumeSettings


SHADERS = ("Monochrome", "Height", "Cut/Fill depth")


class ColorButton(QPushButton):
    def __init__(self, color: str):
        super().__init__()
        self.setFixedHeight(22)
        self.setMinimumWidth(150)
        self.set_color(color)
        self.clicked.connect(self._pick)

    def set_color(self, color: str):
        self._color = QColor(color).name()
        self.setStyleSheet(f"background-color: {self._color}; border: 1px solid #777; border-radius: 3px;")

    def color(self) -> str:
        return self._color

    def _pick(self):
        c = QColorDialog.getColor(QColor(self._color), self, "Choose colour")
        if c.isValid():
            self.set_color(c.name())


def _slider(value: int) -> QSlider:
    s = QSlider(Qt.Horizontal)
    s.setRange(0, 100)
    s.setValue(value)
    return s


class VolumeSettingsDialog(QDialog):
    def __init__(self, name: str, settings: VolumeSettings, display: DisplaySettings, z_unit_label: str, xy_unit_label: str,
                 default_custom_z: float, cell_size: float, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Volume Settings")
        self._settings = settings
        self._display = display
        lay = QVBoxLayout(self)
        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("<b>Name:</b>"))
        self.name_edit = QLineEdit(name)
        self.name_edit.setToolTip("Volume name (used in the list, map labels and exports)")
        name_row.addWidget(self.name_edit, 1)
        lay.addLayout(name_row)
        tabs = QTabWidget()
        lay.addWidget(tabs)

        # ---- Base Surface tab
        base_tab = QWidget()
        bl = QVBoxLayout(base_tab)
        self.base_group = QButtonGroup(self)
        self.base_buttons = {}
        for m in BaseMethod:
            if m == BaseMethod.CUSTOM:
                row = QHBoxLayout()
                rb = QRadioButton(f"{BASE_LABELS[m]} [{z_unit_label}]:")
                self.custom_z = QDoubleSpinBox()
                self.custom_z.setDecimals(2)
                self.custom_z.setRange(-1e7, 1e7)
                self.custom_z.setValue(settings.custom_z if settings.custom_z is not None else default_custom_z)
                row.addWidget(rb)
                row.addWidget(self.custom_z)
                bl.addLayout(row)
            else:
                rb = QRadioButton(BASE_LABELS[m])
                bl.addWidget(rb)
            self.base_group.addButton(rb)
            self.base_buttons[m] = rb
        self.base_buttons[settings.base].setChecked(True)
        self.base_group.buttonToggled.connect(lambda *_: self.custom_z.setEnabled(self._base() == BaseMethod.CUSTOM))
        self.custom_z.setEnabled(settings.base == BaseMethod.CUSTOM)
        bl.addStretch(1)
        tabs.addTab(base_tab, "Base Surface")

        # ---- Display tab
        disp_tab = QWidget()
        fl = QFormLayout(disp_tab)
        self.vertex_color = ColorButton(display.vertex_color)
        self.vertex_radius = _slider(display.vertex_radius)
        self.line_color = ColorButton(display.line_color)
        self.line_width = _slider(display.line_width)
        self.show_base = QCheckBox()
        self.show_base.setChecked(display.show_base)
        self.base_color = ColorButton(display.base_color)
        self.base_shader = QComboBox()
        self.base_shader.addItems(SHADERS[:2])
        self.base_shader.setCurrentText(display.base_shader)
        self.show_terrain = QCheckBox()
        self.show_terrain.setChecked(display.show_terrain)
        self.terrain_color = ColorButton(display.terrain_color)
        self.terrain_shader = QComboBox()
        self.terrain_shader.addItems(SHADERS)
        self.terrain_shader.setCurrentText(display.terrain_shader)
        fl.addRow("Vertex Color", self.vertex_color)
        fl.addRow("Vertex Radius", self.vertex_radius)
        fl.addRow("Line Color", self.line_color)
        fl.addRow("Line Width", self.line_width)
        fl.addRow("Base", self.show_base)
        fl.addRow("    Color", self.base_color)
        fl.addRow("    Shader", self.base_shader)
        fl.addRow("Terrain", self.show_terrain)
        fl.addRow("    Color", self.terrain_color)
        fl.addRow("    Shader", self.terrain_shader)
        tabs.addTab(disp_tab, "Display")

        # ---- Advanced tab
        adv = QWidget()
        al = QFormLayout(adv)
        self.perimeter = QComboBox()
        self.perimeter.addItem("Polygon vertices only (default)", "vertices")
        self.perimeter.addItem("Densified perimeter (follows the toe)", "densified")
        self.perimeter.setCurrentIndex(0 if settings.perimeter_sampling == "vertices" else 1)
        self.spacing = QDoubleSpinBox()
        self.spacing.setRange(0.01, 1e4)
        self.spacing.setDecimals(2)
        self.spacing.setValue(settings.densify_spacing or round(4 * cell_size, 2))
        self.radius = QDoubleSpinBox()
        self.radius.setRange(0, 1e3)
        self.radius.setDecimals(2)
        self.radius.setValue(settings.vertex_z_radius)
        self.zsrc = QComboBox()
        self.zsrc.addItem("Sample from terrain", "surface")
        self.zsrc.addItem("Use polygon Z values (if present)", "polygon")
        self.zsrc.setCurrentIndex(0 if settings.vertex_z_source == "surface" else 1)
        self.fill = QCheckBox("Interpolate data voids inside polygon")
        self.fill.setChecked(settings.fill_voids)
        self.sigma = QDoubleSpinBox()
        self.sigma.setRange(0, 100)
        self.sigma.setDecimals(3)
        self.sigma.setSpecialValueText("off")
        self.sigma.setValue(settings.sigma_z or 0)
        al.addRow("Base sampled from", self.perimeter)
        al.addRow(f"Perimeter spacing [{xy_unit_label}]", self.spacing)
        al.addRow(f"Vertex Z search radius [{xy_unit_label}]", self.radius)
        al.addRow("Vertex Z source", self.zsrc)
        al.addRow(self.fill)
        al.addRow(f"Vertical accuracy σz [{z_unit_label}]", self.sigma)
        self.zunit = QComboBox()
        for label, val in (("From CRS (default)", None), ("Meters", "m"), ("International feet", "ft"),
                           ("US survey feet", "usft")):
            self.zunit.addItem(label, val)
        self.zunit.setCurrentIndex(max(0, self.zunit.findData(settings.z_unit)))
        al.addRow("Vertical unit", self.zunit)
        note = QLabel("Densified perimeter + a small search radius gives a base that follows uneven ground "
                      "and is less sensitive to a single noisy vertex.")
        note.setWordWrap(True)
        note.setStyleSheet("color: #666;")
        al.addRow(note)
        tabs.addTab(adv, "Advanced")

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _base(self) -> BaseMethod:
        for m, b in self.base_buttons.items():
            if b.isChecked():
                return m
        return BaseMethod.TRIANGULATED

    def name(self) -> str:
        return self.name_edit.text().strip()

    def values(self) -> tuple[VolumeSettings, DisplaySettings]:
        s = replace(self._settings, base=self._base(),
                    custom_z=self.custom_z.value() if self._base() == BaseMethod.CUSTOM else self._settings.custom_z,
                    perimeter_sampling=self.perimeter.currentData(), densify_spacing=self.spacing.value(),
                    vertex_z_radius=self.radius.value(), vertex_z_source=self.zsrc.currentData(),
                    fill_voids=self.fill.isChecked(), sigma_z=self.sigma.value() or None,
                    z_unit=self.zunit.currentData())
        d = DisplaySettings(self.vertex_color.color(), self.vertex_radius.value(), self.line_color.color(),
                            self.line_width.value(), self.show_base.isChecked(), self.base_color.color(),
                            self.base_shader.currentText(), self.show_terrain.isChecked(),
                            self.terrain_color.color(), self.terrain_shader.currentText())
        return s, d
