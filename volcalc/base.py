"""Base (reference) surfaces under the stockpile:

    Triangulated (default)       - TIN through the perimeter, constrained to the polygon
    Fit Plane                    - least-squares plane through the perimeter
    Align with Average Altitude  - horizontal plane at mean perimeter elevation
    Align with Lowest Point      - horizontal plane at min perimeter elevation
    Align with Highest Point     - horizontal plane at max perimeter elevation
    Custom Altitude              - horizontal plane at a user value
    Surface Model                - another surface of the site (e.g. a ground survey from before the pile)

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
    SURFACE = "surface_model"


BASE_LABELS = {
    BaseMethod.TRIANGULATED: "Triangulated (Default)",
    BaseMethod.FIT_PLANE: "Fit Plane",
    BaseMethod.AVERAGE: "Align with Average Altitude",
    BaseMethod.LOWEST: "Align with Lowest Point",
    BaseMethod.HIGHEST: "Align with Highest Point",
    BaseMethod.CUSTOM: "Custom Altitude",
    BaseMethod.SURFACE: "Surface Model",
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
    BaseMethod.SURFACE: "Down to another surface of the site, e.g. a ground survey from before the pile was "
                        "placed (add it to the site with Site ▸ Add Data).",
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


def boundary_interp_rings(rings: list, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """boundary_interp over several closed rings: the Z of the nearest point on any of them."""
    if len(rings) == 1:
        return boundary_interp(rings[0], x, y)
    best = np.full(len(x), np.inf)
    out = np.full(len(x), np.nan)
    for r in rings:
        z = boundary_interp(r, x, y)
        a = r
        b = np.roll(r, -1, axis=0)
        # distance to this ring (for choosing the nearest)
        d = np.full(len(x), np.inf)
        ab = b[:, :2] - a[:, :2]
        ab2 = np.maximum((ab ** 2).sum(1), 1e-18)
        for s in range(0, len(x), 4096):
            px, py = x[s:s + 4096, None], y[s:s + 4096, None]
            t = np.clip(((px - a[:, 0]) * ab[:, 0] + (py - a[:, 1]) * ab[:, 1]) / ab2, 0, 1)
            d[s:s + 4096] = ((px - (a[:, 0] + t * ab[:, 0])) ** 2 + (py - (a[:, 1] + t * ab[:, 1])) ** 2).min(1)
        m = d < best
        best[m], out[m] = d[m], z[m]
    return out


def ring_coords(poly: Polygon) -> np.ndarray:
    """Exterior ring as (N, 2|3) array, closing vertex removed, counter-clockwise."""
    ring = poly.exterior
    if not ring.is_ccw:
        ring = shapely.geometry.LinearRing(list(ring.coords)[::-1])
    c = np.asarray(ring.coords, float)
    return c[:-1]


def outer_rings(geom) -> list:
    """Each part's outline (no holes) of a polygon or multipolygon, as (N, 2|3) arrays without the closing vertex:
    what the base is built from. A hole's edge is usually on the pile (around a post or a building), not on the
    ground, so it isn't used for the base; the hole is only left out of the volume."""
    return [ring_coords(p) for p in shapely.get_parts(geom) if p.geom_type == "Polygon" and not p.is_empty]


def all_rings(geom) -> list:
    """Every ring of a polygon or multipolygon (each part's outline, then its holes), as (N, 2|3) arrays with the
    closing vertex removed: the base is built along all of them, so the ground around a hole counts too."""
    out = []
    for part in shapely.get_parts(geom):
        if part.geom_type != "Polygon" or part.is_empty:
            continue
        out.append(ring_coords(part))
        for hole in part.interiors:
            c = np.asarray(hole.coords, float)
            if len(c) > 3:
                out.append(c[:-1])
    return out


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
    grid: object = None  # a Surface: the base is that surface (Surface Model)
    rings: Optional[list] = None  # the outline's rings (each part and hole), (N, 3) each; None = ring_xyz alone

    def evaluate(self, x, y) -> np.ndarray:
        x = np.asarray(x, float)
        y = np.asarray(y, float)
        if self.grid is not None:
            return self.grid.sample_fast(x.ravel(), y.ravel()).reshape(x.shape)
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
            z[miss] = boundary_interp_rings(self.rings or [self.ring_xyz], x.ravel()[miss], y.ravel()[miss])
        return z.reshape(x.shape)

    def evaluate_cells(self, transform, shape, mask) -> np.ndarray:
        """evaluate() at the centres of the grid cells where `mask` (rows, cols) is true, as a 1-D array in
        mask order. For a triangulated base each cell's triangle is found by rasterizing the triangles (one pass
        over the grid instead of a point search per cell); the value is the same plane through that triangle."""
        rows, cols = shape
        r, c = np.nonzero(mask)
        xs = transform.c + (c + 0.5) * transform.a
        ys = transform.f + (r + 0.5) * transform.e
        if self.tri is None or self.grid is not None or self.constant is not None or self.plane is not None:
            return self.evaluate(xs, ys)
        try:
            from rasterio.features import rasterize
        except ImportError:  # pragma: no cover
            return self.evaluate(xs, ys)
        ox, oy = self.tri_origin
        t = self.tri.triangles
        tx, ty = self.tri.x + ox, self.tri.y + oy
        shapes = [({"type": "Polygon", "coordinates": [[(tx[a], ty[a]), (tx[b], ty[b]), (tx[d], ty[d]),
                                                         (tx[a], ty[a])]]}, k + 1)
                  for k, (a, b, d) in enumerate(t)]
        which = rasterize(shapes, out_shape=(rows, cols), transform=transform, fill=0, all_touched=False,
                          dtype="int32")[r, c] - 1
        coef = self.tri.calculate_plane_coefficients(self.tri_z)
        z = np.full(len(r), np.nan)
        hit = which >= 0
        k = which[hit]
        z[hit] = coef[k, 0] * (xs[hit] - ox) + coef[k, 1] * (ys[hit] - oy) + coef[k, 2]
        if not hit.all():  # centres the triangles don't reach (cells partly in the outline): as evaluate()
            z[~hit] = self.evaluate(xs[~hit], ys[~hit])
        return z

    def triangles_xyz(self):
        """(points (N,3), triangles (M,3)) for 3D display; None for planar bases."""
        if self.tri is None:
            return None
        ox, oy = self.tri_origin
        pts = np.column_stack([self.tri.x + ox, self.tri.y + oy, self.tri_z])
        return pts, self.tri.triangles


