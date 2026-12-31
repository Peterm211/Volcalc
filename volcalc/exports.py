"""Exports of perimeters (with volumes) and pile contours: DXF, KML, Shapefile, GeoPackage, GeoJSON.

Each item exported is (name, polygon, VolumeResult). Polygons are in the surface CRS, except KML,
which is always WGS84 longitude/latitude. `rp` (reproject.Reprojection) writes them in another coordinate system.
"""
from __future__ import annotations

import math
import os
from typing import Iterable, Optional
from xml.sax.saxutils import escape

import numpy as np
from shapely.geometry import LineString, Polygon, mapping

from .units import VOLUME_UNITS

FORMATS = {
    "dxf": ("DXF (CAD)", ".dxf"),
    "kml": ("KML (Google Earth)", ".kml"),
    "shp": ("Shapefile", ".shp"),
    "gpkg": ("GeoPackage", ".gpkg"),
    "geojson": ("GeoJSON", ".geojson"),
}


# ---------------------------------------------------------------------- contours
def nice_interval(results, target_lines: int = 10) -> float:
    """A round contour interval giving about `target_lines` contours on the tallest pile."""
    span = 0.0
    for r in results:
        t = r.terrain[np.isfinite(r.terrain)]
        if t.size:
            span = max(span, float(t.max() - t.min()))
    if span <= 0:
        return 1.0
    raw = span / target_lines
    exp = math.floor(math.log10(raw))
    return min((m * 10**e for e in (exp, exp + 1) for m in (1, 2, 2.5, 5)), key=lambda c: abs(math.log(c / raw)))


def contour_lines(result, interval: float) -> list[tuple[float, np.ndarray]]:
    """[(elevation, (N, 2) xy)] contour lines of the terrain inside the volume's perimeter."""
    import contourpy

    z = result.terrain
    finite = np.isfinite(z)
    if interval <= 0 or finite.sum() < 4:
        return []
    tr = result.transform
    rows, cols = z.shape
    xs = tr.c + (np.arange(cols) + 0.5) * tr.a
    ys = tr.f + (np.arange(rows) + 0.5) * tr.e
    gen = contourpy.contour_generator(xs, ys, np.ma.masked_invalid(z), line_type="Separate")
    lo = math.ceil(float(np.nanmin(z)) / interval) * interval
    hi = float(np.nanmax(z))
    out = []
    level = lo
    while level <= hi + 1e-9:
        for seg in gen.lines(level):
            if len(seg) >= 2:
                out.append((round(level, 6), np.asarray(seg)))
        level += interval
    return out


def _contour_out(level: float, seg: np.ndarray, rp=None):
    """A contour line in the export's system: (elevation, (N, 2) xy, (N,) z or None). With an elevation change
    (another vertical datum) each vertex's elevation is converted; the line's elevation is their mean."""
    if rp is None:
        return level, seg, None
    if rp.changes_z:
        c = rp.coords(np.column_stack([seg, np.full(len(seg), level)]))
        return round(float(np.mean(c[:, 2])), 6), c[:, :2], c[:, 2]
    return level, rp.coords(seg), None


# ---------------------------------------------------------------------- attributes
def _attrs(name: str, r) -> dict:
    return {"name": name, "base": r.base_label, "cut": r.cut, "fill": r.fill, "net": r.net,
            "net_yd3": r.net_conv["yd3"], "net_m3": r.net_conv["m3"], "net_usft3": r.net_conv["usft3"],
            "net_ft3": r.net_conv["ft3"], "area": r.polygon_area, "vol_unit": r.units["volume_label"],
            "area_unit": r.units["area_label"], "cell": r.cell_size, "misfit": r.perimeter_misfit_rmse,
            "method": getattr(r, "method", "grid"),
            "grid_net": (r.grid_check or {}).get("net") if getattr(r, "method", "grid") == "tin" else None}


