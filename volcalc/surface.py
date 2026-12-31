"""Surface model: a regular, north-up elevation grid built from a DEM or a LiDAR point cloud.

Everything downstream (base surfaces, volume integration, display) works on this grid,
so DEMs and point clouds go through exactly the same volume math.
"""
from __future__ import annotations

import math
import os
import sys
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
    display_index: Optional[np.ndarray] = None  # per display point: its index in the file (point edits)
    filled_mask: Optional[np.ndarray] = None  # True where the elevation was interpolated across a gap
    rgb: Optional[np.ndarray] = None  # point clouds with colour: mean RGB per cell, uint8 (rows, cols, 4); alpha 0 = no points
    removed_mask: Optional[np.ndarray] = None  # True where cleanup removed noise or an object (then interpolated)
    ortho: Optional[np.ndarray] = None  # orthophoto, uint8 (r, c, 4) on its own north-up grid (alpha 0 = none)
    ortho_transform: Optional[Affine] = None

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
            if self.removed_mask is not None:
                self.removed_mask = self.removed_mask[::-1].copy()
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
        rm = self.removed_mask[r0:r1, c0:c1].copy() if self.removed_mask is not None else None
        return Surface(self.z[r0:r1, c0:c1].copy(), t, self.crs, self.source, self.kind, info=self.info,
                       removed_mask=rm, ortho=self.ortho, ortho_transform=self.ortho_transform)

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
    tr0, tc0 = np.nonzero(target)
    # sums per target cell (not whole grids): the same additions in the same order
    num = np.zeros(len(tr0))
    wsum = np.zeros(len(tr0))
    it = np.int32 if max(z.shape) < 2**31 - 1 else np.int64
    for axis in (1, 0):
        n = z.shape[axis]
        ar = np.arange(n, dtype=it).reshape((1, n) if axis == 1 else (n, 1))
        left = np.maximum.accumulate(np.where(valid, ar, it(-1)), axis=axis)
        lo = left[tr0, tc0].astype(np.int64)
        del left
        right = np.flip(np.minimum.accumulate(np.flip(np.where(valid, ar, it(n)), axis), axis=axis), axis)
        hi = right[tr0, tc0].astype(np.int64)
        del right
        ok = (lo >= 0) & (hi < n) & (hi - lo <= max_span)
        k = np.flatnonzero(ok)
        tr, tc, lo, hi = tr0[k], tc0[k], lo[k], hi[k]
        pos = tc if axis == 1 else tr
        zl = z[tr, lo] if axis == 1 else z[lo, tc]
        zh = z[tr, hi] if axis == 1 else z[hi, tc]
        span = (hi - lo).astype(float)
        w = 1.0 / span**2
        num[k] += (zl + (zh - zl) * (pos - lo) / span) * w
        wsum[k] += w
    good = wsum > 0
    filled = np.zeros(z.shape, bool)
    filled[tr0[good], tc0[good]] = True
    vals = np.full(z.shape, np.nan)
    vals[tr0[good], tc0[good]] = num[good] / wsum[good]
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
    single = target & (sizes == 1)[lab]
    if single.any():
        # only at the single cells themselves (not shifted copies of the whole grid): same sums, same order
        sr, sc = np.nonzero(single)
        rows_, cols_ = z.shape
        acc = np.zeros(len(sr), dtype=z.dtype)
        npair = np.zeros(len(sr))
        for (a, b) in _PAIRS:
            ra, ca, rb, cb = sr + a[0], sc + a[1], sr + b[0], sc + b[1]
            inside = ((ra >= 0) & (ra < rows_) & (ca >= 0) & (ca < cols_)
                      & (rb >= 0) & (rb < rows_) & (cb >= 0) & (cb < cols_))
            ok = np.zeros(len(sr), bool)
            ii = np.flatnonzero(inside)
            ok[ii] = valid[ra[ii], ca[ii]] & valid[rb[ii], cb[ii]]
            jj = np.flatnonzero(ok)
            acc[jj] += (z[ra[jj], ca[jj]] + z[rb[jj], cb[jj]]) / 2
            npair += ok
        g = npair > 0
        out[sr[g], sc[g]] = acc[g] / npair[g]
        good = np.zeros(z.shape, bool)
        good[sr[g], sc[g]] = True
        done += int(g.sum())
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
            is_small = np.zeros(n_lab + 1, bool)  # by label: a lookup, not np.isin over the whole grid
            is_small[small_labels] = True
            small_mask = target & is_small[lab]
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
    dem_kwargs = {k: v for k, v in kwargs.items() if k in ("band", "progress", "cleanup", "crs")}
    return load_dem(path, **dem_kwargs)


