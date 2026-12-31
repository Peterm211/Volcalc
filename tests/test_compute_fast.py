"""The faster compute paths give the same figures as the straightforward ones: exact cell coverage, the base
per cell, the TIN's point reading (early box test, partial decompression), its triangulation options and
contours of a clipped area. Run: pytest -q tests"""
from fractions import Fraction as F

import laspy
import numpy as np
import pytest
import shapely
from rasterio.transform import from_origin
from shapely.geometry import Point, Polygon, box
from shapely.geometry.polygon import orient

from volcalc.surface import Surface
from volcalc.volume import VolumeSettings, _cell_areas, compute_volume, coverage_fraction


def _surface(n=120, px=0.5, x0=500000.0, y0=4000060.0):
    yy, xx = np.mgrid[0:n, 0:n]
    z = 100 + np.clip(6 - np.hypot(xx - n / 2, yy - n / 2) * 0.15, 0, None) + 0.01 * xx
    return Surface(z.astype(float), from_origin(x0, y0, px, px), "EPSG:32618")


def _random_polys(s, k=12, seed=0):
    rng = np.random.default_rng(seed)
    b = s.bounds
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    out = [box(cx - 10.25, cy - 10.25, cx + 10.25, cy + 10.25), box(cx - 10, cy - 10, cx + 10, cy + 10)]
    for i in range(k):
        r = rng.uniform(2, 20)
        n = int(rng.integers(5, 30))
        ang = np.sort(rng.uniform(0, 2 * np.pi, n))
        rad = r * rng.uniform(0.5, 1, n)
        p = Polygon(np.c_[cx + rad * np.cos(ang), cy + rad * np.sin(ang)]).buffer(0)
        if i % 3 == 0:
            p = p.difference(Point(cx, cy).buffer(r * 0.25))
        if i % 4 == 0:
            p = p.union(Point(cx + 22, cy).buffer(2.5))
        out.append(p)
    return out


def _exact(poly, x0, x1, y0, y1):
    """Area of the polygon in a box, in exact rationals (Sutherland-Hodgman, then the shoelace)."""
    total = F(0)
    for part in shapely.get_parts(poly):
        part = orient(part, 1.0)
        for ring, sign in [(part.exterior, 1)] + [(h, 1) for h in part.interiors]:
            pts = [(F(x), F(y)) for x, y in np.asarray(ring.coords)[:-1, :2]]
            for axis, val, ge in [(0, F(x0), True), (0, F(x1), False), (1, F(y0), True), (1, F(y1), False)]:
                out = []
                for i in range(len(pts)):
                    p, q = pts[i - 1], pts[i]
                    ins = (lambda t: t[axis] >= val) if ge else (lambda t: t[axis] <= val)
                    if ins(q):
                        if not ins(p):
                            t = (val - p[axis]) / (q[axis] - p[axis])
                            out.append((p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1])))
                        out.append(q)
                    elif ins(p):
                        t = (val - p[axis]) / (q[axis] - p[axis])
                        out.append((p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1])))
                pts = out
                if not pts:
                    break
            a = F(0)
            for i in range(len(pts)):
                (xa, ya), (xb, yb) = pts[i - 1], pts[i]
                a += xa * yb - xb * ya
            total += sign * a / 2  # holes are clockwise after orient(): their signed area is negative
    return float(total)


def test_cell_areas_are_exact():
    s = _surface()
    rng = np.random.default_rng(1)
    for p in _random_polys(s, 6):
        x0 = rng.uniform(p.bounds[0], p.bounds[2], 40)
        y0 = rng.uniform(p.bounds[1], p.bounds[3], 40)
        a = _cell_areas(p, x0, x0 + 0.5, y0, y0 + 0.5)
        ref = np.array([_exact(p, x0[i], x0[i] + 0.5, y0[i], y0[i] + 0.5) for i in range(len(x0))])
        assert np.allclose(a, ref, rtol=0, atol=1e-12)


def test_coverage_matches_box_intersection():
    s = _surface()
    for p in _random_polys(s):
        win = s.crop(p.bounds, pad_cells=3)
        frac = coverage_fraction(p, win)
        X, Y = win.centers()
        boxes = shapely.box(X - 0.25, Y - 0.25, X + 0.25, Y + 0.25)
        ref = shapely.area(shapely.intersection(boxes, p)) / win.cell_area
        assert np.abs(frac - ref).max() < 1e-8
        assert frac.sum() * win.cell_area == pytest.approx(p.area, rel=1e-9)


def test_base_per_cell_is_evaluate():
    s = _surface()
    for p in _random_polys(s, 8, seed=4):
        r = compute_volume(s, p, VolumeSettings())
        inside = np.isfinite(r.base_grid)
        win = s.crop(p.bounds, pad_cells=3)
        X, Y = win.centers()
        assert np.array_equal(r.base_surface.evaluate(X[inside], Y[inside]), r.base_grid[inside])


