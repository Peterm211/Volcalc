"""Horizontal + vertical coordinate systems for surveyed points (GCPs and checkpoints).

Survey points often come in a different system from the surface: another horizontal CRS (or latitude /
longitude), and elevations on another vertical datum (e.g. GNSS ellipsoidal heights while the surface is
NAVD88), or in other units. `plan()` works out how to bring them onto the surface, `apply()` does it.

Vertical datum changes need a geoid model grid (e.g. GEOID18 for NAD83(2011) <-> NAVD88). When that grid is
not installed, PROJ falls back to a "ballpark" transformation that ignores the geoid; between an ellipsoid
and a geoid-based datum that is wrong by the geoid height (tens of metres). `plan()` never picks a ballpark
transformation on its own: it reports the missing grid instead, which `download_grids()` (internet) or
`add_grid_file()` (a grid you have) can supply.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

SAME = "same"  # points' elevations are already on the surface's vertical datum (only units may differ)
ELLIPSOID = "ellipsoid"  # GNSS ellipsoidal heights on the horizontal CRS's datum
UNKNOWN = ""  # surface vertical datum not set

# Vertical datums offered in the lists (any EPSG code or WKT of a vertical CRS can be typed as well)
VERTICAL_PRESETS = [
    ("EPSG:5703", "NAVD88 height (m)"),
    ("EPSG:6360", "NAVD88 height (US ft)"),
    ("EPSG:8228", "NAVD88 height (ft)"),
    ("EPSG:5702", "NGVD29 height (US ft)"),
    ("EPSG:6647", "CGVD2013 height (m)"),
    ("EPSG:3855", "EGM2008 height (m)"),
    ("EPSG:5773", "EGM96 height (m)"),
]
POINT_VERTICAL_CHOICES = [(SAME, "Same as the surface (no datum change)"),
                          (ELLIPSOID, "Ellipsoidal heights (GNSS, on the horizontal datum's ellipsoid)")] \
    + VERTICAL_PRESETS
SURFACE_VERTICAL_CHOICES = [(UNKNOWN, "Not set"),
                            (ELLIPSOID, "Ellipsoidal heights (on the horizontal datum's ellipsoid)")] \
    + VERTICAL_PRESETS

# file elevation units for ellipsoidal heights / "same" datum
Z_UNIT_TO_M = {"m": 1.0, "usft": 1200 / 3937, "ft": 0.3048}


# ---------------------------------------------------------------------------- CRS helpers
def to_crs(spec):
    """pyproj CRS from a CRS object, EPSG code ("EPSG:6589", "6589") or WKT/PROJ string; None for empty."""
    if spec is None or spec == "":
        return None
    from pyproj import CRS

    if isinstance(spec, CRS):
        return spec
    s = str(spec).strip()
    if s.isdigit():
        s = "EPSG:" + s
    return CRS.from_user_input(s)


def horizontal_part(crs):
    """The 2D (horizontal) CRS of a CRS that may be compound or 3D."""
    crs = to_crs(crs)
    if crs is None:
        return None
    if crs.is_compound:
        return crs.sub_crs_list[0]
    if len(crs.axis_info) == 3:
        try:
            return crs.to_2d()
        except Exception:  # noqa: BLE001
            return crs
    return crs


def vertical_part(crs):
    """The vertical datum of a CRS: a vertical CRS, ELLIPSOID for a 3D geographic/projected CRS, or None."""
    crs = to_crs(crs)
    if crs is None:
        return None
    if crs.is_compound:
        return crs.sub_crs_list[1]
    if crs.is_vertical:
        return crs
    if len(crs.axis_info) == 3:
        return ELLIPSOID
    return None


def vertical_spec(spec):
    """Normalise a vertical datum choice: SAME, ELLIPSOID, UNKNOWN or a vertical pyproj CRS."""
    if spec in (SAME, ELLIPSOID, UNKNOWN, None):
        return spec or UNKNOWN
    c = to_crs(spec)
    if c.is_compound:
        c = c.sub_crs_list[1]
    if not c.is_vertical:
        raise ValueError(f"{c.name} is not a vertical datum (pick a vertical CRS, e.g. EPSG:5703 NAVD88 height).")
    return c


def vertical_name(v) -> str:
    if v == ELLIPSOID:
        return "ellipsoidal heights"
    if v in (SAME,):
        return "same as the surface"
    if v in (UNKNOWN, None):
        return "not set"
    return v.name


def vertical_to_m(v) -> Optional[float]:
    """Metres per unit of a vertical datum's heights (ellipsoidal heights from to_3d() are in metres)."""
    if v == ELLIPSOID:
        return 1.0
    if v in (SAME, UNKNOWN, None):
        return None
    return float(v.axis_info[0].unit_conversion_factor)


