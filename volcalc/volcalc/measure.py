"""Measurements on the surface: distances along a path, areas, spot elevations and slopes.

Horizontal values are in the surface's XY unit, elevations in its Z unit. Lengths and areas measured over the
ground (3D) convert Z to the XY unit first (`z_to_xy`), so a site in metres with heights in US feet still gives
correct slope distances.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
from shapely.geometry import Polygon


@dataclass
class LineMeasure:
    points: np.ndarray  # (N, 3) vertices with surface Z (NaN off the surface)
    horizontal: float  # 2D length of the path
    surface_length: float  # length along the ground, following the surface between vertices
    slope_distance: float  # straight 3D distance from the first to the last vertex
    dz: float  # last - first vertex elevation
    grade_pct: float  # dz / horizontal distance first -> last, in percent
    z_min: float
    z_max: float
    segments: list = field(default_factory=list)  # per segment: dict(h, d3, dz, grade_pct, azimuth)
    profile: tuple = ()  # (chainage, z) sampled along the path every ~cell
    incomplete: bool = False  # some of the path is off the surface or over voids


@dataclass
class AreaMeasure:
    polygon: Polygon
    area: float  # planimetric (2D)
    perimeter: float
    surface_area: float  # area over the ground (3D), from the grid inside the polygon
    z_min: float
    z_mean: float
    z_max: float
    coverage_pct: float  # share of the area with surface data


def z_at(surface, x, y) -> np.ndarray:
    """Bilinear surface elevation; at the very edge of the grid (within a cell) the nearest data is used.
    NaN off the surface."""
    x = np.atleast_1d(np.asarray(x, float))
    y = np.atleast_1d(np.asarray(y, float))
    z = surface.sample_fast(x, y)
    miss = ~np.isfinite(z)
    if miss.any():
        x0, y0, x1, y1 = surface.bounds
        inside = miss & (x >= x0) & (x <= x1) & (y >= y0) & (y <= y1)
        if inside.any():
            row, col = surface.xy_to_rc(x[inside], y[inside])
            r = np.clip(np.round(row).astype(int), 0, surface.z.shape[0] - 1)
            c = np.clip(np.round(col).astype(int), 0, surface.z.shape[1] - 1)
            z[inside] = surface.z[r, c]  # the cell itself (NaN in a void)
    return z


def _sample_path(surface, xy: np.ndarray, step: float):
    """Points every `step` along the path (vertices included): (chainage, x, y, z)."""
    out_s, out_x, out_y = [0.0], [xy[0, 0]], [xy[0, 1]]
    s0 = 0.0
    for a, b in zip(xy[:-1], xy[1:]):
        L = float(np.hypot(*(b - a)))
        n = max(1, int(math.ceil(L / step)))
        t = np.arange(1, n + 1) / n
        out_s += list(s0 + t * L)
        out_x += list(a[0] + t * (b[0] - a[0]))
        out_y += list(a[1] + t * (b[1] - a[1]))
        s0 += L
    s, x, y = np.array(out_s), np.array(out_x), np.array(out_y)
    return s, x, y, z_at(surface, x, y)


def measure_line(surface, xy, z_to_xy: float = 1.0) -> LineMeasure:
    """Measure a path of two or more vertices. z_to_xy converts elevations to the horizontal unit."""
    xy = np.asarray(xy, float)[:, :2]
    if len(xy) < 2:
        raise ValueError("A distance needs at least two points.")
    zv = z_at(surface, xy[:, 0], xy[:, 1])
    step = max(min(surface.dx, surface.dy), 1e-9)
    s, x, y, z = _sample_path(surface, xy, step)
    ok = np.isfinite(z)
    h = float(s[-1])
    # along the ground: 3D length of the sampled profile, over the parts with data (gaps measured flat)
    ds = np.diff(s)
    dzs = np.diff(z) * z_to_xy
    both = ok[:-1] & ok[1:]
    surf_len = float(np.sum(np.where(both, np.hypot(ds, np.nan_to_num(dzs)), ds)))
    segs = []
    for a, b, za, zb in zip(xy[:-1], xy[1:], zv[:-1], zv[1:]):
        dh = float(np.hypot(*(b - a)))
        dz = float(zb - za)
        az = (math.degrees(math.atan2(b[0] - a[0], b[1] - a[1])) + 360) % 360  # grid azimuth from north
        segs.append({"h": dh, "dz": dz, "d3": float(math.hypot(dh, dz * z_to_xy)) if np.isfinite(dz) else float("nan"),
                     "grade_pct": 100 * dz / dh if dh > 0 else float("nan"), "azimuth": az})
    straight_h = float(np.hypot(*(xy[-1] - xy[0])))
    dz_tot = float(zv[-1] - zv[0])
    return LineMeasure(
        points=np.column_stack([xy, zv]), horizontal=h, surface_length=surf_len,
        slope_distance=float(math.hypot(straight_h, dz_tot * z_to_xy)) if np.isfinite(dz_tot) else float("nan"),
        dz=dz_tot, grade_pct=100 * dz_tot / straight_h if straight_h > 0 else float("nan"),
        z_min=float(np.nanmin(z)) if ok.any() else float("nan"),
        z_max=float(np.nanmax(z)) if ok.any() else float("nan"),
        segments=segs, profile=(s, z), incomplete=not bool(ok.all()))


def measure_area(surface, xy, z_to_xy: float = 1.0) -> AreaMeasure:
    """Measure a polygon: planimetric and surface (3D) area, perimeter and elevations inside."""
    from .volume import coverage_fraction

    xy = np.asarray(xy, float)[:, :2]
    if len(xy) < 3:
        raise ValueError("An area needs at least three points.")
    poly = Polygon(xy)
    if not poly.is_valid:
        import shapely

        poly = shapely.make_valid(poly)
        if poly.geom_type != "Polygon":
            poly = max(shapely.get_parts(poly), key=lambda g: g.area)
    nan = float("nan")
    try:
        win = surface.crop(poly.bounds, pad_cells=2)
    except ValueError:
        return AreaMeasure(poly, poly.area, poly.length, nan, nan, nan, nan, 0.0)
    frac = coverage_fraction(poly, win)
    z = win.z
    ok = np.isfinite(z) & (frac > 0)
    # surface area: each cell's planimetric area scaled by 1/cos(slope) = sqrt(1 + gx² + gy²)
    zz = np.where(np.isfinite(z), z, np.nan) * z_to_xy
    gy, gx = np.gradient(zz, win.dy, win.dx)
    factor = np.sqrt(1 + np.nan_to_num(gx) ** 2 + np.nan_to_num(gy) ** 2)
    cov_area = float(frac[ok].sum() * win.cell_area)
    surf = float((frac[ok] * factor[ok]).sum() * win.cell_area) + max(poly.area - cov_area, 0.0)
    w = frac[ok]
    return AreaMeasure(
        polygon=poly, area=float(poly.area), perimeter=float(poly.length), surface_area=surf,
        z_min=float(z[ok].min()) if ok.any() else nan,
        z_mean=float((z[ok] * w).sum() / w.sum()) if ok.any() else nan,
        z_max=float(z[ok].max()) if ok.any() else nan,
        coverage_pct=100 * min(cov_area / poly.area, 1.0) if poly.area > 0 else 0.0)


def spot(surface, xy) -> np.ndarray:
    """(N, 3) points with their surface elevation."""
    xy = np.asarray(xy, float)[:, :2]
    return np.column_stack([xy, z_at(surface, xy[:, 0], xy[:, 1])])


def z_to_xy_factor(units) -> float:
    """Factor converting elevations to the horizontal unit (1 when unknown or geographic)."""
    try:
        f = units.z_to_m / units.xy_to_m
        return f if math.isfinite(f) and f > 0 else 1.0
    except (AttributeError, ZeroDivisionError):
        return 1.0


def _f(v, nd=2):
    return "—" if v is None or not np.isfinite(v) else f"{v:,.{nd}f}"


def line_report(m: LineMeasure, xy_unit: str, z_unit: str) -> list:
    """[(label, value)] rows for display / copying."""
    rows = [("Horizontal distance", f"{_f(m.horizontal)} {xy_unit}"),
            ("Along the ground (3D)", f"{_f(m.surface_length)} {xy_unit}"),
            ("Slope distance, first → last", f"{_f(m.slope_distance)} {xy_unit}"),
            ("Height difference Δz", f"{'' if not np.isfinite(m.dz) or m.dz < 0 else '+'}{_f(m.dz)} {z_unit}"),
            ("Grade, first → last", f"{_f(m.grade_pct, 1)} %" + (
                f"  ({_f(math.degrees(math.atan(abs(m.grade_pct) / 100)), 1)}°)" if np.isfinite(m.grade_pct) else "")),
            ("Elevation min / max", f"{_f(m.z_min)} / {_f(m.z_max)} {z_unit}")]
    if len(m.segments) > 1:
        for k, sgm in enumerate(m.segments, 1):
            rows.append((f"  Segment {k}", f"{_f(sgm['h'])} {xy_unit}, Δz {_f(sgm['dz'])}, {_f(sgm['grade_pct'], 1)} %, "
                                          f"az {sgm['azimuth']:.1f}°"))
    elif m.segments:
        rows.append(("Azimuth (grid)", f"{m.segments[0]['azimuth']:.2f}°"))
    if m.incomplete:
        rows.append(("Note", "Part of the path has no surface data"))
    return rows


def area_report(m: AreaMeasure, xy_unit: str, z_unit: str) -> list:
    rows = [("Area (2D)", f"{_f(m.area)} {xy_unit}²"),
            ("Surface area (3D)", f"{_f(m.surface_area)} {xy_unit}²"),
            ("Perimeter", f"{_f(m.perimeter)} {xy_unit}"),
            ("Elevation min / mean / max", f"{_f(m.z_min)} / {_f(m.z_mean)} / {_f(m.z_max)} {z_unit}")]
    if xy_unit in ("ft", "US ft") and np.isfinite(m.area):
        rows.insert(1, ("", f"{m.area / 43560:,.3f} acres"))
    elif xy_unit == "m" and np.isfinite(m.area):
        rows.insert(1, ("", f"{m.area / 10000:,.4f} ha"))
    if m.coverage_pct < 99.5:
        rows.append(("Note", f"Only {m.coverage_pct:.0f}% of the area has surface data"))
    return rows


def points_report(pts: np.ndarray, xy_unit: str, z_unit: str, z_to_xy: float = 1.0) -> list:
    rows = []
    for k, (x, y, z) in enumerate(pts, 1):
        rows.append((f"Point {k}", f"X {x:,.3f}  Y {y:,.3f}  Z {_f(z, 3)} {z_unit}"))
        if k > 1:
            px, py, pz = pts[k - 2]
            h = math.hypot(x - px, y - py)
            dz = z - pz
            rows.append((f"  {k - 1} → {k}", f"{_f(h)} {xy_unit}, Δz {_f(dz, 3)} {z_unit}, "
                                            f"slope {_f(math.hypot(h, dz * z_to_xy))} {xy_unit}"))
    return rows