def _defined_crs(file_crs, crs, info: dict):
    """The coordinate system to use: the one defined (load option `crs`) over the file's own. Notes both."""
    if not crs:
        return file_crs
    from .crs import NONE, parse

    info["file_crs"] = file_crs.name if file_crs is not None else None
    info["crs_defined"] = True
    return None if crs == NONE else parse(crs)


def local_projected(crs, bounds):
    """For a latitude / longitude coordinate system: (the UTM zone at the middle of `bounds` on the same datum,
    a Transformer lon/lat -> that UTM, always x/y), the vertical part kept. None for a projected system.
    VolCalc measures in a projected system, so distances, areas and volumes come out in metres."""
    if crs is None:
        return None
    from pyproj import CRS, Transformer

    from .vdatum import horizontal_part, make_3d, vertical_part

    h = horizontal_part(crs)
    if h is None or not h.is_geographic:
        return None
    lon, lat = (bounds[0] + bounds[2]) / 2.0, (bounds[1] + bounds[3]) / 2.0
    if not (-180 <= lon <= 180 and -90 <= lat <= 90):
        return None
    name = (h.datum.name if h.datum is not None else "") or ""
    utm = None
    try:
        from pyproj.aoi import AreaOfInterest
        from pyproj.database import query_utm_crs_info

        dn = "NAD83" if "1983" in name or "NAD83" in name else "NAD27" if "1927" in name else "WGS 84"
        infos = query_utm_crs_info(datum_name=dn, area_of_interest=AreaOfInterest(lon, lat, lon, lat))
        if infos:
            utm = CRS.from_authority(infos[0].auth_name, infos[0].code)
    except Exception:  # noqa: BLE001
        utm = None
    if utm is None:
        zone = int((lon + 180) // 6) % 60 + 1
        utm = CRS.from_epsg((32600 if lat >= 0 else 32700) + zone)
    tf = Transformer.from_crs(h, utm, always_xy=True)
    v = vertical_part(crs)
    target = make_3d(utm, v) if v is not None else utm
    return target, tf


def _file_to_site_from(tf):
    def to_site(x, y, z):
        x, y = tf.transform(np.asarray(x, float), np.asarray(y, float))
        return np.asarray(x), np.asarray(y), np.asarray(z, float)

    return to_site


def reattach_reprojection(surf) -> None:
    """After a surface is read back from a cache: how its point cloud file maps onto it (lat/long files)."""
    w = (getattr(surf, "info", None) or {}).get("reprojected_from_wkt")
    if not w or surf.crs is None:
        return
    from pyproj import CRS, Transformer

    from .vdatum import horizontal_part

    surf.file_to_site = _file_to_site_from(Transformer.from_crs(horizontal_part(CRS.from_wkt(w)),
                                                                horizontal_part(surf.crs), always_xy=True))


def _reproject_dem(z, transform, crs):
    """A lat/long DEM resampled (bilinear) into the local UTM zone; (z, transform, crs, note) or None."""
    import rasterio
    from rasterio.warp import Resampling, calculate_default_transform, reproject

    h, w = z.shape
    b = rasterio.transform.array_bounds(h, w, transform)  # (west, south, east, north)
    lp = local_projected(crs, b)
    if lp is None:
        return None
    target, _tf = lp
    from .vdatum import horizontal_part

    src_h, dst_h = horizontal_part(crs), horizontal_part(target)
    dst_t, dw, dh = calculate_default_transform(src_h.to_wkt(), dst_h.to_wkt(), w, h, *b)
    out = np.full((dh, dw), np.nan, dtype="float64")
    reproject(z, out, src_transform=transform, src_crs=src_h.to_wkt(), dst_transform=dst_t, dst_crs=dst_h.to_wkt(),
              resampling=Resampling.bilinear, src_nodata=np.nan, dst_nodata=np.nan)
    return out, dst_t, target


def load_dem(path: str, band: int = 1, progress: ProgressFn = None, cleanup: Optional[dict] = None,
             crs=None) -> Surface:
    import rasterio
    from pyproj import CRS

    if progress:
        progress("Reading DEM", 0.1)
    with rasterio.open(path) as ds:
        z = ds.read(band, masked=True).astype("float64").filled(np.nan)
        transform = ds.transform
        file_crs = CRS.from_wkt(ds.crs.to_wkt()) if ds.crs else None
    info = {}
    crs = _defined_crs(file_crs, crs, info)
    rp = _reproject_dem(z, transform, crs) if crs is not None else None
    if rp is not None:
        if progress:
            progress("Reprojecting from latitude / longitude", 0.3)
        z, transform, utm = rp
        info.update(reprojected_from=crs.name, reprojected_from_wkt=crs.to_wkt(), reprojected_to=utm.name)
        crs = utm
    surf = Surface(z, transform, crs, source=path, kind="dem")
    surf.info = {"cells": int(z.size), "valid_cells": int(np.isfinite(z).sum()), "resolution": surf.dx, **info}
    _clean_dem(surf, cleanup, progress)
    if progress:
        progress("DEM loaded", 1.0)
    return surf


def _clean_dem(surf: Surface, cleanup: Optional[dict], progress: ProgressFn = None):
    """Noise and object removal on a loaded DEM (cleanup settings dict); removed cells are interpolated."""
    from .cleanup import CleanupSettings, clean_grid
    from .units import units_from_crs

    st = CleanupSettings.from_dict(cleanup) if cleanup else None
    if st is None or not st.needs_reference:
        return
    if progress:
        progress("Removing noise and objects", 0.5)
    u = units_from_crs(surf.crs)
    z, removed, counts = clean_grid(surf.z, surf.transform, st, u.xy_to_m or 1.0, u.z_to_m or 1.0)
    if removed.any():
        z, _n = fill_voids(z, where=removed)
        surf.z = z
        surf.removed_mask = removed
    cell_area = abs(surf.transform.a * surf.transform.e)
    surf.info["cleanup"] = {"settings": st.to_dict(), "noise_cells": counts["noise_cells"],
                            "object_cells": counts["object_cells"], "removed_area": float(removed.sum() * cell_area)}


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
    cleanup: Optional[dict] = None,
    crs=None,
    edits=None,
) -> Surface:
    """Grid a LAS/LAZ point cloud into a Surface.

    statistic: 'mean' (default, good for stockpile surfaces), 'max', 'min', 'median',
               or 'tin' (Delaunay of all filtered points sampled at cell centres).
    Gaps inside the data are filled by linear interpolation when fill_gaps=True;
    the number of filled cells is recorded in info['filled_cells'].
    cleanup: CleanupSettings as a dict (volcalc.cleanup): point filters, noise removal, objects on top removed.
    edits: pcedit.PointEdits kept with the project (deleted points, class changes), applied as the points are read
           (a digest string, as stored in the load options, is ignored: the caller passes the edits themselves).
    """
    import laspy

    if isinstance(edits, str) or (edits is not None and edits.empty):
        edits = None

    from .cleanup import CleanupSettings, attribute_mask, reference_mask
    from .units import units_from_crs

    cst = CleanupSettings.from_dict(cleanup) if cleanup else None
    if cst is not None and not cst.active:
        cst = None

    if statistic not in GRID_STATISTICS:
        raise ValueError(f"statistic must be one of {GRID_STATISTICS}")
    exclude = set(int(c) for c in (exclude_classes or ()))
    include = set(int(c) for c in include_classes) if include_classes else None

    with laspy.open(path) as reader:
        hdr = reader.header
        n_total = int(hdr.point_count)
        try:
            file_crs = hdr.parse_crs()
        except Exception:  # noqa: BLE001
            file_crs = None
        crs_info = {}
        crs = _defined_crs(file_crs, crs, crs_info)
        hb = (hdr.mins[0], hdr.mins[1], hdr.maxs[0], hdr.maxs[1])
        lp = local_projected(crs, hb)
        tf = None
        if lp is not None:  # latitude / longitude: measured in the local UTM zone (metres)
            utm, tf = lp
            crs_info.update(reprojected_from=crs.name, reprojected_from_wkt=crs.to_wkt(), reprojected_to=utm.name)
            hb = tuple(tf.transform_bounds(*hb, densify_pts=21))
            crs = utm
        res = float(resolution) if resolution else estimate_resolution(n_total, hb)
        x0 = math.floor(hb[0] / res) * res
        ytop = math.ceil(hb[3] / res) * res
        if ytop <= hb[3]:
            ytop += res
        cols = int(math.ceil((hb[2] - x0) / res)) + 1
        rows = int(math.ceil((ytop - hb[1]) / res)) + 1
        if rows * cols > 400_000_000:
            raise MemoryError(f"Grid would be {rows}x{cols}; choose a coarser resolution.")

        ref = None
        kept = None
        if cst is not None and cst.needs_reference:
            u = units_from_crs(crs)
            # cleanup reads the file twice; when its points fit easily in memory the first read is kept, so the
            # file is decompressed once (decompressing is most of a load's time)
            kept = [] if _fits_in_memory(int(hdr.point_format.size) * n_total) else None
            ref = _reference_pass(path, cst, exclude, include, res, x0, ytop, hb, chunk_size, n_total,
                                  u.xy_to_m or 1.0, u.z_to_m or 1.0, progress, float(hdr.mins[2]), edits, tf,
                                  keep=kept)
        dropped_noise = dropped_obj = dropped_filter = 0
        drop_cnt = np.zeros(rows * cols, dtype=np.int64) if ref is not None else None
        pass_frac, pass_off = (0.45, 0.35) if ref is not None else (0.8, 0.0)

        need_all = statistic in ("median", "tin")
        ncell = rows * cols
        ssum = np.zeros(ncell)
        cnt = np.zeros(ncell, dtype=np.int64)
        zmax = np.full(ncell, -np.inf) if statistic == "max" else None  # only for the statistic that uses them
        zmin = np.full(ncell, np.inf) if statistic == "min" else None
        excl_lut = _class_lut(exclude)
        incl_lut = _class_lut(include) if include is not None else None
        keep_xyz = []
        has_int = "intensity" in set(hdr.point_format.dimension_names)
        isum = np.zeros(rows * cols) if has_int else None
        disp_xyz, disp_rgb, disp_int, disp_cls, disp_idx = [], [], [], [], []
        names = set(hdr.point_format.dimension_names)
        rgb_real = {"red", "green", "blue"} <= names
        csum = np.zeros((3, rows * cols)) if rgb_real else None  # colour image (2D map symbology)
        # one count per cell serves the grid, the intensity and colour images and the cleanup's kept points
        # (they all count the same points)
        cmax = 0.0
        class_counts: dict[int, int] = {}
        p_disp = min(1.0, max_display_points / max(n_total, 1))
        rng = np.random.default_rng(0)
        done = 0

        for chunk in (_drain(kept) if kept is not None else reader.chunk_iterator(chunk_size)):
            start = done
            x = np.asarray(chunk.x, float)
            y = np.asarray(chunk.y, float)
            if tf is not None:
                x, y = (np.asarray(v) for v in tf.transform(x, y))
            z = np.asarray(chunk.z, float)
            cls = np.asarray(chunk.classification)
            alive = None
            if edits is not None:
                cls = edits.classes(start, cls.astype(int))
                alive = edits.alive(start, len(x))
            cl = cls if alive is None else cls[alive]
            if cl.dtype == np.uint8:  # LAS classes are 0..255: a count per class value, no sort
                bc = np.bincount(cl, minlength=256)
                for ui in np.flatnonzero(bc):
                    class_counts[int(ui)] = class_counts.get(int(ui), 0) + int(bc[ui])
            else:
                u, c = np.unique(cl, return_counts=True)
                for ui, ci in zip(u, c):
                    class_counts[int(ui)] = class_counts.get(int(ui), 0) + int(ci)
            m = ~_in_classes(cls, exclude, excl_lut) if exclude else np.ones(len(x), bool)
            if alive is not None:
                m &= alive
            if include is not None:
                m &= _in_classes(cls, include, incl_lut)
            if cst is not None and cst.filters_points:
                fm = attribute_mask(chunk, cst, z)
                dropped_filter += int((m & ~fm).sum())
                m &= fm
            if ref is not None:
                sub = np.flatnonzero(m)
                keep, noi, obj = reference_mask(ref, x[sub], y[sub], z[sub])
                dropped_noise += int(noi.sum())
                dropped_obj += int(obj.sum())
                gone = sub[~keep]
                if len(gone):
                    gc = np.clip(((x[gone] - x0) / res).astype(np.int64), 0, cols - 1)
                    gr = np.clip(((ytop - y[gone]) / res).astype(np.int64), 0, rows - 1)
                    _acc_count(drop_cnt, gr * cols + gc)
                m[gone] = False
            x, y, z = x[m], y[m], z[m]
            col = np.clip(((x - x0) / res).astype(np.int64), 0, cols - 1)
            row = np.clip(((ytop - y) / res).astype(np.int64), 0, rows - 1)
            idx = row * cols + col
            # the cells a chunk touches are a narrow band of the grid: count over that band, not the whole grid
            lo = int(idx.min()) if len(idx) else 0
            band = slice(lo, int(idx.max()) + 1 if len(idx) else 0)
            rel = idx - lo
            nb = band.stop - band.start
            n_here = np.bincount(rel, minlength=nb) if len(idx) else None
            if n_here is not None:
                cnt[band] += n_here
                if has_int:  # intensity image (used to find survey targets)
                    isum[band] += np.bincount(rel, weights=np.asarray(chunk.intensity, float)[m], minlength=nb)
                if rgb_real:
                    for k, ch in enumerate((chunk.red, chunk.green, chunk.blue)):
                        v = np.asarray(ch, float)[m]
                        cmax = max(cmax, float(v.max()))
                        csum[k][band] += np.bincount(rel, weights=v, minlength=nb)
            if need_all:
                keep_xyz.append(np.column_stack([x, y, z]))
            elif n_here is not None:
                ssum[band] += np.bincount(rel, weights=z, minlength=nb)
                if zmax is not None:
                    np.maximum.at(zmax, idx, z)
                if zmin is not None:
                    np.minimum.at(zmin, idx, z)
            # display subset
            sel = rng.random(len(x)) < p_disp if p_disp < 1.0 else np.ones(len(x), bool)
            if sel.any():
                ids = np.flatnonzero(m)[sel]  # the shown points' places in the chunk: pick only those
                disp_xyz.append(np.column_stack([x[sel], y[sel], z[sel]]))
                disp_rgb.append(_point_colors(chunk, ids))
                if has_int:
                    disp_int.append(np.asarray(chunk.intensity)[ids].astype(np.float32))
                disp_cls.append(np.asarray(cls)[ids].astype(np.uint8))
                disp_idx.append(start + ids)
            done += len(m)
            if progress:
                progress(f"Reading points {done:,}/{n_total:,}", pass_off + pass_frac * done / max(n_total, 1))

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
        n_used = int(cnt.sum(dtype=np.int64))
    del ssum, zmax, zmin

    # the images and the cleanup's mask first, so their sums are let go before the gaps are filled
    intensity = None
    if has_int and cnt.any():
        with np.errstate(invalid="ignore", divide="ignore"):
            intensity = np.where(cnt > 0, isum / np.maximum(cnt, 1), np.nan).reshape(rows, cols).astype(np.float32)
    isum = None

    rgb_grid = None
    if rgb_real and cmax > 0 and cnt.any():
        scale = 1 / 256.0 if cmax > 255 else 1.0  # 16-bit colour (LAS spec) or 8-bit stored as-is
        rgb_grid = np.zeros((rows * cols, 4), np.uint8)
        has_c = cnt > 0
        for k in range(3):
            rgb_grid[has_c, k] = np.clip(csum[k][has_c] / cnt[has_c] * scale, 0, 255).astype(np.uint8)
        rgb_grid[has_c, 3] = 255
        rgb_grid = rgb_grid.reshape(rows, cols, 4)
    csum = None

    removed_mask = None
    if drop_cnt is not None and drop_cnt.any():
        removed_mask = ((drop_cnt > 0) & (drop_cnt >= cnt)).reshape(rows, cols)
    drop_cnt = cnt = None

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

    transform = Affine(res, 0, x0, 0, -res, ytop)
    surf = Surface(z_grid, transform, crs, source=path, kind="pointcloud", intensity=intensity,
                   filled_mask=filled_mask, rgb=rgb_grid, removed_mask=removed_mask)
    surf.display_xyz = np.vstack(disp_xyz) if disp_xyz else None
    surf.display_rgb = np.vstack(disp_rgb) if disp_rgb else None
    surf.display_intensity = np.concatenate(disp_int) if disp_int else None
    surf.display_class = np.concatenate(disp_cls) if disp_cls else None
    surf.display_index = np.concatenate(disp_idx).astype(np.int64) if disp_idx else None  # file order
    if tf is not None:
        surf.file_to_site = _file_to_site_from(tf)  # point edits, the TIN and colorizing read the file
    surf.info = {
        "points_total": n_total,
        "points_deleted": edits.n_deleted if edits is not None else 0,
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
        **crs_info,
    }
    if cst is not None:
        surf.info["cleanup"] = {
            "settings": cst.to_dict(), "filtered_points": dropped_filter, "noise_points": dropped_noise,
            "object_points": dropped_obj,
            "removed_area": float(removed_mask.sum() * res * res) if removed_mask is not None else 0.0}
    if progress:
        progress("Point cloud gridded", 1.0)
    return surf


