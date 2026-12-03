"""Unit detection and volume conversions."""
from __future__ import annotations

from dataclasses import dataclass

M3_PER_YD3 = 0.764554857984  # international yard (0.9144 m exactly)
M3_PER_FT3 = 0.028316846592  # international foot (0.3048 m exactly)
US_SURVEY_FT_M = 1200.0 / 3937.0
M3_PER_USFT3 = US_SURVEY_FT_M ** 3  # US survey foot cubed (~0.0283169 m³, 6 ppm larger than ft³)

# Volume units that can be shown next to the native unit: key -> (short label, long name, m³ per unit)
VOLUME_UNITS = {
    "yd3": ("yd³", "cubic yards", M3_PER_YD3),
    "m3": ("m³", "cubic metres", 1.0),
    "ft3": ("ft³", "cubic feet (international)", M3_PER_FT3),
    "usft3": ("US ft³", "cubic US survey feet", M3_PER_USFT3),
}
DEFAULT_VOLUME_UNITS = ("yd3", "m3")


def parse_volume_units(text: str) -> list:
    keys = [k.strip().lower() for k in (text or "").split(",") if k.strip()]
    bad = [k for k in keys if k not in VOLUME_UNITS]
    if bad:
        raise ValueError(f"Unknown volume unit(s) {bad}; choose from {list(VOLUME_UNITS)}")
    return keys

_SHORT = {
    "metre": "m",
    "meter": "m",
    "us survey foot": "US ft",
    "foot_us": "US ft",
    "foot": "ft",
    "international foot": "ft",
}


def _short(name: str) -> str:
    return _SHORT.get(name.strip().lower(), name)


@dataclass
class Units:
    xy_name: str = "unit"
    xy_to_m: float = 1.0
    z_name: str = "unit"
    z_to_m: float = 1.0
    z_assumed: bool = True  # True when the vertical unit was not explicit in the CRS

    @property
    def area_label(self) -> str:
        return f"{self.xy_name}²"

    @property
    def volume_label(self) -> str:
        if self.xy_name == self.z_name:
            return f"{self.xy_name}³"
        return f"{self.xy_name}²·{self.z_name}"

    def volume_to_m3(self, v_native: float) -> float:
        return v_native * self.xy_to_m**2 * self.z_to_m

    def conversions(self, v_native: float) -> dict:
        m3 = self.volume_to_m3(v_native)
        return {k: m3 / per for k, (_s, _n, per) in VOLUME_UNITS.items()}

    def area_to_m2(self, a_native: float) -> float:
        return a_native * self.xy_to_m**2


def units_from_crs(crs, z_unit: str | None = None) -> Units:
    """Derive horizontal/vertical units from a pyproj CRS.

    z_unit overrides the vertical unit: 'm', 'ft', or 'usft'.
    """
    u = Units()
    if crs is not None:
        try:
            horiz = crs
            vert = None
            if crs.is_compound:
                horiz, vert = crs.sub_crs_list[0], crs.sub_crs_list[1]
            ax = horiz.axis_info[0]
            if horiz.is_geographic:
                u.xy_name, u.xy_to_m = "deg", float("nan")
            else:
                u.xy_name, u.xy_to_m = _short(ax.unit_name), float(ax.unit_conversion_factor)
            if vert is not None and vert.axis_info:
                vax = vert.axis_info[0]
                u.z_name, u.z_to_m, u.z_assumed = _short(vax.unit_name), float(vax.unit_conversion_factor), False
            else:
                u.z_name, u.z_to_m, u.z_assumed = u.xy_name, u.xy_to_m, True
        except Exception:  # noqa: BLE001 - CRS without usable axis info
            pass
    if z_unit:
        key = z_unit.lower()
        table = {"m": ("m", 1.0), "ft": ("ft", 0.3048), "usft": ("US ft", US_SURVEY_FT_M)}
        if key not in table:
            raise ValueError(f"z_unit must be one of {list(table)}")
        u.z_name, u.z_to_m = table[key]
        u.z_assumed = False
    return u
