"""Coordinate systems: define one for a surface or an orthophoto whose file has none (or the wrong one).

Defining a coordinate system says what the file's coordinates already are; nothing is moved or reprojected.
The text stored in projects and load options is compact where it can be ("EPSG:6428", "EPSG:6428+6360") and
WKT otherwise.

`check_area()` compares a dataset's coordinates with the system's area of use, which catches the commonest
mistake: coordinates in US survey feet read as metres, or the other way round.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional

US_FT = 1200 / 3937
NONE = "none"  # load option: use the data without a coordinate system, even if its file has one

# common horizontal datums for the UTM helper: label -> name prefix in the EPSG database
UTM_DATUMS = [("WGS 84", "WGS 84"), ("NAD83(2011)", "NAD83(2011)"), ("NAD83", "NAD83"),
              ("NAD83(CSRS)", "NAD83(CSRS)"), ("ETRS89", "ETRS89"), ("GDA2020", "GDA2020"),
              ("SIRGAS 2000", "SIRGAS 2000")]

CRS_FILE_EXT = (".prj", ".wkt", ".txt", ".tif", ".tiff", ".jp2", ".img", ".vrt", ".las", ".laz", ".vcproj",
                ".gpkg", ".shp", ".geojson")


def parse(spec):
    """pyproj CRS from an EPSG code ("6427", "EPSG:6427", "EPSG:6428+6360"), WKT, PROJ string or a CRS;
    None for empty. Raises ValueError with a readable message."""
    if spec is None or (isinstance(spec, str) and not spec.strip()):
        return None
    from pyproj import CRS
    from pyproj.exceptions import CRSError

    if isinstance(spec, CRS):
        return spec
    s = str(spec).strip()
    if re.fullmatch(r"\d+(\+\d+)?", s):
        s = "EPSG:" + s
    try:
        return CRS.from_user_input(s)
    except CRSError as e:
        raise ValueError(f"Not a coordinate system PROJ recognises: {s[:80]}") from e


def to_text(crs) -> Optional[str]:
    """Compact text for storing: "EPSG:code", "EPSG:h+v" for compound systems of two EPSG systems, else WKT."""
    if crs is None:
        return None
    crs = parse(crs)
    auth = crs.to_authority(min_confidence=100)
    if auth and auth[0] == "EPSG":
        return f"EPSG:{auth[1]}"
    if crs.is_compound and len(crs.sub_crs_list) == 2:
        a = [c.to_authority(min_confidence=100) for c in crs.sub_crs_list]
        if all(x and x[0] == "EPSG" for x in a):
            return f"EPSG:{a[0][1]}+{a[1][1]}"
    return crs.to_wkt()


def same(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    a, b = parse(a), parse(b)
    try:
        return a.equals(b, ignore_axis_order=True)
    except TypeError:
        return a == b


def code(crs) -> str:
    """'EPSG:6428' style label, or '' for a custom system."""
    t = to_text(crs) if crs is not None else None
    return t if t and t.startswith("EPSG:") else ""


@dataclass
class Description:
    horizontal: str
    horizontal_unit: str
    vertical: str
    vertical_unit: str
    code: str
    geographic: bool


def describe(crs) -> Description:
    """Names and units of a system's horizontal and vertical parts (for display)."""
    from .units import units_from_crs
    from .vdatum import horizontal_part, vertical_part

    if crs is None:
        return Description("not set", "", "not set", "", "", False)
    crs = parse(crs)
    h = horizontal_part(crs)
    v = vertical_part(crs)
    u = units_from_crs(crs)
    if v is None:
        vname, vunit = "not set (elevations assumed in the horizontal unit)", u.z_name
    elif isinstance(v, str):
        vname, vunit = "ellipsoidal heights", "m"
    else:
        vname, vunit = v.name, u.z_name
    return Description(h.name if h is not None else crs.name, "degrees" if h is not None and h.is_geographic else
                       u.xy_name, vname, vunit, code(crs), bool(h is not None and h.is_geographic))


# ---------------------------------------------------------------------------- the EPSG database
@dataclass(frozen=True)
class Entry:
    code: str  # "6428"
    name: str
    kind: str  # "Projected", "Geographic", "Compound", "Vertical", "Geographic 3D"
    area: str
    bounds: Optional[tuple]  # (west, south, east, north) in degrees


