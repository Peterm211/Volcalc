"""Orthophotos: read one over a surface's area (reprojected to the surface's coordinate system if needed) and
cut it to other grids for the map, the 3D view and the report.

The image is kept as uint8 RGBA (alpha 0 = no image) on its own north-up grid, `surface.ortho` with
`surface.ortho_transform`. Its pixel size is the image's own, but no finer than a quarter of the surface cell
and coarser if the area would need more than MAX_PIXELS pixels.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Optional

import numpy as np
from affine import Affine

MAX_PIXELS = 25_000_000  # ~100 MB as RGBA
ORTHO_EXT = (".tif", ".tiff", ".jp2", ".png", ".jpg", ".jpeg", ".img", ".vrt", ".ecw", ".sid")


def _to_uint8(data: np.ndarray, have: np.ndarray) -> np.ndarray:
    """8-bit images as they are; 16-bit and float images stretched (2-98 %) over the pixels that have data."""
    if data.dtype == np.uint8:
        return data
    vals = data[:, have].astype(np.float32) if have.any() else data.reshape(data.shape[0], -1).astype(np.float32)
    fin = vals[np.isfinite(vals)]
    lo, hi = (np.percentile(fin, [2, 98]) if fin.size else (0.0, 1.0))
    hi = hi if hi > lo else lo + 1.0
    out = (np.clip((np.nan_to_num(data.astype(np.float32), nan=lo) - lo) / (hi - lo), 0, 1) * 255)
    return out.astype(np.uint8)


@dataclass
class OrthoOptions:
    """How an orthophoto is read: a coordinate system defined for it (when its file has none or the wrong one),
    a registration shift in that system's units, black edges made transparent, a contrast stretch."""
    crs: Optional[str] = None
    shift_x: float = 0.0
    shift_y: float = 0.0
    clear_black: bool = False
    black_level: int = 10  # 0-255: darker pixels count as black
    contrast: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        return {k: v for k, v in d.items() if v != getattr(OrthoOptions(), k)}

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "OrthoOptions":
        d = d or {}
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})

    @property
    def registration_changed(self) -> bool:
        return bool(self.crs) or bool(self.shift_x) or bool(self.shift_y)


def file_info(path: str) -> dict:
    """What the orthophoto's file says about itself: size, pixel size, corners, coordinate system, bands."""
    import rasterio

    with rasterio.open(path) as ds:
        b = ds.bounds
        return {"width": ds.width, "height": ds.height, "bands": ds.count, "dtype": ds.dtypes[0],
                "pixel": (abs(ds.transform.a), abs(ds.transform.e)), "rotated": not ds.transform.is_rectilinear,
                "bounds": (b.left, b.bottom, b.right, b.top),
                "crs": ds.crs.to_wkt() if ds.crs else None, "has_alpha": ds.count == 4 or bool(ds.nodata is not None)
                or any(f.name in ("per_dataset", "alpha") for f in ds.mask_flag_enums[0])}


def clear_black(rgba: np.ndarray, level: int = 10) -> int:
    """Makes near-black areas connected to the image's edge (or to its transparent parts) transparent: the
    black collar around an orthophoto. Black inside the image (shadows) is kept. Returns pixels cleared."""
    from scipy import ndimage

    dark = (rgba[..., :3].max(axis=2) <= level) & (rgba[..., 3] > 0)
    if not dark.any():
        return 0
    lab, n = ndimage.label(dark)
    edge = np.zeros(n + 1, bool)
    for side in (lab[0], lab[-1], lab[:, 0], lab[:, -1]):
        edge[np.unique(side)] = True
    clear = rgba[..., 3] == 0
    if clear.any():  # next to parts that are already transparent
        touch = ndimage.binary_dilation(clear) & dark
        edge[np.unique(lab[touch])] = True
    edge[0] = False
    out = edge[lab]
    rgba[out, 3] = 0
    return int(out.sum())


