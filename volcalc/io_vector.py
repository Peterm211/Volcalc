"""Read perimeter polygons (GeoJSON, Shapefile, GeoPackage, CSV) and write results."""
from __future__ import annotations

import csv
import json
import os
from typing import Optional

import numpy as np
import shapely
from shapely.geometry import Polygon, mapping, shape


def _crs_from_geojson(gj: dict, coords_sample) -> Optional[str]:
    crs = gj.get("crs", {}).get("properties", {}).get("name") if isinstance(gj.get("crs"), dict) else None
    if crs:
        return crs
    # RFC 7946: GeoJSON without a crs member is WGS84 lon/lat (ArcGIS "Features To JSON" default)
    if coords_sample is not None and np.all(np.abs(coords_sample[:, 0]) <= 180) and np.all(np.abs(coords_sample[:, 1]) <= 90):
        return "EPSG:4326"
    return None


def _explode(geom) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom]
    if geom.geom_type in ("MultiPolygon", "GeometryCollection"):
        return [g for g in shapely.get_parts(geom) if g.geom_type == "Polygon"]
    if geom.geom_type in ("LineString", "LinearRing") and geom.is_closed:
        return [Polygon(geom.coords)]
    return []


def read_polygons(path: str, target_crs=None) -> list[tuple[str, Polygon, dict]]:
    """Return [(name, polygon, properties)], reprojected into target_crs when possible."""
    ext = os.path.splitext(path)[1].lower()
    feats: list[tuple[str, Polygon, dict]] = []
    src_crs = None
    if ext in (".geojson", ".json"):
        with open(path) as f:
            gj = json.load(f)
        items = gj["features"] if gj.get("type") == "FeatureCollection" else [gj if gj.get("type") == "Feature" else {"type": "Feature", "geometry": gj, "properties": {}}]
        for i, ft in enumerate(items):
            props = ft.get("properties") or {}
            for j, p in enumerate(_explode(shape(ft["geometry"]))):
                feats.append((_name(props, i, j), p, props))
        sample = np.asarray(feats[0][1].exterior.coords) if feats else None
        src_crs = _crs_from_geojson(gj, sample)
    elif ext == ".csv":
        # x,y[,z] per row; blank line or a 'name' column change starts a new polygon
        with open(path, newline="") as f:
            rows = list(csv.reader(f))
        header = [h.strip().lower() for h in rows[0]]
        has_header = not _is_number(rows[0][0])
        body = rows[1:] if has_header else rows
        ix = header.index("x") if has_header and "x" in header else 0
        iy = header.index("y") if has_header and "y" in header else 1
        iz = header.index("z") if has_header and "z" in header else (2 if len(rows[0]) > 2 and not has_header else None)
        iname = header.index("name") if has_header and "name" in header else None
        groups: dict[str, list] = {}
        order = []
        for r in body:
            if not r or not r[0].strip():
                continue
            key = r[iname] if iname is not None else "Volume 1"
            if key not in groups:
                groups[key] = []
                order.append(key)
            pt = [float(r[ix]), float(r[iy])] + ([float(r[iz])] if iz is not None and iz < len(r) and r[iz] else [])
            groups[key].append(pt)
        for k in order:
            feats.append((k, Polygon(groups[k]), {}))
    else:
        try:
            import pyogrio
        except ImportError as e:  # pragma: no cover
            raise ImportError("Reading Shapefile/GeoPackage needs 'pyogrio' (pip install pyogrio).") from e
        meta = pyogrio.read_info(path)
        src_crs = meta.get("crs")
        res = pyogrio.raw.read(path)
        _meta, _fids, geoms, fields = res[0], res[1], res[2], res[3]
        names = list(_meta["fields"])
        for i, wkb in enumerate(geoms):
            props = {n: (fields[k][i].item() if hasattr(fields[k][i], "item") else fields[k][i]) for k, n in enumerate(names)}
            for j, p in enumerate(_explode(shapely.from_wkb(wkb))):
                feats.append((_name(props, i, j), p, props))

    if src_crs and target_crs is not None:
        from pyproj import CRS, Transformer

        src = CRS.from_user_input(src_crs)
        if not src.equals(target_crs):
            tr = Transformer.from_crs(src, target_crs, always_xy=True)
            feats = [(n, shapely.transform(p, lambda c: np.column_stack(tr.transform(c[:, 0], c[:, 1]))), pr)
                     if not p.has_z else (n, _transform_z(p, tr), pr) for n, p, pr in feats]
    return feats


