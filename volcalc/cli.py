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

from .base import BaseMethod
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

    rp = sub.add_parser("report", help="Recompute every volume in a VolCalc project (.vcproj)")
    rp.add_argument("project", help="Project file saved from the app")
    rp.add_argument("--surface", help="Use this surface instead of the project's (e.g. a new survey of the site)")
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

    c = sub.add_parser("compute", help="Compute volumes")
    c.add_argument("surface", help="LAS/LAZ point cloud or GeoTIFF DEM")
    c.add_argument("--polygons", required=True, help="GeoJSON / Shapefile / GeoPackage / CSV (x,y[,z][,name])")
    c.add_argument("--base", default="triangulated", choices=[m.value for m in BaseMethod])
    c.add_argument("--custom-z", type=float, help="Elevation for --base custom")
    c.add_argument("--perimeter", default="vertices", choices=["vertices", "densified"],
                   help="Build the base from the polygon vertices only (default) or a densified perimeter")
    c.add_argument("--densify", type=float, help="Perimeter sample spacing for --perimeter densified")
    c.add_argument("--vertex-z", default="surface", choices=["surface", "polygon"],
                   help="Vertex elevation from the terrain or from the polygon's own Z values")
    c.add_argument("--vertex-radius", type=float, default=0.0, help="Median terrain Z within this radius")
    c.add_argument("--sigma-z", type=float, help="Vertical accuracy (1σ) for uncertainty estimate")
    c.add_argument("--z-unit", choices=["m", "ft", "usft"], help="Override vertical unit")
    c.add_argument("--no-fill", action="store_true", help="Do not interpolate data voids inside polygons")
    pc = c.add_argument_group("point cloud gridding")
    pc.add_argument("--res", type=float, help="Grid cell size (default: from point density)")
    pc.add_argument("--stat", default="mean", choices=GRID_STATISTICS)
    pc.add_argument("--exclude-classes", default="7,18", help="Comma list (default 7,18 = noise)")
    pc.add_argument("--include-classes", help="Comma list; only these classes are used")
    c.add_argument("--out-json")
    c.add_argument("--out-csv")
    c.add_argument("--out-geojson")
    c.add_argument("--out-dz", help="Folder for cut/fill GeoTIFFs (one per polygon)")
    c.add_argument("-q", "--quiet", action="store_true", help="Hide progress output")
    _add_vector_outputs(c)
    c.add_argument("--units", default="yd3,m3", help="Units printed next to the native volume: any of "
                   "yd3, m3, ft3, usft3 (US survey ft³). CSV output always has all of them.")
    return p


def run_compute(a) -> list:
    def prog(msg, frac):
        if not a.quiet:
            print(f"\r[{frac * 100:5.1f}%] {msg:<60}", end="", file=sys.stderr, flush=True)

    surf = load_surface(a.surface, resolution=a.res, statistic=a.stat,
                        exclude_classes=_int_list(a.exclude_classes) or (),
                        include_classes=_int_list(a.include_classes), progress=prog)
    if not a.quiet:
        print(file=sys.stderr)
    settings = VolumeSettings(base=a.base, custom_z=a.custom_z, perimeter_sampling=a.perimeter,
                              densify_spacing=a.densify, vertex_z_source=a.vertex_z,
                              vertex_z_radius=a.vertex_radius, fill_voids=not a.no_fill,
                              sigma_z=a.sigma_z, z_unit=a.z_unit)
    polys = read_polygons(a.polygons, target_crs=surf.crs)
    jobs = [(name, poly, settings) for name, poly, _props in polys]
    return _compute_and_write(a, surf, a.surface, jobs)


