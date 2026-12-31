"""Command line: batch volume computation for one or many perimeter polygons.

Example
    volcalc compute piles.laz --polygons piles.geojson --base triangulated --res 0.25 \
        --out-csv volumes.csv --out-geojson volumes.geojson --out-dz cutfill
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import numpy as np

from .base import BaseMethod
from .exclusions import apply_exclusions, read_areas
from .io_vector import read_polygons, write_results_csv, write_results_geojson
from .surface import GRID_STATISTICS, load_surface
from .volume import VolumeSettings, compute_volume, write_dz_geotiff


def _int_list(s):
    return [int(v) for v in s.split(",") if v.strip()] if s else None


def _add_vector_outputs(p):
    p.add_argument("--out-dxf", help="DXF with 3D perimeters, labels and (with --contours) contours")
    p.add_argument("--out-kml", help="KML perimeters for Google Earth")
    p.add_argument("--out-shp", help="Shapefile of perimeters + volumes (contours to <name>_contours.shp)")
    p.add_argument("--out-gpkg", help="GeoPackage with 'volumes' and 'contours' layers")
    p.add_argument("--contours", type=float, metavar="INTERVAL",
                   help="Contour interval for DXF/SHP/GPKG exports (vertical units)")


def build_parser():
    p = argparse.ArgumentParser(prog="volcalc", description="LiDAR / DEM stockpile volume calculator")
    sub = p.add_subparsers(dest="cmd")

    g = sub.add_parser("gui", help="Open the desktop app")
    g.add_argument("surface", nargs="?", help="Optional LAS/LAZ or DEM to open")

    sub.add_parser("selftest", help="Build a synthetic site and check volumes against analytic truth")

    rp = sub.add_parser("report", help="Recompute every volume in a VolCalc project (.vcproj), all sites")
    rp.add_argument("project", help="Project file saved from the app")
    rp.add_argument("--site", action="append", metavar="NAME",
                    help="Only this site (repeat for several). Default: every site in the project")
    rp.add_argument("--method", choices=["grid", "tin"], default=None,
                    help="Measure every volume this way (default: each volume's own method from the project)")
    rp.add_argument("--surface", help="Use this surface instead of the site's own (e.g. a new survey). "
                    "With several sites, choose the site with --site")
    rp.add_argument("--list-sites", action="store_true", help="List the project's sites and exit")
    for opt in ("--out-json", "--out-csv", "--out-geojson"):
        rp.add_argument(opt)
    rp.add_argument("--out-dz", help="Folder for cut/fill GeoTIFFs (one per volume)")
    rp.add_argument("-q", "--quiet", action="store_true", help="Hide progress output")
    rp.add_argument("--units", default="yd3,m3", help="Units printed next to the native volume (yd3, m3, ft3, usft3)")
    _add_vector_outputs(rp)
    rp.add_argument("--out-pdf", help="PDF report, using the report details saved in the project")
    rp.add_argument("--no-3d", action="store_true", help="Leave the 3D views out of the PDF report")
    rp.add_argument("--no-cache", action="store_true", help="Ignore the project's saved processed surface "
                    "(.vccache) and re-read the surface file")

    rp.add_argument("--no-accuracy", action="store_true", help="Leave the accuracy assessment out of the PDF")

    ac = sub.add_parser("accuracy", help="Accuracy assessment against surveyed GCPs / checkpoints (ASPRS Edition 2)")
    ac.add_argument("surface", help="LAS/LAZ point cloud or GeoTIFF DEM")
    ac.add_argument("points", help="Surveyed points: CSV/TXT with point, northing, easting, elevation, description")
    ac.add_argument("--order", default="auto", choices=["auto", "pnezd", "penzd"],
                    help="Column order without a header (default: auto — whichever order fits the surface)")
    ac.add_argument("--gcps", help="Another point file whose points are all control (GCPs: listed, not counted); "
                    "same columns and coordinate systems as POINTS")
    ac.add_argument("--points-crs", help="Horizontal coordinate system of the points if not the surface's (e.g. "
                    "EPSG:6427, or EPSG:6318 for NAD83(2011) latitude/longitude)")
    ac.add_argument("--points-vcrs", default="same",
                    help="Vertical datum of the points' elevations: 'same' (as the surface; default), 'ellipsoid' "
                    "(GNSS ellipsoidal heights) or an EPSG code, e.g. EPSG:5703 (NAVD88 m), EPSG:6360 (NAVD88 US ft)")
    ac.add_argument("--surface-vcrs", default="",
                    help="Vertical datum of the surface when its file doesn't say ('ellipsoid' or an EPSG code)")
    ac.add_argument("--z-units", choices=["m", "usft", "ft"], help="Elevation units of the points if not the "
                    "surface's (used when the vertical datum doesn't define them)")
    ac.add_argument("--z-offset", type=float, default=0.0, help="Added to every point elevation after conversion "
                    "(surface units)")
    ac.add_argument("--download-geoid", action="store_true",
                    help="Download a missing geoid model grid from cdn.proj.org (needs internet)")
    ac.add_argument("--control", help="Comma list of point names used as control in processing (not counted)")
    ac.add_argument("--vegetated", help="Comma list of point names in vegetation (reported as VVA)")
    ac.add_argument("--horizontal", choices=["none", "intensity", "ortho"], default="none",
                    help="Find each target to measure horizontal accuracy: in the LiDAR intensity, or in "
                    "--ortho. Default: vertical only. Check automatic finds before relying on them")
    ac.add_argument("--ortho", help="Orthophoto (GeoTIFF) for --horizontal ortho")
    ac.add_argument("--target", default="auto", choices=["auto", "bright", "checker"])
    ac.add_argument("--target-size", type=float, help="Target width in the surface's units (default 0.6 m)")
    ac.add_argument("--survey-rmse-h", type=float, default=0.0, help="Checkpoint survey accuracy (RMSE), added "
                    "in quadrature")
    ac.add_argument("--survey-rmse-v", type=float, default=0.0)
    ac.add_argument("--target-h", type=float, default=0.0, help="Target RMSEH class (pass/fail, 25%% mean check)")
    ac.add_argument("--target-v", type=float, default=0.0, help="Target RMSEV class")
    ac.add_argument("--legacy-95", action="store_true", help="Also report NSSDA 95%% confidence values")
    pa = ac.add_argument_group("point cloud gridding")
    pa.add_argument("--res", type=float, help="Grid cell size (default: from point density)")
    pa.add_argument("--stat", default="mean", choices=GRID_STATISTICS)
    pa.add_argument("--exclude-classes", default="7,18")
    pa.add_argument("--include-classes", help="e.g. 2 to test the ground surface only")
    _add_cleanup_args(ac)
    ac.add_argument("--out-csv", help="Residuals per point, then the summary")
    ac.add_argument("--out-json")
    ac.add_argument("--out-pdf", help="PDF accuracy report")
    ac.add_argument("-q", "--quiet", action="store_true")

    ct = sub.add_parser("contours", help="Contour lines of a surface (DXF, GeoPackage, Shapefile, GeoJSON)")
    ct.add_argument("surface", help="LAS/LAZ point cloud, GeoTIFF DEM or VolCalc project (.vcproj)")
    ct.add_argument("out", help="Output file: .dxf, .gpkg, .shp or .geojson")
    ct.add_argument("--site", help="Project site (default: the first)")
    ct.add_argument("--interval", type=float, default=0.0, help="Contour interval in vertical units (default: auto)")
    ct.add_argument("--index", type=int, default=5, help="Every Nth contour is an index contour (default 5; 0 = none)")
    ct.add_argument("--base", type=float, default=0.0, help="Contours at base + k × interval (default 0)")
    ct.add_argument("--smoothing", default="light", choices=["none", "light", "medium", "strong"])
    ct.add_argument("--clip", metavar="FILE", help="Only inside these polygons (e.g. the site boundary)")
    ct.add_argument("--exclude", metavar="FILE", help="Exclusion areas to interpolate across first")
    ct.add_argument("--no-labels", action="store_true", help="DXF: no elevation labels")
    pk = ct.add_argument_group("point cloud gridding")
    pk.add_argument("--res", type=float)
    pk.add_argument("--stat", default="mean", choices=GRID_STATISTICS)
    pk.add_argument("--exclude-classes", default="7,18")
    pk.add_argument("--include-classes")
    _add_cleanup_args(ct)
    ct.add_argument("-q", "--quiet", action="store_true")

    pf = sub.add_parser("profile", help="Cross-section profile of a surface along a line (CSV and/or PNG)")
    pf.add_argument("surface", help="LAS/LAZ point cloud or GeoTIFF DEM")
    pf.add_argument("--line", required=True, help="Section line vertices \"x1,y1 x2,y2 ...\" in the surface's CRS")
    pf.add_argument("--name", default="A–A′", help="Section name (default A–A′)")
    pf.add_argument("--polygons", help="Volume perimeters: their base surfaces are added where the line crosses them")
    pf.add_argument("--base", default="triangulated", choices=[m.value for m in BaseMethod])
    pf.add_argument("--out-csv", help="Chainage, x, y, surface and base elevations")
    pf.add_argument("--out-png", help="Profile chart")
    pf.add_argument("--exaggeration", type=float, help="Vertical exaggeration for the PNG (default: fit)")
    pf.add_argument("--res", type=float)
    pf.add_argument("--stat", default="mean", choices=GRID_STATISTICS)
    pf.add_argument("--exclude-classes", default="7,18")
    _add_cleanup_args(pf)
    pf.add_argument("-q", "--quiet", action="store_true")

    ch = sub.add_parser("change", help="Cut / fill change between two surfaces (A minus B)")
    ch.add_argument("a", help="Surface A (the later one): LAS/LAZ or DEM")
    ch.add_argument("b", help="Surface B (the earlier one): LAS/LAZ or DEM; matched to A's coordinate system and units")
    ch.add_argument("--polygons", help="Only inside these polygons (one result each)")
    ch.add_argument("--threshold", type=float, default=0.0,
                    help="Differences smaller than this (A's vertical unit) count as no change")
    ch.add_argument("--res", type=float, help="Grid cell size for point clouds")
    ch.add_argument("--out-tif", help="The difference raster A - B (GeoTIFF, on A's grid)")
    ch.add_argument("--out-json")
    ch.add_argument("--units", default="yd3,m3")
    ch.add_argument("-q", "--quiet", action="store_true")
    ch.add_argument("--crs", help="Coordinate system of A when its file has none or the wrong one")

    ep = sub.add_parser("edit-points", help="Delete, keep or reclassify the points inside polygons; writes a new "
                                           "LAS/LAZ file (the original is kept)")
    ep.add_argument("cloud", help="LAS/LAZ point cloud")
    ep.add_argument("--polygons", help="Select inside these polygons (GeoJSON / Shapefile / GeoPackage / CSV)")
    ep.add_argument("--box", help="Select inside a box: xmin,ymin,xmax,ymax (the cloud's coordinates)")
    ep.add_argument("--zmin", type=float, help="Only points at or above this elevation")
    ep.add_argument("--zmax", type=float, help="Only points at or below this elevation")
    ep.add_argument("--classes", help="Only points of these classes, e.g. 1,7")
    ep.add_argument("--action", default="cut", choices=["cut", "crop", "classify"],
                    help="cut: delete the selected points; crop: keep only them; classify: set their class")
    ep.add_argument("--class", dest="new_class", type=int, default=7, help="The new class for --action classify")
    ep.add_argument("--out", help="Output file (default: NAME_edit1.laz next to the input)")
    ep.add_argument("-q", "--quiet", action="store_true")

    c = sub.add_parser("compute", help="Compute volumes")
    c.add_argument("surface", help="LAS/LAZ point cloud or GeoTIFF DEM")
    c.add_argument("--polygons", required=True, help="GeoJSON / Shapefile / GeoPackage / CSV (x,y[,z][,name])")
    c.add_argument("--base", default="triangulated", choices=[m.value for m in BaseMethod])
    c.add_argument("--custom-z", type=float, help="Elevation for --base custom")
    c.add_argument("--base-surface", metavar="FILE", help="For --base surface_model: the DEM to measure down to, "
                   "e.g. a ground survey from before the pile (reprojected / unit-converted to the surface's)")
    c.add_argument("--method", default="grid", choices=["grid", "tin"],
                   help="grid (default): measure on the gridded surface; tin: on a TIN of the point cloud's points, "
                        "clipped to the outline (the grid's volume is kept as a cross-check)")
    c.add_argument("--tin-max-points", type=int, default=2_000_000, metavar="N",
                   help="TIN: above N points around an outline, use an even sample (default 2,000,000)")
    c.add_argument("--perimeter", default="vertices", choices=["vertices", "densified"],
                   help="Build the base from the polygon vertices only (default) or a densified perimeter")
    c.add_argument("--densify", type=float, help="Perimeter sample spacing for --perimeter densified")
    c.add_argument("--vertex-z", default="surface", choices=["surface", "polygon"],
                   help="Vertex elevation from the terrain or from the polygon's own Z values")
    c.add_argument("--vertex-radius", type=float, default=0.0, help="Median terrain Z within this radius")
    c.add_argument("--sigma-z", type=float, help="Vertical accuracy (1σ, surface z units) for the volume uncertainty, "
                   "e.g. the RMSEV of an accuracy assessment")
    c.add_argument("--density", help="Bulk density for tonnage: a number in t/m³, or with a unit: 1.4ton/yd3, "
                   "100lb/ft3, 1600kg/m3")
    c.add_argument("--material", default="", help="Material name (for the outputs), e.g. Gravel; with no --density "
                   "a known material's typical density is used")
    c.add_argument("--z-unit", choices=["m", "ft", "usft"], help="Override vertical unit")
    c.add_argument("--no-fill", action="store_true", help="Do not interpolate data voids inside polygons")
    c.add_argument("--exclude", metavar="FILE", help="Exclusion areas (polygons: vehicles, equipment): the surface "
                   "inside them is interpolated from the ground around them")
    pc = c.add_argument_group("point cloud gridding")
    pc.add_argument("--res", type=float, help="Grid cell size (default: from point density)")
    pc.add_argument("--stat", default="mean", choices=GRID_STATISTICS)
    pc.add_argument("--exclude-classes", default="7,18", help="Comma list (default 7,18 = noise)")
    pc.add_argument("--include-classes", help="Comma list; only these classes are used")
    _add_cleanup_args(c)
    c.add_argument("--out-json")
    c.add_argument("--out-csv")
    c.add_argument("--out-geojson")
    c.add_argument("--out-dz", help="Folder for cut/fill GeoTIFFs (one per polygon)")
    c.add_argument("--out-pdf", help="PDF report of the volumes")
    c.add_argument("--title", default="", help="Report title (--out-pdf)")
    c.add_argument("-q", "--quiet", action="store_true", help="Hide progress output")
    _add_vector_outputs(c)
    c.add_argument("--units", default="yd3,m3", help="Units printed next to the native volume: any of "
                   "yd3, m3, ft3, usft3 (US survey ft³). CSV output always has all of them.")
    return p


def _add_cleanup_args(parser):
    parser.add_argument("--crs", metavar="CRS",
                        help="coordinate system of the surface's coordinates when its file has none or the wrong "
                             "one: an EPSG code (6428, or 6428+6360 with a vertical datum), WKT or 'none'. "
                             "Nothing is reprojected")
    g = parser.add_argument_group("surface cleanup")
    g.add_argument("--returns", choices=["all", "last", "first"], default="all",
                   help="Point clouds: keep last and only returns (through vegetation), or first and only")
    g.add_argument("--intensity", metavar="MIN,MAX", help="Point clouds: keep this intensity range (MIN, or ,MAX)")
    g.add_argument("--z-range", metavar="MIN,MAX", help="Point clouds: keep this elevation range (data units)")
    g.add_argument("--remove-noise", action="store_true",
                   help="Remove isolated high and low points (birds, multipath); on a DEM, single spikes and pits")
    g.add_argument("--noise-tol", type=float, default=1.0, help="Noise: vertical tolerance, metres (default 1)")
    g.add_argument("--remove-objects", action="store_true",
                   help="Remove objects on top of the surface (loaders, trucks, people, steam) while keeping piles; "
                   "the surface is interpolated under them")
    g.add_argument("--max-object", type=float, default=12.0, help="Widest object to remove, metres (default 12)")
    g.add_argument("--max-slope", type=float, default=55.0, help="Steepest pile side, degrees (default 55)")


def _pair(text, flag):
    if not text:
        return None, None
    parts = text.split(",")
    try:
        lo = float(parts[0]) if parts[0].strip() else None
        hi = float(parts[1]) if len(parts) > 1 and parts[1].strip() else None
    except ValueError:
        raise SystemExit(f"{flag}: give MIN,MAX (either may be empty)")
    return lo, hi


def _cleanup(a):
    """The cleanup settings (dict) from the command line, or None."""
    from .cleanup import CleanupSettings

    imin, imax = _pair(getattr(a, "intensity", None), "--intensity")
    zmin, zmax = _pair(getattr(a, "z_range", None), "--z-range")
    st = CleanupSettings(returns=getattr(a, "returns", "all") or "all", intensity_min=imin, intensity_max=imax,
                         z_min=zmin, z_max=zmax, noise=bool(getattr(a, "remove_noise", False)),
                         noise_tol_m=getattr(a, "noise_tol", 1.0), ground=bool(getattr(a, "remove_objects", False)),
                         max_object_m=getattr(a, "max_object", 12.0), max_slope_deg=getattr(a, "max_slope", 55.0))
    return st.to_dict() if st.active else None


def run_compute(a) -> list:
    def prog(msg, frac):
        if not a.quiet:
            print(f"\r[{frac * 100:5.1f}%] {msg:<60}", end="", file=sys.stderr, flush=True)

    surf = load_surface(a.surface, resolution=a.res, statistic=a.stat,
                        exclude_classes=_int_list(a.exclude_classes) or (),
                        include_classes=_int_list(a.include_classes), progress=prog,
                        cleanup=_cleanup(a), crs=getattr(a, "crs", None))
    if not a.quiet:
        print(file=sys.stderr)
    if getattr(a, "exclude", None):
        surf = _with_exclusions(a, surf, read_areas(a.exclude, crs=surf.crs))
    models = {}
    base_name = None
    if a.base == "surface_model":
        if not getattr(a, "base_surface", None):
            raise SystemExit("--base surface_model needs --base-surface FILE (the DEM to measure down to).")
        from .models import default_name, match_surface

        base_name = default_name(a.base_surface)
        models[base_name] = match_surface(load_surface(a.base_surface), surf)
    settings = VolumeSettings(base=a.base, custom_z=a.custom_z, perimeter_sampling=a.perimeter,
                              densify_spacing=a.densify, vertex_z_source=a.vertex_z,
                              vertex_z_radius=a.vertex_radius, fill_voids=not a.no_fill,
                              sigma_z=a.sigma_z, z_unit=a.z_unit, material=a.material,
                              density=_density(a.density, a.material), base_surface=base_name,
                              method=getattr(a, "method", "grid") or "grid",
                              tin_max_points=getattr(a, "tin_max_points", None) or 2_000_000)
    polys = read_polygons(a.polygons, target_crs=surf.crs)
    jobs = [(name, poly, settings) for name, poly, _props in polys]
    cloud = (a.surface, dict(exclude_classes=_int_list(a.exclude_classes) or (),
                             include_classes=_int_list(a.include_classes), cleanup=_cleanup(a)), None)
    return _compute_and_write(a, surf, a.surface, jobs, models, cloud=cloud)


def _with_exclusions(a, surf, areas):
    areas = [x for x in areas if x.enabled]
    if not areas:
        return surf
    if not a.quiet:
        print(f"Excluding {len(areas)} area(s): surface interpolated across them", file=sys.stderr)
    return apply_exclusions(surf, areas)


def run_contours(a) -> dict:
    from shapely.ops import unary_union

    from .contours import ContourSettings, export_contours, generate
    from .units import units_from_crs

    def prog(msg, frac):
        if not a.quiet:
            print(f"\r[{frac * 100:5.1f}%] {msg:<60}", end="", file=sys.stderr, flush=True)

    areas = []
    if a.surface.lower().endswith(".vcproj"):
        from .project import load_project

        proj = load_project(a.surface)
        try:
            st = proj.site(a.site) if a.site else proj.sites[0]
        except KeyError as e:
            raise SystemExit(str(e.args[0]))
        a.surface_override = None
        a.no_cache = False
        surf, _path = _site_surface(a, a.surface, st)
        areas = list(st.exclusions)
    else:
        surf = load_surface(a.surface, resolution=a.res, statistic=a.stat,
                            exclude_classes=_int_list(a.exclude_classes) or (),
                            include_classes=_int_list(a.include_classes), progress=prog,
                        cleanup=_cleanup(a), crs=getattr(a, "crs", None))
        if not a.quiet:
            print(file=sys.stderr)
    if a.exclude:
        areas += read_areas(a.exclude, crs=surf.crs)
    surf = _with_exclusions(a, surf, areas)
    clip = None
    if a.clip:
        clip = unary_union([p for _n, p, _pr in read_polygons(a.clip, target_crs=surf.crs)])
    settings = ContourSettings(interval=a.interval, index_every=a.index, base=a.base, smoothing=a.smoothing)
    lines, interval = generate(surf, settings, clip=clip)
    u = units_from_crs(surf.crs)
    info = export_contours(a.out, lines, interval, surf.crs, labels=not a.no_labels, z_unit=u.z_name)
    if not a.quiet:
        print(f"Wrote {a.out}: {len(lines):,} lines at {interval:g} {u.z_name} "
              f"(index every {a.index})" if a.index else f"Wrote {a.out}: {len(lines):,} lines at {interval:g}")
    return info


def _safe(name: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(name)) or "site"


def _density(text, material=""):
    """'1.6' (t/m³), '1.4ton/yd3', '100lb/ft3', '1600kg/m3' -> t/m³; None if not given (a known material's
    typical density when only the material is named)."""
    from .materials import DENSITY_UNITS, MATERIAL_DENSITY, to_t_per_m3

    if not text:
        return MATERIAL_DENSITY.get(material) if material else None
    t = str(text).strip().replace(" ", "")
    for key in sorted(DENSITY_UNITS, key=len, reverse=True):
        if t.lower().endswith(key.lower()):
            return to_t_per_m3(float(t[:-len(key)]), key)
    return float(t)


def _per_site_path(path: str, site: str) -> str:
    stem, ext = os.path.splitext(path)
    return f"{stem}_{_safe(site)}{ext}"


def _compute(a, surf, jobs, site_sigma=None, models=None, cloud=None) -> list:
    """jobs: [(name, polygon, VolumeSettings)] -> [(polygon, result, settings)], printing summaries.
    site_sigma: (RMSEV, n) from the site's accuracy assessment, for volumes without their own σz.
    models: {name: Surface} surface models (matched to surf) for Surface Model bases.
    cloud: (point cloud path, its load options, its point edits) for Method TIN."""
    from .units import parse_volume_units

    units = parse_volume_units(getattr(a, "units", "yd3,m3"))
    out = []
    for name, poly, settings in jobs:
        base_model = None
        if settings.base.value == "surface_model":
            base_model = (models or {}).get(settings.base_surface or "")
            if base_model is None:
                print(f"{name}: skipped, its base surface model '{settings.base_surface}' is not available.",
                      file=sys.stderr)
                continue
        r = compute_volume(surf, poly, settings, name=name, site_sigma_z=site_sigma[0] if site_sigma else None,
                           sigma_source=f"accuracy assessment, RMSEV of {site_sigma[1]} checkpoints" if site_sigma
                           else "", base_model=base_model)
        if getattr(settings, "method", "grid") == "tin":
            _tin(a, r, surf, poly, settings, cloud)
        out.append((poly, r, settings))
        print(r.summary(units))
    return out


def _tin(a, r, surf, poly, settings, cloud) -> None:
    from .exclusions import raw_of
    from .surface import POINT_CLOUD_EXT
    from .tin import tin_for_volume
    from .volume import apply_tin

    path, kwargs, edits = cloud or (None, None, None)
    if not path or os.path.splitext(path)[1].lower() not in POINT_CLOUD_EXT or not os.path.exists(path):
        r.warnings.append("Method TIN needs a point cloud (LAS / LAZ) as the surface; the grid was used.")
        return

    def prog(msg, frac):
        if not a.quiet:
            print(f"\r[{frac * 100:5.1f}%] {r.name}: {msg:<50}", end="", file=sys.stderr, flush=True)

    t = tin_for_volume(r, path, poly, kwargs, surface=raw_of(surf), edits=edits,
                       exclusion_geom=getattr(surf, "exclusion_geom", None), max_points=settings.tin_max_points,
                       progress=prog)
    if not a.quiet:
        print(file=sys.stderr)
    apply_tin(r, t)


def _write_outputs(a, groups) -> None:
    """groups: [(site name or None, surface, surface path, [(polygon, result, settings)])].
    With several sites: the CSV gets a site column, the JSON a list of sites, cut/fill GeoTIFFs one folder
    per site, and GeoJSON/DXF/KML/SHP/GPKG one file per site (GeoJSON: one file if all sites share a CRS)."""
    from .units import parse_volume_units

    units = parse_volume_units(getattr(a, "units", "yd3,m3"))
    multi = len(groups) > 1
    all_dicts = []
    per_group = []
    for site, surf, surface_path, results in groups:
        dicts = []
        for _, r, settings in results:
            d = r.to_dict()
            d["settings"] = {k: (v.value if hasattr(v, "value") else v) for k, v in vars(settings).items()}
            if multi:
                d = {"site": site, **d}
            dicts.append(d)
        all_dicts += dicts
        per_group.append(dicts)
        if a.out_dz:
            folder = os.path.join(a.out_dz, _safe(site)) if multi else a.out_dz
            os.makedirs(folder, exist_ok=True)
            for _, r, _s in results:
                write_dz_geotiff(r, os.path.join(folder, f"{_safe(r.name)}_cutfill.tif"), surf.crs)
    if a.out_json:
        if multi:
            doc = {"sites": [{"site": site, "surface": path, "surface_info": surf.info, "results": dicts}
                             for (site, surf, path, _), dicts in zip(groups, per_group)]}
        else:
            _, surf, path, _ = groups[0]
            doc = {"surface": path, "surface_info": surf.info, "results": per_group[0]}
        with open(a.out_json, "w") as f:
            json.dump(doc, f, indent=2, default=float)
    if a.out_csv:
        write_results_csv(a.out_csv, all_dicts)
    if a.out_geojson:
        crss = [g[1].crs for g in groups]
        same_crs = all(c == crss[0] for c in crss)
        if not multi or same_crs:
            items = [(p, d) for (_, _, _, res), dicts in zip(groups, per_group) for (p, _, _), d in zip(res, dicts)]
            write_results_geojson(a.out_geojson, items, crss[0])
        else:
            for (site, surf, _, res), dicts in zip(groups, per_group):
                write_results_geojson(_per_site_path(a.out_geojson, site), [(p, d) for (p, _, _), d in zip(res, dicts)],
                                      surf.crs)
    for fmt in ("dxf", "kml", "shp", "gpkg"):
        out = getattr(a, f"out_{fmt}", None)
        if not out:
            continue
        from .exports import export

        for site, surf, _, results in groups:
            target = _per_site_path(out, site) if multi else out
            vec = [(r.name, p, r) for p, r, _ in results]
            info = export(target, fmt, vec, surf, contour_interval=getattr(a, "contours", None), units=units)
            if not a.quiet:
                extra = f", {info['contours']} contour lines" if info.get("contours") else ""
                print(f"Wrote {target} ({info['volumes']} volumes{extra})", file=sys.stderr)


def _compute_and_write(a, surf, surface_path, jobs, models=None, cloud=None):
    """Single surface: compute jobs [(name, polygon, VolumeSettings)], print summaries, write outputs."""
    results = _compute(a, surf, jobs, models=models, cloud=cloud)
    _write_outputs(a, [(None, surf, surface_path, results)])
    if getattr(a, "out_pdf", None):
        from types import SimpleNamespace

        from .display import DisplaySettings
        from .report import ReportMeta, build_report
        from .units import parse_volume_units

        meta = ReportMeta()
        if getattr(a, "title", ""):
            meta.title = a.title
        vols = [SimpleNamespace(name=r.name, polygon=p, settings=s_, result=r, display=DisplaySettings())
                for p, r, s_ in results]
        info = build_report(a.out_pdf, surf, vols, meta, units=parse_volume_units(getattr(a, "units", "yd3,m3")))
        if not a.quiet:
            print(f"Report: {a.out_pdf} ({info.get('pages', '?')} pages)", file=sys.stderr)
    return [(p, r) for p, r, _ in results]


def _site_models(a, st, surf) -> dict:
    """The site's surface models that its volumes use (volume surface, Surface Model bases), matched to surf."""
    from .models import match_surface

    want = {v.settings.base_surface for v in st.volumes if v.settings.base.value == "surface_model"}
    if st.volume_surface:
        want.add(st.volume_surface)
    out = {}
    for m in st.surface_models:
        if m.name not in want:
            continue
        if not m.path or not os.path.exists(m.path):
            print(f"Surface model “{m.name}” not found: {m.stored_path or m.path}", file=sys.stderr)
            continue
        out[m.name] = match_surface(load_surface(m.path, **(m.kwargs or {})), surf)
    return out


