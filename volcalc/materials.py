"""Material densities for tonnage (bulk density of stockpiled material).

Densities are stored in tonnes per cubic metre (t/m³ = g/cm³). The presets are typical loose bulk densities
from common references; a stockpile's real density depends on moisture, grading and compaction, so use a
measured value (e.g. from weigh-scale tickets) when there is one.
"""
from __future__ import annotations

from typing import Optional

T_PER_US_TON = 0.90718474  # US short ton (2000 lb)
M3_PER_YD3 = 0.764554857984

# key: (label, t/m³ per 1 of this unit)
DENSITY_UNITS = {
    "t/m3": ("t/m³", 1.0),
    "ton/yd3": ("US ton/yd³", T_PER_US_TON / M3_PER_YD3),
    "lb/ft3": ("lb/ft³", 0.45359237e-3 / 0.3048 ** 3),
    "kg/m3": ("kg/m³", 1e-3),
}

# key: (label, tonnes per 1 of this unit)
MASS_UNITS = {
    "t": ("t", 1.0),  # metric tonne
    "ton": ("US tons", T_PER_US_TON),  # short ton
}

# typical loose bulk densities, t/m³ (name, density)
MATERIALS = [
    ("Sand (dry)", 1.60),
    ("Sand (wet)", 1.90),
    ("Gravel", 1.70),
    ("Crushed stone", 1.60),
    ("Rip-rap", 1.65),
    ("Topsoil", 1.30),
    ("Fill / earth", 1.50),
    ("Clay", 1.75),
    ("Road salt", 1.20),
    ("Asphalt millings", 1.40),
    ("Coal", 0.85),
    ("Compost", 0.60),
    ("Mulch", 0.40),
    ("Wood chips", 0.35),
    ("Snow (piled)", 0.50),
]
MATERIAL_DENSITY = dict(MATERIALS)


def to_t_per_m3(value: float, unit: str) -> float:
    return float(value) * DENSITY_UNITS[unit][1]


def from_t_per_m3(value: float, unit: str) -> float:
    return float(value) / DENSITY_UNITS[unit][1]


def mass(tonnes: Optional[float], unit: str = "t") -> Optional[float]:
    """Metric tonnes -> the given mass unit."""
    return None if tonnes is None else tonnes / MASS_UNITS[unit][1]


def mass_label(unit: str = "t") -> str:
    return MASS_UNITS[unit][0]