def _available_memory() -> Optional[int]:
    """Bytes of memory free for use now, or None if unknown."""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1]) * 1024
        elif sys.platform == "win32":
            import ctypes

            class _MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            ms = _MS()
            ms.dwLength = ctypes.sizeof(_MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                return int(ms.ullAvailPhys)
    except Exception:  # noqa: BLE001
        pass
    return None


KEEP_POINTS_SHARE = 0.25  # keep the first read of a cleanup load when it takes at most this share of free memory


def _fits_in_memory(nbytes: int) -> bool:
    avail = _available_memory()
    return avail is not None and nbytes <= KEEP_POINTS_SHARE * avail


def _drain(chunks: list):
    """Yield the kept chunks, letting each go once it has been read."""
    while chunks:
        yield chunks.pop(0)


def _class_lut(classes):
    """A lookup table over class values 0..255 (None when a class is outside that range)."""
    if not classes:
        return np.zeros(256, bool)
    if min(classes) < 0 or max(classes) > 255:
        return None
    lut = np.zeros(256, bool)
    lut[list(classes)] = True
    return lut


def _in_classes(cls, classes, lut):
    """cls in classes, by table lookup for uint8 classes (np.isin otherwise)."""
    if lut is not None and cls.dtype == np.uint8:
        return lut[cls]
    return np.isin(cls, list(classes))


def _acc_count(acc, idx):
    """acc += bincount(idx) over the span of idx only."""
    if len(idx):
        lo = int(idx.min())
        acc[lo:int(idx.max()) + 1] += np.bincount(idx - lo)


def _reference_pass(path, cst, exclude, include, res, x0, ytop, hb, chunk_size, n_total, xy_to_m, z_to_m,
                    progress, zfloor=0.0, edits=None, tf=None, keep=None):
    """First pass for noise and object removal: coarse cell minima and means of the kept points."""
    import laspy

    from .cleanup import Voxels, attribute_mask, build_reference

    cs = max(res, 0.5 / xy_to_m)  # about 0.5 m, or the grid cell if coarser
    cols = int(math.ceil((hb[2] - x0) / cs)) + 1
    rows = int(math.ceil((ytop - hb[1]) / cs)) + 1
    vox = Voxels(x0, ytop, cs, zfloor, cst.noise_tol_m / z_to_m, rows, cols) if cst.noise else None
    zmin = np.full(rows * cols, np.inf)
    ssum = np.zeros(rows * cols)
    cnt = np.zeros(rows * cols, dtype=np.int64)
    done = 0
    excl_lut = _class_lut(exclude)
    incl_lut = _class_lut(include) if include is not None else None
    with laspy.open(path) as reader:
        for chunk in reader.chunk_iterator(chunk_size):
            if keep is not None:
                keep.append(chunk)  # the main pass reads these again instead of the file
            x = np.asarray(chunk.x, float)
            y = np.asarray(chunk.y, float)
            if tf is not None:
                x, y = (np.asarray(v) for v in tf.transform(x, y))
            z = np.asarray(chunk.z, float)
            cls = np.asarray(chunk.classification)
            if edits is not None:
                cls = edits.classes(done, cls.astype(int))
            m = ~_in_classes(cls, exclude, excl_lut) if exclude else np.ones(len(x), bool)
            if edits is not None:
                alive = edits.alive(done, len(x))
                if alive is not None:
                    m &= alive
            if include is not None:
                m &= _in_classes(cls, include, incl_lut)
            if cst.filters_points:
                m &= attribute_mask(chunk, cst, z)
            x, y, z = x[m], y[m], z[m]
            c = np.clip(((x - x0) / cs).astype(np.int64), 0, cols - 1)
            r = np.clip(((ytop - y) / cs).astype(np.int64), 0, rows - 1)
            idx = r * cols + c
            if len(idx):
                np.minimum.at(zmin, idx, z)
                lo = int(idx.min())
                band = slice(lo, int(idx.max()) + 1)
                ssum[band] += np.bincount(idx - lo, weights=z)
                cnt[band] += np.bincount(idx - lo)
            if vox is not None:
                vox.add(x, y, z)
            done += len(m)
            if progress:
                progress(f"Finding the ground: {done:,}/{n_total:,} points", 0.35 * done / max(n_total, 1))
    has = cnt > 0
    zmin = np.where(has, zmin, np.nan).reshape(rows, cols)
    with np.errstate(invalid="ignore", divide="ignore"):
        zmean = np.where(has, ssum / np.maximum(cnt, 1), np.nan).reshape(rows, cols)
    if progress:
        progress("Finding objects on the surface", 0.35)
    if vox is not None:
        vox.finish()
    return build_reference(zmin, zmean, Affine(cs, 0, x0, 0, -cs, ytop), cst, xy_to_m, z_to_m, vox)


def _point_colors(chunk, ids) -> np.ndarray:
    """Display colours of the chunk's points at ids."""
    names = set(chunk.point_format.dimension_names)
    if {"red", "green", "blue"} <= names:
        rgb = np.column_stack([np.asarray(chunk.red)[ids], np.asarray(chunk.green)[ids], np.asarray(chunk.blue)[ids]])
        if rgb.max(initial=0) > 255:
            rgb = rgb / 256.0
        if rgb.max(initial=0) > 0:
            return np.clip(rgb, 0, 255).astype(np.uint8)
    if "intensity" in names:
        it = np.asarray(chunk.intensity)[ids].astype(float)
        if it.size and it.max() > 0:
            lo, hi = np.percentile(it, [2, 98])
            g = np.clip((it - lo) / max(hi - lo, 1e-9), 0, 1) * 200 + 40
            return np.repeat(g[:, None], 3, axis=1).astype(np.uint8)
    return np.full((len(ids), 3), 160, np.uint8)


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