def run_edit_points(a):
    """Point cloud editing (volcalc.pcedit); prints what was done."""
    import laspy
    from shapely.ops import unary_union

    from .pcedit import Selection, box_polygon, edit_point_cloud, next_edit_name

    geom = None
    if a.polygons:
        with laspy.open(a.cloud) as r:
            try:
                crs = r.header.parse_crs()
            except Exception:  # noqa: BLE001
                crs = None
        polys = [p for _n, p, _ in read_polygons(a.polygons, target_crs=crs)]
        geom = unary_union(polys)
    if a.box:
        x0, y0, x1, y1 = (float(v) for v in a.box.split(","))
        from shapely.geometry import Polygon

        b = Polygon(box_polygon(x0, y0, x1, y1))
        geom = b if geom is None else geom.intersection(b)
    if geom is None and a.zmin is None and a.zmax is None and not a.classes:
        raise SystemExit("Say which points: --polygons, --box, --zmin/--zmax or --classes")
    classes = {int(c) for c in a.classes.split(",")} if a.classes else None
    sel = Selection(polygon=geom, zmin=a.zmin, zmax=a.zmax, classes=classes)
    out = a.out or next_edit_name(a.cloud)
    prog = None if a.quiet else (lambda m, f: print(f"\r{m}", end="", file=sys.stderr, flush=True))
    res = edit_point_cloud(a.cloud, out, sel, a.action, a.new_class, progress=prog)
    if not a.quiet:
        print(file=sys.stderr)
    print(f"{res.summary} ({sel.describe()}): {res.written:,} points written to {res.path}")
    return res