def _label(name: str, r, units: Iterable[str]) -> str:
    parts = [f"{r.net:,.1f} {r.units['volume_label']}"] + [
        f"{r.net_conv[k]:,.1f} {VOLUME_UNITS[k][0]}" for k in units
        if VOLUME_UNITS[k][0] != r.units["volume_label"]]  # don't repeat the native unit
    return f"{name}: " + " | ".join(parts)


# ---------------------------------------------------------------------- DXF
_DXF_UNITS = {"m": 6, "ft": 2, "US ft": 21}  # $INSUNITS codes


def export_dxf(path: str, items, surface, contour_interval: Optional[float] = None,
               units: Iterable[str] = ("yd3", "m3"), rp=None) -> dict:
    """Layers: VOLCALC_PERIMETER (3D polylines draped on the terrain), VOLCALC_LABEL (name + volume),
    VOLCALC_CONTOUR (polylines at their elevation, every 5th on VOLCALC_CONTOUR_INDEX)."""
    import ezdxf

    doc = ezdxf.new("R2010", setup=True)
    xy_unit = items[0][2].units["xy"] if items else "m"
    if rp is not None:
        from .reproject import _h_unit
        from .vdatum import horizontal_part

        h = horizontal_part(rp.dst)
        xy_unit = "" if h.is_geographic else _h_unit(h)
    doc.header["$INSUNITS"] = _DXF_UNITS.get(xy_unit, 0)
    for layer, color in (("VOLCALC_PERIMETER", 3), ("VOLCALC_LABEL", 7), ("VOLCALC_CONTOUR", 8),
                         ("VOLCALC_CONTOUR_INDEX", 1)):
        doc.layers.add(layer, color=color)
    msp = doc.modelspace()
    n_contours = 0
    for name, poly, r in items:
        ring = np.asarray(poly.exterior.coords)[:-1, :2]
        z = surface.sample(ring[:, 0], ring[:, 1]) if surface is not None else np.zeros(len(ring))
        c = poly.representative_point()
        if rp is not None:
            out = rp.coords(np.column_stack([ring, np.nan_to_num(z)]))
            ring, z = out[:, :2], out[:, 2]
            poly, c = rp.geometry(poly), rp.geometry(c)
        msp.add_polyline3d([(float(x), float(y), float(zz)) for (x, y), zz in zip(ring, z)], close=True,
                           dxfattribs={"layer": "VOLCALC_PERIMETER"})
        span = max(poly.bounds[2] - poly.bounds[0], poly.bounds[3] - poly.bounds[1])
        msp.add_mtext(_label(name, r, units).replace(": ", "\\P", 1).replace(" | ", "\\P"),
                      dxfattribs={"layer": "VOLCALC_LABEL", "char_height": span / 25,
                                  "insert": (c.x, c.y, float(np.nanmax(z)) if len(z) else 0.0)}
                      ).set_location((c.x, c.y), attachment_point=5)
        if contour_interval:
            for k, (level, seg) in enumerate(contour_lines(r, contour_interval)):
                index = abs(level / contour_interval / 5 - round(level / contour_interval / 5)) < 1e-6
                lay = "VOLCALC_CONTOUR_INDEX" if index else "VOLCALC_CONTOUR"
                level, seg, zz = _contour_out(level, seg, rp)
                if zz is not None:  # another vertical datum: the line's vertices aren't at one elevation
                    msp.add_polyline3d([(float(a), float(b), float(c_)) for (a, b), c_ in zip(seg, zz)],
                                       dxfattribs={"layer": lay})
                else:
                    msp.add_lwpolyline(seg.tolist(), dxfattribs={"layer": lay, "elevation": level})
                n_contours += 1
    doc.saveas(path)
    return {"volumes": len(items), "contours": n_contours}


# ---------------------------------------------------------------------- KML
def _kml_color(hex_color: str, alpha: int) -> str:
    h = hex_color.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"{alpha:02x}{b}{g}{r}"


