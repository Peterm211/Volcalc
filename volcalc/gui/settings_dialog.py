"""Volume Settings dialog (Base Surface / Display / Advanced)."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QColorDialog, QComboBox, QDialog, QDialogButtonBox, QLineEdit,
                               QDoubleSpinBox, QFormLayout, QHBoxLayout, QLabel, QPushButton, QRadioButton,
                               QSlider, QTabWidget, QVBoxLayout, QWidget)

from ..base import BASE_HELP, BASE_LABELS, BaseMethod
from ..materials import DENSITY_UNITS, MATERIAL_DENSITY, MATERIALS, from_t_per_m3, to_t_per_m3
from ..display import DisplaySettings  # noqa: F401 (re-exported)
from ..volume import VolumeSettings
from .prefs import settings as _prefs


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


class MaterialWidget(QWidget):
    """Material name (a preset or typed) and bulk density, in a chosen density unit."""

    def __init__(self, material: str = "", density=None, parent=None):
        super().__init__(parent)
        f = QFormLayout(self)
        f.setContentsMargins(0, 0, 0, 0)
        self.material = QComboBox()
        self.material.setEditable(True)
        self.material.setInsertPolicy(QComboBox.NoInsert)
        self.material.addItem("", None)
        for name, d in MATERIALS:
            self.material.addItem(name, d)
        self.material.lineEdit().setPlaceholderText("none — or pick a material, or type a name")
        self.material.setEditText(material or "")
        row = QHBoxLayout()
        self.density = QDoubleSpinBox()
        self.density.setDecimals(3)
        self.density.setRange(0, 100000)
        self.density.setSpecialValueText("none (no tonnage)")
        self.unit = QComboBox()
        for k, (label, _f) in DENSITY_UNITS.items():
            self.unit.addItem(label, k)
        unit = _prefs().value("density_unit", "t/m3")
        self.unit.setCurrentIndex(max(0, self.unit.findData(unit)))
        self._unit = self.unit.currentData()
        row.addWidget(self.density, 1)
        row.addWidget(self.unit)
        f.addRow("Material", self.material)
        f.addRow("Bulk density", row)
        self.set_density(density)
        note = QLabel("Tonnage = net volume × bulk density. The presets are typical loose densities; a measured "
                      "density (e.g. from weigh-scale tickets) is better.")
        note.setWordWrap(True)
        note.setStyleSheet("color:#666")
        f.addRow(note)
        self.material.activated.connect(self._preset)
        self.unit.currentIndexChanged.connect(self._unit_changed)

    def set_density(self, t_per_m3):
        self.density.setValue(from_t_per_m3(t_per_m3, self._unit) if t_per_m3 else 0.0)

    def _preset(self, *_):
        d = MATERIAL_DENSITY.get(self.material.currentText().strip())
        if d:
            self.set_density(d)

    def _unit_changed(self, *_):
        t = to_t_per_m3(self.density.value(), self._unit) if self.density.value() else None
        self._unit = self.unit.currentData()
        _prefs().setValue("density_unit", self._unit)
        self.set_density(t)

    def values(self):
        """(material name, density in t/m³ or None)."""
        d = self.density.value()
        return self.material.currentText().strip(), (to_t_per_m3(d, self._unit) if d else None)


class MaterialDialog(QDialog):
    """Material and density for several volumes at once."""

    def __init__(self, n: int, material: str = "", density=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Material & Density")
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(f"For the {n} selected volume{'s' if n != 1 else ''}:"))
        self.w = MaterialWidget(material, density, self)
        lay.addWidget(self.w)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(460, 200)

    def values(self):
        return self.w.values()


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
            hint = QLabel(BASE_HELP[m])
            hint.setWordWrap(True)
            hint.setStyleSheet("color:#666; margin-left:22px; margin-bottom:4px")
            bl.addWidget(hint)
            rb.setToolTip(BASE_HELP[m])
            self.base_group.addButton(rb)
            self.base_buttons[m] = rb
        self.base_buttons[settings.base].setChecked(True)
        self.base_group.buttonToggled.connect(lambda *_: self.custom_z.setEnabled(self._base() == BaseMethod.CUSTOM))
        self.custom_z.setEnabled(settings.base == BaseMethod.CUSTOM)
        bl.addStretch(1)
        tabs.addTab(base_tab, "Base Surface")

        # ---- Material tab
        mat_tab = QWidget()
        ml = QVBoxLayout(mat_tab)
        self.material = MaterialWidget(settings.material, settings.density)
        ml.addWidget(self.material)
        ml.addStretch(1)
        tabs.addTab(mat_tab, "Material")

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
        self.sigma.setSpecialValueText("from the accuracy assessment")
        self.sigma.setToolTip("Vertical accuracy (1σ) used for the volume uncertainty. Leave it at the lowest value to "
                              "use the site's RMSEV from Tools ▸ Accuracy Assessment.")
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
                    z_unit=self.zunit.currentData(), material=self.material.values()[0],
                    density=self.material.values()[1])
        d = DisplaySettings(self.vertex_color.color(), self.vertex_radius.value(), self.line_color.color(),
                            self.line_width.value(), self.show_base.isChecked(), self.base_color.color(),
                            self.base_shader.currentText(), self.show_terrain.isChecked(),
                            self.terrain_color.color(), self.terrain_shader.currentText())
        return s, d
