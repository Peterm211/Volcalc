"""Site contours: generation from the surface, and export to DXF, Shapefile, GeoPackage and GeoJSON.

The same lines are drawn on the map and exported, so what you see is what you get.
"""
from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass
from typing import Optional

import numpy as np
from shapely.geometry import LineString

MAX_CONTOUR_CELLS = 4_000_000  # grids larger than this are averaged down before contouring
SMOOTHING = {"none": 0.0, "light": 1.0, "medium": 2.0, "strong": 3.5}  # Gaussian sigma, in grid cells


@dataclass
class ContourSettings:
    interval: float = 0.0  # 0 = automatic
    index_every: int = 5  # every Nth contour is an index (major) contour
    base: float = 0.0  # contours are at base + k * interval
    smoothing: str = "light"
    min_length: float = 0.0  # drop closed loops shorter than this (0 = 4 cells): noise "bubbles"
    labels: bool = True
    minor_colour: str = "#c8a165"
    index_colour: str = "#ffd27a"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "ContourSettings":
        d = d or {}
        known = cls.__dataclass_fields__
        out = cls(**{k: v for k, v in d.items() if k in known})
        if out.smoothing not in SMOOTHING:
            out.smoothing = "light"
        out.index_every = max(int(out.index_every or 0), 0)
        return out


@dataclass
class ContourLine:
    level: float
    index: bool
    xy: np.ndarray  # (N, 2)

    @property
    def closed(self) -> bool:
        return len(self.xy) > 2 and np.allclose(self.xy[0], self.xy[-1])


def auto_interval(z: np.ndarray, target_lines: int = 25) -> float:
    """A round interval (1, 2, 2.5, 5 x 10^n) giving about `target_lines` contours over the relief."""
    f = z[np.isfinite(z)]
    if f.size < 4:
        return 1.0
    lo, hi = np.percentile(f, [0.5, 99.5])
    span = float(hi - lo)
    if span <= 0:
        return 1.0
    raw = span / target_lines
    e = math.floor(math.log10(raw))
    return min((m * 10**k for k in (e, e + 1) for m in (1, 2, 2.5, 5)), key=lambda c: abs(math.log(c / raw)))


def _smooth(z: np.ndarray, sigma: float) -> np.ndarray:
    """NaN-aware Gaussian smoothing (normalised convolution): voids stay voids, edges aren't pulled down."""
    if sigma <= 0:
        return z
    from scipy import ndimage

    valid = np.isfinite(z)
    num = ndimage.gaussian_filter(np.where(valid, z, 0.0), sigma, mode="nearest")
    den = ndimage.gaussian_filter(valid.astype(float), sigma, mode="nearest")
    with np.errstate(invalid="ignore", divide="ignore"):
        out = num / den
    return np.where(valid, out, np.nan)


