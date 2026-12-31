"""Reprojecting exports: write a layer in another coordinate system than the site's.

`plan_export(site_crs, target)` works out how to take site coordinates (x, y and elevation) to the target system;
the result transforms arrays, shapely geometries and rasters. The elevations:

* target without a vertical datum (or the same one as the site): elevations are written unchanged, in the site's
  units, and only x / y are reprojected;
* target with another vertical datum (or ellipsoidal heights): a full 3D transformation through PROJ, which needs
  the site's vertical datum to be known and, between a geoid-based datum and the ellipsoid, the geoid model grid
  (e.g. GEOID18). A missing grid is reported (vdatum.download_grids() / add_grid_file() supply it) rather than
  quietly ignoring the geoid.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from . import vdatum as vd


@dataclass
class Reprojection:
    src: object  # site CRS (pyproj), may be compound
    dst: object  # target CRS as written in the files (horizontal, compound or 3D)
    mode: str = "horizontal"  # horizontal (z unchanged) | full (3D)
    plan: Optional[vd.Plan] = None
    warnings: list = field(default_factory=list)
    message: str = ""
    _xy: object = None  # pyproj Transformer (horizontal part)

    @property
    def changes_z(self) -> bool:
        return self.mode == "full"

    def xy(self, x, y):
        x = np.asarray(x, float)
        y = np.asarray(y, float)
        if self._xy is None:
            return x, y
        xo, yo = self._xy.transform(x, y)
        return np.asarray(xo, float), np.asarray(yo, float)

    def xyz(self, x, y, z):
        """(x, y, z) arrays in the target system (z: NaN stays NaN)."""
        if self.mode == "full":
            xo, yo, zo = vd.apply(self.plan, x, y, z)
            return xo, yo, zo
        xo, yo = self.xy(x, y)
        return xo, yo, np.asarray(z, float)

    def coords(self, a: np.ndarray) -> np.ndarray:
        """An (N, 2) or (N, 3) array of coordinates in the target system."""
        a = np.asarray(a, float)
        if a.ndim != 2 or len(a) == 0:
            return a
        if a.shape[1] >= 3:
            x, y, z = self.xyz(a[:, 0], a[:, 1], a[:, 2])
            return np.column_stack([x, y, z])
        x, y = self.xy(a[:, 0], a[:, 1])
        return np.column_stack([x, y])

    def geometry(self, g):
        """A shapely geometry in the target system (z of 3D geometries converted too)."""
        if g is None or g.is_empty:
            return g
        import shapely

        has_z = shapely.has_z(g)
        if has_z and self.changes_z:
            return shapely.transform(g, lambda c: self.coords(c), include_z=True)
        return shapely.transform(g, lambda c: self.coords(c[:, :2]) if not has_z else
                                 np.column_stack([self.coords(c[:, :2]), c[:, 2]]), include_z=has_z)

    def describe(self) -> str:
        """One line for files and messages: what was done."""
        return self.message


def _name(c) -> str:
    return getattr(c, "name", str(c)) if c is not None else "none"


def plan_export(site_crs, target, operation: Optional[str] = None) -> Reprojection:
    """How to write site coordinates in `target`. Raises ValueError with a readable reason when it can't be done
    (no site system, unknown site vertical datum for an elevation change, missing geoid grid)."""
    from pyproj import Transformer

    src = vd.to_crs(site_crs)
    dst = vd.to_crs(target)
    if dst is None:
        raise ValueError("Choose a coordinate system to export in.")
    if src is None:
        raise ValueError("The site has no coordinate system, so its data can't be reprojected: define it first "
                         "(Site ▸ Define Coordinate System…).")
    src_h, dst_h = vd.horizontal_part(src), vd.horizontal_part(dst)
    src_v, dst_v = vd.vertical_part(src), vd.vertical_part(dst)
    r = Reprojection(src=src, dst=dst)
    if not vd.same_crs(src_h, dst_h):
        r._xy = Transformer.from_crs(src_h, dst_h, always_xy=True)
    same_v = dst_v is None or (src_v is not None and (src_v == dst_v if isinstance(src_v, str) or isinstance(
        dst_v, str) else vd.same_crs(src_v, dst_v)))
    if same_v:
        r.mode = "horizontal"
        if dst_v is None:
            r.dst = dst_h if src_v is None else vd.make_3d(dst_h, src_v)  # the elevations keep the site's datum
        z_unit = _z_unit(src)
        r.message = (f"Reprojected from {_name(src_h)} to {_name(dst_h)}" if r._xy is not None
                     else f"In {_name(dst_h)} (the site's system)") + \
            f"; elevations unchanged ({vd.vertical_name(src_v) if src_v else 'vertical datum not set'}" + \
            (f", {z_unit}" if z_unit else "") + ")."
        if r._xy is not None and z_unit and not dst_h.is_geographic and _h_unit(dst_h) and _h_unit(dst_h) != z_unit:
            r.warnings.append(f"Elevations stay in {z_unit} while the new x / y are in {_h_unit(dst_h)}.")
        return r
    if src_v is None:
        raise ValueError("To convert elevations to " + vd.vertical_name(dst_v) + ", the site's vertical datum must "
                         "be known: set it in Site ▸ Define Coordinate System…, or export to a system without a "
                         "vertical datum (elevations are then written unchanged).")
    p = vd.plan(src_h, src_v, dst_h, surface_v=dst_v, file_z_to_m=vd.vertical_to_m(src_v),
                surface_z_to_m=vd.vertical_to_m(dst_v) or 1.0, operation=operation)
    if not p.ok:
        raise ValueError(p.error)
    r.mode, r.plan = "full", p
    r.dst = vd.make_3d(dst_h, dst_v)
    r.warnings += list(p.warnings)
    r.message = ((f"Reprojected from {_name(src_h)} to {_name(dst_h)}" if r._xy is not None else
                  f"In {_name(dst_h)} (the site's system)") + "; elevations converted from "
                 + f"{vd.vertical_name(src_v)} to {vd.vertical_name(dst_v)}"
                 + (f" ({p.operation.description})" if p.operation is not None else "") + ".")
    return r


def _unit(c, i: int) -> str:
    try:
        return c.axis_info[i].unit_name
    except (AttributeError, IndexError):
        return ""


def _h_unit(h) -> str:
    u = _unit(h, 0)
    return {"metre": "m", "US survey foot": "US ft", "foot": "ft"}.get(u, u)


def _z_unit(c) -> str:
    v = vd.vertical_part(c)
    if v == vd.ELLIPSOID:
        return "m"
    if v is None:
        return _h_unit(vd.horizontal_part(c))  # elevations are usually in the horizontal unit
    u = _unit(v, 0)
    return {"metre": "m", "US survey foot": "US ft", "foot": "ft"}.get(u, u)


# ---------------------------------------------------------------------------- rasters
def reproject_raster(data: np.ndarray, transform, rp: Reprojection, nodata: float = np.nan,
                     resampling: str = "bilinear", z_values: bool = True):
    """Warp a single-band raster (rows, cols) in site coordinates into the target system. Returns
    (data, transform). z_values: the cells are elevations (converted when the export changes the vertical datum);
    False for other values (cut/fill depths, image bands)."""
    from rasterio.enums import Resampling
    from rasterio.warp import calculate_default_transform, reproject

    rows, cols = data.shape[-2:]
    if rp._xy is None and not (z_values and rp.changes_z):
        return data, transform
    src_h, dst_h = vd.horizontal_part(rp.src), vd.horizontal_part(rp.dst)
    west, south, east, north = _bounds(rows, cols, transform)
    if rp._xy is not None:
        dst_tr, w2, h2 = calculate_default_transform(src_h.to_wkt(), dst_h.to_wkt(), cols, rows, west, south, east,
                                                     north)
        out = np.full((h2, w2), nodata, np.float32 if data.dtype.kind == "f" else data.dtype)
        reproject(np.asarray(data), out, src_transform=transform, src_crs=src_h.to_wkt(), dst_transform=dst_tr,
                  dst_crs=dst_h.to_wkt(), resampling=getattr(Resampling, resampling), src_nodata=nodata,
                  dst_nodata=nodata)
    else:
        dst_tr, out = transform, np.array(data, np.float32 if data.dtype.kind == "f" else data.dtype)
    if z_values and rp.changes_z:  # elevations: convert each cell at its (target) position
        r_, c_ = np.nonzero(np.isfinite(out) if np.isnan(nodata) else out != nodata)
        if len(r_):
            x = dst_tr.c + (c_ + 0.5) * dst_tr.a + (r_ + 0.5) * dst_tr.b
            y = dst_tr.f + (c_ + 0.5) * dst_tr.d + (r_ + 0.5) * dst_tr.e
            if rp._xy is not None:  # back to site x / y for the 3D transformation
                from pyproj import Transformer

                sx, sy = Transformer.from_crs(dst_h, src_h, always_xy=True).transform(x, y)
            else:
                sx, sy = x, y
            _x, _y, z = rp.xyz(sx, sy, out[r_, c_].astype(float))
            out[r_, c_] = z
    return out, dst_tr


def _bounds(rows, cols, tr):
    """(west, south, east, north) of a raster. rasterio's array_bounds returns them as (west, south, east,
    north) for a north-up transform, in that order."""
    from rasterio.transform import array_bounds

    west, south, east, north = array_bounds(rows, cols, tr)
    return west, south, east, north


def reproject_rgba(rgba: np.ndarray, transform, rp: Reprojection):
    """Warp an (rows, cols, 4) uint8 image into the target system (nearest-neighbour keeps it sharp-edged and
    exact in colour; transparent outside)."""
    from rasterio.enums import Resampling
    from rasterio.warp import calculate_default_transform, reproject

    if rp._xy is None:
        return rgba, transform
    rows, cols = rgba.shape[:2]
    src_h, dst_h = vd.horizontal_part(rp.src), vd.horizontal_part(rp.dst)
    west, south, east, north = _bounds(rows, cols, transform)
    dst_tr, w2, h2 = calculate_default_transform(src_h.to_wkt(), dst_h.to_wkt(), cols, rows, west, south, east,
                                                 north)
    out = np.zeros((h2, w2, 4), np.uint8)
    for b in range(4):
        band = np.zeros((h2, w2), np.uint8)
        reproject(np.ascontiguousarray(rgba[:, :, b]), band, src_transform=transform, src_crs=src_h.to_wkt(),
                  dst_transform=dst_tr, dst_crs=dst_h.to_wkt(), resampling=Resampling.bilinear if b < 3 else
                  Resampling.nearest, src_nodata=None, dst_nodata=0)
        out[:, :, b] = band
    return out, dst_tr


def transform_fn(rp: Optional[Reprojection]) -> Optional[Callable]:
    """(x, y, z) -> (x, y, z) for the point cloud writer, or None to keep the site's coordinates."""
    if rp is None or (rp._xy is None and not rp.changes_z):
        return None
    return rp.xyz


