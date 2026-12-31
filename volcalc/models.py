"""Datasets of a site besides the one its volumes are measured on (the ★ surface): point clouds (each gridded into
its own surface) and DEMs / DSMs. Historically "surface models"; the names stay in the code and the project file.

A model can be
- the **volume top**: volumes are computed from it instead of the site surface (Site.volume_surface);
- a **volume base**: BaseMethod.SURFACE measures a volume down to it (VolumeSettings.base_surface), e.g. a ground
  survey from before the pile was placed;
- one side of a **change**: the cut / fill difference between two surfaces (compute_change).

Models are matched to the site surface first (match_surface): reprojected if their coordinate system differs, and
their elevations converted to the site surface's vertical unit, so every comparison is like with like.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from affine import Affine

from .surface import Surface

PRIMARY = ""  # in Site.volume_surface / a change: the site surface (generated from the point cloud or the DEM)
KINDS = ["Point cloud", "DEM", "DSM", "Design", "Other"]
POINT_CLOUD_EXT = (".las", ".laz")


def is_point_cloud(path: str) -> bool:
    return os.path.splitext(path or "")[1].lower() in POINT_CLOUD_EXT
MODEL_EXT = (".tif", ".tiff", ".img", ".vrt", ".asc", ".las", ".laz")


@dataclass
class SurfaceModel:
    """An extra surface of a site (serialised in the project)."""
    name: str
    path: str
    kind: str = "DEM"  # a label: Point cloud, DEM (bare ground), DSM (top of everything), Design, Other
    kwargs: dict = field(default_factory=dict)  # load options (a defined coordinate system, point cloud gridding)
    visible: bool = True  # a point cloud: its points; otherwise the surface
    stored_path: Optional[str] = None  # as written in the project file (when the file was not found)
    surface_visible: bool = True  # a point cloud's own surface

    @property
    def point_cloud(self) -> bool:
        return is_point_cloud(self.path or self.stored_path or "")

    def to_dict(self) -> dict:
        d = {"name": self.name, "kind": self.kind, "visible": self.visible}
        if not self.surface_visible:
            d["surface_visible"] = False

        if self.kwargs:
            d["kwargs"] = dict(self.kwargs)
        return d


@dataclass
class Change:
    """A comparison of two surfaces: a minus b (names; PRIMARY is the site surface)."""
    a: str
    b: str
    visible: bool = True

    @property
    def label(self) -> str:
        return f"{self.a or 'Site surface'} − {self.b or 'Site surface'}"

    def to_dict(self) -> dict:
        return {"a": self.a, "b": self.b, "visible": self.visible}

    @classmethod
    def from_dict(cls, d: dict) -> "Change":
        return cls(str(d.get("a", "")), str(d.get("b", "")), bool(d.get("visible", True)))


def unique_name(name: str, taken) -> str:
    taken = set(taken)
    if name not in taken:
        return name
    k = 2
    while f"{name} ({k})" in taken:
        k += 1
    return f"{name} ({k})"


def default_name(path: str) -> str:
    return os.path.splitext(os.path.basename(path))[0]


def guess_kind(path: str) -> str:
    if is_point_cloud(path):
        return "Point cloud"
    n = os.path.basename(path).lower()
    if any(t in n for t in ("dsm", "surface_model", "first")):
        return "DSM"
    if any(t in n for t in ("design", "grade", "plan")):
        return "Design"
    return "DEM"


# ---------------------------------------------------------------------------- matching to the site surface
def match_surface(model: Surface, target: Surface) -> Surface:
    """`model` in `target`'s coordinate system and vertical unit (at the model's own resolution). Reprojects
    with bilinear resampling when the systems differ; converts elevations when the vertical units differ.
    A model or target without a coordinate system is taken to be in the other's."""
    from .units import units_from_crs

    out = model
    tc, mc = target.crs, model.crs
    notes = []
    if tc is not None and mc is not None and not _same_crs(tc, mc):
        out = _reproject(model, tc)
        notes.append(f"reprojected from {mc.name}")
    if tc is not None and mc is not None:
        mz, tz = units_from_crs(mc).z_to_m, units_from_crs(tc).z_to_m
        if mz and tz and math.isfinite(mz) and math.isfinite(tz) and abs(mz / tz - 1) > 1e-9:
            if out is model:
                out = Surface(model.z.copy(), model.transform, model.crs, source=model.source, kind=model.kind,
                              info=dict(model.info))
            out.z = out.z * (mz / tz)
            notes.append(f"elevations converted to {units_from_crs(tc).z_name}")
            out.crs = tc
    if out is not model:
        out.info = dict(model.info, matched=notes)
        _carry_points(model, out, tc, mc)
        to_site = _file_to_site(tc, mc)
        first = getattr(model, "file_to_site", None)  # a lat/long file: already into its own UTM zone
        if first is not None and to_site is not None:
            out.file_to_site = lambda x, y, z, a=first, b=to_site: b(*a(x, y, z))
        else:
            out.file_to_site = to_site or first
    return out


