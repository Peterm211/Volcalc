"""Point cloud editing: select points by an outline (and optionally by elevation and class), then delete them,
keep only them, or change their classification. The original file is never changed: every edit writes a new
LAS/LAZ file next to it (``name_edit1.laz``, ``name_edit2.laz``, ...), which the site can then use.

The selection is a footprint seen from above (a polygon or a box in the cloud's own x/y), so it takes every
point in the column, unless an elevation range or a class list narrows it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

import numpy as np

# ASPRS standard classes (LAS 1.4, point formats 6-10; 0-12 also apply to formats 0-5)
CLASS_NAMES = {
    0: "Created, never classified", 1: "Unclassified", 2: "Ground", 3: "Low vegetation", 4: "Medium vegetation",
    5: "High vegetation", 6: "Building", 7: "Low point (noise)", 8: "Reserved / model key-point", 9: "Water",
    10: "Rail", 11: "Road surface", 12: "Reserved / overlap", 13: "Wire - guard", 14: "Wire - conductor",
    15: "Transmission tower", 16: "Wire-structure connector", 17: "Bridge deck", 18: "High noise",
}

ACTIONS = ("cut", "crop", "classify")
ACTION_LABELS = {"cut": "Delete the selected points", "crop": "Keep only the selected points",
                 "classify": "Set the class of the selected points"}

ProgressFn = Optional[Callable[[str, float], None]]


def class_name(c: int) -> str:
    c = int(c)
    if c in CLASS_NAMES:
        return CLASS_NAMES[c]
    return "User defined" if c >= 64 else "Reserved"


@dataclass
class Selection:
    """Which points an edit applies to.

    polygon: (N, 2) outline in the cloud's x/y (a box is a 4-corner polygon), or a shapely (Multi)Polygon.
             None: every point.
    zmin / zmax: only points at or above / at or below this elevation (file units). None: no limit.
    classes: only points of these classes. None: every class.
    """

    polygon: Optional[np.ndarray] = None
    zmin: Optional[float] = None
    zmax: Optional[float] = None
    classes: Optional[set] = None
    region: Optional["ScreenRegion"] = None  # a polygon drawn on the screen (instead of a map footprint)
    to_scene: Optional[Callable] = None  # (x, y, z) of the file -> the site's coordinates, for the outline / region

    def __post_init__(self):
        if self.polygon is not None and not hasattr(self.polygon, "geom_type"):
            self.polygon = np.asarray(self.polygon, float)[:, :2]
            if len(self.polygon) < 3:
                raise ValueError("A selection outline needs at least 3 points.")
        if self.classes is not None:
            self.classes = {int(c) for c in self.classes}

    def _footprint(self):
        if self.polygon is None:
            return None, None
        import shapely
        from shapely.geometry import Polygon

        poly = self.polygon if hasattr(self.polygon, "geom_type") else Polygon(self.polygon)
        if not poly.is_valid:
            poly = poly.buffer(0)
        if poly.is_empty:
            raise ValueError("The selection outline has no area.")
        shapely.prepare(poly)
        return poly, poly.bounds

    def inside(self, x, y, poly=None, bounds=None) -> np.ndarray:
        """Footprint test only (x/y)."""
        x = np.asarray(x, float)
        if poly is None:
            return np.ones(len(x), bool)
        import shapely

        y = np.asarray(y, float)
        m = (x >= bounds[0]) & (x <= bounds[2]) & (y >= bounds[1]) & (y <= bounds[3])
        if m.any():
            idx = np.flatnonzero(m)
            m[idx] = shapely.contains_xy(poly, x[idx], y[idx])
        return m

    def mask(self, x, y, z, cls, poly=None, bounds=None) -> np.ndarray:
        sx, sy, sz = (x, y, z) if self.to_scene is None else self.to_scene(x, y, z)
        m = self.inside(sx, sy, poly, bounds)
        if self.region is not None:
            m &= self.region.contains(sx, sy, sz)
        if self.zmin is not None:
            m &= np.asarray(z) >= self.zmin
        if self.zmax is not None:
            m &= np.asarray(z) <= self.zmax
        if self.classes is not None:
            m &= np.isin(np.asarray(cls), list(self.classes))
        return m

    def describe(self, z_unit: str = "") -> str:
        parts = ["inside the outline" if self.polygon is not None else
                 "inside the shape drawn on the screen" if self.region is not None else "everywhere"]
        u = f" {z_unit}" if z_unit else ""
        if self.zmin is not None and self.zmax is not None:
            parts.append(f"between {self.zmin:g} and {self.zmax:g}{u}")
        elif self.zmin is not None:
            parts.append(f"at or above {self.zmin:g}{u}")
        elif self.zmax is not None:
            parts.append(f"at or below {self.zmax:g}{u}")
        if self.classes is not None:
            parts.append("of class " + ", ".join(str(c) for c in sorted(self.classes)))
        return ", ".join(parts)


@dataclass
class Census:
    """What lies inside a footprint: totals by class, and (up to a limit) every inside point's z and class so
    the counts can follow elevation limits without reading the file again."""

    total: int = 0  # points in the file
    inside: int = 0  # points inside the footprint
    by_class: dict = field(default_factory=dict)  # class -> points inside
    z: Optional[np.ndarray] = None  # float32 z of the inside points (None when there were too many)
    cls: Optional[np.ndarray] = None  # uint8/uint16 class of the inside points
    zrange: tuple = (np.nan, np.nan)  # min / max z inside

    def count(self, zmin=None, zmax=None, classes: Optional[Iterable[int]] = None) -> Optional[int]:
        """Points a selection with these limits would take; None if that can't be told without a new pass."""
        if zmin is None and zmax is None:
            if classes is None:
                return self.inside
            return int(sum(self.by_class.get(int(c), 0) for c in classes))
        if self.z is None:
            return None
        m = np.ones(len(self.z), bool)
        if zmin is not None:
            m &= self.z >= zmin
        if zmax is not None:
            m &= self.z <= zmax
        if classes is not None:
            m &= np.isin(self.cls, list(classes))
        return int(m.sum())


