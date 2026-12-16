"""Base (reference) surfaces under the stockpile:

    Triangulated (default)       - TIN through the perimeter, constrained to the polygon
    Fit Plane                    - least-squares plane through the perimeter
    Align with Average Altitude  - horizontal plane at mean perimeter elevation
    Align with Lowest Point      - horizontal plane at min perimeter elevation
    Align with Highest Point     - horizontal plane at max perimeter elevation
    Custom Altitude              - horizontal plane at a user value

The "perimeter" is either the polygon vertices only (default) or the polygon
densified every N units with elevations sampled from the surface (more robust on
uneven ground, because the base follows the actual toe of the pile).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

import numpy as np
import shapely
from matplotlib.tri import LinearTriInterpolator, Triangulation
from shapely.geometry import Polygon


class BaseMethod(str, Enum):
    TRIANGULATED = "triangulated"
    FIT_PLANE = "fit_plane"
    AVERAGE = "average"
    LOWEST = "lowest"
    HIGHEST = "highest"
    CUSTOM = "custom"


BASE_LABELS = {
    BaseMethod.TRIANGULATED: "Triangulated (Default)",
    BaseMethod.FIT_PLANE: "Fit Plane",
    BaseMethod.AVERAGE: "Align with Average Altitude",
    BaseMethod.LOWEST: "Align with Lowest Point",
    BaseMethod.HIGHEST: "Align with Highest Point",
    BaseMethod.CUSTOM: "Custom Altitude",
}


# one line each, for the settings dialog
BASE_HELP = {
    BaseMethod.TRIANGULATED: "A surface stretched across the perimeter's points. Best for most piles, on flat or "
                             "sloping ground.",
    BaseMethod.FIT_PLANE: "A flat, possibly tilted plane fitted to the perimeter. Smooths out bumps along the "
                          "toe.",
    BaseMethod.AVERAGE: "Level, at the perimeter's average elevation.",
    BaseMethod.LOWEST: "Level, at the perimeter's lowest point: everything above it counts (a pile in a dip).",
    BaseMethod.HIGHEST: "Level, at the perimeter's highest point: the volume of a pit or hole below the rim.",
    BaseMethod.CUSTOM: "Level, at an elevation you enter (e.g. a pad or design grade).",
}


def densify_ring(xy: np.ndarray, spacing: float) -> np.ndarray:
    """Insert points along each edge of a closed ring (input not repeated at the end)."""
    out = []
    n = len(xy)
    for i in range(n):
        a, b = xy[i], xy[(i + 1) % n]
        seg = float(np.hypot(*(b - a)))
        k = max(1, int(np.ceil(seg / spacing)))
        t = np.arange(k)[:, None] / k
        out.append(a + t * (b - a))
    return np.vstack(out)


def ring_coords(poly: Polygon) -> np.ndarray:
    """Exterior ring as (N, 2|3) array, closing vertex removed, counter-clockwise."""
    ring = poly.exterior
    if not ring.is_ccw:
        ring = shapely.geometry.LinearRing(list(ring.coords)[::-1])
    c = np.asarray(ring.coords, float)
    return c[:-1]


def boundary_interp(ring_xyz: np.ndarray, x: np.ndarray, y: np.ndarray, chunk: int = 4096) -> np.ndarray:
    """Z of the nearest point on the closed 3D ring (linear along each edge)."""
    a = ring_xyz
    b = np.roll(ring_xyz, -1, axis=0)
    ab = b[:, :2] - a[:, :2]
    ab2 = np.maximum((ab**2).sum(1), 1e-18)
    out = np.empty(len(x))
    for s in range(0, len(x), chunk):
        px, py = x[s : s + chunk, None], y[s : s + chunk, None]
        t = np.clip(((px - a[:, 0]) * ab[:, 0] + (py - a[:, 1]) * ab[:, 1]) / ab2, 0, 1)
        qx, qy = a[:, 0] + t * ab[:, 0], a[:, 1] + t * ab[:, 1]
        d2 = (px - qx) ** 2 + (py - qy) ** 2
        k = np.argmin(d2, axis=1)
        tk = t[np.arange(len(k)), k]
        out[s : s + chunk] = a[k, 2] + tk * (b[k, 2] - a[k, 2])
    return out


@dataclass
class BaseSurface:
    method: BaseMethod
    ring_xyz: np.ndarray  # perimeter samples used to build the base (N, 3)
    constant: Optional[float] = None
    plane: Optional[tuple] = None  # (a, b, c, x0, y0): z = a(x-x0) + b(y-y0) + c
    tri: Optional[Triangulation] = None  # in local coordinates (map coordinates minus tri_origin)
    tri_z: Optional[np.ndarray] = None
    tri_origin: tuple = (0.0, 0.0)
    stats: dict = field(default_factory=dict)

    def evaluate(self, x, y) -> np.ndarray:
        x = np.asarray(x, float)
        y = np.asarray(y, float)
        if self.constant is not None:
            return np.full(x.shape, self.constant)
        if self.plane is not None:
            a, b, c, x0, y0 = self.plane
            return a * (x - x0) + b * (y - y0) + c
        interp = LinearTriInterpolator(self.tri, self.tri_z)
        ox, oy = self.tri_origin
        z = np.ma.filled(interp(x.ravel() - ox, y.ravel() - oy), np.nan).astype(float)
        miss = ~np.isfinite(z)
        if miss.any():  # cell centres just outside the polygon (partial edge cells)
            z[miss] = boundary_interp(self.ring_xyz, x.ravel()[miss], y.ravel()[miss])
        return z.reshape(x.shape)

    def triangles_xyz(self):
        """(points (N,3), triangles (M,3)) for 3D display; None for planar bases."""
        if self.tri is None:
            return None
        ox, oy = self.tri_origin
        pts = np.column_stack([self.tri.x + ox, self.tri.y + oy, self.tri_z])
        return pts, self.tri.triangles


def _triangulate(poly_xy: np.ndarray, z: np.ndarray):
    """Constrained Delaunay triangulation of a simple polygon; returns (Triangulation, z)."""
    poly = Polygon(poly_xy)
    tris = shapely.constrained_delaunay_triangles(poly)
    key = {(round(px, 6), round(py, 6)): i for i, (px, py) in enumerate(poly_xy)}
    xs, ys, zs = list(poly_xy[:, 0]), list(poly_xy[:, 1]), list(z)
    tri_idx = []
    for t in shapely.get_parts(tris):
        idx = []
        for px, py in list(t.exterior.coords)[:3]:
            k = (round(px, 6), round(py, 6))
            if k not in key:  # Steiner point (rare): z from the boundary
                key[k] = len(xs)
                xs.append(px)
                ys.append(py)
                zs.append(float(boundary_interp(np.column_stack([poly_xy, z]), np.array([px]), np.array([py]))[0]))
            idx.append(key[k])
        tri_idx.append(idx)
    tri = Triangulation(np.array(xs), np.array(ys), np.array(tri_idx))
    return tri, np.array(zs, float)


def build_base(method: BaseMethod | str, ring_xyz: np.ndarray, custom_z: Optional[float] = None) -> BaseSurface:
    """Build a base surface from perimeter samples ring_xyz (N, 3), ring not closed."""
    method = BaseMethod(method)
    ring_xyz = np.asarray(ring_xyz, float)
    z = ring_xyz[:, 2]
    stats = {"perimeter_samples": int(len(ring_xyz)), "perimeter_z_min": float(z.min()),
             "perimeter_z_max": float(z.max()), "perimeter_z_mean": float(z.mean())}

    if method == BaseMethod.CUSTOM:
        if custom_z is None:
            raise ValueError("Custom Altitude requires custom_z.")
        return BaseSurface(method, ring_xyz, constant=float(custom_z), stats=stats)
    if method == BaseMethod.AVERAGE:
        return BaseSurface(method, ring_xyz, constant=float(z.mean()), stats=stats)
    if method == BaseMethod.LOWEST:
        return BaseSurface(method, ring_xyz, constant=float(z.min()), stats=stats)
    if method == BaseMethod.HIGHEST:
        return BaseSurface(method, ring_xyz, constant=float(z.max()), stats=stats)
    if method == BaseMethod.FIT_PLANE:
        x0, y0 = ring_xyz[:, 0].mean(), ring_xyz[:, 1].mean()
        A = np.column_stack([ring_xyz[:, 0] - x0, ring_xyz[:, 1] - y0, np.ones(len(z))])
        (a, b, c), *_ = np.linalg.lstsq(A, z, rcond=None)
        resid = z - A @ np.array([a, b, c])
        stats.update(plane_rmse=float(np.sqrt(np.mean(resid**2))),
                     plane_slope_pct=float(100 * np.hypot(a, b)))
        return BaseSurface(method, ring_xyz, plane=(a, b, c, x0, y0), stats=stats)
    # triangulated
    # Triangulate in local coordinates: relative to a whole-unit origin (the subtraction is exact) and
    # rounded to 1e-6 units. The triangulation then does not depend on where the site is (state plane / UTM
    # coordinates in the millions), and the per-triangle planes are computed with full precision.
    origin = (float(np.round(ring_xyz[:, 0].mean())), float(np.round(ring_xyz[:, 1].mean())))
    local = np.round(ring_xyz[:, :2] - np.array(origin), 6)
    tri, tz = _triangulate(local, z)
    return BaseSurface(method, ring_xyz, tri=tri, tri_z=tz, tri_origin=origin, stats=stats)