def run_change(a) -> list:
    """Cut / fill change between two surfaces; prints totals, writes the difference raster."""
    import json

    from .models import compute_change
    from .units import VOLUME_UNITS, parse_volume_units

    sa = load_surface(a.a, resolution=a.res, crs=getattr(a, "crs", None))
    sb = load_surface(a.b, resolution=a.res)
    units = parse_volume_units(a.units)
    polys = read_polygons(a.polygons, target_crs=sa.crs) if a.polygons else [("Whole overlap", None, {})]
    out = []
    for name, poly, _p in polys:
        r = compute_change(sa, sb, poly, a.threshold, label=f"{os.path.basename(a.a)} − {os.path.basename(a.b)}")
        u = r.units
        conv = "  ".join(f"{r.net_conv[k]:,.1f} {VOLUME_UNITS[k][0]}" for k in units)
        print(f"{name}: gain {r.gain:,.2f}  loss {r.loss:,.2f}  net {r.net:+,.2f} {u['volume_label']}  ({conv})  "
              f"over {r.area:,.1f} {u['area_label']}; change {r.dz_min:+.3f} to {r.dz_max:+.3f} {u['z']}")
        out.append((name, r))
    if a.out_tif:
        r = compute_change(sa, sb, None, a.threshold)
        import rasterio

        with rasterio.open(a.out_tif, "w", driver="GTiff", width=r.dz.shape[1], height=r.dz.shape[0], count=1,
                           dtype="float32", crs=sa.crs.to_wkt() if sa.crs is not None else None,
                           transform=r.transform, nodata=-9999, compress="deflate") as ds:
            ds.write(np.where(np.isfinite(r.dz), r.dz, -9999).astype("float32"), 1)
    if a.out_json:
        with open(a.out_json, "w", encoding="utf-8") as f:
            json.dump({"results": [dict(r.to_dict(), name=n) for n, r in out]}, f, indent=1, default=float)
    return out