def census(path: str, polygon=None, keep_limit: int = 20_000_000, chunk_size: int = 5_000_000,
           progress: ProgressFn = None, cancelled: Callable[[], bool] = lambda: False, region=None,
           edits: Optional["PointEdits"] = None, to_scene: Optional[Callable] = None) -> Census:
    """Count the points inside a footprint (or a region drawn on the screen), by class; deleted points (edits)
    left out."""
    import laspy

    sel = Selection(polygon=polygon, region=region, to_scene=to_scene)
    poly, bounds = sel._footprint()
    out = Census()
    zs, cs = [], []
    keep = True
    zlo, zhi = np.inf, -np.inf
    with laspy.open(path) as reader:
        out.total = int(reader.header.point_count)
        done = 0
        for chunk in reader.chunk_iterator(chunk_size):
            if cancelled():
                raise InterruptedError("Cancelled")
            x = np.asarray(chunk.x, float)
            y = np.asarray(chunk.y, float)
            zz = np.asarray(chunk.z, float)
            cc = np.asarray(chunk.classification)
            if edits is not None:
                cc = edits.classes(done, cc)
            m = sel.mask(x, y, zz, cc, poly, bounds)
            if edits is not None:
                alive = edits.alive(done, len(x))
                if alive is not None:
                    m &= alive
            n = int(m.sum())
            done += len(x)
            if n:
                z = zz[m]
                c = cc[m]
                out.inside += n
                u, k = np.unique(c, return_counts=True)
                for ui, ki in zip(u, k):
                    out.by_class[int(ui)] = out.by_class.get(int(ui), 0) + int(ki)
                zlo, zhi = min(zlo, float(z.min())), max(zhi, float(z.max()))
                if keep and out.inside <= keep_limit:
                    zs.append(z.astype(np.float32))
                    cs.append(c.copy())
                else:
                    keep, zs, cs = False, [], []
            if progress:
                progress(f"Counting points: {done:,}/{out.total:,}", done / max(out.total, 1))
    out.by_class = dict(sorted(out.by_class.items()))
    if keep:
        out.z = np.concatenate(zs) if zs else np.zeros(0, np.float32)
        out.cls = np.concatenate(cs) if cs else np.zeros(0, np.uint8)
    if out.inside:
        out.zrange = (zlo, zhi)
    return out


_EDIT_RE = re.compile(r"^(.*)_edit(\d+)$")


