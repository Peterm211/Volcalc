"""TIN volume: the volume between a triangulated irregular network of the points themselves and the base, clipped
to the outline. No grid: no cell size, no gap filling; each point counts at its own position.

The points are the ones the grid is made from: the import's class filter, the project's point edits and the
cleanup's point filters; points the cleanup took out (isolated noise, objects on top of piles) and points in
exclusion areas are left out too, and the TIN bridges those places. Above `max_points` an even sample is used.

The base is the volume's own base (perimeter TIN, plane, constant or another dataset), evaluated at the TIN's
points; between them it is taken as linear, which the small size of point triangles makes exact in practice."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np
import shapely
from shapely.geometry import Polygon

MAX_POINTS = 2_000_000


@dataclass
class TinResult:
    cut: float
    fill: float
    net: float
    area: float  # of the outline covered by the TIN
    uncovered_area: float  # of the outline outside the TIN (no points around it)
    points_found: int  # in and around the outline, after the filters
    points_used: int  # in the TIN (after thinning)
    triangles: int
    spacing: float  # mean point spacing inside the outline
    warnings: list = field(default_factory=list)

    @property
    def thinned(self) -> bool:
        return self.points_used < self.points_found

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__} | {"thinned": self.thinned}


def read_points(path: str, polygon: Polygon, *, pad: float, exclude_classes=(), include_classes=None,
                cleanup: Optional[dict] = None, edits=None, to_site: Optional[Callable] = None, surface=None,
                exclusion_geom=None, chunk_size: int = 2_000_000, progress=None,
                cancelled: Callable[[], bool] = lambda: False) -> np.ndarray:
    """(N, 3) points (site coordinates) in and within `pad` of the outline, filtered like the grid's points.
    surface: the gridded surface made from the cloud (its cleanup-removed cells, and the reference for noise)."""
    from .cleanup import CleanupSettings, attribute_mask
    from .units import units_from_crs

    if isinstance(edits, str) or (edits is not None and edits.empty):
        edits = None
    cst = CleanupSettings.from_dict(cleanup) if cleanup else None
    exclude = set(int(c) for c in (exclude_classes or ()))
    include = set(int(c) for c in include_classes) if include_classes else None
    zone = polygon.buffer(pad, join_style=2)
    shapely.prepare(zone)
    xmin, ymin, xmax, ymax = zone.bounds
    zf = 1.0
    if surface is not None:
        u = units_from_crs(surface.crs)
        zf = 1.0 / (u.z_to_m or 1.0)  # metres -> data units
    noise_tol = cst.noise_tol_m * zf if cst is not None and cst.noise else None
    ground_tol = (cst.ground_tol_m if cst is not None else 0.3) * zf
    removed = getattr(surface, "removed_mask", None) if surface is not None else None
    if exclusion_geom is not None:
        shapely.prepare(exclusion_geom)
    out = []
    need_intensity = cst is not None and cst.filters_points and (cst.intensity_min is not None
                                                                 or cst.intensity_max is not None)
    with _open_las(path, need_intensity) as reader:
        hdr = reader.header
        n = max(int(hdr.point_count), 1)
        sx, sy = float(hdr.scales[0]), float(hdr.scales[1])
        ox_, oy_ = float(hdr.offsets[0]), float(hdr.offsets[1])
        # without a mapping to the site, the box is tested on the stored integers first (no scaling of points
        # far away), a little wider; the exact test on the coordinates then picks the same points
        ibox = None
        if to_site is None and sx > 0 and sy > 0:
            ibox = (math.floor((xmin - ox_) / sx) - 1, math.ceil((xmax - ox_) / sx) + 1,
                    math.floor((ymin - oy_) / sy) - 1, math.ceil((ymax - oy_) / sy) + 1)
        done = 0
        for chunk in reader.chunk_iterator(chunk_size):
            if cancelled():
                raise InterruptedError("Cancelled")
            start, count = done, len(chunk)
            done += count
            if progress:
                progress("Reading the points for the TIN", done / n)
            if ibox is not None:
                X, Y = np.asarray(chunk.X), np.asarray(chunk.Y)
                cand = np.flatnonzero((X >= ibox[0]) & (X <= ibox[1]) & (Y >= ibox[2]) & (Y <= ibox[3]))
                if not len(cand):
                    continue
                x = X[cand] * hdr.scales[0] + hdr.offsets[0]
                y = Y[cand] * hdr.scales[1] + hdr.offsets[1]
                inb = (x >= xmin) & (x <= xmax) & (y >= ymin) & (y <= ymax)
                cand, x, y = cand[inb], x[inb], y[inb]
                if not len(cand):
                    continue
                z = np.asarray(chunk.Z)[cand] * hdr.scales[2] + hdr.offsets[2]
                zfile = z
            else:
                x, y, zfile = np.asarray(chunk.x), np.asarray(chunk.y), np.asarray(chunk.z)
                x, y, z = to_site(x, y, zfile)
                cand = np.flatnonzero((x >= xmin) & (x <= xmax) & (y >= ymin) & (y <= ymax))
                if not len(cand):
                    continue
                x, y, z, zfile = x[cand], y[cand], z[cand], zfile[cand]
            m = np.ones(len(cand), bool)
            if edits is not None or exclude or include is not None:
                cls = np.asarray(chunk.classification, int)
                if edits is not None:
                    cls = edits.classes(start, cls)
                    alive = edits.alive(start, count)
                    if alive is not None:
                        m &= alive[cand]
                cls = cls[cand]
                if exclude:
                    m &= ~np.isin(cls, list(exclude))
                if include is not None:
                    m &= np.isin(cls, list(include))
            if cst is not None and cst.filters_points:
                sub = chunk[cand]
                m &= attribute_mask(sub, cst, zfile)  # the elevation filter is on the file's own z
            if not m.all():
                x, y, z = x[m], y[m], z[m]
            if not len(x):
                continue
            px, py, pz = x, y, z
            keep = shapely.contains_xy(zone, px, py)
            if exclusion_geom is not None:
                keep &= ~shapely.contains_xy(exclusion_geom, px, py)
            if surface is not None and (noise_tol is not None or removed is not None):
                gz = surface.sample_fast(px, py)
                if noise_tol is not None:  # isolated high / low points, as the grid's noise removal
                    keep &= ~(np.isfinite(gz) & (np.abs(pz - gz) > noise_tol))
                if removed is not None:  # objects on top taken out by the cleanup: keep only the ground there
                    rf, cf = surface.xy_to_rc(px, py)
                    r, c = np.rint(rf).astype(np.int64), np.rint(cf).astype(np.int64)
                    ok = (r >= 0) & (r < removed.shape[0]) & (c >= 0) & (c < removed.shape[1])
                    gone = np.zeros(len(px), bool)
                    gone[ok] = removed[r[ok], c[ok]]
                    keep &= ~(gone & np.isfinite(gz) & (pz > gz + ground_tol))
            if keep.any():
                out.append(np.column_stack([px[keep], py[keep], pz[keep]]))
    return np.vstack(out) if out else np.zeros((0, 3))


def _open_las(path: str, intensity: bool):
    """laspy reader decompressing only what the TIN uses of a LAS 1.4 (point format 6+) file: positions,
    returns and classes (and intensity for its filter), not GPS time, colours etc. Older point formats are
    compressed point by point and are decompressed whole regardless."""
    import laspy

    try:
        from laspy import DecompressionSelection as D
    except ImportError:  # pragma: no cover - laspy before 2.4
        return laspy.open(path)
    sel = D.XY_RETURNS_CHANNEL | D.Z | D.CLASSIFICATION
    return laspy.open(path, decompression_selection=sel | D.INTENSITY if intensity else sel)


def _thin(xyz: np.ndarray, max_points: int, seed: int = 0) -> np.ndarray:
    if max_points and len(xyz) > max_points:
        rng = np.random.default_rng(seed)
        return xyz[np.sort(rng.choice(len(xyz), max_points, replace=False))]
    return xyz


# Qhull's default 2D Delaunay options plus Q3 Q5 Q8 (skip vertex merging, outer-plane and near-inside work that
# a 2D Delaunay of distinct points doesn't need): the same triangles, about a quarter faster on LiDAR points
FAST_QHULL = "Qbb Qc Qz Q12 Q3 Q5 Q8"


def _delaunay(xy: np.ndarray):
    """scipy Delaunay of (N, 2) points; the fast options first, Qhull's defaults if those fail."""
    from scipy.spatial import Delaunay

    try:
        return Delaunay(xy, qhull_options=FAST_QHULL)
    except Exception:  # noqa: BLE001 - a precision problem with the fast options: the defaults
        pass
    try:
        return Delaunay(xy)
    except Exception as e:  # noqa: BLE001 - e.g. all points on a line
        raise ValueError(f"The points couldn't be triangulated ({e}).") from e


