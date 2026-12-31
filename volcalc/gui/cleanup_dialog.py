"""Surface cleanup options: point filters (point clouds), noise removal, and removal of objects on top of piles."""
from __future__ import annotations

from typing import Optional

from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
                               QGroupBox, QHBoxLayout, QLabel, QVBoxLayout, QWidget)

from ..cleanup import RETURNS, CleanupSettings
from .info import InfoIcon, info_label


def _opt_spin(lo, hi, decimals, special="any"):
    sp = QDoubleSpinBox()
    sp.setRange(lo, hi)
    sp.setDecimals(decimals)
    sp.setSpecialValueText(special)  # the minimum means "not set"
    sp.setValue(lo)
    return sp


class CleanupWidget(QWidget):
    """point_cloud: show the point filters (returns, intensity, elevation). z_range: (min, max) of the data, to
    suggest an elevation range; z_unit: its unit label."""

    def __init__(self, settings: Optional[CleanupSettings] = None, point_cloud: bool = True, z_range=None,
                 z_unit: str = "", parent=None):
        super().__init__(parent)
        st = settings or CleanupSettings()
        self.point_cloud = point_cloud
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)

        self.filters = QGroupBox("Point filters")
        ff = QFormLayout(self.filters)
        self.returns = QComboBox()
        for k, label in RETURNS:
            self.returns.addItem(label, k)
        self.returns.setCurrentIndex(max(0, self.returns.findData(st.returns)))
        self.returns.setToolTip("Last returns see through vegetation to the ground below it. Photogrammetry point "
                                "clouds have one return per point: keep All.")
        ff.addRow(info_label("Returns", "Which laser returns to use.\n\nAll: every point. Last: the last (and only) "
                             "return of each pulse, which goes through vegetation to the ground or pile below. "
                             "First: the top of everything.\n\nPhotogrammetry point clouds have one return per "
                             "point: keep All."), self.returns)
        self.i_min = _opt_spin(-1, 65535, 0)
        self.i_max = _opt_spin(-1, 65535, 0)
        self.i_min.setValue(st.intensity_min if st.intensity_min is not None else -1)
        self.i_max.setValue(st.intensity_max if st.intensity_max is not None else -1)
        row = QHBoxLayout()
        row.addWidget(self.i_min)
        row.addWidget(QLabel("to"))
        row.addWidget(self.i_max)
        ff.addRow(info_label("Intensity", "Keep only points whose return intensity is in this range ('any' = no "
                             "limit). Useful to drop very weak returns from dust, steam or the edges of "
                             "objects; check the Intensity symbology first to see the values."), row)
        zlo, zhi = (z_range or (-1e6, 1e6))
        lo = -1e7
        self.z_min = _opt_spin(lo, 1e7, 2)
        self.z_max = _opt_spin(lo, 1e7, 2)
        self.z_min.setValue(st.z_min if st.z_min is not None else lo)
        self.z_max.setValue(st.z_max if st.z_max is not None else lo)
        for sp in (self.z_min, self.z_max):
            sp.setSuffix(f" {z_unit}" if z_unit else "")
        row = QHBoxLayout()
        row.addWidget(self.z_min)
        row.addWidget(QLabel("to"))
        row.addWidget(self.z_max)
        ff.addRow(info_label("Elevation", "Keep only points between these elevations ('any' = no limit). Cuts "
                             "birds, aircraft and high noise above the site, and multipath points far below "
                             "the ground."), row)
        if z_range:
            hint = QLabel(f"The data spans {zlo:,.2f} to {zhi:,.2f}{(' ' + z_unit) if z_unit else ''}. "
                          "An elevation range cuts birds, aircraft returns and deep multipath.")
            hint.setWordWrap(True)
            hint.setStyleSheet("color:#666")
            ff.addRow(hint)
        self.filters.setVisible(point_cloud)
        lay.addWidget(self.filters)

        self.noise = QCheckBox("Remove isolated high and low points (birds, dust, multipath)")
        self.noise.setChecked(st.noise)
        self.noise.setToolTip("A point is noise when hardly any other point lies near it. On a DEM: single cells "
                              "that no neighbour agrees with (spikes and pits).")
        self.noise_tol = QDoubleSpinBox()
        self.noise_tol.setRange(0.1, 20)
        self.noise_tol.setDecimals(2)
        self.noise_tol.setSuffix(" m")
        self.noise_tol.setValue(st.noise_tol_m)
        self.noise_tol.setToolTip("How far up or down a point must be from the others to count as isolated")
        nrow = QHBoxLayout()
        nrow.addWidget(self.noise, 1)
        nrow.addWidget(QLabel("tolerance"))
        nrow.addWidget(self.noise_tol)
        nrow.addWidget(InfoIcon("Removes points with almost no other points near them in 3D: birds, dust and "
                                "multipath returns below the ground. Dense things (steam, machines, pile faces) "
                                "are not noise; use the option below for those.\n\nTolerance: how far up or "
                                "down a point must be from the others to count as isolated.\n\nOn a DEM: "
                                "single-cell spikes and pits that no neighbouring cell agrees with."))
        lay.addLayout(nrow)

        self.ground = QGroupBox("Remove objects on top of the piles (loaders, trucks, people, steam)")
        self.ground.setCheckable(True)
        self.ground.setChecked(st.ground)
        gf = QFormLayout(self.ground)
        self.max_obj = QDoubleSpinBox()
        self.max_obj.setRange(1, 100)
        self.max_obj.setDecimals(1)
        self.max_obj.setSuffix(" m")
        self.max_obj.setValue(st.max_object_m)
        self.max_obj.setToolTip("The widest object to remove. Anything wider is kept as a pile.")
        self.min_obj = QDoubleSpinBox()
        self.min_obj.setRange(0.1, 10)
        self.min_obj.setDecimals(2)
        self.min_obj.setSuffix(" m")
        self.min_obj.setValue(st.min_object_m)
        self.min_obj.setToolTip("Objects lower than this are left alone (boulders, kerbs)")
        self.slope = QDoubleSpinBox()
        self.slope.setRange(20, 85)
        self.slope.setDecimals(0)
        self.slope.setSuffix("°")
        self.slope.setValue(st.max_slope_deg)
        self.slope.setToolTip("Pile sides are never steeper than this (angle of repose is about 30-45°). Steeper, "
                              "compact things standing on the surface are objects.")
        self.tol = QDoubleSpinBox()
        self.tol.setRange(0.05, 5)
        self.tol.setDecimals(2)
        self.tol.setSuffix(" m")
        self.tol.setValue(st.ground_tol_m)
        self.tol.setToolTip("Points this far above the surface still belong to it (surface roughness)")
        gf.addRow(info_label("Max object width", "The widest thing to remove, in metres. Anything wider is kept "
                             "as ground (a pile). The default of 12 m covers loaders and trucks; raise it for "
                             "larger machines or steam plumes, lower it if small piles are being removed."),
                  self.max_obj)
        gf.addRow(info_label("Min object height", "Objects lower than this above the surface are left alone "
                             "(boulders, kerbs, small debris)."), self.min_obj)
        gf.addRow(info_label("Steepest pile side", "Pile sides and peaks are never steeper than this: loose "
                             "material rests at about 30-45° (its angle of repose). Steeper, compact things "
                             "standing on the surface, such as machine sides and the edges of steam, are "
                             "objects.\n\nLower it only if objects are missed; piles with near-vertical faces "
                             "may then be cut."), self.slope)
        gf.addRow(info_label("Surface tolerance", "Points up to this far above the cleaned surface still belong to "
                             "it (surface roughness). Points higher than that, such as steam over a pile or "
                             "vegetation, are dropped."), self.tol)
        how = QLabel("Piles, their peaks and faces dug by a loader are kept; the surface under removed objects "
                     "is interpolated. Check the Removed layer on the map afterwards.")
        how.setWordWrap(True)
        how.setStyleSheet("color:#666")
        gf.addRow(how)
        lay.addWidget(self.ground)

    def settings(self) -> CleanupSettings:
        def opt(sp, unset):
            return None if sp.value() <= unset else float(sp.value())

        pc = self.point_cloud
        return CleanupSettings(
            returns=self.returns.currentData() if pc else "all",
            intensity_min=opt(self.i_min, -1) if pc else None, intensity_max=opt(self.i_max, -1) if pc else None,
            z_min=opt(self.z_min, -1e7) if pc else None, z_max=opt(self.z_max, -1e7) if pc else None,
            noise=self.noise.isChecked(), noise_tol_m=self.noise_tol.value(), ground=self.ground.isChecked(),
            max_object_m=self.max_obj.value(), min_object_m=self.min_obj.value(), max_slope_deg=self.slope.value(),
            ground_tol_m=self.tol.value())

    def cleanup(self) -> Optional[dict]:
        st = self.settings()
        return st.to_dict() if st.active else None


class CleanupDialog(QDialog):
    """Site ▸ Surface Cleanup…: change the cleanup of the active site's surface (it is reloaded)."""

    def __init__(self, settings: Optional[CleanupSettings], point_cloud: bool, z_range=None, z_unit: str = "",
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle("Surface Cleanup")
        lay = QVBoxLayout(self)
        intro = QLabel("The surface is rebuilt from its file with these settings and the site's volumes are "
                       "recomputed." if point_cloud else
                       "The DEM is reloaded with these settings and the site's volumes are recomputed. Point "
                       "filters need a point cloud.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        self.w = CleanupWidget(settings, point_cloud, z_range, z_unit, self)
        lay.addWidget(self.w)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Rebuild Surface")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.setMinimumWidth(520)

    def cleanup(self) -> Optional[dict]:
        return self.w.cleanup()