def z_factor(rp: Optional[Reprojection]) -> float:
    """Multiplier for elevation differences (cut/fill depths) in the export's vertical unit."""
    if rp is None or not rp.changes_z:
        return 1.0
    a = vd.vertical_to_m(vd.vertical_part(rp.src)) or 1.0
    b = vd.vertical_to_m(vd.vertical_part(rp.dst)) or 1.0
    return a / b


def write_elevation_geotiff(path: str, z: np.ndarray, transform, crs, rp: Optional[Reprojection] = None,
                            description: str = "elevation", z_values: bool = True) -> tuple:
    """Write a float raster (NaN = no data) as a GeoTIFF, in the site's system or reprojected with rp.
    z_values: cells are elevations (False: differences, e.g. cut/fill, which only change unit).
    Returns (rows, cols)."""
    import rasterio

    data = np.asarray(z, np.float32)
    out_crs = crs
    if rp is not None:
        data, transform = reproject_raster(data, transform, rp, nodata=np.nan, z_values=z_values)
        if not z_values:
            data = data * np.float32(z_factor(rp))
        out_crs = rp.dst
    rows, cols = data.shape
    profile = dict(driver="GTiff", height=rows, width=cols, count=1, dtype="float32", transform=transform,
                   nodata=-9999.0, compress="deflate", tiled=rows >= 256 and cols >= 256)
    if out_crs is not None:
        profile["crs"] = out_crs.to_wkt()
    with rasterio.open(path, "w", **profile) as ds:
        ds.write(np.where(np.isfinite(data), data, -9999.0).astype("float32"), 1)
        ds.set_band_description(1, description)
    return rows, cols