def export_kml(path: str, items, crs, colors: Optional[list] = None, units: Iterable[str] = ("yd3", "m3")) -> dict:
    """Perimeters as polygons on the ground with a labelled point; volumes in each balloon."""
    from pyproj import CRS, Transformer

    if crs is None:
        raise ValueError("KML needs a coordinate system; this surface has none.")
    tr = Transformer.from_crs(crs, CRS.from_epsg(4326), always_xy=True)
    units = list(units)
    marks = []
    for i, (name, poly, r) in enumerate(items):
        ring = np.asarray(poly.exterior.coords)[:, :2]
        lon, lat = tr.transform(ring[:, 0], ring[:, 1])
        coords = " ".join(f"{a:.8f},{b:.8f},0" for a, b in zip(lon, lat))
        c = poly.representative_point()
        clon, clat = tr.transform(c.x, c.y)
        color = (colors[i] if colors else None) or "#33ff33"
        rows = [("Base surface", r.base_label),
                ("Cut", f"{r.cut:,.2f} {r.units['volume_label']}"),
                ("Fill", f"{r.fill:,.2f} {r.units['volume_label']}"),
                ("Net", f"{r.net:,.2f} {r.units['volume_label']}")]
        rows += [(f"Net ({VOLUME_UNITS[k][0]})", f"{r.net_conv[k]:,.2f}") for k in units]
        rows += [("2D area", f"{r.polygon_area:,.1f} {r.units['area_label']}")]
        table = "".join(f"<tr><td><b>{escape(a)}</b></td><td>{escape(b)}</td></tr>" for a, b in rows)
        net_lbl = (f"{r.net_conv[units[0]]:,.0f} {VOLUME_UNITS[units[0]][0]}" if units
                   else f"{r.net:,.0f} {r.units['volume_label']}")
        marks.append(f"""  <Placemark>
    <name>{escape(name)} ({escape(net_lbl)})</name>
    <description><![CDATA[<table>{table}</table>]]></description>
    <Style><LineStyle><color>{_kml_color(color, 255)}</color><width>3</width></LineStyle>
      <PolyStyle><color>{_kml_color(color, 64)}</color></PolyStyle>
      <IconStyle><scale>0.6</scale></IconStyle><LabelStyle><scale>0.9</scale></LabelStyle></Style>
    <MultiGeometry>
      <Point><coordinates>{clon:.8f},{clat:.8f},0</coordinates></Point>
      <Polygon><tessellate>1</tessellate><altitudeMode>clampToGround</altitudeMode>
        <outerBoundaryIs><LinearRing><coordinates>{coords}</coordinates></LinearRing></outerBoundaryIs>
      </Polygon>
    </MultiGeometry>
  </Placemark>""")
    title = os.path.splitext(os.path.basename(path))[0]
    with open(path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2">\n'
                f"<Document>\n  <name>{escape(title)}</name>\n" + "\n".join(marks) + "\n</Document>\n</kml>\n")
    return {"volumes": len(items), "contours": 0}


# ---------------------------------------------------------------------- GIS formats
def _write_layer(path, layer, driver, geoms, records, crs, geometry_type):
    import pyogrio.raw
    import shapely

    fields = list(records[0].keys())
    data = [np.array([rec[f] for rec in records],
                     dtype=object if isinstance(records[0][f], str) else float) for f in fields]
    pyogrio.raw.write(path, shapely.to_wkb(np.array(geoms, dtype=object)), data, fields, layer=layer,
                      driver=driver, geometry_type=geometry_type, crs=crs.to_wkt() if crs is not None else None,
                      encoding="UTF-8" if driver == "ESRI Shapefile" else None,
                      append=driver == "GPKG" and os.path.exists(path) and layer != "volumes")