def _reference_read(path, polygon, pad, exclude=(), cleanup=None, edits=None, to_site=None):
    """The points read_points keeps, the straightforward way (whole chunks in floats)."""
    from volcalc.cleanup import CleanupSettings, attribute_mask

    cst = CleanupSettings.from_dict(cleanup) if cleanup else None
    zone = polygon.buffer(pad, join_style=2)
    out = []
    las = laspy.read(path)
    x, y, zf = np.asarray(las.x), np.asarray(las.y), np.asarray(las.z)
    z = zf
    if to_site is not None:
        x, y, z = to_site(x, y, zf)
    m = shapely.contains_xy(zone, x, y)
    cls = np.asarray(las.classification, int)
    if edits is not None:
        cls = edits.classes(0, cls)
        if edits.alive(0, len(cls)) is not None:
            m &= edits.alive(0, len(cls))
    if exclude:
        m &= ~np.isin(cls, list(exclude))
    if cst is not None and cst.filters_points:
        m &= attribute_mask(las.points, cst, zf)
    out.append(np.column_stack([x[m], y[m], z[m]]))
    return np.vstack(out)


@pytest.mark.parametrize("fmt", [1, 7])
def test_tin_reading_keeps_the_same_points(tmp_path, fmt):
    from volcalc.pcedit import PointEdits
    from volcalc.tin import read_points

    rng = np.random.default_rng(fmt)
    n = 30_000
    hdr = laspy.LasHeader(point_format=fmt, version="1.4" if fmt >= 6 else "1.2")
    hdr.scales, hdr.offsets = [0.001] * 3, [500000.0, 4000000.0, 0.0]
    las = laspy.LasData(hdr)
    las.x = 500000 + rng.uniform(0, 60, n)
    las.y = 4000000 + rng.uniform(0, 60, n)
    las.z = rng.uniform(100, 110, n)
    las.classification = rng.choice([1, 2, 7], n).astype(np.uint8)
    las.intensity = rng.integers(0, 1000, n).astype(np.uint16)
    las.return_number = np.ones(n, np.uint8)
    las.number_of_returns = rng.choice([1, 2], n).astype(np.uint8)
    path = str(tmp_path / f"p{fmt}.laz")
    las.write(path)
    poly = Point(500030, 4000030).buffer(15, 16)
    ed = PointEdits(path, n)
    ed.delete(np.arange(0, n, 7))
    ed.set_class(np.arange(3, n, 11), 7)
    cases = [dict(), dict(exclude=(7,)), dict(edits=ed, exclude=(7,)),
             dict(cleanup={"returns": "last", "intensity_min": 200, "z_max": 108.0}),
             dict(to_site=lambda x, y, z: (x + 1.5, y - 2.0, z * 0.3048), cleanup={"z_min": 102.0})]
    for kw in cases:
        ref = _reference_read(path, poly, 0.6, **kw)
        got = read_points(path, poly, pad=0.6, exclude_classes=kw.get("exclude", ()), cleanup=kw.get("cleanup"),
                          edits=kw.get("edits"), to_site=kw.get("to_site"), chunk_size=7_000)
        assert got.shape == ref.shape and np.array_equal(got, ref), kw


def test_fast_triangulation_is_the_same():
    from scipy.spatial import Delaunay

    from volcalc.tin import _delaunay

    rng = np.random.default_rng(2)
    xy = np.round(rng.uniform(0, 50, (60_000, 2)), 3)  # quantized like LAS coordinates
    xy = np.vstack([xy, np.c_[np.arange(0, 50, 0.5), np.zeros(100)]])  # and a row of collinear points

    def key(t):
        t = np.sort(t, axis=1).astype(np.int64)
        return np.sort((t[:, 0] * 1_000_003 + t[:, 1]) * 1_000_003 + t[:, 2])

    assert np.array_equal(key(_delaunay(xy).simplices), key(Delaunay(xy).simplices))


def test_clipped_contours_are_the_crop_of_the_whole():
    from volcalc.contours import ContourSettings, contour_grid, generate

    s = _surface(400, px=0.1)
    b = s.bounds
    clip = Point((b[0] + b[2]) / 2, (b[1] + b[3]) / 2).buffer(9)
    for cells in (4_000_000, 20_000):  # as is, and averaged down
        z, tr = contour_grid(s, cells)
        whole = Surface(z, tr, s.crs).crop(clip.bounds, pad_cells=3)
        zc, trc = contour_grid(s, cells, clip_bounds=clip.bounds)
        assert trc == whole.transform and np.array_equal(zc, whole.z, equal_nan=True)
        lines, _iv = generate(s, ContourSettings(), clip=clip, max_cells=cells)
        assert lines