def _site_surface(a, project_path, st, override=None):
    """Load one site's surface: its processed-surface cache if usable, else the file. -> (surface, path)."""
    from .cache import load_surface_cache, usable_cache
    from .surface import POINT_CLOUD_EXT

    ref = st.surface_path or st.surface_stored_path
    if not override and not getattr(a, "no_cache", False):
        cp, reason = usable_cache(project_path, ref, st.surface_kwargs, st.cache_key)
        if cp:
            if not a.quiet:
                print(f"Using processed surface cache {os.path.basename(cp)} ({reason})", file=sys.stderr)
            return load_surface_cache(cp), ref
        if not a.quiet and reason not in ("no cache",):
            print(f"Not using the cache: {reason}", file=sys.stderr)
    path = override or st.surface_path
    if not path:
        missing = st.surface_stored_path or "(none saved)"
        hint = (f"Pass --site \"{st.name}\" --surface FILE to point at it, or leave the site out with --site."
                if getattr(a, "_multi", False) else "Pass --surface to point at it.")
        raise SystemExit(f"Surface not found{f' for site “{st.name}”' if getattr(a, '_multi', False) else ''}: "
                         f"{missing}. {hint}")
    is_pc = os.path.splitext(path)[1].lower() in POINT_CLOUD_EXT
    kwargs = dict(st.surface_kwargs) if is_pc else {k: v for k, v in st.surface_kwargs.items() if k in ("cleanup", "crs")}
    if is_pc:  # the project's point edits of the cloud
        kwargs["edits"] = (getattr(st, "point_edits", None) or {}).get(os.path.abspath(path))

    def prog(msg, frac):
        if not a.quiet:
            print(f"\r[{frac * 100:5.1f}%] {msg:<60}", end="", file=sys.stderr, flush=True)

    surf = load_surface(path, progress=prog, **kwargs)
    if not a.quiet:
        print(file=sys.stderr)
    return surf, path