def make_3d(horizontal, vertical):
    """3D CRS from a horizontal CRS and a vertical choice (vertical CRS or ELLIPSOID)."""
    from pyproj.crs import CompoundCRS

    h = horizontal_part(horizontal)
    if vertical == ELLIPSOID:
        return h.to_3d()
    return CompoundCRS(f"{h.name} + {vertical.name}", [h, vertical])


def same_crs(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    try:
        return a.equals(b, ignore_axis_order=True)
    except TypeError:
        return a == b


# ---------------------------------------------------------------------------- operations
@dataclass
class Operation:
    description: str
    available: bool
    ballpark: bool  # vertical part ignores the geoid (only valid when both sides share a vertical datum)
    accuracy: Optional[float]  # metres, if PROJ knows it
    grids: list = field(default_factory=list)  # grid files used (short names)
    missing: list = field(default_factory=list)  # grids not installed
    transformer: object = None  # pyproj Transformer when available

    def label(self) -> str:
        s = self.description
        if self.accuracy is not None and self.accuracy >= 0:
            s += f" — ±{self.accuracy:g} m"
        if self.missing:
            s += f" — needs {', '.join(self.missing)} (not installed)"
        elif self.ballpark:
            s += " — no geoid correction"
        return s


def _clean(desc: str) -> str:
    return desc.replace(" (with axis order normalized for visualization)", "").replace(" + unnamed", "").strip()


def _is_ballpark(desc: str) -> bool:
    d = desc.lower()
    return "ballpark vertical" in d or ("ballpark" in d and "height" in d)


@dataclass
class Plan:
    """How points get from the file's systems to the surface's."""
    src_h: object = None  # file horizontal CRS (None = the surface's)
    src_v: object = SAME  # SAME / ELLIPSOID / vertical CRS
    dst_h: object = None  # surface horizontal CRS
    dst_v: object = UNKNOWN  # surface vertical datum (UNKNOWN / ELLIPSOID / vertical CRS)
    file_z_to_m: Optional[float] = None  # metres per file elevation unit where the datum doesn't say (None = surface's)
    surface_z_to_m: float = 1.0
    z_offset: float = 0.0  # added after conversion, in the surface's vertical units
    mode: str = "none"  # none | horizontal | units | full
    operations: list = field(default_factory=list)  # Operation, for mode "full"
    chosen: int = -1  # index into operations
    ok: bool = True
    message: str = ""  # one line: what will happen
    warnings: list = field(default_factory=list)
    error: str = ""
    src3d: object = None
    dst3d: object = None

    @property
    def operation(self) -> Optional[Operation]:
        return self.operations[self.chosen] if 0 <= self.chosen < len(self.operations) else None

    @property
    def missing_grids(self) -> list:
        """Grids needed by the best operation that isn't installed (empty when nothing is missing)."""
        for op in self.operations:
            if op.missing:
                return op.missing
        return []

    def describe(self) -> str:
        """One line for reports: how the survey points were brought onto the surface ("" if untouched)."""
        parts = []
        if self.src_h is not None and not same_crs(horizontal_part(self.src_h), self.dst_h):
            parts.append(f"reprojected from {self.src_h.name}")
        if self.mode == "full" and self.operation is not None:
            parts.append(f"elevations converted from {vertical_name(self.src_v)} to {vertical_name(self.dst_v)} "
                         f"({self.operation.description})")
        elif self.mode == "units":
            parts.append(f"elevations on {vertical_name(self.src_v)}, converted to the surface's units only "
                         "(surface vertical datum not set)")
        elif self.file_z_to_m and abs(self.file_z_to_m - self.surface_z_to_m) > 1e-12:
            parts.append("elevations converted to the surface's units")
        if self.z_offset:
            parts.append(f"{self.z_offset:+g} added to elevations")
        return ("Survey points: " + "; ".join(parts)) if parts else ""

def plan(src_h, src_v, surface_crs, surface_v=UNKNOWN, file_z_to_m: Optional[float] = None,
         surface_z_to_m: float = 1.0, operation: Optional[str] = None, z_offset: float = 0.0) -> Plan:
    """Work out the conversion.

    src_h: points' horizontal CRS (None/"" = the surface's). src_v: SAME, ELLIPSOID or a vertical CRS.
    surface_v: the surface's vertical datum when the surface CRS doesn't carry one (UNKNOWN = not set).
    file_z_to_m: metres per file elevation unit, used when the vertical datum doesn't define the unit
    (SAME, ELLIPSOID); None = the surface's unit. operation: description of a specific transformation to use
    (from a previous plan), else the most accurate installed one."""
    p = Plan(src_h=to_crs(src_h) if src_h else None, src_v=vertical_spec(src_v), z_offset=float(z_offset or 0),
             file_z_to_m=file_z_to_m, surface_z_to_m=surface_z_to_m or 1.0)
    surf = to_crs(surface_crs)
    p.dst_h = horizontal_part(surf)
    sv = vertical_spec(surface_v) if surface_v not in (None, UNKNOWN) else UNKNOWN
    p.dst_v = vertical_part(surf) or sv
    if p.src_h is not None and p.dst_h is None:
        p.ok, p.error = False, "The surface has no coordinate system, so the points can't be reprojected."
        return p
    src_h2 = horizontal_part(p.src_h) if p.src_h is not None else p.dst_h

    if p.src_v == SAME:
        p.mode = "horizontal" if p.src_h is not None and not same_crs(src_h2, p.dst_h) else "none"
        p.message = "Elevations are used as they are" + (" (converted to the surface's units)" if
                                                         file_z_to_m else "") + "."
        return p
    if p.dst_v == UNKNOWN:
        p.mode = "units"
        p.message = ("The surface's vertical datum is not set, so elevations are only converted to the surface's "
                     "units.")
        if p.src_v == ELLIPSOID:
            p.warnings.append("Ellipsoidal heights can't be compared with a surface whose vertical datum is not set: "
                              "set the surface's vertical datum, or the elevations will be off by the geoid height.")
        else:
            p.warnings.append(f"Assuming the surface is also on {p.src_v.name.split(' height')[0]}.")
        return p
    if src_h2 is None:
        p.ok, p.error = False, "Set the points' horizontal coordinate system (the surface has none)."
        return p

    # full 3D transformation
    p.mode = "full"
    try:
        p.src3d = make_3d(src_h2, p.src_v)
        p.dst3d = make_3d(p.dst_h, p.dst_v)
    except Exception as e:  # noqa: BLE001
        p.ok, p.error = False, f"These coordinate systems can't be combined: {e}"
        return p
    import warnings

    from pyproj.transformer import TransformerGroup

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # "best transformation is not available" - reported below instead
        g = TransformerGroup(p.src3d, p.dst3d, always_xy=True)
    ops = []
    for t in g.transformers:
        grids = [gr.short_name for o in (t.operations or []) for gr in (o.grids or [])]
        ops.append(Operation(_clean(t.description), True, _is_ballpark(t.description), _acc(t.accuracy), grids, [],
                             t))
    for o in g.unavailable_operations:
        miss = [gr.short_name for gr in o.grids if not gr.available]
        ops.append(Operation(_clean(o.name), False, _is_ballpark(o.name), _acc(getattr(o, "accuracy", None)),
                             [gr.short_name for gr in o.grids], miss))
    # most useful first: installed exact ones, then those needing a grid, then ballpark
    ops.sort(key=lambda o: (o.ballpark, not o.available,
                            o.accuracy if o.accuracy is not None and o.accuracy >= 0 else 1e9))
    p.operations = ops
    if not ops:
        p.ok, p.error = False, "PROJ knows no transformation between these systems."
        return p
    if operation:
        p.chosen = next((i for i, o in enumerate(ops) if o.description == operation and o.available), -1)
    if p.chosen < 0:
        p.chosen = next((i for i, o in enumerate(ops) if o.available and not o.ballpark), -1)
    op = p.operation
    if op is None:
        p.ok = False
        miss = p.missing_grids
        p.error = ("The geoid model needed for this vertical datum change is not installed" +
                   (f" ({', '.join(miss)})" if miss else "") +
                   ". Download it, add the grid file, or choose a transformation without geoid correction "
                   "only if both sides are on the same vertical datum.")
        return p
    if op.ballpark:
        p.warnings.append("This transformation does not correct for the geoid: elevations can be off by tens of "
                          "metres unless the points and the surface are on the same vertical datum.")
    p.message = f"Converted with {op.description}."
    return p


def _acc(a):
    try:
        a = float(a)
    except (TypeError, ValueError):
        return None
    return a if a >= 0 else None


def apply(p: Plan, x, y, z):
    """Convert arrays (z may contain NaN for points without elevation) -> (x, y, z) in the surface's CRS and
    vertical units."""
    x = np.asarray(x, float)
    y = np.asarray(y, float)
    z = np.asarray(z, float)
    if not p.ok:
        raise ValueError(p.error)
    has_z = np.isfinite(z)
    if p.mode == "full":
        z_src = np.where(has_z, z, 0.0)
        if p.src_v == ELLIPSOID and p.file_z_to_m:
            z_src = z_src * p.file_z_to_m  # ellipsoidal heights of a 3D CRS are in metres
        xo, yo, zo = p.operation.transformer.transform(x, y, z_src)
        zo = np.asarray(zo, float) * (vertical_to_m(p.dst_v) or 1.0) / p.surface_z_to_m
        if not (np.all(np.isfinite(xo)) and np.all(np.isfinite(yo)) and np.all(np.isfinite(np.asarray(zo)[has_z]))):
            raise ValueError("Some points could not be transformed (outside the area of the geoid model or "
                             "coordinate system?).")
    else:
        xo, yo = x, y
        if p.mode == "horizontal" or (p.src_h is not None and p.mode == "units"):
            from pyproj import Transformer

            s, d = horizontal_part(p.src_h), p.dst_h
            if not same_crs(s, d):
                xo, yo = Transformer.from_crs(s, d, always_xy=True).transform(x, y)
        if p.mode == "units" and p.src_v not in (SAME, ELLIPSOID):
            f = vertical_to_m(p.src_v) / p.surface_z_to_m
        else:  # SAME, or ellipsoid onto an unknown datum: file units only
            f = (p.file_z_to_m / p.surface_z_to_m) if p.file_z_to_m else 1.0
        zo = z * f
    zo = np.where(has_z, np.asarray(zo, float) + p.z_offset, np.nan)
    return np.asarray(xo, float), np.asarray(yo, float), zo


# ---------------------------------------------------------------------------- grids
def grid_directory() -> str:
    """Where PROJ looks for grids the user adds or downloads (created if needed)."""
    from pyproj.datadir import get_user_data_dir

    return get_user_data_dir(True)


def refresh_grids() -> None:
    """Make PROJ look for grids again (it remembers a missing grid for the rest of the session otherwise)."""
    import pyproj.datadir as dd

    d = grid_directory()
    paths = dd.get_data_dir().split(os.pathsep)
    if d in paths:
        dd.set_data_dir(dd.get_data_dir())  # resets PROJ's context, and with it the grid cache
    else:
        dd.append_data_dir(d)


def download_grids(p: Plan) -> list:
    """Download the grids the plan's transformations need from the PROJ CDN (cdn.proj.org) into
    grid_directory(). Returns the names that were missing."""
    from pyproj.transformer import TransformerGroup

    miss = sorted({g for o in p.operations for g in o.missing})
    if not miss or p.src3d is None:
        return []
    g = TransformerGroup(p.src3d, p.dst3d, always_xy=True)
    g.download_grids(directory=grid_directory(), open_license=True)
    refresh_grids()
    return miss


def add_grid_file(path: str) -> str:
    """Copy a grid file (GeoTIFF / GTX, e.g. us_noaa_g2018u0.tif) where PROJ finds it. Returns the copy's path."""
    d = grid_directory()
    dst = os.path.join(d, os.path.basename(path))
    if os.path.abspath(path) != os.path.abspath(dst):
        shutil.copy2(path, dst)
    refresh_grids()
    return dst