def next_edit_name(path: str) -> str:
    """name.laz -> name_edit1.laz; name_edit1.laz -> name_edit2.laz; skips names already taken."""
    folder, base = os.path.split(os.path.abspath(path))
    stem, ext = os.path.splitext(base)
    m = _EDIT_RE.match(stem)
    root, k = (m.group(1), int(m.group(2)) + 1) if m else (stem, 1)
    while True:
        cand = os.path.join(folder, f"{root}_edit{k}{ext}")
        if not os.path.exists(cand):
            return cand
        k += 1


@dataclass
class EditResult:
    path: str
    action: str
    total: int  # points read
    selected: int  # points the selection took
    written: int  # points in the new file
    summary: str = ""


def edit_point_cloud(src: str, dst: str, selection: Selection, action: str = "cut", new_class: int = 2,
                     chunk_size: int = 2_000_000, progress: ProgressFn = None,
                     cancelled: Callable[[], bool] = lambda: False) -> EditResult:
    """Write a copy of `src` to `dst` with the edit applied.

    action: 'cut' (drop the selected points), 'crop' (keep only them) or 'classify' (set their class to
    `new_class`, keep everything). Every other attribute is copied unchanged.
    """
    import laspy

    if action not in ACTIONS:
        raise ValueError(f"action must be one of {ACTIONS}")
    if os.path.abspath(src) == os.path.abspath(dst):
        raise ValueError("Write the edit to a new file: the original is kept unchanged.")
    poly, bounds = selection._footprint()
    tmp = dst + ".partial" + os.path.splitext(dst)[1]
    total = selected = written = 0
    with laspy.open(src) as reader:
        hdr = reader.header
        n_total = int(hdr.point_count)
        if action == "classify":
            hi = 255 if hdr.point_format.id >= 6 else 31
            if not 0 <= int(new_class) <= hi:
                raise ValueError(f"Class {new_class} doesn't fit point format {hdr.point_format.id} (0-{hi}).")
        try:
            with laspy.open(tmp, mode="w", header=hdr, do_compress=dst.lower().endswith(".laz")) as writer:
                for chunk in reader.chunk_iterator(chunk_size):
                    if cancelled():
                        raise InterruptedError("Cancelled")
                    m = selection.mask(chunk.x, chunk.y, chunk.z, chunk.classification, poly, bounds)
                    total += len(m)
                    selected += int(m.sum())
                    if action == "cut":
                        out = chunk[~m]
                    elif action == "crop":
                        out = chunk[m]
                    else:
                        out = chunk
                        if m.any():
                            cls = np.asarray(out.classification).copy()
                            cls[m] = int(new_class)
                            out.classification = cls
                    if len(out):
                        writer.write_points(out)
                        written += len(out)
                    if progress:
                        progress(f"Editing points: {total:,}/{n_total:,}", total / max(n_total, 1))
            if written == 0:
                raise ValueError("The edit would leave no points: nothing was written.")
            os.replace(tmp, dst)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    if action == "cut":
        summary = f"Deleted {selected:,} of {total:,} points"
    elif action == "crop":
        summary = f"Kept {selected:,} of {total:,} points"
    else:
        summary = f"Set {selected:,} points to class {int(new_class)} ({class_name(new_class)})"
    return EditResult(dst, action, total, selected, written, summary)


def box_polygon(x0, y0, x1, y1) -> np.ndarray:
    xa, xb = sorted((float(x0), float(x1)))
    ya, yb = sorted((float(y0), float(y1)))
    return np.array([[xa, ya], [xb, ya], [xb, yb], [xa, yb]])