def run_report(a) -> list:
    """Recompute every volume of every site (or the sites named with --site); returns [(polygon, result)]."""
    from .project import load_project

    proj = load_project(a.project)
    if getattr(a, "list_sites", False):
        for st in proj.sites:
            print(f"{st.name}\t{len(st.volumes)} volumes\t{st.surface_path or st.surface_stored_path or '(no surface)'}")
        return []
    names = getattr(a, "site", None) or []
    try:
        sites = [proj.site(n) for n in names] if names else list(proj.sites)
    except KeyError as e:
        raise SystemExit(str(e.args[0]))
    if a.surface and len(sites) > 1:
        raise SystemExit("--surface replaces one site's surface: choose the site with --site NAME.")
    a._multi = len(sites) > 1
    groups = []
    want_acc = bool(getattr(a, "out_pdf", None)) and not getattr(a, "no_accuracy", False)
    for st in sites:
        if not st.volumes and not (want_acc and st.accuracy.get("points")):
            if not a.quiet:
                print(f"Site “{st.name}” has no volumes; skipped.", file=sys.stderr)
            continue
        if a._multi:
            print(f"== {st.name} ==")
        surf, path = _site_surface(a, a.project, st, override=a.surface)
        models = _site_models(a, st, surf)
        if st.volume_surface and st.volume_surface in models:  # volumes from a surface model
            if not a.quiet:
                print(f"Volumes from the surface model “{st.volume_surface}”", file=sys.stderr)
            surf = models[st.volume_surface]
        surf = _with_exclusions(a, surf, st.exclusions)
        if getattr(a, "out_pdf", None) and st.ortho_path:  # the report's maps show the site's orthophoto
            from .ortho import attach, read_ortho

            try:
                from .ortho import OrthoOptions

                attach(surf, *read_ortho(st.ortho_path, surf, options=OrthoOptions.from_dict(st.ortho_options)))
            except Exception as e:  # noqa: BLE001
                print(f"Orthophoto not used ({e}).", file=sys.stderr)
        elif getattr(a, "out_pdf", None) and st.ortho_stored_path and not a.quiet:
            print(f"Orthophoto not found: {st.ortho_stored_path}", file=sys.stderr)
        from .accuracy import site_sigma_z

        for v in st.volumes:
            if getattr(a, "method", None):  # --method overrides the project's per-volume method
                v.settings.method = a.method
        results = _compute(a, surf, [(v.name, v.polygon, v.settings) for v in st.volumes],
                           site_sigma=site_sigma_z(surf, st.accuracy), models=models,
                           cloud=(path, st.surface_kwargs, (getattr(st, "point_edits", None) or {}).get(
                               os.path.abspath(path)) if path else None))
        groups.append((st, surf, path, results))
    if not groups:
        raise SystemExit("No volumes to compute.")
    with_vols = [g for g in groups if g[3]]
    if len(with_vols) == 1:  # one site: outputs exactly as for a single-site project
        st, surf, path, results = with_vols[0]
        _write_outputs(a, [(None, surf, path, results)])
    elif with_vols:
        _write_outputs(a, [(st.name, surf, path, results) for st, surf, path, results in with_vols])
    _pdf(a, proj, groups)
    return [(p, r) for _st, _s, _p, results in groups for p, r, _ in results]