def export_gis(path: str, fmt: str, items, crs, contour_interval: Optional[float] = None, rp=None) -> dict:
    """Shapefile / GeoPackage / GeoJSON. Volumes are one layer (file); contours are another:
    a 'contours' layer in the GeoPackage, or <name>_contours.shp/.geojson next to the file."""
    import json

    driver = {"shp": "ESRI Shapefile", "gpkg": "GPKG", "geojson": "GeoJSON"}[fmt]
    if fmt == "gpkg" and os.path.exists(path):
        os.remove(path)
    recs = [_attrs(n, r) for n, _, r in items]
    polys = [Polygon(np.asarray(p.exterior.coords)[:, :2]) for _, p, _ in items]
    if rp is not None:
        polys = [rp.geometry(p) for p in polys]
        crs = rp.dst
    if fmt == "geojson":  # plain writer: keeps long field names and adds the CRS member
        fc = {"type": "FeatureCollection", "features": [
            {"type": "Feature", "geometry": mapping(g), "properties": rec} for g, rec in zip(polys, recs)]}
        if crs is not None and crs.to_epsg():
            fc["crs"] = {"type": "name", "properties": {"name": f"urn:ogc:def:crs:EPSG::{crs.to_epsg()}"}}
        with open(path, "w") as f:
            json.dump(fc, f, default=float)
    else:
        _write_layer(path, "volumes", driver, polys, recs, crs, "Polygon")
    n = 0
    if contour_interval:
        lines, crecs = [], []
        for name, _p, r in items:
            for level, seg in contour_lines(r, contour_interval):
                level, seg, _z = _contour_out(level, seg, rp)
                lines.append(LineString(seg))
                crecs.append({"volume": name, "elev": level})
        n = len(lines)
        if lines:
            if fmt == "gpkg":
                _write_layer(path, "contours", driver, lines, crecs, crs, "LineString")
            else:
                cpath = os.path.splitext(path)[0] + "_contours" + os.path.splitext(path)[1]
                if fmt == "geojson":
                    fc = {"type": "FeatureCollection", "features": [
                        {"type": "Feature", "geometry": mapping(g), "properties": rec}
                        for g, rec in zip(lines, crecs)]}
                    with open(cpath, "w") as f:
                        json.dump(fc, f, default=float)
                else:
                    _write_layer(cpath, None, driver, lines, crecs, crs, "LineString")
    return {"volumes": len(items), "contours": n}


def export(path: str, fmt: str, items, surface, contour_interval: Optional[float] = None,
           colors: Optional[list] = None, units: Iterable[str] = ("yd3", "m3"), rp=None) -> dict:
    """rp: reproject.Reprojection to write in another coordinate system (KML is always WGS 84)."""
    if not items:
        raise ValueError("No computed volumes to export.")
    crs = surface.crs if surface is not None else None
    if fmt == "dxf":
        return export_dxf(path, items, surface, contour_interval, units, rp=rp)
    if fmt == "kml":
        return export_kml(path, items, crs, colors, units)
    return export_gis(path, fmt, items, crs, contour_interval, rp=rp)


def export_polygons(path: str, fmt: str, polygons, records: list, crs=None, rp=None, layer: str = "areas") -> int:
    """Plain polygons with attributes (e.g. exclusion areas) as GeoJSON / Shapefile / GeoPackage.
    rp: reproject.Reprojection to write them in another coordinate system."""
    import json

    if not polygons:
        raise ValueError("Nothing to export.")
    geoms = list(polygons)
    if rp is not None:
        geoms, crs = [rp.geometry(g) for g in geoms], rp.dst
    if fmt == "geojson":
        fc = {"type": "FeatureCollection", "features": [
            {"type": "Feature", "geometry": mapping(g), "properties": rec} for g, rec in zip(geoms, records)]}
        if crs is not None and crs.to_epsg():
            fc["crs"] = {"type": "name", "properties": {"name": f"urn:ogc:def:crs:EPSG::{crs.to_epsg()}"}}
        with open(path, "w") as f:
            json.dump(fc, f, default=float)
        return len(geoms)
    driver = {"shp": "ESRI Shapefile", "gpkg": "GPKG"}[fmt]
    if os.path.exists(path) and fmt == "gpkg":
        os.remove(path)
    multi = any(g.geom_type == "MultiPolygon" for g in geoms)
    _write_layer(path, layer, driver, geoms, records, crs, "MultiPolygon" if multi else "Polygon")
    return len(geoms)