# ---------------------------------------------------------------------------- selections drawn on the screen
@dataclass
class ScreenRegion:
    """A polygon drawn on the screen: the points that appear inside it, through the whole depth of the view.

    matrix: the camera's composite projection (scene coordinates -> clip space), 4 x 4; origin: subtracted from
    map coordinates to get scene coordinates; size / offset: the viewport in display pixels; polygon: (N, 2)
    display pixels. In 2D (looking straight down) this is a footprint, like an outline on the map."""

    matrix: np.ndarray
    origin: np.ndarray
    size: tuple
    offset: tuple
    polygon: np.ndarray

    def __post_init__(self):
        self.matrix = np.asarray(self.matrix, float).reshape(4, 4)
        self.origin = np.asarray(self.origin, float).reshape(3)
        self.polygon = np.asarray(self.polygon, float)[:, :2]
        if len(self.polygon) < 3:
            raise ValueError("A selection needs at least 3 corners.")
        from matplotlib.path import Path

        self._path = Path(np.vstack([self.polygon, self.polygon[:1]]), closed=True)
        self._box = (*self.polygon.min(axis=0), *self.polygon.max(axis=0))

    def to_display(self, x, y, z):
        """Display pixels (N, 2) of map points, and whether each is in front of the camera."""
        p = np.c_[np.asarray(x, float) - self.origin[0], np.asarray(y, float) - self.origin[1],
                  np.asarray(z, float) - self.origin[2], np.ones(len(np.atleast_1d(x)))]
        q = p @ self.matrix.T
        w = q[:, 3]
        front = w > 1e-12
        w = np.where(front, w, 1.0)
        sx = (q[:, 0] / w + 1) / 2 * self.size[0] + self.offset[0]
        sy = (q[:, 1] / w + 1) / 2 * self.size[1] + self.offset[1]
        return np.c_[sx, sy], front

    def contains(self, x, y, z) -> np.ndarray:
        s, front = self.to_display(x, y, z)
        b = self._box
        m = front & (s[:, 0] >= b[0]) & (s[:, 0] <= b[2]) & (s[:, 1] >= b[1]) & (s[:, 1] <= b[3])
        if m.any():
            idx = np.flatnonzero(m)
            m[idx] = self._path.contains_points(s[idx])
        return m


