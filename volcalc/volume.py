"""Cut / fill volume between the terrain surface and a base surface inside a polygon."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import shapely
from affine import Affine
from shapely.geometry import Polygon

from .base import BASE_LABELS, BaseMethod, BaseSurface, build_base, densify_ring, ring_coords
from .surface import Surface, fill_voids
from .units import DEFAULT_VOLUME_UNITS, VOLUME_UNITS, Units, units_from_crs


@dataclass
class VolumeSettings:
    base: BaseMethod = BaseMethod.TRIANGULATED
    custom_z: Optional[float] = None
    # "vertices" = base from the polygon vertices; "densified" = sample terrain every densify_spacing along the perimeter
    perimeter_sampling: str = "vertices"
    densify_spacing: Optional[float] = None  # native units; default 4 x cell size
    # "surface" samples vertex Z from the terrain; "polygon" uses Z stored on the polygon (if any)
    vertex_z_source: str = "surface"
    vertex_z_radius: float = 0.0  # >0 -> median of terrain within radius (robust to edge noise)
    fill_voids: bool = True
    sigma_z: Optional[float] = None  # vertical accuracy (1-sigma, native z units) for uncertainty
    z_unit: Optional[str] = None  # override vertical unit: 'm', 'ft', 'usft'

    def __post_init__(self):
        self.base = BaseMethod(self.base)


@dataclass
class VolumeResult:
    name: str
    base_method: str
    base_label: str
    cut: float  # terrain above base (material to remove / stockpile volume)
    fill: float  # terrain below base
    net: float  # cut - fill ("total" / net volume)
    polygon_area: float
    integrated_area: float
    cell_size: float
    cells: int
    void_area: float
    void_pct: float
    perimeter_misfit_mean: float  # terrain - base along perimeter (should be ~0)
    perimeter_misfit_rmse: float
    volume_per_unit_base_shift: float  # d(net)/d(base z): area -> sensitivity to base error
    uncertainty_systematic: Optional[float]
    uncertainty_random: Optional[float]
    base_stats: dict
    units: dict
    cut_conv: dict
    fill_conv: dict
    net_conv: dict
    warnings: list = field(default_factory=list)
    excluded_area: float = 0.0  # part of the polygon inside exclusion areas (surface interpolated there)
    # rasters (not serialised)
    dz: Optional[np.ndarray] = field(default=None, repr=False)
    terrain: Optional[np.ndarray] = field(default=None, repr=False)
    base_grid: Optional[np.ndarray] = field(default=None, repr=False)
    coverage: Optional[np.ndarray] = field(default=None, repr=False)
    transform: Optional[Affine] = field(default=None, repr=False)
    base_surface: Optional[BaseSurface] = field(default=None, repr=False)

    def to_dict(self) -> dict:
        skip = {"dz", "terrain", "base_grid", "coverage", "transform", "base_surface"}
        return {k: getattr(self, k) for k in self.__dataclass_fields__ if k not in skip}

    def summary(self, units=DEFAULT_VOLUME_UNITS) -> str:
        u = self.units
        vl, al = u["volume_label"], u["area_label"]

        def conv(c):
            return " | ".join(f"{c[k]:,.1f} {VOLUME_UNITS[k][0]}" for k in units)

        lines = [
            f"{self.name}  [{self.base_label}]",
            f"  Cut  (above base): {self.cut:,.2f} {vl}   ({conv(self.cut_conv)})",
            f"  Fill (below base): {self.fill:,.2f} {vl}   ({conv(self.fill_conv)})",
            f"  Net  (cut - fill): {self.net:,.2f} {vl}   ({conv(self.net_conv)})",
            f"  2D area: {self.polygon_area:,.2f} {al}   cell {self.cell_size:g} {u['xy']}   cells {self.cells:,}",
            f"  Perimeter misfit (terrain-base): mean {self.perimeter_misfit_mean:+.3f}, RMSE {self.perimeter_misfit_rmse:.3f} {u['z']}",
            f"  Sensitivity: {self.volume_per_unit_base_shift:,.1f} {vl} per 1 {u['z']} of base shift",
        ]
        if self.uncertainty_systematic is not None:
            lines.append(f"  Uncertainty (σz): ±{self.uncertainty_systematic:,.2f} systematic, ±{self.uncertainty_random:,.2f} random {vl}")
        if u.get("z_assumed"):
            lines.append(f"  (vertical unit assumed = {u['z']}; override with z_unit)")
        if self.void_area > 0:
            lines.append(f"  Voids filled: {self.void_pct:.1f}% of area")
        if self.excluded_area > 0:
            lines.append(f"  Excluded areas: {self.excluded_area:,.2f} {self.units['area_label']} "
                         f"({100 * self.excluded_area / self.polygon_area:.1f}% of area, interpolated)")
        for w in self.warnings:
            lines.append(f"  ! {w}")
        return "\n".join(lines)


def coverage_fraction(poly: Polygon, surf: Surface) -> np.ndarray:
    """Exact fraction of each cell covered by the polygon (0..1)."""
    X, Y = surf.centers()
    shapely.prepare(poly)
    frac = shapely.contains_xy(poly, X, Y).astype(float)
    try:
        from rasterio.features import rasterize

        edge = rasterize([poly.exterior] + list(poly.interiors), out_shape=surf.shape,
                         transform=surf.transform, all_touched=True, fill=0, default_value=1).astype(bool)
    except Exception:  # noqa: BLE001 - rasterio not available
        d = shapely.distance(poly.boundary, shapely.points(X, Y))
        edge = d <= 0.5 * math.hypot(surf.dx, surf.dy) + 1e-9
    if edge.any():
        hx, hy = surf.dx / 2, surf.dy / 2
        xe, ye = X[edge], Y[edge]
        boxes = shapely.box(xe - hx, ye - hy, xe + hx, ye + hy)
        frac[edge] = shapely.area(shapely.intersection(boxes, poly)) / surf.cell_area
    return np.clip(frac, 0.0, 1.0)


def perimeter_samples(poly: Polygon, surf: Surface, settings: VolumeSettings) -> np.ndarray:
    """(N, 3) perimeter points with Z used to build the base surface."""
    coords = ring_coords(poly)
    xy = coords[:, :2]
    if settings.perimeter_sampling == "densified":
        spacing = settings.densify_spacing or 4 * max(surf.dx, surf.dy)
        pts = densify_ring(xy, spacing)
        z = surf.sample(pts[:, 0], pts[:, 1], radius=settings.vertex_z_radius)
        return np.column_stack([pts, z])
    if settings.vertex_z_source == "polygon" and coords.shape[1] == 3 and np.all(np.isfinite(coords[:, 2])):
        return coords[:, :3].copy()
    z = surf.sample(xy[:, 0], xy[:, 1], radius=settings.vertex_z_radius)
    return np.column_stack([xy, z])


def compute_volume(surface: Surface, polygon: Polygon, settings: Optional[VolumeSettings] = None,
                   name: str = "Volume") -> VolumeResult:
    settings = settings or VolumeSettings()
    warnings: list[str] = []
    if not polygon.is_valid:
        polygon = shapely.make_valid(polygon)
        if polygon.geom_type != "Polygon":
            polygon = max(shapely.get_parts(polygon), key=lambda g: g.area)
        warnings.append("Polygon was self-intersecting and has been repaired.")
    if polygon.area <= 0:
        raise ValueError("Polygon has zero area.")

    win = surface.crop(polygon.bounds, pad_cells=3)
    frac = coverage_fraction(polygon, win)
    inside = frac > 0
    if not inside.any():
        raise ValueError("Polygon is smaller than one cell or does not overlap the surface.")

    # terrain inside the polygon, with voids filled
    terrain = win.z.copy()
    void = inside & ~np.isfinite(terrain)
    void_area = float((frac[void]).sum() * win.cell_area)
    if void.any():
        if settings.fill_voids:
            terrain, _ = fill_voids(terrain, where=void)
        still = inside & ~np.isfinite(terrain)
        if still.any():
            warnings.append(f"{int(still.sum())} cells inside the polygon have no data and were ignored.")
            frac = np.where(still, 0.0, frac)
            inside = frac > 0
    void_pct = 100 * void_area / polygon.area
    excl_geom = getattr(surface, "exclusion_geom", None)
    excluded_area = float(polygon.intersection(excl_geom).area) if excl_geom is not None else 0.0
    if excluded_area > 0.25 * polygon.area:
        warnings.append(f"{100 * excluded_area / polygon.area:.0f}% of the polygon is in exclusion areas, where the "
                        "surface was interpolated.")
    if void_pct > 10:
        warnings.append(f"{void_pct:.1f}% of the polygon had no data and was interpolated.")

    # base surface
    ring = perimeter_samples(polygon, win, settings)
    if not np.all(np.isfinite(ring[:, 2])):
        raise ValueError("Could not sample elevation at every perimeter vertex (polygon outside data?).")
    base = build_base(settings.base, ring, settings.custom_z)
    X, Y = win.centers()
    base_grid = np.full(terrain.shape, np.nan)
    base_grid[inside] = base.evaluate(X[inside], Y[inside])

    dz = np.full(terrain.shape, np.nan)
    dz[inside] = terrain[inside] - base_grid[inside]
    w = frac * win.cell_area
    cut = float(np.nansum(np.where(dz > 0, dz, 0.0) * w))
    fill = float(np.nansum(np.where(dz < 0, -dz, 0.0) * w))
    integrated_area = float(w[inside].sum())

    # perimeter misfit: how well the base matches the terrain along the toe
    coords = ring_coords(polygon)[:, :2]
    chk = densify_ring(coords, max(win.dx, win.dy))
    tz = win.sample(chk[:, 0], chk[:, 1])
    bz = base.evaluate(chk[:, 0], chk[:, 1])
    mis = tz - bz
    mis = mis[np.isfinite(mis)]
    mis_mean = float(mis.mean()) if mis.size else float("nan")
    mis_rmse = float(np.sqrt(np.mean(mis**2))) if mis.size else float("nan")

    unc_sys = unc_rand = None
    if settings.sigma_z:
        unc_sys = float(settings.sigma_z * integrated_area)
        unc_rand = float(settings.sigma_z * win.cell_area * math.sqrt((frac[inside] ** 2).sum()))

    units: Units = units_from_crs(surface.crs, settings.z_unit)
    if surface.crs is None:
        warnings.append("No CRS found; volumes are in native units³ (m³/yd³ assume metres).")
    udict = {"xy": units.xy_name, "z": units.z_name, "area_label": units.area_label,
             "volume_label": units.volume_label, "xy_to_m": units.xy_to_m, "z_to_m": units.z_to_m,
             "z_assumed": units.z_assumed}

    return VolumeResult(
        name=name,
        base_method=base.method.value,
        base_label=BASE_LABELS[base.method],
        cut=cut,
        fill=fill,
        net=cut - fill,
        polygon_area=float(polygon.area),
        integrated_area=integrated_area,
        cell_size=float(win.dx),
        cells=int(inside.sum()),
        void_area=void_area,
        void_pct=float(void_pct),
        excluded_area=excluded_area,
        perimeter_misfit_mean=mis_mean,
        perimeter_misfit_rmse=mis_rmse,
        volume_per_unit_base_shift=integrated_area,
        uncertainty_systematic=unc_sys,
        uncertainty_random=unc_rand,
        base_stats=base.stats,
        units=udict,
        cut_conv=units.conversions(cut),
        fill_conv=units.conversions(fill),
        net_conv=units.conversions(cut - fill),
        warnings=warnings,
        dz=dz,
        terrain=np.where(inside, terrain, np.nan),
        base_grid=base_grid,
        coverage=frac,
        transform=win.transform,
        base_surface=base,
    )


def write_dz_geotiff(result: VolumeResult, path: str, crs=None):
    """Write the cut/fill (terrain - base) raster; positive = cut, negative = fill."""
    import rasterio

    rows, cols = result.dz.shape
    profile = dict(driver="GTiff", height=rows, width=cols, count=1, dtype="float32",
                   transform=result.transform, nodata=-9999.0, compress="deflate")
    if crs is not None:
        profile["crs"] = crs.to_wkt()
    data = np.where(np.isfinite(result.dz), result.dz, -9999.0).astype("float32")
    with rasterio.open(path, "w", **profile) as ds:
        ds.write(data, 1)
        ds.set_band_description(1, "terrain minus base (positive = cut)")
