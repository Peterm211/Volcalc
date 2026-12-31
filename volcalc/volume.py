"""Cut / fill volume between the terrain surface and a base surface inside a polygon."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import shapely
from affine import Affine
from shapely.geometry import Polygon

from .base import BASE_LABELS, BaseMethod, BaseSurface, build_base, densify_ring, outer_rings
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
    sigma_z: Optional[float] = None  # vertical accuracy (1-sigma, native z units); None = the site's (accuracy assessment)
    material: str = ""  # stockpiled material (for the report)
    density: Optional[float] = None  # bulk density, t/m³ (tonnage = net volume x density)
    z_unit: Optional[str] = None  # override vertical unit: 'm', 'ft', 'usft'
    base_surface: Optional[str] = None  # BaseMethod.SURFACE: the name of the site's surface model to measure down to
    method: str = "grid"  # "grid": the gridded surface; "tin": a TIN of the point cloud's points (volcalc.tin)
    tin_max_points: int = 2_000_000  # TIN: above this many points around the outline, an even sample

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
    material: str = ""
    density: Optional[float] = None  # t/m³
    tonnage: Optional[float] = None  # metric tonnes of the net volume (None without a density)
    uncertainty: Optional[dict] = None  # see set_uncertainty()
    removed_pct: float = 0.0  # share of the polygon where the surface cleanup removed objects or noise
    method: str = "grid"  # what cut / fill / net come from: "grid" or "tin"
    tin: Optional[dict] = None  # TIN details (tin.TinResult.to_dict) when method == "tin"
    grid_check: Optional[dict] = None  # with TIN: the grid's cut / fill / net, as a cross-check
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

    def to_m3(self, v_native: float) -> float:
        u = self.units
        return v_native * u["xy_to_m"] ** 2 * u["z_to_m"]

    def set_uncertainty(self, sigma_z: Optional[float], source: str = "") -> None:
        """Volume uncertainty (1σ) from a vertical accuracy σz (native z units):

        - surface: σz x area — the whole surface off by σz. Conservative: errors that vary across the pile
          partly cancel, and with a base built from the perimeter a uniform offset moves the base too.
        - base: (perimeter misfit RMSE) x area for bases that follow the ground at the toe (triangulated, best
          fit plane): how far the ground along the perimeter departs from the base surface.
        total = √(surface² + base²); 95 % = 1.96 x total."""
        if not sigma_z or not math.isfinite(sigma_z) or sigma_z <= 0:
            self.uncertainty = None
            self.uncertainty_systematic = self.uncertainty_random = None
            return
        a = self.integrated_area
        surf = sigma_z * a
        mis = self.perimeter_misfit_rmse
        base_sigma = mis if self.base_method in ("triangulated", "fit_plane") and mis is not None and \
            math.isfinite(mis) else 0.0
        base = base_sigma * a
        tot = math.hypot(surf, base)
        cells_rand = self.uncertainty_random
        if self.coverage is not None and self.cells:
            frac = self.coverage[self.coverage > 0]
            cells_rand = float(sigma_z * (self.cell_size ** 2) * math.sqrt((frac ** 2).sum()))
        self.uncertainty_systematic, self.uncertainty_random = surf, cells_rand
        self.uncertainty = {
            "sigma_z": float(sigma_z), "source": source, "surface": surf, "base": base, "base_sigma": base_sigma,
            "total": tot, "total_95": 1.96 * tot,
            "pct": 100.0 * tot / abs(self.net) if self.net else None,
            "tonnage": (self.to_m3(tot) * self.density) if self.density else None,
        }

    def set_density(self, density: Optional[float], material: str = "") -> None:
        self.density = float(density) if density else None
        self.material = material or ""
        self.tonnage = self.to_m3(self.net) * self.density if self.density else None
        if self.uncertainty:
            self.uncertainty["tonnage"] = self.to_m3(self.uncertainty["total"]) * self.density if self.density \
                else None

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
        if self.tonnage is not None:
            lines.append(f"  Tonnage (net): {self.tonnage:,.1f} t   ({self.tonnage / 0.90718474:,.1f} US tons)  "
                         f"at {self.density:g} t/m³" + (f" ({self.material})" if self.material else ""))
        if self.uncertainty:
            un = self.uncertainty
            lines.append(f"  Uncertainty: ±{un['total']:,.2f} {vl} (1σ), ±{un['total_95']:,.2f} (95%)"
                         + (f" = ±{un['pct']:.1f}%" if un["pct"] is not None else "")
                         + f"   [σz {un['sigma_z']:g} {u['z']}" + (f" from {un['source']}" if un["source"] else "")
                         + f"; surface ±{un['surface']:,.2f}, base ±{un['base']:,.2f}]")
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
    rows, cols = surf.shape
    try:
        from rasterio.features import rasterize
    except ImportError:  # pragma: no cover - rasterio is a dependency; the slow way without it
        return _coverage_fraction_shapely(poly, surf)
    lines = [ln for ln in shapely.get_parts(shapely.boundary(poly)) if not ln.is_empty]
    # cells the outline passes through (measured exactly below); every other cell is wholly inside or outside,
    # so its centre decides (rasterizing the polygon burns the cells whose centre is inside)
    edge = rasterize(lines, out_shape=(rows, cols), transform=surf.transform, all_touched=True, fill=0,
                     default_value=1, dtype="uint8").astype(bool)
    frac = rasterize([poly], out_shape=(rows, cols), transform=surf.transform, all_touched=False, fill=0,
                     default_value=1, dtype="uint8").astype(float)
    r, c = np.nonzero(edge)
    if len(r):
        x0 = surf.transform.c + c * surf.dx
        y1 = surf.transform.f - r * surf.dy
        frac[r, c] = _cell_areas(poly, x0, x0 + surf.dx, y1 - surf.dy, y1) / surf.cell_area
    return np.clip(frac, 0.0, 1.0)


def _oriented_edges(geom):
    """Every edge of the polygon(s), exteriors counter-clockwise and holes clockwise: (A, B) (N, 2) each."""
    from shapely.geometry.polygon import orient

    a, b = [], []
    for p in shapely.get_parts(geom):
        if p.geom_type != "Polygon" or p.is_empty:
            continue
        p = orient(p, 1.0)
        for ring in (p.exterior, *p.interiors):
            c = np.asarray(ring.coords, float)[:, :2]
            a.append(c[:-1])
            b.append(c[1:])
    if not a:
        return np.zeros((0, 2)), np.zeros((0, 2))
    return np.vstack(a), np.vstack(b)


def _left_area(X, y0, y1, ax, ay, bx, by):
    """Area of the polygon inside the strip y0 <= y <= y1 and left of x = X, for each row of X, y0, y1 (M, 1),
    from its oriented edges (1, N): by Green's theorem, the sum over the edges' parts in that region of
    ∫ (x - X) dy (the strip's sides and the line x = X add nothing)."""
    dy = by - ay
    flat = dy == 0
    with np.errstate(divide="ignore", invalid="ignore"):
        ta = (y0 - ay) / dy
        tb = (y1 - ay) / dy
    tlo = np.where(flat, 0.0, np.clip(np.minimum(ta, tb), 0.0, 1.0))
    thi = np.where(flat, 0.0, np.clip(np.maximum(ta, tb), 0.0, 1.0))
    a0 = ax + tlo * (bx - ax) - X  # x - X at both ends of the edge's part in the strip
    a1 = ax + thi * (bx - ax) - X
    with np.errstate(divide="ignore", invalid="ignore"):
        mean_neg = np.where((a0 <= 0) & (a1 <= 0), 0.5 * (a0 + a1),
                            np.where(a0 < 0, -a0 * a0 / (2 * (a1 - a0)),
                                     np.where(a1 < 0, -a1 * a1 / (2 * (a0 - a1)), 0.0)))
    return (mean_neg * ((thi - tlo) * dy)).sum(axis=1)


def _cell_areas(poly, x0, x1, y0, y1, block: int = 1_000_000) -> np.ndarray:
    """Exact area of the polygon inside each axis-aligned cell [x0, x1] x [y0, y1] (1-D arrays): the area left
    of x1 less the area left of x0, within the cell's row. Same figures as intersecting each cell's box with
    the polygon (to ~1e-9 of a cell), several times faster."""
    A, B = _oriented_edges(poly)
    if not len(A):
        return np.zeros(len(x0))
    o = A.min(axis=0)  # local coordinates: no precision lost to large map coordinates
    A, B = A - o, B - o
    x0, x1, y0, y1 = x0 - o[0], x1 - o[0], y0 - o[1], y1 - o[1]
    ax, ay, bx, by = A[None, :, 0], A[None, :, 1], B[None, :, 0], B[None, :, 1]
    out = np.empty(len(x0))
    step = max(1, block // len(A))
    for s in range(0, len(x0), step):
        sl = slice(s, s + step)
        lo, hi = y0[sl, None], y1[sl, None]
        out[sl] = _left_area(x1[sl, None], lo, hi, ax, ay, bx, by) - _left_area(x0[sl, None], lo, hi, ax, ay, bx, by)
    return out


def _coverage_fraction_shapely(poly: Polygon, surf: Surface) -> np.ndarray:
    X, Y = surf.centers()
    shapely.prepare(poly)
    frac = shapely.contains_xy(poly, X, Y).astype(float)
    d = shapely.distance(poly.boundary, shapely.points(X, Y))
    edge = d <= 0.5 * math.hypot(surf.dx, surf.dy) + 1e-9
    if edge.any():
        hx, hy = surf.dx / 2, surf.dy / 2
        xe, ye = X[edge], Y[edge]
        boxes = shapely.box(xe - hx, ye - hy, xe + hx, ye + hy)
        frac[edge] = shapely.area(shapely.intersection(boxes, poly)) / surf.cell_area
    return np.clip(frac, 0.0, 1.0)


def perimeter_samples(poly, surf: Surface, settings: VolumeSettings) -> list:
    """The perimeter points with Z the base is built from, one (N, 3) array per part of the outline (its outer
    edge: holes are left out of the volume but don't shape the base)."""
    out = []
    for r in outer_rings(poly):
        if settings.perimeter_sampling == "densified":
            spacing = settings.densify_spacing or 4 * max(surf.dx, surf.dy)
            pts = densify_ring(r[:, :2], spacing)
            out.append(np.column_stack([pts, surf.sample(pts[:, 0], pts[:, 1], radius=settings.vertex_z_radius)]))
        elif settings.vertex_z_source == "polygon" and r.shape[1] == 3 and np.all(np.isfinite(r[:, 2])):
            out.append(r[:, :3].copy())
        else:
            out.append(np.column_stack([r[:, :2], surf.sample(r[:, 0], r[:, 1], radius=settings.vertex_z_radius)]))
    return out


def hole_counts(poly) -> list:
    """The number of holes of each part of a polygon or multipolygon (build_base's `parts`)."""
    return [len(p.interiors) for p in shapely.get_parts(poly) if p.geom_type == "Polygon" and not p.is_empty]


def measured_geometry(polygon):
    """The outline as measured, and the warning about how it was repaired (None if it was valid). A
    self-crossing outline keeps every part (a figure-eight is measured as its two loops)."""
    if polygon.is_valid and polygon.geom_type in ("Polygon", "MultiPolygon"):
        return polygon, None
    fixed = shapely.make_valid(polygon)
    parts = [g for g in shapely.get_parts(fixed) if g.geom_type == "Polygon" and g.area > 0]
    if not parts:
        return polygon, None
    geom = parts[0] if len(parts) == 1 else shapely.MultiPolygon(parts)
    if polygon.is_valid:
        return geom, None
    note = ("The outline crosses itself; it was split where it crosses and all "
            f"{len(parts)} parts were measured ({geom.area:,.2f} in all)." if len(parts) > 1 else
            "The outline was self-intersecting and has been repaired.")
    return geom, note


def compute_volume(surface: Surface, polygon: Polygon, settings: Optional[VolumeSettings] = None,
                   name: str = "Volume", site_sigma_z: Optional[float] = None,
                   sigma_source: str = "accuracy assessment", base_model: Optional[Surface] = None) -> VolumeResult:
    """Volume of `polygon` over `surface`. Uncertainty uses settings.sigma_z, else site_sigma_z (e.g. the
    site's RMSEV from the accuracy assessment); tonnage uses settings.density. base_model: the surface to measure
    down to with BaseMethod.SURFACE (already in `surface`'s coordinate system and units: models.match_surface)."""
    settings = settings or VolumeSettings()
    warnings: list[str] = []
    polygon, note = measured_geometry(polygon)
    if note:
        warnings.append(note)
    if polygon.area <= 0:
        raise ValueError("Polygon has zero area.")
    if surface.crs is not None and getattr(surface.crs, "is_geographic", False):
        warnings.append("The surface is in latitude / longitude: areas and volumes would be in degrees. Open it "
                        "again in VolCalc to have it reprojected to a projected coordinate system.")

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
    outside = max(float(polygon.area) - float(frac.sum() * win.cell_area), 0.0)
    if outside > 0.005 * polygon.area and outside > win.cell_area:
        warnings.append(f"{100 * outside / polygon.area:.1f}% of the outline ({outside:,.1f} of {polygon.area:,.1f}) "
                        "is outside the surface and isn't measured.")
    excl_geom = getattr(surface, "exclusion_geom", None)
    excluded_area = float(polygon.intersection(excl_geom).area) if excl_geom is not None else 0.0
    if excluded_area > 0.25 * polygon.area:
        warnings.append(f"{100 * excluded_area / polygon.area:.0f}% of the polygon is in exclusion areas, where the "
                        "surface was interpolated.")
    if void_pct > 10:
        warnings.append(f"{void_pct:.1f}% of the polygon had no data and was interpolated.")
    removed_pct = 0.0
    if win.removed_mask is not None:
        removed_pct = 100 * float(frac[win.removed_mask & inside].sum() * win.cell_area) / polygon.area
        if removed_pct >= 1.0:
            warnings.append(f"{removed_pct:.1f}% of the polygon had objects or noise removed by the surface cleanup "
                            "and was interpolated: check the Removed layer on the map.")

    # base surface
    rings = perimeter_samples(polygon, win, settings)
    ring = np.vstack(rings)
    if not np.all(np.isfinite(ring[:, 2])):
        raise ValueError("Could not sample elevation at every perimeter vertex (polygon outside data?).")
    base = build_base(settings.base, rings if len(rings) > 1 else ring, settings.custom_z, grid=base_model,
                      parts=[0] * len(rings))
    n_holes = sum(hole_counts(polygon))
    if n_holes:
        warnings.append(f"The outline has {n_holes} hole{'s' if n_holes != 1 else ''}: "
                        f"{'their' if n_holes != 1 else 'its'} area is left out of the volume, and the base follows "
                        "the outer outline.")
    base_grid = np.full(terrain.shape, np.nan)
    base_grid[inside] = base.evaluate_cells(win.transform, terrain.shape, inside)
    if base.grid is not None:  # a surface model: it may not cover the whole polygon
        gap = inside & ~np.isfinite(base_grid)
        if gap.any():
            gap_pct = 100 * float(frac[gap].sum()) / max(float(frac[inside].sum()), 1e-12)
            warnings.append(f"The base surface model has no data under {gap_pct:.1f}% of the polygon; that part "
                            "is left out of the volume.")
            frac = np.where(gap, 0.0, frac)
            inside = frac > 0
            if not inside.any():
                raise ValueError("The base surface model doesn't cover the polygon.")
        bz = base_grid[inside]
        base.stats.update(perimeter_z_min=float(bz.min()), perimeter_z_mean=float(np.average(bz, weights=frac[inside])),
                          perimeter_z_max=float(bz.max()), surface_model=settings.base_surface or "")

    dz = np.full(terrain.shape, np.nan)
    dz[inside] = terrain[inside] - base_grid[inside]
    w = frac * win.cell_area
    cut = float(np.nansum(np.where(dz > 0, dz, 0.0) * w))
    fill = float(np.nansum(np.where(dz < 0, -dz, 0.0) * w))
    integrated_area = float(w[inside].sum())

    # perimeter misfit: how well the base matches the terrain along the toe
    chk = np.vstack([densify_ring(r[:, :2], max(win.dx, win.dy)) for r in outer_rings(polygon)])
    tz = win.sample(chk[:, 0], chk[:, 1])
    bz = base.evaluate(chk[:, 0], chk[:, 1])
    mis = tz - bz
    mis = mis[np.isfinite(mis)]
    mis_mean = float(mis.mean()) if mis.size else float("nan")
    mis_rmse = float(np.sqrt(np.mean(mis**2))) if mis.size else float("nan")

    unc_sys = unc_rand = None

    units: Units = units_from_crs(surface.crs, settings.z_unit)
    if surface.crs is None:
        warnings.append("No CRS found; volumes are in native units³ (m³/yd³ assume metres).")
    udict = {"xy": units.xy_name, "z": units.z_name, "area_label": units.area_label,
             "volume_label": units.volume_label, "xy_to_m": units.xy_to_m, "z_to_m": units.z_to_m,
             "z_assumed": units.z_assumed}

    r = VolumeResult(
        name=name,
        base_method=base.method.value,
        base_label=BASE_LABELS[base.method] + (f" ({settings.base_surface})" if base.grid is not None and
                                               settings.base_surface else ""),
        cut=cut,
        fill=fill,
        net=cut - fill,
        polygon_area=float(polygon.area),
        integrated_area=integrated_area,
        cell_size=float(win.dx),
        cells=int(inside.sum()),
        void_area=void_area,
        void_pct=float(void_pct), removed_pct=float(removed_pct),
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
    r.geometry = polygon  # the outline as measured (repaired, all its parts): the TIN uses the same
    if settings.sigma_z:
        r.set_uncertainty(settings.sigma_z, "volume settings")
    elif site_sigma_z:
        r.set_uncertainty(site_sigma_z, sigma_source)
    r.set_density(settings.density, settings.material)
    return r


def apply_tin(r: VolumeResult, t) -> VolumeResult:
    """Make the TIN's cut / fill / net the volume's figures (tonnage and uncertainty follow); the grid's are kept
    in r.grid_check. The cut / fill rasters (dz) stay the grid's: they are for display."""
    r.grid_check = {"cut": r.cut, "fill": r.fill, "net": r.net, "cut_conv": r.cut_conv, "fill_conv": r.fill_conv,
                    "net_conv": r.net_conv}
    r.method, r.tin = "tin", t.to_dict()
    r.cut, r.fill, r.net = t.cut, t.fill, t.net
    r.cut_conv, r.fill_conv, r.net_conv = _conversions(r, t.cut), _conversions(r, t.fill), _conversions(r, t.net)
    r.warnings = list(r.warnings) + list(t.warnings)
    if r.uncertainty:
        r.uncertainty["pct"] = 100.0 * r.uncertainty["total"] / abs(r.net) if r.net else None
    r.set_density(r.density, r.material)
    return r


def _conversions(r: VolumeResult, v: float) -> dict:
    """v (native units³) in every volume unit, as Units.conversions."""
    m3 = r.to_m3(v)
    return {k: m3 / VOLUME_UNITS[k][2] for k in VOLUME_UNITS}


def write_dz_geotiff(result: VolumeResult, path: str, crs=None, rp=None):
    """Write the cut/fill (terrain - base) raster; positive = cut, negative = fill. rp: reproject.Reprojection to
    write it in another coordinate system."""
    import rasterio

    if rp is not None:
        from .reproject import write_elevation_geotiff

        write_elevation_geotiff(path, result.dz, result.transform, crs, rp,
                                description="terrain minus base (positive = cut)", z_values=False)
        return

    rows, cols = result.dz.shape
    profile = dict(driver="GTiff", height=rows, width=cols, count=1, dtype="float32",
                   transform=result.transform, nodata=-9999.0, compress="deflate")
    if crs is not None:
        profile["crs"] = crs.to_wkt()
    data = np.where(np.isfinite(result.dz), result.dz, -9999.0).astype("float32")
    with rasterio.open(path, "w", **profile) as ds:
        ds.write(data, 1)
        ds.set_band_description(1, "terrain minus base (positive = cut)")


def combined_uncertainty(results) -> Optional[dict]:
    """Uncertainty of a total over several volumes on one surface (native units): the surface terms share one
    σz, so they add up; the base-fit terms are independent, so they add in quadrature. None if any volume
    has no uncertainty."""
    rs = list(results)
    if not rs or any(not r.uncertainty for r in rs):
        return None
    surf = sum(r.uncertainty["surface"] for r in rs)
    base = math.sqrt(sum(r.uncertainty["base"] ** 2 for r in rs))
    tot = math.hypot(surf, base)
    net = sum(r.net for r in rs)
    return {"surface": surf, "base": base, "total": tot, "total_95": 1.96 * tot,
            "pct": 100.0 * tot / abs(net) if net else None}