# ---------------------------------------------------------------------------- edits kept with the project
class PointEdits:
    """Edits of one point cloud file, kept with the project (the file itself is never changed): deleted points and
    class changes, by the points' order in the file. Re-applied whenever the cloud is read; File ▸ Export Point
    Cloud writes a copy with them."""

    def __init__(self, path: str, n_points: int):
        self.path = os.path.abspath(path)
        self.n = int(n_points)
        self.deleted: Optional[np.ndarray] = None  # bool (n), made on the first deletion
        self.cls_idx = np.zeros(0, np.int64)  # sorted point indices with a new class
        self.cls_val = np.zeros(0, np.uint8)
        self.log: list = []  # what was done, for the layer's tooltip
        self.version = 0  # goes up with every change (undo snapshots share unchanged states)

    @property
    def empty(self) -> bool:
        return (self.deleted is None or not self.deleted.any()) and not len(self.cls_idx)

    @property
    def n_deleted(self) -> int:
        return int(self.deleted.sum()) if self.deleted is not None else 0

    def alive(self, start: int, count: int) -> Optional[np.ndarray]:
        """Which points of file range [start, start + count) are kept (None: all)."""
        if self.deleted is None:
            return None
        return ~self.deleted[start:start + count]

    def classes(self, start: int, cls: np.ndarray) -> np.ndarray:
        """The classes of points [start, start + len(cls)) with the changes applied."""
        if not len(self.cls_idx):
            return cls
        lo, hi = np.searchsorted(self.cls_idx, [start, start + len(cls)])
        if hi <= lo:
            return cls
        cls = np.array(cls, copy=True)
        cls[self.cls_idx[lo:hi] - start] = self.cls_val[lo:hi]
        return cls

    # ---- the edits (each returns what undo() needs)
    def delete(self, idx) -> tuple:
        idx = np.unique(np.asarray(idx, np.int64))
        if self.deleted is None:
            self.deleted = np.zeros(self.n, bool)
        idx = idx[~self.deleted[idx]]
        self.deleted[idx] = True
        self.version += 1
        return ("delete", idx)

    def keep_only(self, idx) -> tuple:
        if self.deleted is None:
            self.deleted = np.zeros(self.n, bool)
        before = np.packbits(self.deleted)
        keep = np.zeros(self.n, bool)
        keep[np.asarray(idx, np.int64)] = True
        self.deleted |= ~keep
        self.version += 1
        return ("mask", before)

    def set_class(self, idx, value: int) -> tuple:
        idx = np.unique(np.asarray(idx, np.int64))
        pos = np.searchsorted(self.cls_idx, idx)
        ok = pos < len(self.cls_idx)
        present = np.zeros(len(idx), bool)
        present[ok] = self.cls_idx[pos[ok]] == idx[ok]
        prev = self.cls_val[pos[present]].copy()
        keep = np.ones(len(self.cls_idx), bool)
        keep[pos[present]] = False
        ci = np.concatenate([self.cls_idx[keep], idx])
        cv = np.concatenate([self.cls_val[keep], np.full(len(idx), int(value), np.uint8)])
        order = np.argsort(ci, kind="stable")
        self.cls_idx, self.cls_val = ci[order], cv[order]
        self.version += 1
        return ("class", idx, present, prev)

    def undo(self, record: tuple):
        kind = record[0]
        self.version += 1
        if kind == "delete":
            if self.deleted is not None:
                self.deleted[record[1]] = False
        elif kind == "mask":
            self.deleted = np.unpackbits(record[1], count=self.n).astype(bool)
        elif kind == "class":
            _k, idx, present, prev = record
            keep = ~np.isin(self.cls_idx, idx)
            ci = np.concatenate([self.cls_idx[keep], idx[present]])
            cv = np.concatenate([self.cls_val[keep], prev])
            order = np.argsort(ci, kind="stable")
            self.cls_idx, self.cls_val = ci[order], cv[order]

    def state(self) -> tuple:
        """A copy of the edits (for undo / redo); the same object while they don't change."""
        c = self.__dict__.get("_state")
        if c is None or c[0] != self.version:
            c = (self.version, (None if self.deleted is None or not self.deleted.any() else np.packbits(self.deleted),
                                self.cls_idx.copy(), self.cls_val.copy(), tuple(self.log)))
            self._state = c
        return c[1]

    def set_state(self, state: tuple):
        d, ci, cv, log = state
        self.deleted = None if d is None else np.unpackbits(d, count=self.n).astype(bool)
        self.cls_idx, self.cls_val, self.log = ci.copy(), cv.copy(), list(log)
        self.version += 1
        self._state = (self.version, state)

    def digest(self) -> str:
        """Changes whenever the edits do (part of the processed-surface cache's identity)."""
        import hashlib

        h = hashlib.sha1()
        if self.deleted is not None:
            h.update(np.packbits(self.deleted).tobytes())
        h.update(self.cls_idx.tobytes())
        h.update(self.cls_val.tobytes())
        return h.hexdigest()[:16]

    def describe(self) -> str:
        parts = []
        if self.n_deleted:
            parts.append(f"{self.n_deleted:,} points deleted")
        if len(self.cls_idx):
            parts.append(f"{len(self.cls_idx):,} reclassified")
        return ", ".join(parts) or "no edits"

    # ---- storage
    def save(self, path: str):
        arrays = {"n": np.array(self.n), "cls_idx": self.cls_idx, "cls_val": self.cls_val,
                  "log": np.array("\n".join(self.log))}
        if self.deleted is not None and self.deleted.any():
            arrays["deleted"] = np.packbits(self.deleted)
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        tmp = path + ".tmp.npz"
        np.savez_compressed(tmp, **arrays)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str, cloud_path: str) -> "PointEdits":
        with np.load(path, allow_pickle=False) as z:
            out = cls(cloud_path, int(z["n"]))
            if "deleted" in z:
                out.deleted = np.unpackbits(z["deleted"], count=out.n).astype(bool)
            out.cls_idx = z["cls_idx"].astype(np.int64)
            out.cls_val = z["cls_val"].astype(np.uint8)
            log = str(z["log"]) if "log" in z else ""
            out.log = [x for x in log.split("\n") if x]
        return out


def point_count(path: str) -> int:
    import laspy

    with laspy.open(path) as r:
        return int(r.header.point_count)


def select_indices(path: str, selection: "Selection", edits: Optional[PointEdits] = None,
                   chunk_size: int = 5_000_000, progress: ProgressFn = None,
                   cancelled: Callable[[], bool] = lambda: False) -> np.ndarray:
    """File indices of the (not deleted) points a selection takes."""
    import laspy

    poly, bounds = selection._footprint()
    out = []
    with laspy.open(path) as reader:
        n = int(reader.header.point_count)
        start = 0
        for chunk in reader.chunk_iterator(chunk_size):
            if cancelled():
                raise InterruptedError("Cancelled")
            cls = np.asarray(chunk.classification)
            if edits is not None:
                cls = edits.classes(start, cls)
            m = selection.mask(chunk.x, chunk.y, chunk.z, cls, poly, bounds)
            if edits is not None:
                alive = edits.alive(start, len(m))
                if alive is not None:
                    m &= alive
            out.append(start + np.flatnonzero(m))
            start += len(m)
            if progress:
                progress(f"Selecting points: {start:,}/{n:,}", start / max(n, 1))
    return np.concatenate(out) if out else np.zeros(0, np.int64)