def _triangulate(poly_xy: np.ndarray, z: np.ndarray, geom=None, rings=None):
    """Constrained Delaunay triangulation of a simple polygon (or of `geom`, a polygon with holes or a
    multipolygon in the same local coordinates, whose vertices are poly_xy); returns (Triangulation, z)."""
    poly = Polygon(poly_xy) if geom is None else geom
    tris = shapely.constrained_delaunay_triangles(poly)
    key = {(round(px, 6), round(py, 6)): i for i, (px, py) in enumerate(poly_xy)}
    xs, ys, zs = list(poly_xy[:, 0]), list(poly_xy[:, 1]), list(z)
    near = rings or [np.column_stack([poly_xy, z])]
    tri_idx = []
    for t in shapely.get_parts(tris):
        idx = []
        for px, py in list(t.exterior.coords)[:3]:
            k = (round(px, 6), round(py, 6))
            if k not in key:  # Steiner point (rare): z from the boundary
                key[k] = len(xs)
                xs.append(px)
                ys.append(py)
                zs.append(float(boundary_interp_rings(near, np.array([px]), np.array([py]))[0]))
            idx.append(key[k])
        tri_idx.append(idx)
    tri = Triangulation(np.array(xs), np.array(ys), np.array(tri_idx))
    return tri, np.array(zs, float)


def build_base(method: BaseMethod | str, ring_xyz, custom_z: Optional[float] = None,
               grid=None, parts: Optional[list] = None) -> BaseSurface:
    """Build a base surface from perimeter samples ring_xyz (N, 3), ring not closed — or a list of rings (each
    part's outline then its holes; `parts` = the number of holes of each part, in order). grid: the Surface to
    use as the base for BaseMethod.SURFACE."""
    method = BaseMethod(method)
    rings = None
    if isinstance(ring_xyz, (list, tuple)):
        rings = [np.asarray(r, float) for r in ring_xyz]
        ring_xyz = np.vstack(rings)
        if len(rings) == 1:
            rings = None
    ring_xyz = np.asarray(ring_xyz, float)
    z = ring_xyz[:, 2]
    stats = {"perimeter_samples": int(len(ring_xyz)), "perimeter_z_min": float(z.min()),
             "perimeter_z_max": float(z.max()), "perimeter_z_mean": float(z.mean())}
    if method == BaseMethod.SURFACE:
        if grid is None:
            raise ValueError("Pick the surface model to measure down to (Volume Settings ▸ Base Surface).")
        return BaseSurface(method, ring_xyz, grid=grid, stats=stats)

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
    geom = None
    if rings is not None:  # holes and parts: triangulate the outline itself
        o = np.array(origin)
        loc = [np.round(r[:, :2] - o, 6) for r in rings]
        polys, i = [], 0
        for h in (parts or [len(rings) - 1]):
            polys.append(Polygon(loc[i], [loc[j] for j in range(i + 1, i + 1 + h)]))
            i += 1 + h
        geom = polys[0] if len(polys) == 1 else shapely.MultiPolygon(polys)
        if not geom.is_valid:
            geom = shapely.make_valid(geom)
    tri, tz = _triangulate(local, z, geom, [np.column_stack([r[:, :2] - np.array(origin), r[:, 2]]) for r in rings]
                           if rings is not None else None)
    return BaseSurface(method, ring_xyz, tri=tri, tri_z=tz, tri_origin=origin, stats=stats, rings=rings)
