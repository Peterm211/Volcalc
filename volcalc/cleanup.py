"""Point cloud and surface cleanup, applied when a surface is loaded.

Point filters (point clouds only):
    returns            all | last (last and only returns: through vegetation) | first (first and only)
    intensity range    keep points with intensity in [min, max]
    elevation range    keep points with z in [min, max] (data units): cuts birds, aircraft returns, deep multipath

Noise removal ("remove isolated high and low points"):
    a point is noise when hardly any other point lies near it in 3D (within half a metre across and the noise
    tolerance up or down): birds, dust, aircraft returns, multipath below the ground. Steam, machines and pile faces
    are dense, so they are left to the ground classification. On a DEM, a cell is a spike or pit when almost none
    of the cells around it agree with it.

Ground classification that keeps stockpiles:
    Standard ground filters remove anything raised, stockpiles included. Here the ground is the lower surface of the
    data (cell minimum), and something is an *object on top of it* only where it is both
      * steep-sided: it rises above the surface's slope-limited lower envelope (steeper than the max pile slope),
        which a pile's sides, cone peaks included, never do, and
      * small: a flat opening as wide as the max object size takes it away (a pile is wider than that),
    and raised on (nearly) all sides: a loader drops off all round, the top of a dug face only on one side.
    Those cells (loaders, trucks, people, compact steam puffs) are bridged by interpolating the ground around them;
    points more than the tolerance above the resulting ground (steam over a pile, vegetation canopy, the rest of an
    object) are dropped. Where steam was so dense that no pulse reached the pile under it, no ground exists there
    to keep: only its edges can be told apart.

All distances are in metres (and degrees) and converted with the surface's units.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, fields
from typing import Optional

import numpy as np
from scipy import ndimage

ENCLOSED = 0.75  # share of an object's surroundings that must be lower than it (pile ridges and dug faces: < 0.7)
RETURNS = [("all", "All returns"), ("last", "Last and only returns (through vegetation)"),
           ("first", "First and only returns")]


@dataclass
class CleanupSettings:
    returns: str = "all"
    intensity_min: Optional[float] = None
    intensity_max: Optional[float] = None
    z_min: Optional[float] = None  # data units
    z_max: Optional[float] = None
    noise: bool = False  # remove isolated high and low points
    noise_tol_m: float = 1.0
    ground: bool = False  # remove objects on top of the surface, keeping piles
    max_object_m: float = 12.0  # widest object to remove (a loader is ~3 x 9 m)
    min_object_m: float = 0.5  # lowest object to remove (taller than this above the surface)
    max_slope_deg: float = 55.0  # steepest pile side (angle of repose is ~30-45 degrees)
    ground_tol_m: float = 0.3  # points this far above the ground are still ground

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d) -> "CleanupSettings":
        d = d or {}
        names = {f.name: f for f in fields(cls)}
        out = {}
        for k, v in d.items():
            if k not in names:
                continue
            if k == "returns":
                out[k] = v if v in dict(RETURNS) else "all"
            elif k in ("noise", "ground"):
                out[k] = bool(v)
            elif v is None or v == "":
                out[k] = None if names[k].default is None else names[k].default
            else:
                try:
                    out[k] = float(v)
                except (TypeError, ValueError):
                    pass
        return cls(**out)

    @property
    def filters_points(self) -> bool:
        return (self.returns != "all" or self.intensity_min is not None or self.intensity_max is not None
                or self.z_min is not None or self.z_max is not None)

    @property
    def needs_reference(self) -> bool:
        return self.noise or self.ground

    @property
    def active(self) -> bool:
        return self.filters_points or self.needs_reference

    def describe(self, z_unit: str = "") -> str:
        """One line for the surface details and reports."""
        parts = []
        if self.returns != "all":
            parts.append(f"{self.returns} returns")
        if self.intensity_min is not None or self.intensity_max is not None:
            parts.append(f"intensity {_rng(self.intensity_min, self.intensity_max)}")
        if self.z_min is not None or self.z_max is not None:
            parts.append(f"elevation {_rng(self.z_min, self.z_max)}{(' ' + z_unit) if z_unit else ''}")
        if self.noise:
            parts.append(f"noise removed (±{self.noise_tol_m:g} m)")
        if self.ground:
            parts.append(f"objects on top removed (up to {self.max_object_m:g} m wide, piles ≤ "
                         f"{self.max_slope_deg:g}°)")
        return ", ".join(parts)


def _rng(lo, hi) -> str:
    if lo is not None and hi is not None:
        return f"{lo:g}–{hi:g}"
    return f"≥ {lo:g}" if lo is not None else f"≤ {hi:g}"


def cleanup_from_kwargs(kwargs) -> Optional[CleanupSettings]:
    c = (kwargs or {}).get("cleanup")
    if not c:
        return None
    st = CleanupSettings.from_dict(c)
    return st if st.active else None


# ---------------------------------------------------------------------- point filters
def attribute_mask(chunk, st: CleanupSettings, z: np.ndarray) -> np.ndarray:
    """Points kept by the returns, intensity and elevation filters."""
    m = np.ones(len(z), bool)
    names = set(chunk.point_format.dimension_names)
    if st.returns != "all" and {"return_number", "number_of_returns"} <= names:
        rn = np.asarray(chunk.return_number, int)
        nr = np.asarray(chunk.number_of_returns, int)
        m &= (rn == nr) if st.returns == "last" else (rn == 1)
    if "intensity" in names and (st.intensity_min is not None or st.intensity_max is not None):
        it = np.asarray(chunk.intensity, float)
        if st.intensity_min is not None:
            m &= it >= st.intensity_min
        if st.intensity_max is not None:
            m &= it <= st.intensity_max
    if st.z_min is not None:
        m &= z >= st.z_min
    if st.z_max is not None:
        m &= z <= st.z_max
    return m


# ---------------------------------------------------------------------- reference surfaces
def _filled(g: np.ndarray) -> np.ndarray:
    """NaN cells take their nearest value (for filtering only)."""
    valid = np.isfinite(g)
    if valid.all() or not valid.any():
        return np.where(valid, g, 0.0)
    _d, (ri, ci) = ndimage.distance_transform_edt(~valid, return_indices=True)
    return g[ri, ci]


def slope_envelope(g: np.ndarray, cell: float, slope: float, radius: float) -> np.ndarray:
    """The highest surface below g whose slope is nowhere steeper than `slope` (rise/run), looking `radius` away:
    min over neighbours q of g(q) + slope * distance (octagonal distance, by repeated 3x3 steps)."""
    w = slope * cell * np.array([[math.sqrt(2), 1, math.sqrt(2)], [1, 0, 1], [math.sqrt(2), 1, math.sqrt(2)]])
    e = g.copy()
    for _ in range(max(1, int(math.ceil(radius / cell)))):
        nxt = ndimage.grey_erosion(e, structure=-w, mode="nearest")  # min of e(q) + w(q)
        np.minimum(e, nxt, out=e)
    return e


def isolated_cells(g: np.ndarray, cell: float, tol: float, slope: float, radius: int = 2,
                   max_agree: int = 3) -> np.ndarray:
    """Cells that almost no neighbour (within `radius` cells) agrees with: fewer than `max_agree` neighbours lie
    within tol + slope x distance of it. Single spikes and pits; a face or an edge has neighbours on its own side."""
    rows, cols = g.shape
    gp = np.pad(g, radius, mode="constant", constant_values=np.nan)
    agree = np.zeros(g.shape, np.int16)
    for dr in range(-radius, radius + 1):
        for dc in range(-radius, radius + 1):
            if dr == 0 and dc == 0:
                continue
            nb = gp[radius + dr:radius + dr + rows, radius + dc:radius + dc + cols]
            with np.errstate(invalid="ignore"):
                agree += (np.abs(nb - g) <= tol + slope * cell * math.hypot(dr, dc))
    return np.isfinite(g) & (agree < max_agree)


def object_cells(g: np.ndarray, cell: float, st: CleanupSettings, xy_to_m: float = 1.0,
                 z_to_m: float = 1.0) -> np.ndarray:
    """Cells of g (a lower surface: cell minima, NaN-free) that are objects on top of the surface: steep-sided, no
    wider than the max object size, and raised on (nearly) all sides."""
    slope = math.tan(math.radians(min(max(st.max_slope_deg, 5.0), 85.0))) * z_to_m / xy_to_m  # z per xy unit
    dh = st.min_object_m / z_to_m
    width = st.max_object_m / xy_to_m
    env = slope_envelope(g, cell, slope, width / 2 + 2 * cell)
    n = max(3, int(round(width / cell)) | 1)
    opened = ndimage.grey_opening(g, size=(n, n), mode="nearest")
    raised = g - opened
    core = ((g - env) > dh) & (raised > dh)
    if not core.any():
        return core
    # down to half height at the edges (but only where it is still steeper than a pile: not up a pile's peak)
    cand = core | (ndimage.binary_dilation(core, iterations=2) & (raised > dh / 2) & ((g - env) > dh / 2))
    lab, n_obj = ndimage.label(cand, structure=np.ones((3, 3)))
    # enclosure: around each candidate, the share of the ring just outside it that is lower than its nearest core
    # cell by the object height (a loader: all round; the top edge of a dug face: one side only)
    ring = ndimage.binary_dilation(cand, iterations=2) & ~cand
    _d, (ri, ci) = ndimage.distance_transform_edt(~core, return_indices=True)
    near_lab = lab[ri, ci]
    lower = ring & (g < g[ri, ci] - dh / 2)
    tot = np.bincount(near_lab[ring], minlength=n_obj + 1)
    low = np.bincount(near_lab[lower], minlength=n_obj + 1)
    enclosed = np.zeros(n_obj + 1, bool)
    enclosed[1:] = low[1:] >= ENCLOSED * np.maximum(tot[1:], 1)
    return enclosed[lab] & cand


DENSE_MAX_CELLS = 64_000_000  # voxels in the lookup table (2 bytes each)
DENSE_CAP = 65535


class Voxels:
    """Point counts per voxel (coarse cell x z slice), for the isolation test."""

    def __init__(self, x0, ytop, cell, z0, dz, rows, cols):
        self.x0, self.ytop, self.cell, self.z0, self.dz, self.rows, self.cols = x0, ytop, cell, z0, dz, rows, cols
        self._keys, self._counts = [], []
        self.keys = self.counts = None
        self.threshold = 2
        self._dense = None  # (first key, counts table) when the voxels fit a table: a lookup is then a gather

    def _ijk(self, x, y, z):
        c = np.clip(((x - self.x0) / self.cell).astype(np.int64), 0, self.cols - 1)
        r = np.clip(((self.ytop - y) / self.cell).astype(np.int64), 0, self.rows - 1)
        k = np.floor((z - self.z0) / self.dz).astype(np.int64)
        return r, c, k

    def _key(self, r, c, k):
        return (k * self.rows + r) * self.cols + c

    def add(self, x, y, z):
        u, n = np.unique(self._key(*self._ijk(x, y, z)), return_counts=True)
        self._keys.append(u)
        self._counts.append(n)

    def finish(self):
        if self._keys:
            k = np.concatenate(self._keys)
            n = np.concatenate(self._counts)
            self.keys, inv = np.unique(k, return_inverse=True)
            self.counts = np.bincount(inv, weights=n).astype(np.int64)
        else:
            self.keys = np.empty(0, np.int64)
            self.counts = np.empty(0, np.int64)
        self._keys = self._counts = None
        # a point is isolated with fewer neighbours than a tenth of a typical 3 x 3 x 3 neighbourhood (at least 3)
        typical = float(np.median(self.counts)) if len(self.counts) else 1.0
        self.threshold = max(3, int(0.1 * 9 * typical))
        rc = self.rows * self.cols
        if len(self.keys) and self.threshold < DENSE_CAP:
            kmin, kmax = int(self.keys[0]) // rc, int(self.keys[-1]) // rc
            size = (kmax - kmin + 1) * rc
            if size <= DENSE_MAX_CELLS:
                # counts above the cap are only ever compared with the (much lower) threshold: saturating is exact
                table = np.zeros(size, np.uint16)
                table[self.keys - kmin * rc] = np.minimum(self.counts, DENSE_CAP)
                self._dense = (kmin * rc, table)

    def _lookup(self, keys):
        if self._dense is not None:
            base, table = self._dense
            j = keys - base
            ok = (j >= 0) & (j < len(table))
            return np.where(ok, table[np.where(ok, j, 0)], 0).astype(np.int64)
        i = np.searchsorted(self.keys, keys)
        i = np.clip(i, 0, len(self.keys) - 1)
        return np.where(self.keys[i] == keys, self.counts[i], 0) if len(self.keys) else np.zeros(len(keys), int)

    def isolated(self, x, y, z) -> np.ndarray:
        r, c, k = self._ijk(x, y, z)
        own = self._lookup(self._key(r, c, k))
        out = np.zeros(len(x), bool)
        cand = np.flatnonzero(own < self.threshold)  # most points are in busy voxels: no neighbours needed
        if not len(cand):
            return out
        r, c, k = r[cand], c[cand], k[cand]
        tot = np.zeros(len(cand), np.int64)
        for dk in (-1, 0, 1):
            for dr in (-1, 0, 1):
                for dc in (-1, 0, 1):
                    rr, cc = r + dr, c + dc
                    ok = (rr >= 0) & (rr < self.rows) & (cc >= 0) & (cc < self.cols)
                    tot += np.where(ok, self._lookup(self._key(np.clip(rr, 0, self.rows - 1),
                                                               np.clip(cc, 0, self.cols - 1), k + dk)), 0)
        out[cand] = tot < self.threshold
        return out


@dataclass
class Reference:
    """Coarse reference grids for the second pass."""
    transform: object  # Affine of the coarse grid
    voxels: Optional[Voxels] = None  # noise: point counts around each point
    ground: Optional[np.ndarray] = None
    objects: Optional[np.ndarray] = None  # coarse cells taken as objects on top
    ground_lo: float = 0.0  # data z units, including the allowance for slopes within a cell
    ground_hi: float = 0.0


def build_reference(zmin: np.ndarray, zmean: np.ndarray, transform, st: CleanupSettings, xy_to_m: float = 1.0,
                    z_to_m: float = 1.0, voxels: Optional[Voxels] = None) -> Reference:
    """From coarse cell minima (and voxel counts, for noise) of the attribute-filtered points."""
    from .surface import fill_voids

    cell = abs(transform.a)
    slope = math.tan(math.radians(min(max(st.max_slope_deg, 5.0), 85.0))) * z_to_m / xy_to_m
    valid = np.isfinite(zmin)
    ref = Reference(transform, voxels=voxels if st.noise else None)
    if st.ground:
        g = _filled(zmin)
        tol = st.ground_tol_m / z_to_m
        # isolated low cells (multipath below the surface) or spikes would bend the lower surface
        odd = isolated_cells(np.where(valid, g, np.nan), cell, max(st.noise_tol_m / z_to_m, 2 * tol), slope)
        if odd.any():
            g = np.where(odd, ndimage.median_filter(g, size=5, mode="nearest"), g)
        obj = object_cells(g, cell, st, xy_to_m, z_to_m) & valid
        # an object's walls stand on the surface, so their cells look like ground: take in 1 m around it
        if obj.any():
            obj = ndimage.binary_dilation(obj, iterations=max(1, int(round(1.0 / xy_to_m / cell)))) & valid
        ground = np.where(obj | ~valid, np.nan, g)
        if obj.any():
            ground, _ = fill_voids(ground, where=obj)
        ref.ground, ref.objects = ground, obj
        ref.ground_lo = tol + slope * cell * 0.5
        ref.ground_hi = tol + slope * cell
    return ref


def sample(grid: np.ndarray, transform, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Bilinear sample of a north-up grid at points (NaN outside or next to empty cells)."""
    c = (x - transform.c) / transform.a - 0.5
    r = (y - transform.f) / transform.e - 0.5
    return ndimage.map_coordinates(grid, [r, c], order=1, mode="nearest", cval=np.nan)


