"""Positional accuracy assessment against surveyed points (GCPs / checkpoints).

Vertical: the surface elevation at each surveyed point minus the surveyed elevation.
Horizontal: where the target appears in the data (marked on a hillshade, LiDAR intensity or orthophoto,
optionally snapped to the target's centre) minus its surveyed position.

Statistics follow the ASPRS Positional Accuracy Standards for Digital Geospatial Data, Edition 2,
Version 2 (2024): RMSE per axis, RMSEH = sqrt(RMSEx² + RMSEy²), RMSEV from the vertical residuals, the
checkpoint survey's own error added in quadrature when given, mean error checked against 25% of the target
class and residuals over 3× the target treated as blunders. NVA (open terrain) and VVA (vegetated) are
reported separately. Legacy NSSDA 95% values (FGDC-STD-007.3-1998) are available for older specifications.

All residuals are "data minus survey" in the surface's units.
"""
from __future__ import annotations

import csv
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Optional

import numpy as np

ROLE_CHECK, ROLE_CONTROL = "check", "control"
COVER_OPEN, COVER_VEGETATED = "open", "vegetated"
ORDERS = {"auto": "Auto (header, or whichever order fits the surface)", "pnezd": "P, N, E, Z, D (point, northing, "
          "easting, elevation, description)", "penzd": "P, E, N, Z, D (point, easting/x, northing/y, elevation, "
          "description)"}
STEEP_SLOPE_PCT = 10.0  # vertical checkpoints should be on flat or gently, uniformly sloping ground
MIN_CHECKPOINTS = 30  # ASPRS Ed. 2 minimum for NVA / horizontal testing


@dataclass
class CheckPoint:
    name: str
    x: float  # surveyed position in the surface CRS
    y: float
    z: Optional[float]  # surveyed elevation in the surface's vertical units (None = horizontal only)
    description: str = ""
    role: str = ROLE_CHECK  # "control" = used in processing: listed, but not counted in the statistics
    cover: str = COVER_OPEN  # "open" (NVA) or "vegetated" (VVA)
    use: bool = True  # include in the statistics
    obs_x: Optional[float] = None  # where the target is in the data (marked / snapped)
    obs_y: Optional[float] = None
    mark: str = ""  # how obs_x/obs_y were found: "click", "snap", "auto"
    note: str = ""  # user note
    src: dict = field(default_factory=dict)  # coordinates as read from the file (before reprojection)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "CheckPoint":
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        return cls(**known)


# ============================================================================ reading
_NUM = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
_HDR = {"name": ("name", "point", "pt", "id", "pointid", "point_id", "number", "pnt", "p", "label"),
        "n": ("n", "northing", "north", "y", "lat", "latitude"),
        "e": ("e", "easting", "east", "x", "lon", "long", "longitude"),
        "z": ("z", "elev", "elevation", "height", "h", "ortho", "orthometric", "zm"),
        "d": ("d", "desc", "description", "code", "type", "feature", "remarks", "note")}


def _isnum(s: str) -> bool:
    return bool(_NUM.match(s.strip().replace(",", "")))