def _file_to_site(tc, mc):
    """(x, y, z) in a point cloud file's coordinates -> the site's (None: the same)."""
    if tc is None or mc is None:
        return None
    from .units import units_from_crs

    t = None
    if not _same_crs(tc, mc):
        from pyproj import Transformer

        from .vdatum import horizontal_part

        t = Transformer.from_crs(horizontal_part(mc), horizontal_part(tc), always_xy=True)
    mz, tz = units_from_crs(mc).z_to_m, units_from_crs(tc).z_to_m
    f = mz / tz if mz and tz and math.isfinite(mz) and math.isfinite(tz) and abs(mz / tz - 1) > 1e-9 else 1.0
    if t is None and f == 1.0:
        return None

    def to_site(x, y, z):
        x, y, z = np.asarray(x, float), np.asarray(y, float), np.asarray(z, float)
        if t is not None:
            x, y = t.transform(x, y)
        return x, y, z * f

    return to_site


def _carry_points(model: Surface, out: Surface, tc, mc):
    """Keep a point cloud's display points with its matched surface (moved and scaled the same way)."""
    xyz = getattr(model, "display_xyz", None)
    for k in ("display_rgb", "display_intensity", "display_class", "display_index"):
        setattr(out, k, getattr(model, k, None))
    if xyz is None:
        out.display_xyz = None
        return
    xyz = np.array(xyz, float, copy=True)
    if tc is not None and mc is not None and not _same_crs(tc, mc):
        from pyproj import Transformer

        from .vdatum import horizontal_part

        t = Transformer.from_crs(horizontal_part(mc), horizontal_part(tc), always_xy=True)
        xyz[:, 0], xyz[:, 1] = t.transform(xyz[:, 0], xyz[:, 1])
    if tc is not None and mc is not None:
        from .units import units_from_crs

        mz, tz = units_from_crs(mc).z_to_m, units_from_crs(tc).z_to_m
        if mz and tz and math.isfinite(mz) and math.isfinite(tz) and abs(mz / tz - 1) > 1e-9:
            xyz[:, 2] *= mz / tz
    out.display_xyz = xyz


def _same_crs(a, b) -> bool:
    from .vdatum import horizontal_part

    try:
        return horizontal_part(a).equals(horizontal_part(b), ignore_axis_order=True)
    except Exception:  # noqa: BLE001
        return a == b


def _reproject(s: Surface, dst_crs) -> Surface:
    from rasterio.crs import CRS as RCRS
    from rasterio.warp import Resampling, calculate_default_transform, reproject

    from .vdatum import horizontal_part

    src = RCRS.from_wkt(horizontal_part(s.crs).to_wkt())
    dst = RCRS.from_wkt(horizontal_part(dst_crs).to_wkt())
    rows, cols = s.z.shape
    left, top = s.transform.c, s.transform.f
    right, bottom = left + cols * s.transform.a, top + rows * s.transform.e
    tr, w, h = calculate_default_transform(src, dst, cols, rows, left, bottom, right, top)
    out = np.full((h, w), np.nan, dtype="float64")
    reproject(s.z, out, src_transform=s.transform, src_crs=src, dst_transform=tr, dst_crs=dst,
              src_nodata=np.nan, dst_nodata=np.nan, resampling=Resampling.bilinear)
    return Surface(out, tr, dst_crs, source=s.source, kind=s.kind, info=dict(s.info))