def reference_mask(ref: Reference, x: np.ndarray, y: np.ndarray, z: np.ndarray):
    """(keep, dropped_as_noise, dropped_as_objects) for points of the second pass."""
    keep = np.ones(len(z), bool)
    noise = np.zeros(len(z), bool)
    objs = np.zeros(len(z), bool)
    if ref.voxels is not None:
        noise = ref.voxels.isolated(x, y, z)
        keep &= ~noise
    if ref.ground is not None:
        g = sample(ref.ground, ref.transform, x, y)
        fin = np.isfinite(g)
        above = fin & (z > g + ref.ground_hi)
        if ref.objects is not None and ref.objects.any():
            # under an object nothing is ground: its footprint is filled from the surface around it
            t = ref.transform
            c = np.clip(((x - t.c) / t.a).astype(np.int64), 0, ref.objects.shape[1] - 1)
            r = np.clip(((y - t.f) / t.e).astype(np.int64), 0, ref.objects.shape[0] - 1)
            above |= ref.objects[r, c]
        below = fin & (z < g - ref.ground_lo)
        objs = (above | below) & keep
        keep &= ~(above | below)
    return keep, noise, objs


# ---------------------------------------------------------------------- DEMs
def clean_grid(z: np.ndarray, transform, st: CleanupSettings, xy_to_m: float = 1.0, z_to_m: float = 1.0):
    """Noise and object removal on a DEM: (z with the removed cells emptied, removed mask, counts)."""
    cell = abs(transform.a)
    valid = np.isfinite(z)
    removed = np.zeros(z.shape, bool)
    counts = {"noise_cells": 0, "object_cells": 0}
    if not valid.any():
        return z, removed, counts
    slope = math.tan(math.radians(min(max(st.max_slope_deg, 5.0), 85.0))) * z_to_m / xy_to_m
    g = _filled(z)
    if st.noise:
        noise = isolated_cells(np.where(valid, g, np.nan), cell, st.noise_tol_m / z_to_m, slope)
        removed |= noise
        counts["noise_cells"] = int(noise.sum())
        if noise.any():
            g = np.where(noise, ndimage.median_filter(g, size=5, mode="nearest"), g)
    if st.ground:
        # work on a grid of about 0.5 m: the object test needs a window as wide as the biggest object
        f = max(1, int(round((0.5 / xy_to_m) / cell)))
        rows, cols = g.shape
        if f > 1:
            pr, pc = (-rows) % f, (-cols) % f
            gp = np.pad(g, ((0, pr), (0, pc)), mode="edge")
            gc = gp.reshape(gp.shape[0] // f, f, gp.shape[1] // f, f).min(axis=(1, 3))
        else:
            gc = g
        obj_c = object_cells(gc, cell * f, st, xy_to_m, z_to_m)
        if obj_c.any():  # as for point clouds: 1 m around each object, then all of its footprint is filled
            obj_c = ndimage.binary_dilation(obj_c, iterations=max(1, int(round(1.0 / xy_to_m / (cell * f)))))
        obj = np.repeat(np.repeat(obj_c, f, 0), f, 1)[:rows, :cols] & valid
        removed |= obj
        counts["object_cells"] = int(obj.sum())
    out = np.where(removed, np.nan, z)
    return out, removed, counts


def summary(info: Optional[dict], z_name: str = "", area_label: str = "") -> str:
    """One line for the surface details and the report: the settings, then what was removed."""
    if not info:
        return ""
    parts = []
    if info.get("filtered_points"):
        parts.append(f"{info['filtered_points']:,} points filtered out")
    for k, label in (("noise_points", "noise points"), ("object_points", "object points"),
                     ("noise_cells", "noise cells"), ("object_cells", "object cells")):
        if info.get(k):
            parts.append(f"{info[k]:,} {label}")
    if info.get("removed_area"):
        parts.append(f"{info['removed_area']:,.0f} {area_label} interpolated".replace("  ", " "))
    desc = CleanupSettings.from_dict(info.get("settings")).describe(z_name)
    return desc + (" — " + ", ".join(parts) if parts else " — nothing removed")