def read_points(path: str, order: str = "auto", bounds=None) -> tuple[list, str]:
    """Read a point file (CSV/TXT, comma, tab, semicolon or space delimited; header optional).
    order: 'auto', 'pnezd' or 'penzd'. Without a header, 'auto' picks the order that puts more points
    inside `bounds` (xmin, ymin, xmax, ymax), else P,N,E,Z,D (the usual survey export).
    Returns (rows, order used): rows are dicts name, x, y, z, description."""
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
        lines = [ln for ln in fh.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        raise ValueError("The point file is empty.")
    sample = "\n".join(lines[:20])
    delim = max([",", "\t", ";", " "], key=lambda d: (sample.count(d) if d != " " else sample.count(" ") * 0.5))
    rows = [[c.strip() for c in r if c.strip() != ""] for r in
            csv.reader(lines, delimiter=delim, skipinitialspace=True)]
    header = None
    if rows and not any(_isnum(c) for c in rows[0][1:4] if c):
        header = [c.lower().replace(" ", "").replace("_", "") for c in rows[0]]
        rows = rows[1:]
    cols = None  # index of name, x(e), y(n), z, description
    if header:
        def find(key):
            alias = [a.replace("_", "") for a in _HDR[key]]
            return next((i for i, h in enumerate(header) if h in alias), None)
        cn, ce, cnn, cz, cd = find("name"), find("e"), find("n"), find("z"), find("d")
        if ce is not None and cnn is not None:
            cols = (cn if cn is not None else None, ce, cnn, cz, cd)
            order = "header"
    data = [r for r in rows if len(r) >= 3]
    if cols is None:
        if order == "auto":
            order = _guess_order(data, bounds)
        if order == "pnezd":
            cols = (0, 2, 1, 3, 4)
        elif order == "penzd":
            cols = (0, 1, 2, 3, 4)
        else:
            raise ValueError(f"Unknown column order '{order}'.")
    out, bad = [], 0
    for k, r in enumerate(data):
        cn, ce, cnn, cz, cd = cols
        try:
            x = float(r[ce].replace(",", ""))
            y = float(r[cnn].replace(",", ""))
        except (ValueError, IndexError):
            bad += 1
            continue
        z = None
        if cz is not None and cz < len(r) and _isnum(r[cz]):
            z = float(r[cz].replace(",", ""))
        name = r[cn] if cn is not None and cn < len(r) else f"P{k + 1}"
        desc = " ".join(r[cd:]) if cd is not None and cd < len(r) else ""
        out.append({"name": name, "x": x, "y": y, "z": z, "description": desc})
    if not out:
        raise ValueError("No points could be read (expected name, northing/easting or x/y, elevation).")
    return out, order


def _guess_order(data, bounds) -> str:
    if bounds is None or not data:
        return "pnezd"
    xmin, ymin, xmax, ymax = bounds
    score = {}
    for order, (ie, inn) in (("pnezd", (2, 1)), ("penzd", (1, 2))):
        n = 0
        for r in data:
            try:
                x, y = float(r[ie]), float(r[inn])
            except (ValueError, IndexError):
                continue
            n += xmin <= x <= xmax and ymin <= y <= ymax
        score[order] = n
    if score["pnezd"] == score["penzd"]:
        return "pnezd"
    return max(score, key=score.get)


ROLE_AUTO = "auto"  # import: control if the description says GCP / CONTROL, else checkpoint


def make_points(rows: list, src_crs=None, dst_crs=None, z_factor: float = 1.0, plan=None,
                role: str = ROLE_AUTO) -> list:
    """Rows from read_points -> CheckPoints in the surface CRS.

    Either `plan` (a vdatum.Plan: horizontal and vertical coordinate systems, units, geoid) or the simple
    form: src_crs -> dst_crs horizontally, and z_factor converting the file's elevation units to the
    surface's. role: ROLE_AUTO (descriptions containing GCP / CONTROL mark control points), ROLE_CHECK or
    ROLE_CONTROL for every point."""
    xs = np.array([r["x"] for r in rows], float)
    ys = np.array([r["y"] for r in rows], float)
    zs = np.array([np.nan if r.get("z") is None else r["z"] for r in rows], float)
    if plan is not None:
        from .vdatum import apply

        xs, ys, zs = apply(plan, xs, ys, zs)
    else:
        if src_crs is not None and dst_crs is not None:
            from pyproj import CRS, Transformer

            s, d = CRS.from_user_input(src_crs), CRS.from_user_input(dst_crs)
            if not s.equals(d):
                xs, ys = Transformer.from_crs(s, d, always_xy=True).transform(xs, ys)
        zs = zs * z_factor
    pts, seen = [], {}
    for r, x, y, zc in zip(rows, np.atleast_1d(xs), np.atleast_1d(ys), np.atleast_1d(zs)):
        name = str(r["name"])
        if name in seen:  # names must be unique
            seen[name] += 1
            name = f"{name} ({seen[name]})"
        else:
            seen[name] = 1
        desc = str(r.get("description") or "")
        if role == ROLE_AUTO:
            rl = ROLE_CONTROL if re.search(r"\b(gcp|control|ctrl)\b", desc, re.I) else ROLE_CHECK
        else:
            rl = role
        cover = COVER_VEGETATED if re.search(r"\b(veg|vegetated|vva|brush|forest|weeds|crop)\b", desc, re.I) \
            else COVER_OPEN
        z = r.get("z")
        pts.append(CheckPoint(name, float(x), float(y), None if z is None or not np.isfinite(zc) else float(zc),
                              desc, rl, cover, src={"x": r["x"], "y": r["y"], "z": z}))
    return pts


# ============================================================================ residuals
@dataclass
class Residual:
    name: str
    dz: Optional[float] = None  # surface - survey
    z_surface: Optional[float] = None
    dx: Optional[float] = None  # observed - survey
    dy: Optional[float] = None
    dh: Optional[float] = None
    slope_pct: Optional[float] = None
    gap_filled: bool = False
    outside: bool = False
    flags: list = field(default_factory=list)


def residuals(surface, points: list) -> list:
    """Per-point residuals and quality flags (steep ground, gap-filled cell, outside the surface)."""
    out = []
    if not points:
        return out
    x = np.array([p.x for p in points])
    y = np.array([p.y for p in points])
    zs = surface.sample_fast(x, y)
    # slope (percent) over about 1 m either side, so LiDAR noise in single cells doesn't look like slope
    from .units import units_from_crs

    xy_to_m = units_from_crs(surface.crs).xy_to_m
    one_m = 1.0 / xy_to_m if xy_to_m and math.isfinite(xy_to_m) else 1.0
    d = max(3 * max(surface.dx, surface.dy), 0.5 * one_m)
    gx = (surface.sample_fast(x + d, y) - surface.sample_fast(x - d, y)) / (2 * d)
    gy = (surface.sample_fast(x, y + d) - surface.sample_fast(x, y - d)) / (2 * d)
    slope = np.hypot(gx, gy) * 100
    row, col = surface.xy_to_rc(x, y)
    r_i, c_i = np.round(row).astype(int), np.round(col).astype(int)
    rows, cols = surface.shape
    inside = (r_i >= 0) & (r_i < rows) & (c_i >= 0) & (c_i < cols)
    for k, p in enumerate(points):
        res = Residual(p.name)
        res.outside = not inside[k] or not np.isfinite(zs[k])
        if p.z is not None and not res.outside:
            res.z_surface = float(zs[k])
            res.dz = float(zs[k] - p.z)
        if np.isfinite(slope[k]):
            res.slope_pct = float(slope[k])
        if inside[k] and surface.filled_mask is not None:
            # a real void (most cells around the point interpolated), not scattered empty cells
            rr = max(1, int(round(0.25 * one_m / surface.dy)))
            r0, r1 = max(r_i[k] - rr, 0), min(r_i[k] + rr + 1, rows)
            c0, c1 = max(c_i[k] - rr, 0), min(c_i[k] + rr + 1, cols)
            res.gap_filled = bool(surface.filled_mask[r0:r1, c0:c1].mean() > 0.5)
        if p.obs_x is not None and p.obs_y is not None:
            res.dx, res.dy = float(p.obs_x - p.x), float(p.obs_y - p.y)
            res.dh = math.hypot(res.dx, res.dy)
        if res.outside:
            res.flags.append("outside the surface")
        else:
            if res.slope_pct is not None and res.slope_pct > STEEP_SLOPE_PCT and p.z is not None:
                res.flags.append(f"steep ground ({res.slope_pct:.0f}%)")
            if res.gap_filled and p.z is not None:
                res.flags.append("in a gap-filled area")
        out.append(res)
    return out


# ============================================================================ statistics
@dataclass
class AccuracySettings:
    survey_rmse_h: float = 0.0  # checkpoint survey accuracy (RMSE, surface units); 0 = not included
    survey_rmse_v: float = 0.0
    target_h: float = 0.0  # target accuracy class (RMSE, surface units); 0 = no pass/fail
    target_v: float = 0.0
    legacy_95: bool = False  # also report NSSDA 95% values
    target_size: float = 0.0  # target width in surface units for snapping; 0 = 0.6 m equivalent
    target_type: str = "auto"  # auto | bright | checker
    # point import (remembered for the next import): coordinate systems, units, geoid transformation
    points_crs: str = ""  # horizontal CRS of the point file ("" = the surface's)
    points_vcrs: str = "same"  # vertical datum of the point file: "same", "ellipsoid" or a CRS (e.g. EPSG:6360)
    surface_vcrs: str = ""  # the surface's vertical datum when its CRS doesn't say ("" = not set)
    z_units: str = "same"  # file elevation units when the datum doesn't define them: same | m | usft | ft
    vertical_op: str = ""  # transformation chosen (PROJ description; "" = the most accurate installed)
    z_offset: float = 0.0  # added to imported elevations (surface units)
    datum_note: str = ""  # how the loaded points were converted (shown in the summary, CSV and report)

    @classmethod
    def from_dict(cls, d) -> "AccuracySettings":
        d = d or {}
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


def _rmse(a):
    a = np.asarray(a, float)
    return float(np.sqrt(np.mean(a ** 2))) if a.size else None


def _stats1(v):
    v = np.asarray(v, float)
    if not v.size:
        return None
    return {"n": int(v.size), "mean": float(v.mean()), "std": float(v.std(ddof=1)) if v.size > 1 else 0.0,
            "rmse": _rmse(v), "min": float(v.min()), "max": float(v.max()),
            "median_abs": float(np.median(np.abs(v)))}


def statistics(points: list, res: list, settings: Optional[AccuracySettings] = None, fmt=None) -> dict:
    """ASPRS Edition 2 statistics from the points that are used checkpoints (control points and points
    switched off are left out). Values in the surface's units; fmt(value) formats the values quoted in the
    check messages (default: 3 decimals)."""
    st = settings or AccuracySettings()
    f = fmt or (lambda x: f"{x:.3f}")

    def fs(x):  # signed
        t = f(x)
        return t if t.startswith(("-", "+", "−")) else ("+" + t if x >= 0 else t)
    used = [(p, r) for p, r in zip(points, res) if p.use and p.role == ROLE_CHECK]
    out = {"n_points": len(points), "n_control": sum(p.role == ROLE_CONTROL for p in points),
           "n_excluded": sum((not p.use) and p.role == ROLE_CHECK for p in points)}
    # vertical
    dz_open = [r.dz for p, r in used if r.dz is not None and p.cover == COVER_OPEN]
    dz_veg = [r.dz for p, r in used if r.dz is not None and p.cover == COVER_VEGETATED]
    v = {}
    for key, vals in (("nva", dz_open), ("vva", dz_veg)):
        s1 = _stats1(vals)
        if s1:
            s1["rmse_v"] = math.sqrt(s1["rmse"] ** 2 + st.survey_rmse_v ** 2)  # with checkpoint survey error
            if st.legacy_95:
                s1["nssda_95" if key == "nva" else "p95_abs"] = (1.96 * s1["rmse"] if key == "nva" else
                                                                 float(np.percentile(np.abs(vals), 95)))
            v[key] = s1
    out["vertical"] = v
    # horizontal
    hv = [(r.dx, r.dy) for p, r in used if r.dx is not None]
    if hv:
        dx = np.array([a for a, _ in hv])
        dy = np.array([b for _, b in hv])
        h = {"n": int(dx.size), "mean_dx": float(dx.mean()), "mean_dy": float(dy.mean()),
             "rmse_x": _rmse(dx), "rmse_y": _rmse(dy), "max_dh": float(np.hypot(dx, dy).max()),
             "std_dx": float(dx.std(ddof=1)) if dx.size > 1 else 0.0,
             "std_dy": float(dy.std(ddof=1)) if dy.size > 1 else 0.0}
        h["rmse_h1"] = math.hypot(h["rmse_x"], h["rmse_y"])
        h["rmse_h"] = math.sqrt(h["rmse_h1"] ** 2 + st.survey_rmse_h ** 2)
        if st.legacy_95:
            lo, hi = sorted((h["rmse_x"], h["rmse_y"]))
            if hi > 0 and lo / hi >= 0.6:
                h["nssda_95"] = 1.7308 * h["rmse_h1"]
            else:  # FGDC 1998 approximation when RMSEx and RMSEy differ
                h["nssda_95"] = 2.4477 * 0.5 * (h["rmse_x"] + h["rmse_y"])
        out["horizontal"] = h
    # 3D: from checkpoints with both residuals (open terrain), survey errors added in quadrature (ASPRS Ed. 2, 7.5)
    both = [(r.dx, r.dy, r.dz) for p, r in used if r.dx is not None and r.dz is not None and p.cover == COVER_OPEN]
    if both:
        a3 = np.array(both, float)
        r3 = float(np.sqrt(np.mean((a3 ** 2).sum(axis=1))))
        out["three_d"] = {"n": len(both), "rmse_3d1": r3,
                          "rmse_3d": math.sqrt(r3 ** 2 + st.survey_rmse_h ** 2 + st.survey_rmse_v ** 2)}
    # checks against the target class
    checks = []  # (message, ok); values in surface units, formatted by the caller's units
    if st.target_v > 0 and "nva" in v:
        nva = v["nva"]
        ok = nva["rmse_v"] <= st.target_v
        checks.append((f"NVA RMSEV {f(nva['rmse_v'])} {'meets' if ok else 'exceeds'} the target {f(st.target_v)}", ok))
        if abs(nva["mean"]) >= 0.25 * st.target_v:
            checks.append((f"Vertical mean error {fs(nva['mean'])} is 25% or more of the target: possible "
                           "systematic shift (investigate; report in the metadata)", False))
    if st.target_h > 0 and "horizontal" in out:
        h = out["horizontal"]
        ok = h["rmse_h"] <= st.target_h
        checks.append((f"RMSEH {f(h['rmse_h'])} {'meets' if ok else 'exceeds'} the target {f(st.target_h)}", ok))
        if max(abs(h["mean_dx"]), abs(h["mean_dy"])) >= 0.25 * st.target_h:
            checks.append((f"Horizontal mean error (Δx {fs(h['mean_dx'])}, Δy {fs(h['mean_dy'])}) is 25% or more "
                           "of the target: possible systematic shift (investigate; report in the metadata)", False))
    if len([1 for p, _ in used]) and min([x["n"] for x in ([v["nva"]] if "nva" in v else []) +
                                          ([out["horizontal"]] if "horizontal" in out else [])] or [MIN_CHECKPOINTS]) \
            < MIN_CHECKPOINTS:
        checks.append((f"Fewer than {MIN_CHECKPOINTS} checkpoints: the ASPRS statement must say so (it does)", False))
    blunders = []
    for p, r in used:
        if st.target_v > 0 and r.dz is not None and abs(r.dz) > 3 * st.target_v:
            blunders.append(f"{p.name}: |Δz| {f(abs(r.dz))} is more than 3× the target")
        if st.target_h > 0 and r.dx is not None and max(abs(r.dx), abs(r.dy)) > 3 * st.target_h:
            blunders.append(f"{p.name}: horizontal residual > 3× target")
    out["checks"] = checks
    out["blunders"] = blunders
    return out


def statement(stats: dict, to_cm: float, settings: Optional[AccuracySettings] = None) -> str:
    """Report text in the form ASPRS Edition 2 asks for (in centimetres). to_cm: surface units -> cm.
    Review and edit before use: it describes the test, not the whole project."""
    st = settings or AccuracySettings()
    std = "ASPRS Positional Accuracy Standards for Digital Geospatial Data, Edition 2, Version 2 (2024)"
    parts = []
    h = stats.get("horizontal")
    nva = (stats.get("vertical") or {}).get("nva")
    vva = (stats.get("vertical") or {}).get("vva")
    n_min = min([x["n"] for x in (h, nva) if x] or [0])
    if not (h or nva):
        return "No checkpoint residuals yet."
    parts.append(f"This data set was tested as required by the {std}.")
    if n_min < MIN_CHECKPOINTS:
        parts.append(f"Although the Standards call for a minimum of thirty (30) checkpoints, this test was "
                     f"performed using ONLY {n_min} checkpoints.")
    if h:
        if st.target_h > 0:
            parts.append(f"This data set was produced to meet a {st.target_h * to_cm:.1f} (cm) RMSEH horizontal "
                         "positional accuracy class.")
        parts.append(f"The tested horizontal positional accuracy was found to be RMSEH = {h['rmse_h'] * to_cm:.1f} "
                     f"cm{_reduced(h['n'])}.")
    if nva:
        if st.target_v > 0:
            parts.append(f"This data set was produced to meet a {st.target_v * to_cm:.1f} (cm) RMSEV vertical "
                         "positional accuracy class.")
        parts.append(f"NVA accuracy was found to be RMSEV = {nva['rmse_v'] * to_cm:.1f} cm{_reduced(nva['n'])}.")
    if vva:
        parts.append(f"VVA accuracy was found to be RMSEV = {vva['rmse_v'] * to_cm:.1f} cm{_reduced(vva['n'])}.")
    t3 = stats.get("three_d")
    if t3 and h and nva:
        parts.append(f"The tested 3D positional accuracy was found to be RMSE3D = {t3['rmse_3d'] * to_cm:.1f} cm.")
    return " ".join(parts)


def _reduced(n):
    return " using the reduced number of checkpoints" if n < MIN_CHECKPOINTS else ""


# ============================================================================ finding targets
def _otsu(v):
    v = v[np.isfinite(v)]
    if v.size < 4:
        return None
    hist, edges = np.histogram(v, bins=64)
    w = np.cumsum(hist).astype(float)
    m = np.cumsum(hist * (edges[:-1] + edges[1:]) / 2)
    wt, mt = w[-1], m[-1]
    with np.errstate(invalid="ignore", divide="ignore"):
        between = (mt * w - m * wt) ** 2 / (w * (wt - w))
    between[~np.isfinite(between)] = -1
    return float(edges[int(np.argmax(between)) + 1])


def find_target(img: np.ndarray, transform, x: float, y: float, radius: float, size: float,
                kind: str = "auto") -> Optional[dict]:
    """Snap to the centre of a survey target near map point (x, y).

    img: greyscale image (rows, cols), row 0 at the top; transform: its affine (pixel corner -> map).
    radius: search radius and size: target width, both in map units. kind: 'bright' (a light square,
    disc or chevron on a darker background, e.g. in LiDAR intensity), 'checker' (black/white quadrants:
    the centre is the saddle point where they meet) or 'auto' (tries the checkerboard test first).
    Returns {'x', 'y', 'method', 'score'} or None if no clear target is found."""
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return _find_target(img, transform, x, y, radius, size, kind)


def _find_target(img, transform, x, y, radius, size, kind):
    px = abs(transform.a)
    if not np.isfinite(img).any():
        return None
    a = np.where(np.isfinite(img), img, np.nanmedian(img)).astype(float)
    col = (x - transform.c) / transform.a - 0.5
    row = (y - transform.f) / transform.e - 0.5
    rows, cols = a.shape
    gy, gx = np.mgrid[0:rows, 0:cols]
    near = (gx - col) ** 2 + (gy - row) ** 2 <= (radius / px) ** 2
    if not near.any():
        return None
    order = []
    if kind in ("auto", "checker"):
        order.append("checker")
    if kind in ("auto", "bright"):
        order.append("bright")
    for method in order:
        res = _checker(a, near, size / px) if method == "checker" else _bright(a, near, col, row, size / px)
        if res is None:
            continue
        c, r, score = res
        if method == "checker" and score < 0.45:
            continue  # not clearly a checkerboard (e.g. the corner of a plain square): try a bright target
        mx = transform.c + (c + 0.5) * transform.a
        my = transform.f + (r + 0.5) * transform.e
        return {"x": float(mx), "y": float(my), "method": method, "score": float(score)}
    return None


def _noise(a) -> float:
    """Pixel noise: spread of the image minus a lightly smoothed copy."""
    from scipy import ndimage

    return float(np.std(a - ndimage.gaussian_filter(a, 1.0))) + 1e-9


def _bright(a, near, col, row, size_px):
    """A light square or disc on a darker background: the intensity-weighted centroid of the light blob
    nearest the click. Needs clear contrast over the image noise and a blob of roughly the target's size
    (one light quadrant of a checkerboard is too small, so it is not mistaken for a target)."""
    from scipy import ndimage

    sm = ndimage.gaussian_filter(a, 0.7)
    thr = _otsu(sm[near])
    if thr is None:
        return None
    lab, n = ndimage.label((sm > thr) & near)
    if n == 0:
        return None
    best, bd = None, None
    for k in range(1, n + 1):
        rr, cc = np.nonzero(lab == k)
        area = rr.size
        if area < 3:
            continue
        cr, ccen = rr.mean(), cc.mean()
        d = math.hypot(cr - row, ccen - col)
        exp_area = size_px ** 2
        if exp_area > 0 and not (0.35 * exp_area <= area <= 4 * exp_area):
            continue  # too small or too large to be the target
        if bd is None or d < bd:
            best, bd = k, d
    if best is None:
        return None
    m = lab == best
    w = (sm - thr)[m]
    rr, cc = np.nonzero(m)
    r = float((rr * w).sum() / w.sum())
    c = float((cc * w).sum() / w.sum())
    if not (near & ~m).any():
        return None
    contrast = float(sm[m].mean() - sm[near & ~m].mean()) / _noise(a)  # in units of pixel noise
    if contrast < 4:
        return None  # not clearly brighter than its surroundings: probably noise
    return c, r, min(1.0, contrast / 10.0)


def _checker(a, near, size_px):
    """Centre of a checkerboard target: a saddle of the smoothed image (Hessian determinant most negative)
    where the brightness around a small circle alternates light/dark/light/dark. Corners of a plain bright
    square are saddle-like too, but show only one light arc around the circle, so they score low."""
    from scipy import ndimage

    sig = max(0.8, size_px / 6.0)
    sm = ndimage.gaussian_filter(a, sig)
    ixx = ndimage.sobel(ndimage.sobel(sm, 1), 1)
    iyy = ndimage.sobel(ndimage.sobel(sm, 0), 0)
    ixy = ndimage.sobel(ndimage.sobel(sm, 0), 1)
    resp = np.where(near, -(ixx * iyy - ixy ** 2), -np.inf)
    # candidate saddles: local maxima of the response
    peaks = (resp == ndimage.maximum_filter(resp, size=max(3, int(size_px / 3) | 1))) & (resp > 0) & near
    rr, cc = np.nonzero(peaks)
    if not rr.size:
        return None
    best = None
    fine = ndimage.gaussian_filter(a, 0.7)
    ring_r = max(1.5, size_px / 4.0)
    ang = np.linspace(0, 2 * np.pi, 32, endpoint=False)
    noise = _noise(a)
    for k in np.argsort(resp[rr, cc])[::-1][:8]:
        r, c = int(rr[k]), int(cc[k])
        ring = ndimage.map_coordinates(fine, [r + ring_r * np.sin(ang), c + ring_r * np.cos(ang)], order=1,
                                       mode="nearest")
        f = np.abs(np.fft.rfft(ring - ring.mean()))
        a1, a2, rest = f[1], f[2], f[3:6].sum()
        score = float(a2 / (a1 + a2 + 0.5 * rest + 1e-9))
        strength = float(2 * a2 / len(ang)) / noise  # alternating contrast, in noise units
        if strength < 2:
            continue
        if best is None or score > best[2]:
            best = (r, c, score)
    if best is None:
        return None
    r, c, score = best
    rows, cols = a.shape
    if 1 <= r < rows - 1 and 1 <= c < cols - 1:  # sub-pixel position by a quadratic fit of the response
        rv = resp[r - 1:r + 2, c - 1:c + 2]
        if np.isfinite(rv).all():
            den_c = rv[1, 0] - 2 * rv[1, 1] + rv[1, 2]
            den_r = rv[0, 1] - 2 * rv[1, 1] + rv[2, 1]
            dc = 0.5 * (rv[1, 0] - rv[1, 2]) / den_c if den_c < 0 else 0.0
            dr = 0.5 * (rv[0, 1] - rv[2, 1]) / den_r if den_r < 0 else 0.0
            c, r = c + float(np.clip(dc, -0.5, 0.5)), r + float(np.clip(dr, -0.5, 0.5))
    return float(c), float(r), score


def window(arr: np.ndarray, transform, x: float, y: float, half: float):
    """Crop a north-up grid to a square of half-width `half` around (x, y): -> (sub-array, transform)."""
    from affine import Affine

    px, py = abs(transform.a), abs(transform.e)
    c0 = max(int(math.floor((x - half - transform.c) / px)), 0)
    c1 = min(int(math.ceil((x + half - transform.c) / px)), arr.shape[1])
    r0 = max(int(math.floor((transform.f - (y + half)) / py)), 0)
    r1 = min(int(math.ceil((transform.f - (y - half)) / py)), arr.shape[0])
    if c1 <= c0 or r1 <= r0:
        return None, None
    t = transform
    return arr[r0:r1, c0:c1], Affine(t.a, t.b, t.c + c0 * t.a, t.d, t.e, t.f + r0 * t.e)


def default_target_size(units) -> float:
    """0.6 m (about 2 ft), in the surface's horizontal units."""
    xy_to_m = getattr(units, "xy_to_m", 1.0) or 1.0
    return 0.6 / xy_to_m if math.isfinite(xy_to_m) and xy_to_m > 0 else 0.6


def auto_mark(surface, points: list, image=None, image_transform=None, size: float = 0.0, kind: str = "auto",
              overwrite: bool = False) -> int:
    """Snap every point (or every unmarked one) to its target in `image` (default: the surface's LiDAR
    intensity). Searches within 1.5 target widths of the surveyed position. Returns how many were found."""
    from .units import units_from_crs

    if image is None:
        if surface.intensity is None:
            raise ValueError("No image to search: the surface has no LiDAR intensity. Load an orthophoto.")
        image, image_transform = surface.intensity, surface.transform
    size = size or default_target_size(units_from_crs(surface.crs))
    found = 0
    for p in points:
        if p.obs_x is not None and not overwrite:
            continue
        sub, tr = window(image, image_transform, p.x, p.y, 3 * size)
        if sub is None:
            continue
        hit = find_target(sub, tr, p.x, p.y, 1.5 * size, size, kind)
        if hit:
            p.obs_x, p.obs_y, p.mark = hit["x"], hit["y"], "auto"
            found += 1
    return found


# ============================================================================ output
def table_rows(points: list, res: list) -> list:
    """One dict per point for CSV export (surface units)."""
    out = []
    for p, r in zip(points, res):
        out.append({"name": p.name, "role": p.role, "cover": p.cover, "used": int(p.use and p.role == ROLE_CHECK),
                    "x": p.x, "y": p.y, "z": p.z, "z_surface": r.z_surface, "dz": r.dz,
                    "obs_x": p.obs_x, "obs_y": p.obs_y, "dx": r.dx, "dy": r.dy, "dh": r.dh,
                    "mark": p.mark, "slope_pct": r.slope_pct, "flags": "; ".join(r.flags),
                    "description": p.description, "note": p.note})
    return out


def write_csv(path: str, points: list, res: list, stats: Optional[dict] = None, unit: str = "",
              to_cm: Optional[float] = None, note: str = "") -> None:
    """Residuals per point, then a table of the RMSE values and checks."""
    rows = table_rows(points, res)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        if note:
            w.writerow(["# " + note])
        cols = list(rows[0].keys()) if rows else []
        w.writerow(cols)
        for r in rows:
            w.writerow(["" if r[c] is None else (f"{r[c]:.4f}" if isinstance(r[c], float) else r[c]) for c in cols])
        if stats:
            w.writerow([])
            w.writerow(["statistic", "points", f"value ({unit})" if unit else "value"] + (["cm"] if to_cm else []))
            for name, n, v in rmse_rows(stats):
                w.writerow([name, n, f"{v:.4f}"] + ([f"{v * to_cm:.2f}"] if to_cm else []))
            for text, ok in stats.get("checks", []):
                w.writerow([("OK: " if ok else "NOTE: ") + text])
            for b in stats.get("blunders", []):
                w.writerow(["Possible blunder: " + b])


def rmse_rows(stats: dict) -> list:
    """[(statistic, points, value)] for every RMSE and mean, in the surface's units."""
    rows = []
    h = stats.get("horizontal")
    if h:
        rows += [("RMSEx", h["n"], h["rmse_x"]), ("RMSEy", h["n"], h["rmse_y"]),
                 ("RMSEH (data only, RMSEH1)", h["n"], h["rmse_h1"]),
                 ("RMSEH (with survey accuracy)", h["n"], h["rmse_h"]),
                 ("Mean dx", h["n"], h["mean_dx"]), ("Mean dy", h["n"], h["mean_dy"]),
                 ("Std dx", h["n"], h["std_dx"]), ("Std dy", h["n"], h["std_dy"]), ("Max dH", h["n"], h["max_dh"])]
        if "nssda_95" in h:
            rows.append(("NSSDA horizontal 95%", h["n"], h["nssda_95"]))
    for key, tag in (("nva", "NVA"), ("vva", "VVA")):
        v = (stats.get("vertical") or {}).get(key)
        if v:
            rows += [(f"RMSEz {tag} (data only, RMSEV1)", v["n"], v["rmse"]),
                     (f"RMSEV {tag} (with survey accuracy)", v["n"], v["rmse_v"]),
                     (f"Mean dz {tag}", v["n"], v["mean"]), (f"Std dz {tag}", v["n"], v["std"]),
                     (f"Min dz {tag}", v["n"], v["min"]), (f"Max dz {tag}", v["n"], v["max"])]
            if "nssda_95" in v:
                rows.append((f"NSSDA vertical 95% {tag}", v["n"], v["nssda_95"]))
            if "p95_abs" in v:
                rows.append((f"95th percentile |dz| {tag}", v["n"], v["p95_abs"]))
    t3 = stats.get("three_d")
    if t3:
        rows += [("RMSE3D (data only)", t3["n"], t3["rmse_3d1"]), ("RMSE3D (with survey accuracy)", t3["n"],
                                                                   t3["rmse_3d"])]
    return rows


def summary_lines(stats: dict, unit: str = "", to_cm: Optional[float] = None) -> list:
    """Plain-text summary, one statistic per line."""
    def f(v):
        s = f"{v:.3f}{(' ' + unit) if unit else ''}"
        return s + (f" ({v * to_cm:.1f} cm)" if to_cm else "")
    lines = []
    h = stats.get("horizontal")
    if h:
        with_survey = abs(h["rmse_h"] - h["rmse_h1"]) > 1e-12
        rh = (f"RMSEH {f(h['rmse_h1'])} data only, {f(h['rmse_h'])} with survey accuracy" if with_survey
              else f"RMSEH {f(h['rmse_h'])}")
        lines.append(f"Horizontal ({h['n']} checkpoints): RMSEx {f(h['rmse_x'])}, RMSEy {f(h['rmse_y'])}, {rh}; "
                     f"mean Δx {f(h['mean_dx'])}, mean Δy {f(h['mean_dy'])}, max {f(h['max_dh'])}")
        if "nssda_95" in h:
            lines.append(f"  NSSDA horizontal accuracy at 95% confidence: {f(h['nssda_95'])}")
    for key, label in (("nva", "Vertical, open terrain (NVA)"), ("vva", "Vertical, vegetated (VVA)")):
        v = (stats.get("vertical") or {}).get(key)
        if v:
            lines.append(f"{label} ({v['n']} checkpoints): RMSEz {f(v['rmse'])}"
                         + (f", RMSEV {f(v['rmse_v'])} with survey accuracy" if abs(v["rmse_v"] - v["rmse"]) > 1e-12
                            else "")
                         + f"; mean {f(v['mean'])}, std {f(v['std'])}, range {f(v['min'])} to {f(v['max'])}")
            if "nssda_95" in v:
                lines.append(f"  NSSDA vertical accuracy at 95% confidence: {f(v['nssda_95'])}")
            if "p95_abs" in v:
                lines.append(f"  95th percentile |Δz|: {f(v['p95_abs'])}")
    t3 = stats.get("three_d")
    if t3:
        lines.append(f"3D ({t3['n']} checkpoints): " + (
            f"RMSE3D {f(t3['rmse_3d1'])} data only, {f(t3['rmse_3d'])} with survey accuracy"
            if abs(t3["rmse_3d"] - t3["rmse_3d1"]) > 1e-12 else f"RMSE3D {f(t3['rmse_3d'])}"))
    for text, ok in stats.get("checks", []):
        lines.append(f"{'OK' if ok else 'NOTE'}: {text}")
    for b in stats.get("blunders", []):
        lines.append(f"Possible blunder — {b}")
    return lines


def site_sigma_z(surface, data: Optional[dict]) -> Optional[tuple]:
    """(RMSEV, n) of a site's open-terrain (NVA) checkpoints from its saved accuracy data — the vertical
    accuracy used for volume uncertainty — or None without checkpoints. RMSEV includes the checkpoint survey
    accuracy when one is set."""
    if surface is None or not data or not data.get("points"):
        return None
    pts = [CheckPoint.from_dict(p) for p in data["points"]]
    try:
        st = statistics(pts, residuals(surface, pts), AccuracySettings.from_dict(data.get("settings")))
    except Exception:  # noqa: BLE001
        return None
    nva = (st.get("vertical") or {}).get("nva")
    if not nva or not nva.get("n"):
        return None
    return float(nva["rmse_v"]), int(nva["n"])