def _split_volumes(area: np.ndarray, h: np.ndarray):
    """Volumes of a linear function over triangles (heights h (M, 3) at the corners) above and below zero."""
    hs = np.sort(h, axis=1)
    a, b, c = hs[:, 0], hs[:, 1], hs[:, 2]  # a <= b <= c
    total = area * (a + b + c) / 3.0
    pos = np.where(a >= 0, total, 0.0)
    neg = np.where(c <= 0, -total, 0.0)
    eps = 1e-300
    # one corner above (c > 0 >= b): the positive part is a small tetrahedron
    one = (c > 0) & (b <= 0)
    p1 = area * c ** 3 / (3.0 * np.maximum((c - a) * (c - b), eps))
    pos = np.where(one, p1, pos)
    neg = np.where(one, p1 - total, neg)
    # two corners above (b > 0 > a): the negative part is the small tetrahedron
    two = (b > 0) & (a < 0)
    n2 = area * (-a) ** 3 / (3.0 * np.maximum((b - a) * (c - a), eps))
    pos = np.where(two, total + n2, pos)
    neg = np.where(two, n2, neg)
    return pos, neg


def tin_volume(xyz: np.ndarray, polygon: Polygon, base, max_points: int = MAX_POINTS,
               progress=None) -> TinResult:
    """Cut / fill between the TIN of `xyz` (site coordinates) and `base` (volume.BaseSurface) inside `polygon`."""
    warnings = []
    found = len(xyz)
    xyz = _thin(xyz, max_points)
    used = len(xyz)
    if used < 3:
        raise ValueError("Too few points in and around the outline to make a TIN.")
    if used < found:
        warnings.append(f"TIN: {found:,} points around the outline; an even sample of {used:,} was used.")
    ox, oy = float(np.round(xyz[:, 0].mean())), float(np.round(xyz[:, 1].mean()))
    lx, ly = xyz[:, 0] - ox, xyz[:, 1] - oy
    if progress:
        progress("Triangulating the points", 0.6)
    tri = _delaunay(np.column_stack([lx, ly]))
    T = tri.simplices
    if progress:
        progress("Measuring the TIN", 0.8)
    zb = np.asarray(base.evaluate(xyz[:, 0], xyz[:, 1]), float)
    h = xyz[:, 2] - zb  # height above the base at each point
    shapely.prepare(polygon)
    inside = shapely.contains_xy(polygon, xyz[:, 0], xyz[:, 1])
    vin = inside[T]
    full = vin.all(axis=1)
    x1, y1 = lx[T[:, 0]], ly[T[:, 0]]
    x2, y2 = lx[T[:, 1]], ly[T[:, 1]]
    x3, y3 = lx[T[:, 2]], ly[T[:, 2]]
    area = 0.5 * np.abs((x2 - x1) * (y3 - y1) - (x3 - x1) * (y2 - y1))
    hh = h[T]
    okf = full & np.isfinite(hh).all(axis=1) & (area > 0)
    pos, neg = _split_volumes(area[okf], hh[okf])
    cut, fill = float(pos.sum()), float(neg.sum())
    covered = float(area[okf].sum())
    nobase = float(area[full & ~np.isfinite(hh).all(axis=1)].sum())

    # triangles across the outline: clipped exactly; the height over each piece is linear, so its volume is
    # its area times the height at its centroid
    part = np.flatnonzero(~full)
    if len(part):
        coords = np.stack([np.column_stack([lx[T[part, k]] + ox, ly[T[part, k]] + oy]) for k in (0, 1, 2, 0)],
                          axis=1)
        polys = shapely.polygons(coords)
        hit = shapely.intersects(polygon, polys)
        part, polys = part[hit], polys[hit]
        pieces = shapely.intersection(polys, polygon)
        pa = shapely.area(pieces)
        good = pa > 0
        part, pieces, pa = part[good], pieces[good], pa[good]
        if len(part):
            cen = shapely.centroid(pieces)
            cx, cy = shapely.get_x(cen) - ox, shapely.get_y(cen) - oy
            # barycentric weights of the centroid in its triangle
            t = T[part]
            ax_, ay_ = lx[t[:, 0]], ly[t[:, 0]]
            bx_, by_ = lx[t[:, 1]], ly[t[:, 1]]
            cx_, cy_ = lx[t[:, 2]], ly[t[:, 2]]
            det = (by_ - cy_) * (ax_ - cx_) + (cx_ - bx_) * (ay_ - cy_)
            det = np.where(det == 0, 1e-300, det)
            w1 = ((by_ - cy_) * (cx - cx_) + (cx_ - bx_) * (cy - cy_)) / det
            w2 = ((cy_ - ay_) * (cx - cx_) + (ax_ - cx_) * (cy - cy_)) / det
            w3 = 1.0 - w1 - w2
            ht = w1 * h[t[:, 0]] + w2 * h[t[:, 1]] + w3 * h[t[:, 2]]
            ok = np.isfinite(ht)
            v = pa[ok] * ht[ok]
            cut += float(v[v > 0].sum())
            fill += float(-v[v < 0].sum())
            covered += float(pa[ok].sum())
            nobase += float(pa[~ok].sum())
    uncovered = max(float(polygon.area) - covered - nobase, 0.0)
    if uncovered > 0.005 * polygon.area:
        warnings.append(f"TIN: {100 * uncovered / polygon.area:.1f}% of the outline has no points around it "
                        "and is left out of the TIN volume.")
    if nobase > 0.005 * polygon.area:
        warnings.append(f"TIN: the base has no data under {100 * nobase / polygon.area:.1f}% of the outline; "
                        "that part is left out.")
    n_in = int(inside.sum())
    spacing = math.sqrt(polygon.area / n_in) if n_in else float("nan")
    return TinResult(cut=cut, fill=fill, net=cut - fill, area=covered, uncovered_area=uncovered,
                     points_found=found, points_used=used, triangles=int(len(T)), spacing=spacing,
                     warnings=warnings)


