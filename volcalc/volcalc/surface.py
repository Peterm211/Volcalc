"""Surface model: a regular, north-up elevation grid built from a DEM or a LiDAR point cloud.

Everything downstream (base surfaces, volume integration, display) works on this grid,
so DEMs and point clouds go through exactly the same volume math.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

import numpy as np
from affine import Affine
from scipy import ndimage
from scipy.interpolate import LinearNDInterpolator, griddata

# ASPRS classes dropped by default: 7 = low noise, 18 = high noise
DEFAULT_EXCLUDE_CLASSES = (7, 18)
GRID_STATISTICS = ("mean", "max", "min", "median", "tin")
POINT_CLOUD_EXT = {".las", ".laz"}

ProgressFn = Optional[Callable[[str, float], None]]


@dataclass
class Surface:
    z: np.ndarray  # (rows, cols) float64, NaN = no data, row 0 = top (max y)
    transform: Affine  # pixel corner (col, row) -> map (x, y)
    crs: object = None  # pyproj.CRS or None
    source: str = ""
    kind: str = "dem"  # "dem" | "pointcloud"
    display_xyz: Optional[np.ndarray] = None  # subsampled points for 3D display
    display_rgb: Optional[np.ndarray] = None  # uint8 (N, 3)
    info: dict = field(default_factory=dict)
    intensity: Optional[np.ndarray] = None  # point clouds: mean LiDAR intensity per cell (NaN = no points)
    display_intensity: Optional[np.ndarray] = None  # per display point (float32), for 3D colouring
    display_class: Optional[np.ndarray] = None  # per display point (uint8 ASPRS class)
    filled_mask: Optional[np.ndarray] = None  # True where the elevation was interpolated across a gap
    rgb: Optional[np.ndarray] = None  # point clouds with colour: mean RGB per cell, uint8 (rows, cols, 4); alpha 0 = no points

    def __post_init__(self):
        t = self.transform
        if abs(t.b) > 1e-12 or abs(t.d) > 1e-12:
            raise ValueError("Rotated rasters are not supported; please resample to north-up.")
        if t.e > 0:  # south-up -> flip to north-up
            self.z = self.z[::-1].copy()
            if self.intensity is not None:
                self.intensity = self.intensity[::-1].copy()
            if self.filled_mask is not None:
                self.filled_mask = self.filled_mask[::-1].copy()
            if self.rgb is not None:
                self.rgb = self.rgb[::-1].copy()
            rows = self.z.shape[0]
            self.transform = Affine(t.a, 0, t.c, 0, -t.e, t.f + t.e * rows)

    # ------------------------------------------------------------------ geometry
    @property
    def shape(self):
        return self.z.shape

    @property
    def dx(self) -> float:
        return abs(self.transform.a)

    @property
    def dy(self) -> float:
        return abs(self.transform.e)

    @property
    def cell_area(self) -> float:
        return self.dx * self.dy

    @property
    def bounds(self):
        rows, cols = self.z.shape
        x0, y1 = self.transform.c, self.transform.f
        return (x0, y1 - rows * self.dy, x0 + cols * self.dx, y1)

    def centers(self):
        rows, cols = self.z.shape
        xs = self.transform.c + (np.arange(cols) + 0.5) * self.dx
        ys = self.transform.f - (np.arange(rows) + 0.5) * self.dy
        return np.meshgrid(xs, ys)

    def xy_to_rc(self, x, y):
        """Fractional (row, col) of map coordinates, measured from cell centers."""
        col = (np.asarray(x, float) - self.transform.c) / self.dx - 0.5
        row = (self.transform.f - np.asarray(y, float)) / self.dy - 0.5
        return row, col

    def crop(self, bounds, pad_cells: int = 3) -> "Surface":
        xmin, ymin, xmax, ymax = bounds
        rows, cols = self.z.shape
        c0 = max(int(math.floor((xmin - self.transform.c) / self.dx)) - pad_cells, 0)
        c1 = min(int(math.ceil((xmax - self.transform.c) / self.dx)) + pad_cells, cols)
        r0 = max(int(math.floor((self.transform.f - ymax) / self.dy)) - pad_cells, 0)
        r1 = min(int(math.ceil((self.transform.f - ymin) / self.dy)) + pad_cells, rows)
        if c1 <= c0 or r1 <= r0:
            raise ValueError("Polygon does not overlap the surface.")
        t = self.transform @ Affine.translation(c0, r0)
        return Surface(self.z[r0:r1, c0:c1].copy(), t, self.crs, self.source, self.kind, info=self.info)

    # ------------------------------------------------------------------ sampling
    def _bilinear_arrays(self):
        """(z with voids zeroed, validity as float), cached - the grid is never modified in place."""
        c = self.__dict__.get("_bilin")
        if c is None or c[0].shape != self.z.shape:
            valid = np.isfinite(self.z)
            c = (np.where(valid, self.z, 0.0), valid.astype(float))
            self.__dict__["_bilin"] = c
        return c

    def sample_fast(self, x, y) -> np.ndarray:
        """Bilinear elevation; NaN outside the grid or in voids. No fallbacks, so it is fast."""
        x = np.atleast_1d(np.asarray(x, float))
        y = np.atleast_1d(np.asarray(y, float))
        z0, vf = self._bilinear_arrays()
        row, col = self.xy_to_rc(x, y)
        num = ndimage.map_coordinates(z0, [row, col], order=1, mode="constant", cval=0.0)
        den = ndimage.map_coordinates(vf, [row, col], order=1, mode="constant", cval=0.0)
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where(den > 0.5, num / den, np.nan)

    def sample(self, x, y, radius: float = 0.0) -> np.ndarray:
        """Elevation at map points. radius=0 -> bilinear; radius>0 -> median of cells within radius."""
        x = np.atleast_1d(np.asarray(x, float))
        y = np.atleast_1d(np.asarray(y, float))
        valid = np.isfinite(self.z)
        if radius <= 0:
            row, col = self.xy_to_rc(x, y)
            z0, vf = self._bilinear_arrays()
            num = ndimage.map_coordinates(z0, [row, col], order=1, mode="nearest")
            den = ndimage.map_coordinates(vf, [row, col], order=1, mode="nearest")
            with np.errstate(invalid="ignore", divide="ignore"):
                out = np.where(den > 1e-6, num / den, np.nan)
        else:
            out = np.full(x.shape, np.nan)
            rr = int(math.ceil(radius / min(self.dx, self.dy)))
            for i, (xi, yi) in enumerate(zip(x, y)):
                row, col = self.xy_to_rc(xi, yi)
                r, c = int(round(float(row))), int(round(float(col)))
                r0, r1 = max(r - rr, 0), min(r + rr + 1, self.z.shape[0])
                c0, c1 = max(c - rr, 0), min(c + rr + 1, self.z.shape[1])
                if r1 <= r0 or c1 <= c0:
                    continue
                win = self.z[r0:r1, c0:c1]
                gy, gx = np.mgrid[r0:r1, c0:c1]
                d2 = ((gx - col) * self.dx) ** 2 + ((gy - row) * self.dy) ** 2
                vals = win[(d2 <= radius**2) & np.isfinite(win)]
                if vals.size:
                    out[i] = np.median(vals)
        # points still missing (e.g. landed in a void): nearest valid value
        miss = ~np.isfinite(out)
        if miss.any() and valid.any():
            row, col = self.xy_to_rc(x[miss], y[miss])
            vr, vc = np.nonzero(valid)
            for j, (r, c) in enumerate(zip(np.atleast_1d(row), np.atleast_1d(col))):
                k = np.argmin((vr - r) ** 2 + (vc - c) ** 2)
                out[np.flatnonzero(miss)[j]] = self.z[vr[k], vc[k]]
        return out

    def display_grid(self, max_cells: int = 1_000_000):
        """Decimated copy of the grid for fast display. Returns (z, transform)."""
        rows, cols = self.z.shape
        step = max(1, int(math.ceil(math.sqrt(rows * cols / max_cells))))
        if step == 1:
            return self.z, self.transform
        return self.z[::step, ::step], self.transform @ Affine.scale(step)


# ---------------------------------------------------------------------- void filling
_TILE = 256  # core size of the tiles used for small gaps
_SMALL_GAP = 32  # gaps whose bounding box fits in this many cells are filled tile-by-tile
_PAIRS = (((-1, 0), (1, 0)), ((0, -1), (0, 1)), ((-1, -1), (1, 1)), ((-1, 1), (1, -1)))


def _shift(a, dr, dc, fill):
    """a shifted so out[r, c] = a[r + dr, c + dc] (out-of-range -> fill)."""
    out = np.full_like(a, fill)
    rows, cols = a.shape
    rs, re_ = max(0, -dr), min(rows, rows - dr)
    cs, ce = max(0, -dc), min(cols, cols - dc)
    out[rs:re_, cs:ce] = a[rs + dr:re_ + dr, cs + dc:ce + dc]
    return out


def _interp_cells(z, valid, targets, r0, r1, c0, c1):
    """Linear (TIN) interpolation of target cells inside window [r0:r1, c0:c1] from the valid cells
    that border the gaps in that window; nearest value where the TIN does not reach."""
    win_valid = valid[r0:r1, c0:c1]
    gaps = ~win_valid & np.isnan(z[r0:r1, c0:c1])
    ring = ndimage.binary_dilation(gaps, iterations=2) & win_valid
    src = np.argwhere(ring)
    if len(src) < 3:
        src = np.argwhere(win_valid)
    if len(src) == 0:
        return np.full(len(targets), np.nan)
    vals = z[r0:r1, c0:c1][src[:, 0], src[:, 1]]
    tgt = targets - np.array([r0, c0])
    out = np.full(len(tgt), np.nan)
    if len(src) >= 3:
        try:
            out = griddata(src, vals, tgt, method="linear")
        except Exception:  # noqa: BLE001 - collinear sources
            pass
    miss = np.isnan(out)
    if miss.any():
        out[miss] = griddata(src, vals, tgt[miss], method="nearest")
    return out


def _line_fill(z, valid, target, max_span):
    """Linear interpolation across gaps along rows and columns (vectorised, exact on a plane).

    Each target cell gets the value interpolated between the nearest valid cells on either side, in
    the row and in the column; the two are averaged with weight 1/span^2 so the shorter crossing
    dominates. Returns (values grid, mask of cells that could be filled).
    """
    num = np.zeros(z.shape)
    wsum = np.zeros(z.shape)
    tr0, tc0 = np.nonzero(target)
    for axis in (1, 0):
        n = z.shape[axis]
        ar = np.arange(n).reshape((1, n) if axis == 1 else (n, 1))
        left = np.maximum.accumulate(np.where(valid, ar, -1), axis=axis)
        right = np.flip(np.minimum.accumulate(np.flip(np.where(valid, ar, n), axis), axis=axis), axis)
        lo, hi = left[tr0, tc0], right[tr0, tc0]
        ok = (lo >= 0) & (hi < n) & (hi - lo <= max_span)
        tr, tc, lo, hi = tr0[ok], tc0[ok], lo[ok], hi[ok]
        pos = tc if axis == 1 else tr
        zl = z[tr, lo] if axis == 1 else z[lo, tc]
        zh = z[tr, hi] if axis == 1 else z[hi, tc]
        span = (hi - lo).astype(float)
        w = 1.0 / span**2
        num[tr, tc] += (zl + (zh - zl) * (pos - lo) / span) * w
        wsum[tr, tc] += w
    filled = target & (wsum > 0)
    vals = np.full(z.shape, np.nan)
    vals[filled] = num[filled] / wsum[filled]
    return vals, filled


def fill_voids(z: np.ndarray, where: Optional[np.ndarray] = None,
               progress: ProgressFn = None) -> tuple[np.ndarray, int]:
    """Fill NaN cells by linear (TIN) interpolation from the surrounding valid cells.

    Only cells flagged in `where` are filled (all NaN cells if None). Returns (filled_copy, n_filled).

    Done in passes so it is fast, memory stays small and progress can be reported at any grid size:
      1. isolated single empty cells (cells that simply caught no points) get the mean of their
         opposite-neighbour pairs - exact on a plane, like linear interpolation;
      2. other small gaps are interpolated linearly across the gap along rows and columns (vectorised);
      3. large gaps (real dropouts) are triangulated one at a time from their own surroundings, and any
         leftover cells are triangulated tile by tile.
    """
    out = z.copy()
    nan = ~np.isfinite(z)
    target = nan if where is None else (nan & where)
    n_total = int(target.sum())
    if n_total == 0:
        return out, 0
    valid = ~nan
    if valid.sum() < 3:
        return out, 0
    done = 0

    def report(msg):
        if progress:
            progress(f"{msg} ({done:,} / {n_total:,} cells)", done / n_total)

    # 1. isolated single cells: all 8 neighbours valid (8-connected component of size 1)
    lab, n_lab = ndimage.label(target, structure=np.ones((3, 3)))
    sizes = np.bincount(lab.ravel(), minlength=n_lab + 1)
    single = target & (sizes[lab] == 1)
    if single.any():
        zv = np.where(valid, z, 0.0)
        acc = np.zeros_like(z)
        npair = np.zeros(z.shape)
        for (a, b) in _PAIRS:
            va = _shift(valid, a[0], a[1], False)
            vb = _shift(valid, b[0], b[1], False)
            ok = va & vb
            acc += np.where(ok, (_shift(zv, a[0], a[1], 0.0) + _shift(zv, b[0], b[1], 0.0)) / 2, 0.0)
            npair += ok
        good = single & (npair > 0)
        out[good] = acc[good] / npair[good]
        done += int(good.sum())
        report("Filling single-cell gaps")
        # cells without a complete pair (edge of the grid) fall through to the general passes
        target = target & ~good

    if target.any():
        objs = ndimage.find_objects(np.where(target, lab, 0))
        rows, cols = z.shape
        small_by_tile: dict = {}
        large = []
        for k, sl in enumerate(objs, start=1):
            if sl is None:
                continue
            h, w = sl[0].stop - sl[0].start, sl[1].stop - sl[1].start
            if h <= _SMALL_GAP and w <= _SMALL_GAP:
                small_by_tile.setdefault((sl[0].start // _TILE, sl[1].start // _TILE), []).append((k, sl))
            else:
                large.append((k, sl))
        margin = _SMALL_GAP + 3

        # 2. small gaps: linear interpolation across the gap along rows and columns
        if small_by_tile:
            small_labels = np.array([k for comps in small_by_tile.values() for k, _ in comps])
            small_mask = target & np.isin(lab, small_labels)
            vals, ok = _line_fill(z, valid, small_mask, max_span=_SMALL_GAP + 1)
            out[ok] = vals[ok]
            done += int(ok.sum())
            report("Filling small gaps")
            target = target & ~ok
            # whatever the line pass could not reach (e.g. at the grid edge) is triangulated per tile
            left = set(np.unique(lab[target & small_mask]).tolist()) - {0}
            small_by_tile = {t: [(k, sl) for k, sl in comps if k in left] for t, comps in small_by_tile.items()}
            small_by_tile = {t: c for t, c in small_by_tile.items() if c}

        # 2b. leftover small gaps, tile by tile
        for n_t, ((tr, tc), comps) in enumerate(sorted(small_by_tile.items()), 1):
            r0, c0 = max(tr * _TILE - margin, 0), max(tc * _TILE - margin, 0)
            r1, c1 = min((tr + 1) * _TILE + margin, rows), min((tc + 1) * _TILE + margin, cols)
            labels = np.array([k for k, _ in comps])
            win_lab = lab[r0:r1, c0:c1]
            sel = np.isin(win_lab, labels) & target[r0:r1, c0:c1]
            tgt = np.argwhere(sel) + np.array([r0, c0])
            vals = _interp_cells(z, valid, tgt, r0, r1, c0, c1)
            out[tgt[:, 0], tgt[:, 1]] = vals
            done += len(tgt)
            if n_t % 4 == 0 or n_t == len(small_by_tile):
                report("Filling gaps")

        # 3. large gaps, one at a time
        for k, sl in large:
            pad = 3
            r0, r1 = max(sl[0].start - pad, 0), min(sl[0].stop + pad, rows)
            c0, c1 = max(sl[1].start - pad, 0), min(sl[1].stop + pad, cols)
            sel = (lab[r0:r1, c0:c1] == k) & target[r0:r1, c0:c1]
            tgt = np.argwhere(sel) + np.array([r0, c0])
            out[tgt[:, 0], tgt[:, 1]] = _interp_cells(z, valid, tgt, r0, r1, c0, c1)
            done += len(tgt)
            report("Filling large gaps")
    return out, n_total


# ---------------------------------------------------------------------- loaders
def load_surface(path: str, **kwargs) -> Surface:
    ext = os.path.splitext(path)[1].lower()
    if ext in POINT_CLOUD_EXT:
        return load_point_cloud(path, **kwargs)
    dem_kwargs = {k: v for k, v in kwargs.items() if k in ("band", "progress")}
    return load_dem(path, **dem_kwargs)


def load_dem(path: str, band: int = 1, progress: ProgressFn = None) -> Surface:
    import rasterio
    from pyproj import CRS

    if progress:
        progress("Reading DEM", 0.1)
    with rasterio.open(path) as ds:
        z = ds.read(band, masked=True).astype("float64").filled(np.nan)
        transform = ds.transform
        crs = CRS.from_wkt(ds.crs.to_wkt()) if ds.crs else None
    surf = Surface(z, transform, crs, source=path, kind="dem")
    surf.info = {"cells": int(z.size), "valid_cells": int(np.isfinite(z).sum()), "resolution": surf.dx}
    if progress:
        progress("DEM loaded", 1.0)
    return surf


def _nice_resolution(r: float) -> float:
    if r <= 0 or not math.isfinite(r):
        return 1.0
    exp = math.floor(math.log10(r))
    cands = [m * 10**e for e in (exp - 1, exp, exp + 1) for m in (1, 2, 2.5, 5)]
    return min(cands, key=lambda c: abs(math.log(c / r)))


def estimate_resolution(n_points: int, bounds) -> float:
    """~2 points per cell on average, rounded to a nice number."""
    area = max((bounds[2] - bounds[0]) * (bounds[3] - bounds[1]), 1e-9)
    spacing = math.sqrt(area / max(n_points, 1))
    return _nice_resolution(spacing * 1.5)


def load_point_cloud(
    path: str,
    resolution: Optional[float] = None,
    statistic: str = "mean",
    exclude_classes: Iterable[int] = DEFAULT_EXCLUDE_CLASSES,
    include_classes: Optional[Iterable[int]] = None,
    fill_gaps: bool = True,
    max_display_points: int = 1_500_000,
    chunk_size: int = 5_000_000,
    progress: ProgressFn = None,
) -> Surface:
    """Grid a LAS/LAZ point cloud into a Surface.

    statistic: 'mean' (default, good for stockpile surfaces), 'max', 'min', 'median',
               or 'tin' (Delaunay of all filtered points sampled at cell centres).
    Gaps inside the data are filled by linear interpolation when fill_gaps=True;
    the number of filled cells is recorded in info['filled_cells'].
    """
    import laspy

    if statistic not in GRID_STATISTICS:
        raise ValueError(f"statistic must be one of {GRID_STATISTICS}")
    exclude = set(int(c) for c in (exclude_classes or ()))
    include = set(int(c) for c in include_classes) if include_classes else None

    with laspy.open(path) as reader:
        hdr = reader.header
        n_total = int(hdr.point_count)
        try:
            crs = hdr.parse_crs()
        except Exception:  # noqa: BLE001
            crs = None
        hb = (hdr.mins[0], hdr.mins[1], hdr.maxs[0], hdr.maxs[1])
        res = float(resolution) if resolution else estimate_resolution(n_total, hb)
        x0 = math.floor(hb[0] / res) * res
        ytop = math.ceil(hb[3] / res) * res
        if ytop <= hb[3]:
            ytop += res
        cols = int(math.ceil((hb[2] - x0) / res)) + 1
        rows = int(math.ceil((ytop - hb[1]) / res)) + 1
        if rows * cols > 400_000_000:
            raise MemoryError(f"Grid would be {rows}x{cols}; choose a coarser resolution.")

        need_all = statistic in ("median", "tin")
        ssum = np.zeros(rows * cols)
        cnt = np.zeros(rows * cols, dtype=np.int64)
        zmax = np.full(rows * cols, -np.inf)
        zmin = np.full(rows * cols, np.inf)
        keep_xyz = []
        has_int = "intensity" in set(hdr.point_format.dimension_names)
        isum = np.zeros(rows * cols) if has_int else None
        icnt = np.zeros(rows * cols, dtype=np.int64) if has_int else None
        disp_xyz, disp_rgb, disp_int, disp_cls = [], [], [], []
        names = set(hdr.point_format.dimension_names)
        rgb_real = {"red", "green", "blue"} <= names
        csum = np.zeros((3, rows * cols)) if rgb_real else None  # colour image (2D map symbology)
        ccnt = np.zeros(rows * cols, dtype=np.int64) if rgb_real else None
        cmax = 0.0
        class_counts: dict[int, int] = {}
        p_disp = min(1.0, max_display_points / max(n_total, 1))
        rng = np.random.default_rng(0)
        done = 0

        for chunk in reader.chunk_iterator(chunk_size):
            x = np.asarray(chunk.x, float)
            y = np.asarray(chunk.y, float)
            z = np.asarray(chunk.z, float)
            cls = np.asarray(chunk.classification, int)
            u, c = np.unique(cls, return_counts=True)
            for ui, ci in zip(u, c):
                class_counts[int(ui)] = class_counts.get(int(ui), 0) + int(ci)
            m = ~np.isin(cls, list(exclude)) if exclude else np.ones(len(x), bool)
            if include is not None:
                m &= np.isin(cls, list(include))
            x, y, z = x[m], y[m], z[m]
            col = np.clip(((x - x0) / res).astype(np.int64), 0, cols - 1)
            row = np.clip(((ytop - y) / res).astype(np.int64), 0, rows - 1)
            idx = row * cols + col
            if has_int:  # intensity image (used to find survey targets)
                isum += np.bincount(idx, weights=np.asarray(chunk.intensity, float)[m], minlength=rows * cols)
                icnt += np.bincount(idx, minlength=rows * cols)
            if rgb_real:
                for k, ch in enumerate((chunk.red, chunk.green, chunk.blue)):
                    v = np.asarray(ch, float)[m]
                    if v.size:
                        cmax = max(cmax, float(v.max()))
                    csum[k] += np.bincount(idx, weights=v, minlength=rows * cols)
                ccnt += np.bincount(idx, minlength=rows * cols)
            if need_all:
                keep_xyz.append(np.column_stack([x, y, z]))
            else:
                ssum += np.bincount(idx, weights=z, minlength=rows * cols)
                cnt += np.bincount(idx, minlength=rows * cols)
                np.maximum.at(zmax, idx, z)
                np.minimum.at(zmin, idx, z)
            # display subset
            sel = rng.random(len(x)) < p_disp
            if sel.any():
                disp_xyz.append(np.column_stack([x[sel], y[sel], z[sel]]))
                disp_rgb.append(_point_colors(chunk, m, sel))
                if has_int:
                    disp_int.append(np.asarray(chunk.intensity, np.float32)[m][sel])
                disp_cls.append(np.asarray(chunk.classification, np.uint8)[m][sel])
            done += len(m)
            if progress:
                progress(f"Reading points {done:,}/{n_total:,}", 0.8 * done / max(n_total, 1))

    if need_all:
        pts = np.vstack(keep_xyz) if keep_xyz else np.empty((0, 3))
        grid = np.full(rows * cols, np.nan)
        if statistic == "median":
            col = np.clip(((pts[:, 0] - x0) / res).astype(np.int64), 0, cols - 1)
            row = np.clip(((ytop - pts[:, 1]) / res).astype(np.int64), 0, rows - 1)
            idx = row * cols + col
            order = np.lexsort((pts[:, 2], idx))
            idx_s, z_s = idx[order], pts[order, 2]
            uniq, start, counts = np.unique(idx_s, return_index=True, return_counts=True)
            lo = z_s[start + (counts - 1) // 2]
            hi = z_s[start + counts // 2]
            grid[uniq] = 0.5 * (lo + hi)
            z_grid = grid.reshape(rows, cols)
        else:  # tin
            if progress:
                progress("Triangulating points (TIN)", 0.85)
            if len(pts) > 15_000_000:
                raise MemoryError("TIN gridding of >15M points is impractical; use 'mean' or crop the cloud.")
            xs = x0 + (np.arange(cols) + 0.5) * res
            ys = ytop - (np.arange(rows) + 0.5) * res
            gx, gy = np.meshgrid(xs, ys)
            interp = LinearNDInterpolator(pts[:, :2], pts[:, 2])
            z_grid = interp(gx, gy)
            # cells with no point nearby stay NaN (TIN would otherwise bridge huge gaps)
            col = np.clip(((pts[:, 0] - x0) / res).astype(np.int64), 0, cols - 1)
            row = np.clip(((ytop - pts[:, 1]) / res).astype(np.int64), 0, rows - 1)
            has = np.zeros(rows * cols, bool)
            has[row * cols + col] = True
            near = ndimage.binary_dilation(has.reshape(rows, cols), iterations=2)
            z_grid[~near] = np.nan
        n_used = len(pts)
    else:
        with np.errstate(invalid="ignore", divide="ignore"):
            if statistic == "mean":
                g = ssum / cnt
            elif statistic == "max":
                g = zmax
            else:
                g = zmin
        g = np.where(cnt > 0, g, np.nan)
        z_grid = g.reshape(rows, cols)
        n_used = int(cnt.sum())

    filled = 0
    filled_mask = None
    if fill_gaps:
        if progress:
            progress("Finding gaps", 0.90)
        # only fill holes that are enclosed by data (not the outside of an irregular footprint)
        has = np.isfinite(z_grid)
        closed = ndimage.binary_closing(has, structure=np.ones((3, 3)), iterations=3)
        holes = ndimage.binary_fill_holes(closed) & ~has
        gap_prog = (lambda m, f: progress(m, 0.91 + 0.08 * f)) if progress else None
        z_grid, filled = fill_voids(z_grid, where=holes, progress=gap_prog)
        filled_mask = holes & np.isfinite(z_grid)

    intensity = None
    if has_int and icnt.any():
        with np.errstate(invalid="ignore", divide="ignore"):
            intensity = np.where(icnt > 0, isum / np.maximum(icnt, 1), np.nan).reshape(rows, cols).astype(np.float32)

    rgb_grid = None
    if rgb_real and cmax > 0 and ccnt.any():
        scale = 1 / 256.0 if cmax > 255 else 1.0  # 16-bit colour (LAS spec) or 8-bit stored as-is
        rgb_grid = np.zeros((rows * cols, 4), np.uint8)
        has_c = ccnt > 0
        for k in range(3):
            rgb_grid[has_c, k] = np.clip(csum[k][has_c] / ccnt[has_c] * scale, 0, 255).astype(np.uint8)
        rgb_grid[has_c, 3] = 255
        rgb_grid = rgb_grid.reshape(rows, cols, 4)
        del csum

    transform = Affine(res, 0, x0, 0, -res, ytop)
    surf = Surface(z_grid, transform, crs, source=path, kind="pointcloud", intensity=intensity,
                   filled_mask=filled_mask, rgb=rgb_grid)
    surf.display_xyz = np.vstack(disp_xyz) if disp_xyz else None
    surf.display_rgb = np.vstack(disp_rgb) if disp_rgb else None
    surf.display_intensity = np.concatenate(disp_int) if disp_int else None
    surf.display_class = np.concatenate(disp_cls) if disp_cls else None
    surf.info = {
        "points_total": n_total,
        "points_used": n_used,
        "class_counts": dict(sorted(class_counts.items())),
        "excluded_classes": sorted(exclude),
        "included_classes": sorted(include) if include else None,
        "resolution": res,
        "statistic": statistic,
        "filled_cells": filled,
        "valid_cells": int(np.isfinite(z_grid).sum()),
        "display_rgb_source": ("rgb" if rgb_real and surf.display_rgb is not None and surf.display_rgb.any()
                               else "intensity" if has_int else "none"),
    }
    if progress:
        progress("Point cloud gridded", 1.0)
    return surf


def _point_colors(chunk, mask, sel) -> np.ndarray:
    names = set(chunk.point_format.dimension_names)
    if {"red", "green", "blue"} <= names:
        rgb = np.column_stack([np.asarray(chunk.red), np.asarray(chunk.green), np.asarray(chunk.blue)])[mask][sel]
        if rgb.max(initial=0) > 255:
            rgb = rgb / 256.0
        if rgb.max(initial=0) > 0:
            return np.clip(rgb, 0, 255).astype(np.uint8)
    if "intensity" in names:
        it = np.asarray(chunk.intensity, float)[mask][sel]
        if it.size and it.max() > 0:
            lo, hi = np.percentile(it, [2, 98])
            g = np.clip((it - lo) / max(hi - lo, 1e-9), 0, 1) * 200 + 40
            return np.repeat(g[:, None], 3, axis=1).astype(np.uint8)
    n = int(sel.sum())
    return np.full((n, 3), 160, np.uint8)


def hillshade_rgb(z: np.ndarray, transform, colour: bool = False) -> np.ndarray:
    """RGB (0-1) hillshade of a grid, as drawn on the 2D map: grey, or tinted by elevation (colour=True).
    NaN cells are filled with the minimum; mask them yourself."""
    from matplotlib.colors import LightSource

    valid = np.isfinite(z)
    zf = np.where(valid, z, np.nanmin(z) if valid.any() else 0)
    ls = LightSource(azdeg=315, altdeg=45)
    if colour:
        import matplotlib

        return ls.shade(zf, cmap=matplotlib.colormaps["gist_earth"], blend_mode="soft", vert_exag=1.0,
                        dx=abs(transform.a), dy=abs(transform.e))[..., :3]
    hs = ls.hillshade(zf, vert_exag=1.0, dx=abs(transform.a), dy=abs(transform.e))
    return np.repeat((0.15 + 0.75 * hs)[..., None], 3, axis=2)