def _compute_and_write(a, surf, surface_path, jobs):
    """jobs: [(name, polygon, VolumeSettings)] -> computes, prints summaries, writes requested outputs."""
    from .units import parse_volume_units

    units = parse_volume_units(getattr(a, "units", "yd3,m3"))
    results = []
    if a.out_dz:
        os.makedirs(a.out_dz, exist_ok=True)
    for name, poly, settings in jobs:
        r = compute_volume(surf, poly, settings, name=name)
        results.append((poly, r, settings))
        print(r.summary(units))
        if a.out_dz:
            safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name)
            write_dz_geotiff(r, os.path.join(a.out_dz, f"{safe}_cutfill.tif"), surf.crs)
    dicts = []
    for _, r, settings in results:
        d = r.to_dict()
        d["settings"] = {k: (v.value if hasattr(v, "value") else v) for k, v in vars(settings).items()}
        dicts.append(d)
    if a.out_json:
        with open(a.out_json, "w") as f:
            json.dump({"surface": surface_path, "surface_info": surf.info, "results": dicts}, f, indent=2,
                      default=float)
    if a.out_csv:
        write_results_csv(a.out_csv, dicts)
    if a.out_geojson:
        write_results_geojson(a.out_geojson, [(p, d) for (p, _, _), d in zip(results, dicts)], surf.crs)
    vec = [(r.name, p, r) for p, r, _ in results]
    for fmt in ("dxf", "kml", "shp", "gpkg"):
        out = getattr(a, f"out_{fmt}", None)
        if out:
            from .exports import export

            info = export(out, fmt, vec, surf, contour_interval=getattr(a, "contours", None), units=units)
            if not a.quiet:
                extra = f", {info['contours']} contour lines" if info.get("contours") else ""
                print(f"Wrote {out} ({info['volumes']} volumes{extra})", file=sys.stderr)
    return [(p, r) for p, r, _ in results]


def run_report(a) -> list:
    from .project import load_project
    from .surface import POINT_CLOUD_EXT

    from .cache import load_surface_cache, usable_cache

    proj = load_project(a.project)
    if not a.surface and not a.no_cache:
        cp, reason = usable_cache(a.project, proj.surface_path or proj.surface_stored_path, proj.surface_kwargs)
        if cp:
            if not a.quiet:
                print(f"Using processed surface cache {os.path.basename(cp)} ({reason})", file=sys.stderr)
            surf = load_surface_cache(cp)
            jobs = [(v.name, v.polygon, v.settings) for v in proj.volumes]
            out = _compute_and_write(a, surf, proj.surface_path or proj.surface_stored_path, jobs)
            _pdf(a, proj, surf, out)
            return out
        if not a.quiet and reason not in ("no cache",):
            print(f"Not using the cache: {reason}", file=sys.stderr)
    path = a.surface or proj.surface_path
    if not path:
        missing = proj.surface_stored_path or "(none saved)"
        raise SystemExit(f"Surface not found: {missing}. Pass --surface to point at it.")
    is_pc = os.path.splitext(path)[1].lower() in POINT_CLOUD_EXT
    kwargs = dict(proj.surface_kwargs) if is_pc else {}

    def prog(msg, frac):
        if not a.quiet:
            print(f"\r[{frac * 100:5.1f}%] {msg:<60}", end="", file=sys.stderr, flush=True)

    surf = load_surface(path, progress=prog, **kwargs)
    if not a.quiet:
        print(file=sys.stderr)
    jobs = [(v.name, v.polygon, v.settings) for v in proj.volumes]
    out = _compute_and_write(a, surf, path, jobs)
    _pdf(a, proj, surf, out)
    return out


def _pdf(a, proj, surf, results):
    if not getattr(a, "out_pdf", None):
        return
    from types import SimpleNamespace

    from .report import ReportMeta, build_report
    from .units import parse_volume_units

    meta = ReportMeta.from_dict((proj.view or {}).get("report"))
    if a.no_3d:
        meta.include_3d = False
    units = (proj.view or {}).get("volume_units") or parse_volume_units(a.units)
    vols = [SimpleNamespace(name=v.name, polygon=v.polygon, settings=v.settings, result=r, display=v.display)
            for v, (_p, r) in zip(proj.volumes, results)]
    info = build_report(a.out_pdf, surf, vols, meta, units=units)
    if not a.quiet:
        print(f"Wrote {a.out_pdf} ({info['pages']} pages, {info['views_3d']} 3D views)", file=sys.stderr)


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


def main(argv=None):
    p = build_parser()
    a = p.parse_args(argv)
    if a.cmd == "compute":
        run_compute(a)
    elif a.cmd == "report":
        run_report(a)
    elif a.cmd == "selftest":
        sys.exit(0 if run_selftest() else 1)
    elif a.cmd == "gui" or a.cmd is None:
        from .gui.app import run_app

        run_app(getattr(a, "surface", None))
    else:
        p.print_help()


if __name__ == "__main__":
    main()