_KIND = {"PROJECTED_CRS": "Projected", "GEOGRAPHIC_2D_CRS": "Geographic", "COMPOUND_CRS": "Compound",
         "VERTICAL_CRS": "Vertical", "GEOGRAPHIC_3D_CRS": "Geographic 3D"}


@lru_cache(maxsize=1)
def _entries() -> tuple:
    from pyproj.database import query_crs_info
    from pyproj.enums import PJType

    types = [PJType.PROJECTED_CRS, PJType.GEOGRAPHIC_2D_CRS, PJType.COMPOUND_CRS, PJType.VERTICAL_CRS,
             PJType.GEOGRAPHIC_3D_CRS]
    out = []
    for i in query_crs_info(auth_name="EPSG", pj_types=types, allow_deprecated=False):
        a = i.area_of_use
        out.append(Entry(i.code, i.name, _KIND.get(i.type.name, i.type.name.title()), a.name if a else "",
                         tuple(a.bounds) if a else None))
    return tuple(out)


def search(text: str, kinds=("Projected", "Geographic", "Compound"), limit: int = 300) -> list:
    """EPSG systems matching every word of text in their name, area or code (e.g. "colorado ftus", "utm 18n
    nad83(2011)", "6428"). An exact code comes first."""
    words = [w for w in re.split(r"\s+", (text or "").lower().strip()) if w]
    if not words:
        return []
    exact = [e for e in _entries() if e.code == words[0] and len(words) == 1]
    out = list(exact)
    for e in _entries():
        if e.kind not in kinds or e in exact:
            continue
        hay = f"{e.name} {e.code} {e.area}".lower()
        if all(w in hay for w in words):
            out.append(e)
            if len(out) >= limit:
                break
    # name matches before area-only matches
    return exact + sorted(out[len(exact):], key=lambda e: (not all(w in f"{e.name} {e.code}".lower()
                                                                     for w in words), e.name))


def vertical_entries() -> list:
    return [e for e in _entries() if e.kind == "Vertical"]


def utm(zone: int, north: bool, datum: str = "WGS 84"):
    """The EPSG UTM system for a zone, hemisphere and datum (a UTM_DATUMS label)."""
    if not 1 <= int(zone) <= 60:
        raise ValueError("UTM zones are 1 to 60.")
    prefix = dict(UTM_DATUMS).get(datum, datum)
    name = f"{prefix} / UTM zone {int(zone)}{'N' if north else 'S'}"
    for e in _entries():
        if e.name == name:
            return parse(f"EPSG:{e.code}")
    raise ValueError(f"No EPSG system named '{name}'.")


# ---------------------------------------------------------------------------- reading one from a file
def from_file(path: str):
    """The coordinate system of another file: .prj/.wkt/.txt (WKT or EPSG text), a raster (GeoTIFF etc.), a
    point cloud (LAS/LAZ), a vector file, or a VolCalc project (its first site's surface). None if it has none."""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".prj", ".wkt", ".txt"):
        with open(path, encoding="utf-8", errors="replace") as f:
            return parse(f.read())
    if ext in (".las", ".laz"):
        import laspy

        with laspy.open(path) as r:
            return r.header.parse_crs()
    if ext == ".vcproj":
        from .project import load_project

        p = load_project(path)
        for st in p.sites:
            c = (st.surface_kwargs or {}).get("crs")
            if c:
                return parse(c)
            if st.surface_path and os.path.exists(st.surface_path):
                return from_file(st.surface_path)
        return None
    if ext in (".gpkg", ".shp", ".geojson"):
        import pyogrio

        info = pyogrio.read_info(path)
        return parse(info.get("crs")) if info.get("crs") else None
    import rasterio

    with rasterio.open(path) as ds:
        return parse(ds.crs.to_wkt()) if ds.crs else None


# ---------------------------------------------------------------------------- does the data fit?
@dataclass
class AreaCheck:
    ok: Optional[bool]  # None: could not tell
    message: str
    suggestion: Optional[str] = None  # "EPSG:6428" when a unit sibling fits the data instead