def tin_pad(polygon: Polygon, surface=None) -> float:
    """How far around the outline points are taken, so the TIN covers the outline's edge."""
    return 3.0 * (surface.dx if surface is not None else max(polygon.length / 200.0, 0.5))


def read_for(cloud: str, area: Polygon, load_options: Optional[dict] = None, surface=None, edits=None,
             exclusion_geom=None, pad: float = 0.0, progress=None) -> np.ndarray:
    """read_points with a point cloud's import options (class filter, cleanup)."""
    from .surface import DEFAULT_EXCLUDE_CLASSES

    kw = load_options or {}
    return read_points(cloud, area, pad=pad, exclude_classes=kw.get("exclude_classes", DEFAULT_EXCLUDE_CLASSES),
                       include_classes=kw.get("include_classes"), cleanup=kw.get("cleanup"), edits=edits,
                       to_site=getattr(surface, "file_to_site", None), surface=surface,
                       exclusion_geom=exclusion_geom, progress=progress)


def tin_for_volume(result, cloud: str, polygon: Polygon, load_options: Optional[dict] = None, surface=None,
                   edits=None, exclusion_geom=None, max_points: int = MAX_POINTS, progress=None, points=None):
    """The TIN volume of a grid result's outline and base (volume.apply_tin makes it the volume's figures).
    load_options: the point cloud's import options (class filter, cleanup); surface: the grid made from it.
    points: (N, 3) already read (read_for) over an area holding the outline and its pad: only those near the
    outline are used, and the file isn't read again."""
    polygon = getattr(result, "geometry", None) or polygon  # as the grid measured it (repaired, every part)
    pad = tin_pad(polygon, surface)
    if points is None:
        xyz = read_for(cloud, polygon, load_options, surface, edits, exclusion_geom, pad, progress)
    else:
        zone = polygon.buffer(pad, join_style=2)
        xmin, ymin, xmax, ymax = zone.bounds
        m = (points[:, 0] >= xmin) & (points[:, 0] <= xmax) & (points[:, 1] >= ymin) & (points[:, 1] <= ymax)
        xyz = points[m]
        xyz = xyz[shapely.contains_xy(zone, xyz[:, 0], xyz[:, 1])]
    return tin_volume(xyz, polygon, result.base_surface, max_points=max_points, progress=progress)