def stretch(rgba: np.ndarray, lo_pct: float = 2, hi_pct: float = 98) -> None:
    """Contrast stretch of each colour band (2-98 % of the pixels with image), in place."""
    have = rgba[..., 3] > 0
    if not have.any():
        return
    for b in range(3):
        band = rgba[..., b]
        vals = band[have]
        if vals.size > 2_000_000:
            vals = vals[:: vals.size // 2_000_000]
        lo, hi = np.percentile(vals, [lo_pct, hi_pct])
        if hi <= lo:
            continue
        lut = np.clip((np.arange(256) - lo) * 255.0 / (hi - lo), 0, 255).astype(np.uint8)
        rgba[..., b] = lut[band]


def read_ortho(path: str, surface, max_pixels: int = MAX_PIXELS, min_cell: Optional[float] = None,
               options: Optional[OrthoOptions] = None):
    """(rgba uint8 (rows, cols, 4), Affine) of the orthophoto over the surface's extent, in the surface's
    coordinate system. Raises ValueError when it has no coordinate system or doesn't overlap the surface."""
    import rasterio
    from rasterio.enums import ColorInterp, Resampling
    from rasterio.vrt import WarpedVRT
    from rasterio.windows import from_bounds

    from .crs import parse

    opt = options or OrthoOptions()
    xmin, ymin, xmax, ymax = surface.bounds
    with rasterio.open(path) as src:
        src_crs = rasterio.crs.CRS.from_wkt(parse(opt.crs).to_wkt()) if opt.crs else src.crs
        if src_crs is None and surface.crs is not None:
            raise ValueError("The orthophoto has no coordinate system: define it in Site ▸ Orthophoto Properties "
                             "(or use a GeoTIFF, or an image with a world file and .prj).")
        src_tr = src.transform
        if opt.shift_x or opt.shift_y:
            src_tr = Affine.translation(opt.shift_x, opt.shift_y) @ src_tr
        same = surface.crs is None or src_crs is None or src_crs == surface.crs
        if same and not opt.registration_changed:
            ds = src
        else:
            dst = src_crs if same else surface.crs
            kw = {}
            if opt.registration_changed:  # the output grid must come from the shifted / redefined placement
                from rasterio.transform import array_bounds
                from rasterio.warp import calculate_default_transform

                left, bottom, right, top = array_bounds(src.height, src.width, src_tr)
                dtr, w, h = calculate_default_transform(src_crs, dst, src.width, src.height, left, bottom, right, top)
                kw = {"src_crs": src_crs, "src_transform": src_tr, "transform": dtr, "width": w, "height": h}
            ds = WarpedVRT(src, crs=dst, resampling=Resampling.bilinear, **kw)
        try:
            b = ds.bounds
            x0, x1 = max(xmin, b.left), min(xmax, b.right)
            y0, y1 = max(ymin, b.bottom), min(ymax, b.top)
            if x1 <= x0 or y1 <= y0:
                raise ValueError("The orthophoto does not overlap the surface (check that both are in the same "
                                 "area and coordinate system).")
            native = max(abs(ds.transform.a), abs(ds.transform.e))
            px = max(native, (min_cell if min_cell is not None else abs(surface.transform.a) / 4))
            px = max(px, math.sqrt((x1 - x0) * (y1 - y0) / max_pixels))
            cols = max(1, int(math.ceil((x1 - x0) / px)))
            rows = max(1, int(math.ceil((y1 - y0) / px)))
            x1, y0 = x0 + cols * px, y1 - rows * px
            win = from_bounds(x0, y0, x1, y1, ds.transform)
            rs = Resampling.average if px > native * 1.5 else Resampling.bilinear
            interp = list(src.colorinterp)
            if src.count >= 3:
                pick = {ci: i + 1 for i, ci in enumerate(interp)}
                bands = [pick.get(ColorInterp.red, 1), pick.get(ColorInterp.green, 2), pick.get(ColorInterp.blue, 3)]
            else:
                bands = [1]
            paletted = src.count == 1 and interp and interp[0] == ColorInterp.palette
            data = ds.read(bands, window=win, out_shape=(len(bands), rows, cols),
                           resampling=Resampling.nearest if paletted else rs, boundless=False)
            mask = ds.read_masks(bands[0], window=win, out_shape=(rows, cols), resampling=Resampling.nearest,
                                 boundless=False) > 0
            if paletted:
                cmap = src.colormap(1)
                lut = np.zeros((256, 3), np.uint8)
                for k, c in cmap.items():
                    if 0 <= k < 256:
                        lut[k] = c[:3]
                rgb = lut[data[0].astype(np.uint8)]
            else:
                d8 = _to_uint8(data, mask)
                rgb = np.repeat(d8, 3, axis=0).transpose(1, 2, 0) if len(bands) == 1 else d8.transpose(1, 2, 0)
        finally:
            if ds is not src:
                ds.close()
    rgba = np.empty((rows, cols, 4), np.uint8)
    rgba[..., :3] = rgb
    rgba[..., 3] = np.where(mask, 255, 0)
    if opt.clear_black:
        clear_black(rgba, opt.black_level)
    if opt.contrast:
        stretch(rgba)
    return np.ascontiguousarray(rgba), Affine(px, 0, x0, 0, -px, y1)


def write_geotiff(path: str, rgba: np.ndarray, transform: Affine, crs) -> None:
    """The orthophoto as VolCalc shows it (cut to the site, reprojected, cleaned) as an RGBA GeoTIFF."""
    import rasterio

    rows, cols = rgba.shape[:2]
    with rasterio.open(path, "w", driver="GTiff", width=cols, height=rows, count=4, dtype="uint8",
                       crs=crs.to_wkt() if crs is not None else None, transform=transform, photometric="RGB",
                       compress="deflate", tiled=True, alpha="YES") as ds:
        ds.write(np.moveaxis(rgba, 2, 0))


def downsample(rgba: np.ndarray, transform: Affine, factor: int):
    """Average blocks of factor × factor pixels (only those with image); alpha marks blocks with any image."""
    if factor <= 1:
        return rgba, transform
    rows, cols = rgba.shape[:2]
    r2, c2 = rows // factor, cols // factor
    if r2 < 1 or c2 < 1:
        return rgba, transform
    out = np.empty((r2, c2, 4), np.uint8)
    step = max(1, 4_000_000 // max(cols * factor, 1))  # rows of blocks per chunk: bounded memory
    for r0 in range(0, r2, step):
        r1 = min(r0 + step, r2)
        blk = rgba[r0 * factor:r1 * factor, :c2 * factor].reshape(r1 - r0, factor, c2, factor, 4)
        a = (blk[..., 3] > 0).astype(np.float32)
        n = a.sum(axis=(1, 3))
        s = (blk[..., :3].astype(np.float32) * a[..., None]).sum(axis=(1, 3))
        out[r0:r1, :, :3] = np.clip(s / np.maximum(n, 1)[..., None], 0, 255).astype(np.uint8)
        out[r0:r1, :, 3] = np.where(n > 0, 255, 0)
    return out, transform @ Affine.scale(factor, factor)


def limited(rgba: np.ndarray, transform: Affine, max_pixels: int):
    """The image downsampled (whole blocks) to at most max_pixels."""
    f = int(math.ceil(math.sqrt(rgba.shape[0] * rgba.shape[1] / max_pixels))) if max_pixels else 1
    return downsample(rgba, transform, f)


def window(surface, bounds, max_pixels: int = 4_000_000):
    """The part of the surface's orthophoto inside bounds (xmin, ymin, xmax, ymax), at most max_pixels:
    (rgba, transform) or None."""
    img, tr = getattr(surface, "ortho", None), getattr(surface, "ortho_transform", None)
    if img is None or tr is None:
        return None
    xmin, ymin, xmax, ymax = bounds
    px = abs(tr.a)
    rows, cols = img.shape[:2]
    c0 = max(int(math.floor((xmin - tr.c) / px)), 0)
    c1 = min(int(math.ceil((xmax - tr.c) / px)), cols)
    r0 = max(int(math.floor((tr.f - ymax) / px)), 0)
    r1 = min(int(math.ceil((tr.f - ymin) / px)), rows)
    if c1 <= c0 or r1 <= r0:
        return None
    sub = img[r0:r1, c0:c1]
    return limited(sub, Affine(px, 0, tr.c + c0 * px, 0, -px, tr.f - r0 * px), max_pixels)


def on_grid(surface, transform: Affine, shape) -> Optional[np.ndarray]:
    """The orthophoto sampled at the centres of a grid's cells (averaged first when the grid is coarser):
    rgba uint8 of `shape`, or None without an orthophoto."""
    img, tr = getattr(surface, "ortho", None), getattr(surface, "ortho_transform", None)
    if img is None or tr is None:
        return None
    f = int(abs(transform.a) / abs(tr.a))
    if f >= 2:
        img, tr = downsample(img, tr, f)
    rows, cols = shape
    xs = transform.c + (np.arange(cols) + 0.5) * transform.a
    ys = transform.f + (np.arange(rows) + 0.5) * transform.e
    ci = np.floor((xs - tr.c) / tr.a).astype(np.int64)
    ri = np.floor((ys - tr.f) / tr.e).astype(np.int64)
    okc = (ci >= 0) & (ci < img.shape[1])
    okr = (ri >= 0) & (ri < img.shape[0])
    out = np.zeros((rows, cols, 4), np.uint8)
    sub = img[np.clip(ri, 0, img.shape[0] - 1)][:, np.clip(ci, 0, img.shape[1] - 1)]
    ok = okr[:, None] & okc[None, :]
    out[ok] = sub[ok]
    return out


def sample_points(rgba, transform: Affine, x, y):
    """The orthophoto's colour under each point: (rgb uint8 (N, 3), covered bool (N,)). Nothing is stored: the
    points keep their own colours."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    rgb = np.zeros((len(x), 3), np.uint8)
    if rgba is None or transform is None or not len(x):
        return rgb, np.zeros(len(x), bool)
    ci = np.floor((x - transform.c) / transform.a).astype(np.int64)
    ri = np.floor((y - transform.f) / transform.e).astype(np.int64)
    ok = (ci >= 0) & (ci < rgba.shape[1]) & (ri >= 0) & (ri < rgba.shape[0])
    px = rgba[ri[ok], ci[ok]]
    have = px[:, 3] > 0
    idx = np.flatnonzero(ok)[have]
    rgb[idx] = px[have, :3]
    cov = np.zeros(len(x), bool)
    cov[idx] = True
    return rgb, cov


def attach(surface, rgba, transform):
    """Give a surface (and the raw surface behind an exclusion copy) the orthophoto; None removes it."""
    from .exclusions import raw_of

    for s in {id(surface): surface, id(raw_of(surface)): raw_of(surface)}.values():
        s.ortho, s.ortho_transform = rgba, transform
    return surface


def placement(path: str, surface, options: Optional[OrthoOptions] = None) -> dict:
    """Where the orthophoto lands with these options: its bounds in the surface's coordinate system and how much
    of the surface it covers (for the properties dialog). Raises ValueError like read_ortho."""
    import rasterio
    from rasterio.warp import transform_bounds

    from .crs import parse

    opt = options or OrthoOptions()
    with rasterio.open(path) as src:
        src_crs = parse(opt.crs) if opt.crs else (parse(src.crs.to_wkt()) if src.crs else None)
        b = src.bounds
        left, bottom, right, top = b.left + opt.shift_x, b.bottom + opt.shift_y, b.right + opt.shift_x, \
            b.top + opt.shift_y
    if src_crs is None and surface.crs is not None:
        raise ValueError("The orthophoto has no coordinate system: define it.")
    if src_crs is not None and surface.crs is not None and not src_crs.equals(surface.crs, ignore_axis_order=True):
        left, bottom, right, top = transform_bounds(src_crs, surface.crs, left, bottom, right, top, densify_pts=21)
    sx0, sy0, sx1, sy1 = surface.bounds
    ix = max(0.0, min(right, sx1) - max(left, sx0))
    iy = max(0.0, min(top, sy1) - max(bottom, sy0))
    cover = ix * iy / max((sx1 - sx0) * (sy1 - sy0), 1e-12)
    return {"bounds": (left, bottom, right, top), "cover": cover, "crs": src_crs}