def _pdf(a, proj, groups):
    if not getattr(a, "out_pdf", None):
        return
    from types import SimpleNamespace

    from .report import ReportMeta, build_report
    from .units import parse_volume_units

    meta = ReportMeta.from_dict((proj.view or {}).get("report"))
    meta.mass_unit = (proj.view or {}).get("mass_unit", meta.mass_unit)
    if a.no_3d:
        meta.include_3d = False
    units = (proj.view or {}).get("volume_units") or parse_volume_units(a.units)
    vols = [SimpleNamespace(name=v.name, polygon=v.polygon, settings=v.settings, result=r, display=v.display,
                            site=st.name, surface=surf)
            for st, surf, _path, results in groups for v, (_p, r, _s) in zip(st.volumes, results)]
    accuracy = []
    if meta.include_accuracy and not getattr(a, "no_accuracy", False):
        from .accuracy import AccuracySettings, CheckPoint

        for st, surf, _path, _results in groups:
            if st.accuracy.get("points"):
                accuracy.append({"site": st.name if len(groups) > 1 else "", "surface": surf,
                                 "points": [CheckPoint.from_dict(p) for p in st.accuracy["points"]],
                                 "settings": AccuracySettings.from_dict(st.accuracy.get("settings"))})
    sections = [{"site": st.name if len(groups) > 1 else "", "surface": surf, "sections": list(st.sections)}
                for st, surf, _path, _results in groups if getattr(st, "sections", None)]
    if not vols and meta.title == ReportMeta().title:
        meta.title = "Positional Accuracy Report"
    info = build_report(a.out_pdf, None, vols, meta, units=units, accuracy=accuracy, sections=sections)
    if not a.quiet:
        print(f"Wrote {a.out_pdf} ({info['pages']} pages, {info['sites']} site{'s' if info['sites'] != 1 else ''}, "
              f"{info['views_3d']} 3D views)", file=sys.stderr)