_RGB_FORMAT = {0: 2, 1: 3, 2: 2, 3: 3, 4: 5, 5: 5, 6: 7, 7: 7, 8: 8, 9: 10, 10: 10}  # the same + RGB


def _rgb_header(header):
    """A header like `header` whose point format holds RGB (LAS 1.4 for the 1.4 formats)."""
    import laspy

    fid = _RGB_FORMAT.get(header.point_format.id, 3)
    if fid == header.point_format.id:
        return header, False
    version = header.version if fid < 6 or str(header.version) >= "1.4" else laspy.header.Version(1, 4)
    out = laspy.LasHeader(point_format=fid, version=version)
    out.offsets, out.scales = header.offsets, header.scales
    for v in header.vlrs:
        if type(v).__name__ != "ExtraBytesVlr":  # remade by add_extra_dim
            out.vlrs.append(v)
    for dim in header.point_format.extra_dimensions:
        out.add_extra_dim(laspy.ExtraBytesParams(name=dim.name, type=dim.dtype))
    return out, True


def _reprojected_header(header, transform: Callable, crs, z_changes: bool):
    """A copy of `header` for points written in another coordinate system: offsets at the new coordinates, a
    scale that keeps about a millimetre (1e-8 degree for latitude / longitude) and the new CRS's VLR."""
    import copy

    out = copy.deepcopy(header)
    mins, maxs = np.asarray(header.mins, float), np.asarray(header.maxs, float)
    gx = np.array([mins[0], maxs[0], mins[0], maxs[0], (mins[0] + maxs[0]) / 2])
    gy = np.array([mins[1], mins[1], maxs[1], maxs[1], (mins[1] + maxs[1]) / 2])
    gz = np.full(5, (mins[2] + maxs[2]) / 2)
    x, y, z = transform(gx, gy, gz)
    geographic = crs is not None and getattr(crs, "is_geographic", False)
    sx = 1e-8 if geographic else min(float(header.scales[0]), 0.001)
    sz = min(float(header.scales[2]), 0.001) if z_changes else float(header.scales[2])
    out.scales = np.array([sx, sx, sz])
    out.offsets = np.array([np.floor(np.nanmin(x)), np.floor(np.nanmin(y)),
                            np.floor(np.nanmin(z)) if z_changes else float(header.offsets[2])])
    from laspy.vlrs.vlrlist import VLRList

    out.vlrs = VLRList([v for v in header.vlrs if getattr(v, "user_id", "") != "LASF_Projection"])
    if getattr(out, "evlrs", None):
        out.evlrs = VLRList([v for v in out.evlrs if getattr(v, "user_id", "") != "LASF_Projection"])
    if crs is not None:
        out.add_crs(crs)
    return out