# ---------------------------------------------------------------------------- change between two surfaces
@dataclass
class ChangeResult:
    label: str
    gain: float  # volume where a is above b (material added / a higher), native units³
    loss: float  # volume where a is below b
    net: float
    area: float  # area compared (both surfaces have data)
    changed_area: float  # |dz| > threshold
    dz_min: float
    dz_max: float
    dz_mean: float
    threshold: float
    units: dict
    gain_conv: dict
    loss_conv: dict
    net_conv: dict
    dz: Optional[np.ndarray] = field(default=None, repr=False)  # on a's grid (NaN outside)
    transform: Optional[Affine] = field(default=None, repr=False)

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__ if k not in ("dz", "transform")}


def compute_change(a: Surface, b: Surface, polygon=None, threshold: float = 0.0, label: str = "") -> ChangeResult:
    """a − b on a's grid (b matched to a first: match_surface). Optionally only inside a polygon. Differences
    smaller than `threshold` (in a's vertical unit) count as no change in the gain / loss totals."""
    from .units import units_from_crs
    from .volume import coverage_fraction

    b = match_surface(b, a)
    if polygon is not None:
        win = a.crop(polygon.bounds, pad_cells=2)
        frac = coverage_fraction(polygon, win)
    else:
        win = a
        frac = np.ones(a.z.shape)
    X, Y = win.centers()
    bz = b.sample_fast(X.ravel(), Y.ravel()).reshape(X.shape)
    dz = win.z - bz
    ok = np.isfinite(dz) & (frac > 0)
    if not ok.any():
        raise ValueError("The two surfaces don't overlap" + (" inside the polygon." if polygon is not None else "."))
    w = np.where(ok, frac, 0.0) * win.cell_area
    d = np.where(ok, dz, 0.0)
    big = np.abs(d) > threshold
    gain = float((np.where(big & (d > 0), d, 0.0) * w).sum())
    loss = float((np.where(big & (d < 0), -d, 0.0) * w).sum())
    u = units_from_crs(a.crs)
    udict = {"xy": u.xy_name, "z": u.z_name, "area_label": u.area_label, "volume_label": u.volume_label,
             "xy_to_m": u.xy_to_m, "z_to_m": u.z_to_m}
    vals = dz[ok]
    return ChangeResult(label=label, gain=gain, loss=loss, net=gain - loss, area=float(w.sum()),
                        changed_area=float(w[big & ok].sum()), dz_min=float(vals.min()), dz_max=float(vals.max()),
                        dz_mean=float(np.average(vals, weights=w[ok])), threshold=float(threshold), units=udict,
                        gain_conv=u.conversions(gain), loss_conv=u.conversions(loss),
                        net_conv=u.conversions(gain - loss), dz=np.where(ok, dz, np.nan), transform=win.transform)


def change_rgba(dz: np.ndarray, limit: Optional[float] = None, threshold: float = 0.0,
                alpha: int = 190) -> tuple:
    """Diverging colours for a change raster: blue where a is higher (gain), red where lower (loss), clear within
    the threshold. Returns (rgba uint8, limit used)."""
    fin = np.isfinite(dz)
    if limit is None or limit <= 0:
        limit = float(np.percentile(np.abs(dz[fin]), 98)) if fin.any() else 1.0
        limit = limit or 1.0
    t = np.clip(np.nan_to_num(dz) / limit, -1, 1)
    rgba = np.zeros(dz.shape + (4,), np.uint8)
    pos, neg = t > 0, t < 0
    a = np.abs(t)
    # white -> blue (gain), white -> red (loss)
    rgba[..., 0] = np.where(pos, 255 - a * 222, np.where(neg, 255 - a * 41, 255)).astype(np.uint8)
    rgba[..., 1] = np.where(pos, 255 - a * 153, np.where(neg, 255 - a * 214, 255)).astype(np.uint8)
    rgba[..., 2] = np.where(pos, 255 - a * 75, np.where(neg, 255 - a * 214, 255)).astype(np.uint8)
    show = fin & (np.abs(np.nan_to_num(dz)) > threshold)
    rgba[..., 3] = np.where(show, alpha, 0)
    return rgba, limit