def run_profile(a):
    from .sections import Section, cut_fill_area, profile, save_profile_png, write_profile_csv

    try:
        coords = [[float(v) for v in pt.split(",")[:2]] for pt in a.line.replace(";", " ").split()]
    except ValueError:
        raise SystemExit("--line: give vertices as \"x1,y1 x2,y2 ...\"")
    if len(coords) < 2:
        raise SystemExit("--line needs at least two vertices.")
    surf = load_surface(a.surface, resolution=a.res, statistic=a.stat, exclude_classes=_int_list(a.exclude_classes) or (),
                        cleanup=_cleanup(a), crs=getattr(a, "crs", None))
    vols = []
    if a.polygons:
        for name, poly, _p in read_polygons(a.polygons, target_crs=surf.crs):
            vols.append((name, poly, compute_volume(surf, poly, VolumeSettings(base=a.base), name=name)))
    sec = Section(a.name, coords)
    pr = profile(surf, sec, vols)
    zs = pr.z[np.isfinite(pr.z)]
    xyu, zu = pr.units["xy"], pr.units["z"]
    print(f"{sec.name}: {pr.length:,.2f} {xyu} long, {len(pr.s)} samples"
          + (f", surface {zs.min():,.3f} to {zs.max():,.3f} {zu}" if len(zs) else ", no surface data"))
    au = f"{xyu}²" if xyu == zu else f"{xyu}·{zu}"
    for n, c_, f_ in cut_fill_area(pr):
        print(f"  {n}: cross-sectional cut {c_:,.2f}, fill {f_:,.2f} {au}")
    if a.out_csv:
        write_profile_csv(a.out_csv, pr, sec.name)
    if a.out_png:
        save_profile_png(a.out_png, pr, sec.name, a.exaggeration)
    if not a.quiet and (a.out_csv or a.out_png):
        print("Wrote " + ", ".join(x for x in (a.out_csv, a.out_png) if x), file=sys.stderr)
    return pr


def run_selftest() -> bool:
    import tempfile

    from . import synthetic
    from .io_vector import read_polygons
    from .surface import load_surface
    from .volume import compute_volume

    ok = True
    with tempfile.TemporaryDirectory() as d:
        synthetic.main(d)
        for fname, kw, tol in (("synthetic_dem.tif", {}, 0.002), ("synthetic_piles.laz", {"resolution": 0.5}, 0.005)):
            surf = load_surface(os.path.join(d, fname), **kw)
            for name, poly, _ in read_polygons(os.path.join(d, "synthetic_polygons.geojson"), surf.crs):
                r = compute_volume(surf, poly, name=name)
                got = r.fill - r.cut if name == "pit" else r.net
                truth = synthetic.TRUE["pit_fill" if name == "pit" else name]
                err = (got - truth) / truth
                passed = abs(err) <= tol
                ok &= passed
                print(f"{'PASS' if passed else 'FAIL'}  {fname:<22} {name:<11} {got:12,.1f}  truth {truth:12,.1f}  ({err:+.3%})")
    print("SELFTEST", "PASSED" if ok else "FAILED")
    return ok