def contour_grid(surface, max_cells: int = MAX_CONTOUR_CELLS, clip_bounds=None, pad_cells: int = 3):
    """(z, transform) used for contouring: the surface averaged down to at most max_cells (block means).
    clip_bounds: only the blocks around these bounds (as cropping the whole averaged grid with Surface.crop and
    pad_cells, without averaging the rest of the surface)."""
    from affine import Affine

    z = surface.z
    rows, cols = z.shape
    step = max(1, int(math.ceil(math.sqrt(rows * cols / max_cells))))
    if clip_bounds is not None:
        from .surface import Surface

        if step == 1:
            sub = surface.crop(clip_bounds, pad_cells=pad_cells)
            return sub.z, sub.transform
        # the averaged grid's cells around the bounds (Surface.crop's rule), then those blocks alone
        br, bc = rows // step, cols // step
        tr = surface.transform @ Affine.scale(step)
        shape_only = Surface(np.broadcast_to(np.float32(0), (br, bc)), tr, surface.crs)
        win = shape_only.crop(clip_bounds, pad_cells=pad_cells)
        c0 = int(round((win.transform.c - tr.c) / tr.a))
        r0 = int(round((win.transform.f - tr.f) / tr.e))
        h, w = win.z.shape
        blk = z[r0 * step:(r0 + h) * step, c0 * step:(c0 + w) * step].reshape(h, step, w, step)
        with np.errstate(invalid="ignore"):
            cnt = np.isfinite(blk).sum(axis=(1, 3))
            s = np.nansum(blk, axis=(1, 3))
            zz = np.where(cnt > 0, s / np.maximum(cnt, 1), np.nan)
        return zz, win.transform
    if step == 1:
        return z, surface.transform
    r, c = rows // step * step, cols // step * step
    blk = z[:r, :c].reshape(r // step, step, c // step, step)
    with np.errstate(invalid="ignore"):
        cnt = np.isfinite(blk).sum(axis=(1, 3))
        s = np.nansum(blk, axis=(1, 3))
        zz = np.where(cnt > 0, s / np.maximum(cnt, 1), np.nan)
    return zz, surface.transform @ Affine.scale(step)


def generate(surface, settings: Optional[ContourSettings] = None, clip=None,
             max_cells: int = MAX_CONTOUR_CELLS) -> tuple:
    """Contour lines of the surface. clip: optional shapely geometry (lines are cut to it).
    Returns (lines, interval used)."""
    import contourpy

    st = settings or ContourSettings()
    # with a clip, only the part of the grid that matters (averaged there alone)
    z, tr = contour_grid(surface, max_cells, clip_bounds=clip.bounds if clip is not None else None)
    interval = float(st.interval) if st.interval and st.interval > 0 else auto_interval(z)
    zs = _smooth(z, SMOOTHING[st.smoothing])
    fin = np.isfinite(zs)
    if fin.sum() < 4:
        return [], interval
    rows, cols = zs.shape
    xs = tr.c + (np.arange(cols) + 0.5) * tr.a
    ys = tr.f + (np.arange(rows) + 0.5) * tr.e
    gen = contourpy.contour_generator(xs, ys, np.ma.masked_invalid(zs), line_type="Separate")
    lo_k = math.ceil((float(np.nanmin(zs)) - st.base) / interval - 1e-9)
    hi_k = math.floor((float(np.nanmax(zs)) - st.base) / interval + 1e-9)
    if hi_k - lo_k > 5000:
        raise ValueError(f"An interval of {interval:g} gives {hi_k - lo_k:,} contour levels; use a larger one.")
    cell = abs(tr.a)
    min_len = st.min_length if st.min_length > 0 else 4 * cell
    tol = cell * 0.25  # simplify: removes the stair-step vertices without moving lines visibly
    out = []
    for k in range(lo_k, hi_k + 1):
        level = round(st.base + k * interval, 9)
        idx = st.index_every > 0 and k % st.index_every == 0
        for seg in gen.lines(level):
            seg = np.asarray(seg)
            if len(seg) < 2:
                continue
            ls = LineString(seg)
            closed = np.allclose(seg[0], seg[-1])
            if closed and ls.length < min_len:
                continue
            ls = ls.simplify(tol)
            if clip is not None:
                ls = ls.intersection(clip)
                if ls.is_empty:
                    continue
            for part in getattr(ls, "geoms", [ls]):
                if part.geom_type == "LineString" and len(part.coords) >= 2:
                    out.append(ContourLine(level, idx, np.asarray(part.coords)[:, :2]))
    return out, interval


def label_points(lines, spacing: float, index_only: bool = True, max_labels: int = 400):
    """[(x, y, angle_deg, level)] positions for contour labels: along each (index) line every `spacing`,
    angled with the line and kept upright."""
    out = []
    for ln in lines:
        if index_only and not ln.index:
            continue
        xy = ln.xy
        seg = np.hypot(*np.diff(xy, axis=0).T)
        L = float(seg.sum())
        if L < spacing * 0.6:
            continue
        n = max(1, int(L // spacing))
        cum = np.concatenate([[0], np.cumsum(seg)])
        for t in (np.arange(n) + 0.5) * L / n:
            i = min(int(np.searchsorted(cum, t, side="right")) - 1, len(seg) - 1)
            f = (t - cum[i]) / seg[i] if seg[i] > 0 else 0.0
            p = xy[i] + f * (xy[i + 1] - xy[i])
            ang = math.degrees(math.atan2(xy[i + 1, 1] - xy[i, 1], xy[i + 1, 0] - xy[i, 0]))
            if ang > 90:
                ang -= 180
            elif ang < -90:
                ang += 180
            out.append((float(p[0]), float(p[1]), ang, ln.level))
            if len(out) >= max_labels:
                return out
    return out


def level_text(level: float, interval: float) -> str:
    nd = 0 if interval >= 1 and float(interval).is_integer() else max(0, -math.floor(math.log10(interval)) + 1)
    nd = min(nd, 3)
    return f"{level:.{nd}f}"


# ---------------------------------------------------------------------- export
FORMATS = {"dxf": ("DXF (CAD)", ".dxf"), "gpkg": ("GeoPackage", ".gpkg"), "shp": ("Shapefile", ".shp"),
           "geojson": ("GeoJSON", ".geojson")}


def reprojected_lines(lines, rp) -> list:
    """Contour lines in an export's coordinate system (reproject.Reprojection): x / y reprojected; with another
    vertical datum each line's elevation is converted (at its vertices' mean)."""
    from dataclasses import replace

    if rp is None:
        return list(lines)
    out = []
    for ln in lines:
        if rp.changes_z:
            c = rp.coords(np.column_stack([ln.xy, np.full(len(ln.xy), float(ln.level))]))
            out.append(replace(ln, xy=c[:, :2], level=round(float(np.mean(c[:, 2])), 6)))
        else:
            out.append(replace(ln, xy=rp.coords(ln.xy)))
    return out


def export_contours(path: str, lines, interval: float, crs=None, fmt: Optional[str] = None,
                    labels: bool = True, z_unit: str = "", rp=None) -> dict:
    """Write contour lines. DXF: 2D polylines at their elevation on layers C-TOPO-MINR / C-TOPO-MAJR (US National
    CAD Standard names), with elevation labels on the index contours. GIS formats: one LineString per contour with
    'elev' and 'type' fields. rp: reproject.Reprojection to write them in another coordinate system."""
    if rp is not None:
        lines, crs = reprojected_lines(lines, rp), rp.dst
    fmt = fmt or os.path.splitext(path)[1].lower().lstrip(".")
    if fmt == "json":
        fmt = "geojson"
    if fmt not in FORMATS:
        raise ValueError(f"Unknown contour format '{fmt}'; choose from {list(FORMATS)}")
    if fmt == "dxf":
        import ezdxf

        if not lines:
            raise ValueError("There are no contour lines to export.")

        doc = ezdxf.new("R2010", setup=True)
        doc.header["$INSUNITS"] = 0
        for name, colour in (("C-TOPO-MINR", 8), ("C-TOPO-MAJR", 30), ("C-TOPO-TEXT", 7)):
            if name not in doc.layers:
                doc.layers.add(name, color=colour)
        msp = doc.modelspace()
        for ln in lines:
            pl = msp.add_lwpolyline([(float(x), float(y)) for x, y in ln.xy],
                                    dxfattribs={"layer": "C-TOPO-MAJR" if ln.index else "C-TOPO-MINR",
                                                "elevation": float(ln.level)})
            if len(ln.xy) > 2 and np.allclose(ln.xy[0], ln.xy[-1]):
                pl.closed = True
        if labels and lines:
            xs = np.concatenate([ln.xy[:, 0] for ln in lines])
            ys = np.concatenate([ln.xy[:, 1] for ln in lines])
            span = max(xs.max() - xs.min(), ys.max() - ys.min())
            h = max(span / 250, 1e-3)
            for x, y, ang, level in label_points(lines, spacing=span / 6, max_labels=2000):
                t = msp.add_text(level_text(level, interval),
                                 dxfattribs={"layer": "C-TOPO-TEXT", "height": h, "rotation": ang})
                t.set_placement((x, y, level), align=ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
        doc.saveas(path)
        return {"lines": len(lines), "format": "dxf"}
    from .exports import _write_layer

    if not lines:
        raise ValueError("There are no contour lines to export.")
    if fmt == "gpkg" and os.path.exists(path):
        os.remove(path)  # otherwise the layer would be appended to the old file

    driver = {"gpkg": "GPKG", "shp": "ESRI Shapefile", "geojson": "GeoJSON"}[fmt]
    recs = [{"elev": float(ln.level), "type": "index" if ln.index else "minor", "z_unit": z_unit} for ln in lines]
    _write_layer(path, "contours", driver, [LineString(ln.xy) for ln in lines], recs, crs, "LineString")
    return {"lines": len(lines), "format": fmt}