def _area(h):
    """A system's area of use; looked up by its EPSG identity when it came without one (e.g. from a GeoTIFF)."""
    if h is None:
        return None
    if h.area_of_use is not None:
        return h.area_of_use
    try:
        auth = h.to_authority(min_confidence=70)
        if auth:
            from pyproj import CRS

            return CRS.from_authority(*auth).area_of_use
    except Exception:  # noqa: BLE001
        pass
    return None


def _inside(crs, x, y) -> Optional[bool]:
    from pyproj import Transformer

    from .vdatum import horizontal_part

    h = horizontal_part(crs)
    a = _area(h)
    if a is None:
        return None
    try:
        lon, lat = Transformer.from_crs(h, "EPSG:4326", always_xy=True).transform(x, y)
    except Exception:  # noqa: BLE001
        return False
    if lon != lon or lat != lat or abs(lon) == float("inf"):
        return False
    w, s, e, n = a.bounds
    pad = 0.5  # degrees: data just outside a zone's official area is common and fine
    if w > e:  # crosses the antimeridian
        in_lon = lon >= w - pad or lon <= e + pad
    else:
        in_lon = w - pad <= lon <= e + pad
    return bool(in_lon and s - pad <= lat <= n + pad)


def _siblings(crs) -> list:
    """The same system in other units: 'X', 'X (ftUS)', 'X (ft)' (EPSG naming)."""
    from .vdatum import horizontal_part

    h = horizontal_part(crs)
    if h is None or not h.is_projected:
        return []
    base = re.sub(r"\s*\((ftUS|ft|ftSe|ftCla|ftGC|ftIn|m)\)\s*$", "", h.name)
    names = {base, base + " (ftUS)", base + " (ft)"} - {h.name}
    return [e for e in _entries() if e.kind == "Projected" and e.name in names]


def check_area(crs, bounds) -> AreaCheck:
    """Whether data with these bounds (xmin, ymin, xmax, ymax, in the system's coordinates) lies in the
    system's area of use; if not, whether the same system in other units would fit (feet vs metres)."""
    if crs is None or bounds is None:
        return AreaCheck(None, "")
    crs = parse(crs)
    x = (bounds[0] + bounds[2]) / 2
    y = (bounds[1] + bounds[3]) / 2
    from .vdatum import horizontal_part

    h = horizontal_part(crs)
    if h is not None and h.is_geographic:
        ok = -180 <= x <= 360 and -90 <= y <= 90
        return AreaCheck(ok, "The data's coordinates look like longitude / latitude." if ok else
                         "The data's coordinates are not longitude / latitude: this is probably a projected "
                         "system (e.g. UTM or a state plane).")
    inside = _inside(crs, x, y)
    area = _area(h).name if _area(h) is not None else ""
    if inside is None:
        return AreaCheck(None, "This system has no area of use to check the data against.")
    if inside:
        return AreaCheck(True, "The data lies in this system's area of use" + (f" ({_short_area(area)})."
                                                                                if area else "."))
    for e in _siblings(crs):
        if _inside(parse(f"EPSG:{e.code}"), x, y):
            return AreaCheck(False, f"The data is outside this system's area of use, but fits {e.name} "
                                    f"(EPSG:{e.code}): the coordinates are probably in its units.",
                             f"EPSG:{e.code}")
    return AreaCheck(False, "The data is outside this system's area of use" + (f" ({_short_area(area)})"
                                                                              if area else "")
                     + ": check the system and its units.")


def _short_area(area: str) -> str:
    a = area.split(" - counties")[0].split(";")[0]
    return a if len(a) < 90 else a[:87] + "…"


def utm_zone_for(crs, bounds) -> Optional[tuple]:
    """(zone, north) of the UTM zone at the middle of data in this system, or None."""
    if crs is None or bounds is None:
        return None
    from pyproj import Transformer

    from .vdatum import horizontal_part

    try:
        lon, lat = Transformer.from_crs(horizontal_part(parse(crs)), "EPSG:4326", always_xy=True).transform(
            (bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2)
    except Exception:  # noqa: BLE001
        return None
    if not (-180 <= lon <= 180 and -90 <= lat <= 90):
        return None
    return int((lon + 180) // 6) % 60 + 1, lat >= 0