def run_accuracy(a) -> dict:
    from .accuracy import (COVER_VEGETATED, ROLE_CONTROL, AccuracySettings, auto_mark, make_points, read_points,
                           residuals, statement, statistics, summary_lines, table_rows, write_csv)
    from .units import units_from_crs

    def prog(msg, frac):
        if not a.quiet:
            print(f"\r[{frac * 100:5.1f}%] {msg:<60}", end="", file=sys.stderr, flush=True)

    surf = load_surface(a.surface, resolution=a.res, statistic=a.stat,
                        exclude_classes=_int_list(a.exclude_classes) or (),
                        include_classes=_int_list(a.include_classes), progress=prog,
                        cleanup=_cleanup(a), crs=getattr(a, "crs", None))
    if not a.quiet:
        print(file=sys.stderr)
    u = units_from_crs(surf.crs)
    from . import vdatum as vd

    fz = vd.Z_UNIT_TO_M[a.z_units] if a.z_units else None
    if a.points_vcrs == vd.ELLIPSOID and fz is None:
        fz = u.z_to_m or 1.0

    def make_plan():
        return vd.plan(a.points_crs or None, a.points_vcrs or vd.SAME, surf.crs, a.surface_vcrs or vd.UNKNOWN,
                       file_z_to_m=fz, surface_z_to_m=u.z_to_m or 1.0, z_offset=a.z_offset)

    pl = make_plan()
    if not pl.ok and pl.missing_grids and a.download_geoid:
        print(f"Downloading {', '.join(pl.missing_grids)} into {vd.grid_directory()} …", file=sys.stderr)
        vd.download_grids(pl)
        pl = make_plan()
    if not pl.ok:
        raise SystemExit(pl.error + (" Add --download-geoid, or put the grid in " + vd.grid_directory() + "."
                                     if pl.missing_grids else ""))
    for wmsg in pl.warnings:
        print("Note: " + wmsg, file=sys.stderr)
    bounds = surf.bounds if not a.points_crs else None
    rows, order = read_points(a.points, a.order, bounds=bounds)
    pts = make_points(rows, plan=pl)
    if a.gcps:
        rows2, _o = read_points(a.gcps, a.order, bounds=bounds)
        names = {p.name for p in pts}
        for p in make_points(rows2, plan=pl, role=ROLE_CONTROL):
            base, k = p.name, 2
            while p.name in names:
                p.name = f"{base} ({k})"
                k += 1
            names.add(p.name)
            pts.append(p)
    ctrl = {n.strip() for n in (a.control or "").split(",") if n.strip()}
    veg = {n.strip() for n in (a.vegetated or "").split(",") if n.strip()}
    for p in pts:
        if p.name in ctrl:
            p.role = ROLE_CONTROL
        if p.name in veg:
            p.cover = COVER_VEGETATED
    st = AccuracySettings(a.survey_rmse_h, a.survey_rmse_v, a.target_h, a.target_v, a.legacy_95,
                          a.target_size or 0.0, a.target, points_crs=a.points_crs or "",
                          points_vcrs=a.points_vcrs or "same", surface_vcrs=a.surface_vcrs or "",
                          z_units=a.z_units or "same", z_offset=a.z_offset, datum_note=pl.describe())
    if a.horizontal != "none":
        image = tr = None
        if a.horizontal == "ortho":
            if not a.ortho:
                raise SystemExit("--horizontal ortho needs --ortho FILE")
            image, tr = _ortho_grey(a.ortho, surf)
        found = auto_mark(surf, pts, image, tr, a.target_size or 0.0, a.target)
        if not a.quiet:
            print(f"Found {found} of {len(pts)} targets automatically — check them (e.g. in the app) before "
                  "relying on the horizontal result.", file=sys.stderr)
    res = residuals(surf, pts)
    to_cm = u.xy_to_m * 100 if u.xy_to_m == u.xy_to_m else None
    stats = statistics(pts, res, st, fmt=(lambda x: f"{x * to_cm:.1f} cm") if to_cm else None)
    lines = summary_lines(stats, u.xy_name, to_cm)
    if st.datum_note:
        lines.append(st.datum_note + ".")
    print("\n".join(lines))
    stmt = statement(stats, to_cm or 100.0, st)
    print("\n" + stmt)
    if a.out_csv:
        write_csv(a.out_csv, pts, res, stats, u.xy_name, to_cm, note=st.datum_note)
    if a.out_json:
        with open(a.out_json, "w") as f:
            json.dump({"surface": a.surface, "points": a.points, "columns": order, "settings": vars(st),
                       "statistics": stats, "statement": stmt, "residuals": table_rows(pts, res)}, f, indent=2,
                      default=float)
    if a.out_pdf:
        from .report import ReportMeta, build_report

        info = build_report(a.out_pdf, surf, [], ReportMeta(title="Positional Accuracy Report"),
                            accuracy=[{"site": "", "surface": surf, "points": pts, "settings": st}])
        if not a.quiet:
            print(f"Wrote {a.out_pdf} ({info['pages']} pages)", file=sys.stderr)
    return stats


def _ortho_grey(path, surf):
    """Whole orthophoto as a greyscale image in the surface's CRS (reprojected if needed)."""
    import numpy as np
    import rasterio
    from rasterio.vrt import WarpedVRT

    with rasterio.open(path) as src:
        same = surf.crs is None or src.crs == surf.crs
        ds = src if same else WarpedVRT(src, crs=surf.crs)
        try:
            bands = [1, 2, 3] if ds.count >= 3 else [1]
            arr = ds.read(bands).astype("float32")
            tr = ds.transform
        finally:
            if not same:
                ds.close()
    return np.mean(arr, axis=0), tr


def main(argv=None):
    p = build_parser()
    a = p.parse_args(argv)
    if a.cmd == "compute":
        run_compute(a)
    elif a.cmd == "contours":
        run_contours(a)
    elif a.cmd == "accuracy":
        run_accuracy(a)
    elif a.cmd == "report":
        run_report(a)
    elif a.cmd == "profile":
        run_profile(a)
    elif a.cmd == "edit-points":
        run_edit_points(a)
    elif a.cmd == "change":
        run_change(a)
    elif a.cmd == "selftest":
        sys.exit(0 if run_selftest() else 1)
    elif a.cmd == "gui" or a.cmd is None:
        from .gui.app import run_app

        run_app(getattr(a, "surface", None))
    else:
        p.print_help()


if __name__ == "__main__":
    main()