def _transform_z(p: Polygon, tr) -> Polygon:
    c = np.asarray(p.exterior.coords)
    x, y = tr.transform(c[:, 0], c[:, 1])
    return Polygon(np.column_stack([x, y, c[:, 2]]))


def _is_number(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def _name(props: dict, i: int, j: int) -> str:
    for k in ("name", "Name", "NAME", "id", "ID", "label"):
        if props.get(k) not in (None, ""):
            return str(props[k]) + (f"_{j + 1}" if j else "")
    return f"Volume {i + 1}" + (f"_{j + 1}" if j else "")


def write_results_geojson(path: str, items: list[tuple[Polygon, dict]], crs=None):
    """items: [(polygon, result_dict)]. Polygon coordinates are written in the surface CRS."""
    fc = {"type": "FeatureCollection", "features": []}
    if crs is not None:
        epsg = crs.to_epsg()
        if epsg:
            fc["crs"] = {"type": "name", "properties": {"name": f"urn:ogc:def:crs:EPSG::{epsg}"}}
    for poly, props in items:
        flat = {}
        for k, v in props.items():
            if isinstance(v, dict):
                for k2, v2 in v.items():
                    flat[f"{k}_{k2}"] = v2
            elif isinstance(v, list):
                flat[k] = "; ".join(map(str, v))
            else:
                flat[k] = v
        fc["features"].append({"type": "Feature", "geometry": mapping(poly), "properties": flat})
    with open(path, "w") as f:
        json.dump(fc, f, indent=1, default=float)


def _mass_cols(r: dict) -> list:
    t = r.get("tonnage")
    un = r.get("uncertainty") or {}
    return [r.get("material", ""), r.get("density") or "", "" if t is None else t,
            "" if t is None else t / 0.90718474, un.get("total", ""), un.get("total_95", ""),
            "" if un.get("pct") is None else un.get("pct"), un.get("sigma_z", ""), un.get("source", "")]


def write_results_csv(path: str, results: list[dict]):
    cols = ["name", "base_label", "cut", "fill", "net", "cut_yd3", "fill_yd3", "net_yd3", "cut_m3", "fill_m3",
            "net_m3", "polygon_area", "cell_size", "void_pct", "perimeter_misfit_mean", "perimeter_misfit_rmse",
            "uncertainty_systematic", "volume_unit", "area_unit", "warnings",
            "cut_ft3", "fill_ft3", "net_ft3", "cut_usft3", "fill_usft3", "net_usft3", "excluded_area",
            "material", "density_t_m3", "tonnage_t", "tonnage_us_tons", "uncertainty_1sigma", "uncertainty_95",
            "uncertainty_pct", "uncertainty_sigma_z", "uncertainty_source", "method", "tin_points",
            "grid_net"]
    with_site = any("site" in r for r in results)  # multi-site export: site name in the first column
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow((["site"] if with_site else []) + cols)
        for r in results:
            w.writerow(([r.get("site", "")] if with_site else []) + [r["name"], r["base_label"], r["cut"], r["fill"], r["net"],
                        r["cut_conv"]["yd3"], r["fill_conv"]["yd3"], r["net_conv"]["yd3"],
                        r["cut_conv"]["m3"], r["fill_conv"]["m3"], r["net_conv"]["m3"],
                        r["polygon_area"], r["cell_size"], r["void_pct"], r["perimeter_misfit_mean"],
                        r["perimeter_misfit_rmse"], r["uncertainty_systematic"], r["units"]["volume_label"],
                        r["units"]["area_label"], "; ".join(r["warnings"]),
                        r["cut_conv"]["ft3"], r["fill_conv"]["ft3"], r["net_conv"]["ft3"],
                        r["cut_conv"]["usft3"], r["fill_conv"]["usft3"], r["net_conv"]["usft3"],
                        r.get("excluded_area", 0.0), *_mass_cols(r), r.get("method", "grid"),
                        (r.get("tin") or {}).get("points_used", ""),
                        (r.get("grid_check") or {}).get("net", "") if r.get("method") == "tin" else ""])