def export_point_cloud(src: str, dst: str, edits: Optional[PointEdits], chunk_size: int = 2_000_000,
                       progress: ProgressFn = None, colour: Optional[Callable] = None,
                       transform: Optional[Callable] = None, crs=None, z_changes: bool = False) -> int:
    """Write the point cloud with its edits (deleted points left out, classes changed). Returns points written.
    colour: (x, y, z) -> (rgb uint8 (N, 3), covered bool (N,)) writes those colours into the copy (e.g. from an
    orthophoto); points it doesn't cover keep theirs (or black if the file had none). Without RGB in the file's
    point format, the copy gets the same format plus RGB.
    transform: (x, y, z) file coordinates -> (x, y, z) in the coordinate system `crs` (pyproj), which is written in
    the copy's header (z_changes: the elevations are converted too)."""
    import laspy

    if os.path.abspath(src) == os.path.abspath(dst):
        raise ValueError("Export to a new file: the original is kept unchanged.")
    tmp = dst + ".partial" + os.path.splitext(dst)[1]
    written = 0
    try:
        with laspy.open(src) as reader:
            n = int(reader.header.point_count)
            header, convert = (_rgb_header(reader.header) if colour is not None else (reader.header, False))
            if transform is not None:
                header = _reprojected_header(header, transform, crs, z_changes)
                convert = True
            with laspy.open(tmp, mode="w", header=header, do_compress=dst.lower().endswith(".laz")) as w:
                start = 0
                for chunk in reader.chunk_iterator(chunk_size):
                    count = len(chunk)
                    if edits is not None and len(edits.cls_idx):
                        cls = edits.classes(start, np.asarray(chunk.classification))
                        chunk.classification = cls
                    alive = edits.alive(start, count) if edits is not None else None
                    out = chunk[alive] if alive is not None else chunk
                    if transform is not None and len(out):
                        fx, fy, fz = np.asarray(out.x), np.asarray(out.y), np.asarray(out.z)
                    if convert and len(out):
                        rec = laspy.ScaleAwarePointRecord.zeros(len(out), header=header)
                        have = set(header.point_format.dimension_names)
                        skip = {"X", "Y", "Z"} if transform is not None else set()
                        for name in out.point_format.dimension_names:
                            if name in have and name not in skip:
                                rec[name] = out[name]
                        out = rec
                    if transform is not None and len(out):
                        tx, ty, tz = transform(fx, fy, fz)
                        if not (np.all(np.isfinite(tx)) and np.all(np.isfinite(ty)) and np.all(np.isfinite(tz))):
                            raise ValueError("Some points could not be transformed into the export's coordinate "
                                             "system (outside its area, or of the geoid model?).")
                        out.x, out.y, out.z = tx, ty, tz
                    if colour is not None and len(out):
                        rgb, cov = colour(fx, fy, fz) if transform is not None else \
                            colour(np.asarray(out.x), np.asarray(out.y), np.asarray(out.z))
                        rgb16 = rgb.astype(np.uint16) * 257
                        for i, band in enumerate(("red", "green", "blue")):
                            col = np.array(out[band], dtype=np.uint16, copy=True)
                            col[cov] = rgb16[cov, i]
                            out[band] = col
                    if len(out):
                        w.write_points(out)
                        written += len(out)
                    start += count
                    if progress:
                        progress(f"Exporting points: {start:,}/{n:,}", start / max(n, 1))
        if written == 0:
            raise ValueError("Every point is deleted: nothing to export.")
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return written


_DISPLAY_KEYS = ("display_xyz", "display_rgb", "display_intensity", "display_class", "display_index")


def apply_display(surface, edits: Optional[PointEdits]) -> bool:
    """Show a surface's display points with the edits (deleted points hidden, new classes). The points as read are
    kept, so undoing an edit brings them back. False if the surface can't tell its points' order in the file
    (a cache from before 0.9): regenerate it to see the edits."""
    if surface is None or getattr(surface, "display_xyz", None) is None:
        return True
    orig = surface.__dict__.get("_display_as_read")
    if orig is None:
        if getattr(surface, "display_index", None) is None:
            return False
        orig = {k: getattr(surface, k, None) for k in _DISPLAY_KEYS}
        surface._display_as_read = orig
    idx = orig["display_index"]
    keep = None
    if edits is not None and edits.deleted is not None:
        keep = ~edits.deleted[idx]
    for k in _DISPLAY_KEYS:
        v = orig[k]
        setattr(surface, k, v if v is None or keep is None else v[keep])
    if edits is not None and len(edits.cls_idx) and surface.display_class is not None:
        di = surface.display_index
        pos = np.searchsorted(edits.cls_idx, di)
        ok = pos < len(edits.cls_idx)
        hit = np.zeros(len(di), bool)
        hit[ok] = edits.cls_idx[pos[ok]] == di[ok]
        if hit.any():
            cls = np.array(surface.display_class, copy=True)
            cls[hit] = edits.cls_val[pos[hit]]
            surface.display_class = cls
    return True


def merge_census(parts: list) -> Census:
    """One census of several point clouds."""
    out = Census()
    zs, cs, keep = [], [], True
    lo, hi = np.inf, -np.inf
    for c in parts:
        out.total += c.total
        out.inside += c.inside
        for k, v in c.by_class.items():
            out.by_class[k] = out.by_class.get(k, 0) + v
        if c.inside:
            lo, hi = min(lo, c.zrange[0]), max(hi, c.zrange[1])
        if c.z is None:
            keep = False
        elif keep:
            zs.append(c.z)
            cs.append(c.cls)
    out.by_class = dict(sorted(out.by_class.items()))
    if keep:
        out.z = np.concatenate(zs) if zs else np.zeros(0, np.float32)
        out.cls = np.concatenate(cs) if cs else np.zeros(0, np.uint8)
    if out.inside:
        out.zrange = (lo, hi)
    return out
