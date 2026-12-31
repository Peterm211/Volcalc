"""PDF site report: summary table, overview map, a page per volume (map, 3D view, results, settings),
and a method / notes section. Needs no GUI (maps are drawn with matplotlib, 3D views off-screen with
pyvista when OpenGL is available)."""
from __future__ import annotations

import math
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from datetime import date
from types import SimpleNamespace
from typing import Callable, Iterable, Optional

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.colors import LightSource, LinearSegmentedColormap, to_rgb
from matplotlib.figure import Figure

from . import __version__
from .display import DisplaySettings
from .labels import Label, artist_box, place_labels
from .units import VOLUME_UNITS
from .volume import combined_uncertainty

ProgressFn = Optional[Callable[[str, float], None]]


@dataclass
class ReportMeta:
    title: str = "Stockpile Volume Report"
    site: str = ""
    client: str = ""
    survey_date: str = ""
    prepared_by: str = ""
    organization: str = ""
    notes: str = ""
    logo_path: str = ""
    include_volume_pages: bool = True
    include_3d: bool = True
    include_accuracy: bool = True  # accuracy assessment section, when the site has surveyed checkpoints
    include_sections: bool = True  # cross-section profiles, when the site has section lines
    contours: Optional[dict] = None  # ContourSettings (as a dict) to draw contours on the maps; None = no contours
    mass_unit: str = "t"  # tonnage in tonnes ("t") or US tons ("ton")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "ReportMeta":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in (d or {}).items() if k in known})


# ====================================================================== maps (matplotlib)
def _fit_bounds(bounds, aspect, pad=0.12):
    """Expand bounds by `pad` and to the figure's width/height ratio."""
    xmin, ymin, xmax, ymax = bounds
    w, h = max(xmax - xmin, 1e-9), max(ymax - ymin, 1e-9)
    w, h = w * (1 + 2 * pad), h * (1 + 2 * pad)
    if w / h < aspect:
        w = h * aspect
    else:
        h = w / aspect
    cx, cy = (xmin + xmax) / 2, (ymin + ymax) / 2
    return cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2


def _nice_length(target):
    if target <= 0:
        return 1.0
    e = math.floor(math.log10(target))
    return max(m * 10**e for m in (1, 2, 2.5, 5, 10) if m * 10**e <= target * 1.0001)


def _cutfill_cmap(base_color, terrain_color):
    return LinearSegmentedColormap.from_list("cutfill", [to_rgb(base_color), (1, 1, 1), to_rgb(terrain_color)])


def _bar_box(ax, bx, by, length, pad=4.0):
    """Display box of the scale bar (a thick line from (bx, by) to (bx + length, by))."""
    (x0, y0), (x1, y1) = ax.transData.transform([(bx, by), (bx + length, by)])
    return (min(x0, x1) - pad, min(y0, y1) - pad, max(x0, x1) + pad, max(y0, y1) + pad)


def _draw_exclusions(ax, geom, zorder=8):
    """Exclusion areas: red outline with diagonal hatching."""
    from matplotlib.patches import PathPatch
    from matplotlib.path import Path as MPath

    if geom is None or geom.is_empty:
        return []
    out = []
    for poly in getattr(geom, "geoms", [geom]):
        if poly.geom_type != "Polygon":
            continue
        rings = [np.asarray(poly.exterior.coords)[:, :2]] + [np.asarray(r.coords)[:, :2] for r in poly.interiors]
        verts = np.concatenate(rings)
        codes = np.concatenate([[MPath.MOVETO] + [MPath.LINETO] * (len(r) - 2) + [MPath.CLOSEPOLY] for r in rings])
        out.append(ax.add_patch(PathPatch(MPath(verts, codes), facecolor=(0.65, 0.25, 0.95, 0.22),
                                          edgecolor="#b44dff", hatch="////", lw=1.4, zorder=zorder)))
    return out


def _draw_contours(ax, lines, interval, labels=True, zorder=4, light_bg=True, label_spacing=None):
    """Contour lines (thin minor, thicker index) with elevation labels on the index contours."""
    from matplotlib.collections import LineCollection
    import matplotlib.patheffects as pe

    from .contours import label_points, level_text

    minor = [ln.xy for ln in lines if not ln.index]
    major = [ln.xy for ln in lines if ln.index]
    c_minor, c_major = ("#8a6a3a", "#5a3d16") if light_bg else ("#c8a165", "#ffd27a")
    arts = []
    if minor:
        arts.append(ax.add_collection(LineCollection(minor, colors=c_minor, linewidths=0.45, alpha=0.85,
                                                     zorder=zorder)))
    if major:
        arts.append(ax.add_collection(LineCollection(major, colors=c_major, linewidths=1.0, zorder=zorder)))
    if labels and major:
        x0, x1 = ax.get_xlim()
        spacing = label_spacing or abs(x1 - x0) / 4
        halo = [pe.withStroke(linewidth=2.2, foreground="white" if light_bg else "#20242a")]
        for x, y, ang, level in label_points(lines, spacing, max_labels=300):
            if not (min(x0, x1) <= x <= max(x0, x1)):
                continue
            arts.append(ax.text(x, y, level_text(level, interval), fontsize=5.5, color=c_major, rotation=ang,
                                rotation_mode="anchor", ha="center", va="center", zorder=zorder + 0.5,
                                path_effects=halo, clip_on=True))
    return arts


def _draw_ortho(ax, surface, bounds, size, dpi):
    """The site's orthophoto over the hillshade (where it has image), at about the figure's resolution."""
    from .ortho import window

    w = window(surface, bounds, max_pixels=int(size[0] * size[1] * dpi * dpi * 1.5))
    if w is None:
        return
    img, tr = w
    rows, cols = img.shape[:2]
    ax.imshow(img, extent=(tr.c, tr.c + cols * tr.a, tr.f + rows * tr.e, tr.f), origin="upper",
              interpolation="bilinear", zorder=0.5)


def render_map(path: str, surface, vols, bounds, focus=None, units: Iterable[str] = ("yd3",),
               size=(7.0, 4.4), dpi=200, contours=None, sections=None):
    """Hillshade + cut/fill + perimeters. `focus` (a volume) adds a cut/fill depth colour bar.
    contours: optional (lines, interval) drawn under the volumes; exclusion areas of the surface are hatched."""
    units = list(units)
    fig = Figure(figsize=size, dpi=dpi, facecolor="white")
    FigureCanvasAgg(fig)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_axis_off()
    x0, y0, x1, y1 = _fit_bounds(bounds, size[0] / size[1])
    # hillshade of the visible window only
    try:
        win = surface.crop((x0, y0, x1, y1), pad_cells=2)
        z, tr = win.display_grid(4_000_000)
        valid = np.isfinite(z)
        zf = np.where(valid, z, np.nanmin(z) if valid.any() else 0)
        hs = LightSource(azdeg=315, altdeg=45).hillshade(zf, vert_exag=1.0, dx=abs(tr.a), dy=abs(tr.e))
        g = 0.25 + 0.7 * hs
        rgba = np.dstack([g, g, g, valid.astype(float)])
        rows, cols = z.shape
        ax.imshow(rgba, extent=(tr.c, tr.c + cols * tr.a, tr.f + rows * tr.e, tr.f), origin="upper",
                  interpolation="bilinear", zorder=0)
    except ValueError:
        pass
    _draw_ortho(ax, surface, (x0, y0, x1, y1), size, dpi)
    ax.set_xlim(x0, x1)
    ax.set_ylim(y0, y1)
    if contours is not None and contours[0]:
        _draw_contours(ax, contours[0], contours[1], labels=True, zorder=4, light_bg=True)
    _draw_exclusions(ax, getattr(surface, "exclusion_geom", None), zorder=8)
    mappable = None
    labels = []
    for v in vols:
        r, d = v.result, v.display
        if r is None:
            continue
        dz = r.dz
        m = np.isfinite(dz)
        if m.any():
            vmax = max(float(np.nanpercentile(np.abs(dz[m]), 98)), 1e-6)
            rows, cols = dz.shape
            t = r.transform
            im = ax.imshow(np.ma.masked_invalid(dz), extent=(t.c, t.c + cols * t.a, t.f + rows * t.e, t.f),
                           origin="upper", cmap=_cutfill_cmap(d.base_color, d.terrain_color), vmin=-vmax,
                           vmax=vmax, alpha=0.78, interpolation="nearest", zorder=5)
            if focus is not None and v is focus:
                mappable = im
        xy = np.asarray(v.polygon.exterior.coords)[:, :2]
        lw = 2.2 if (focus is not None and v is focus) else 1.5
        ax.plot(xy[:, 0], xy[:, 1], "-", color="#111111", lw=lw + 1.2, zorder=9, solid_joinstyle="round")
        ax.plot(xy[:, 0], xy[:, 1], "-", color=d.line_color, lw=lw, zorder=10, solid_joinstyle="round")
        ax.plot(xy[:-1, 0], xy[:-1, 1], "o", color=d.vertex_color, mec="#111111", mew=0.6, ms=3.2, zorder=11)
        if focus is None:
            c = v.polygon.representative_point()
            net = (f"{r.net_conv[units[0]]:,.0f} {VOLUME_UNITS[units[0]][0]}" if units
                   else f"{r.net:,.0f} {r.units['volume_label']}")
            labels.append(Label(c.x, c.y, f"{v.name}\n{net}", mode="center", color="white",
                                box=dict(boxstyle="round,pad=0.25", fc="#000000b0", ec="none")))
    for sec in sections or []:  # cross-section lines with their end letters
        xy = sec.xy
        ax.plot(xy[:, 0], xy[:, 1], "-", color="#111111", lw=3.0, zorder=12, solid_capstyle="round")
        ax.plot(xy[:, 0], xy[:, 1], "-", color="#ff9f43", lw=1.8, zorder=13, solid_capstyle="round")
        for lab, (x, y), (dx, dy) in zip(sec.end_labels(), (xy[0], xy[-1]), (xy[0] - xy[1], xy[-1] - xy[-2])):
            n = math.hypot(dx, dy) or 1.0
            ax.annotate(lab, (x, y), xytext=(9 * dx / n, 9 * dy / n), textcoords="offset points", ha="center",
                        va="center", fontsize=8, fontweight="bold", color="white", zorder=14,
                        bbox=dict(boxstyle="round,pad=0.2", fc="#a65a14", ec="none"))
    ax.set_xlim(x0, x1)
    ax.set_ylim(y0, y1)
    ax.set_aspect("equal", adjustable="box")
    # scale bar + north arrow
    unit = vols[0].result.units["xy"] if vols and vols[0].result is not None else ""
    L = _nice_length((x1 - x0) / 5)
    bx, by = x0 + (x1 - x0) * 0.04, y0 + (y1 - y0) * 0.06
    ax.plot([bx, bx + L], [by, by], color="black", lw=4, solid_capstyle="butt", zorder=20)
    ax.plot([bx, bx + L / 2], [by, by], color="white", lw=2.4, solid_capstyle="butt", zorder=21)
    sb_text = ax.text(bx + L / 2, by + (y1 - y0) * 0.025, f"{L:g} {unit}", ha="center", va="bottom", fontsize=7,
                      zorder=22, bbox=dict(boxstyle="round,pad=0.15", fc="white", ec="none", alpha=0.8))
    nx, ny = x1 - (x1 - x0) * 0.05, y1 - (y1 - y0) * 0.16
    north = ax.annotate("N", xy=(nx, y1 - (y1 - y0) * 0.05), xytext=(nx, ny), ha="center", va="top", fontsize=9,
                        fontweight="bold", zorder=22, arrowprops=dict(arrowstyle="-|>", lw=1.6, color="black"))
    if mappable is not None:
        cax = fig.add_axes([0.80, 0.08, 0.025, 0.4])
        cb = fig.colorbar(mappable, cax=cax)
        cb.ax.tick_params(labelsize=6)
        cb.set_label(f"terrain − base ({focus.result.units['z']})\ncut (+) / fill (−)", fontsize=6.5)
    if labels:  # volume names: kept apart, inside the map, clear of the scale bar and north arrow
        fig.canvas.draw()
        place_labels(ax, labels, fontsize=7, min_fontsize=5,
                     obstacles=[artist_box(sb_text), _bar_box(ax, bx, by, L), artist_box(north, pad=4)])
    fig.savefig(path, dpi=dpi, facecolor="white")


def render_3d(path: str, surface, vol, size=(1500, 950)) -> bool:
    """Off-screen 3D view of one volume and its surroundings. False if 3D rendering isn't available."""
    try:
        from .render3d import build_scene, pv

        if pv is None:
            return False
        b = vol.polygon.bounds
        span = max(b[2] - b[0], b[3] - b[1])
        pad = 0.4 * span
        crop = surface.crop((b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad), pad_cells=1)
        if surface.display_xyz is not None and len(surface.display_xyz):
            p = surface.display_xyz
            cb = crop.bounds
            keep = (p[:, 0] >= cb[0]) & (p[:, 0] <= cb[2]) & (p[:, 1] >= cb[1]) & (p[:, 1] <= cb[3])
            crop.display_xyz, crop.display_rgb = p[keep], surface.display_rgb[keep]
        pl = pv.Plotter(off_screen=True, window_size=list(size))
        o = build_scene(pl, crop, [vol], max_points=2_000_000)
        pl.set_background("#f5f7fa", top="#d9e1ec")
        z = crop.z[np.isfinite(crop.z)]
        fz = (float(z.mean()) if z.size else 0.0) - o[2]
        fp = np.array([(b[0] + b[2]) / 2 - o[0], (b[1] + b[3]) / 2 - o[1], fz])
        el, az, d = math.radians(35), math.radians(-125), span * 1.45
        pl.camera.focal_point = fp.tolist()
        pl.camera.position = (fp + d * np.array([math.cos(el) * math.cos(az), math.cos(el) * math.sin(az),
                                                 math.sin(el)])).tolist()
        pl.camera.up = (0, 0, 1)
        pl.screenshot(path)
        pl.close()
        return True
    except Exception:  # noqa: BLE001 - no OpenGL context etc.: the report just omits the 3D view
        return False


# ====================================================================== PDF
def _fonts():
    """DejaVu Sans ships with matplotlib, so ³, σ, − etc. render on every machine."""
    import matplotlib
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.pdfmetrics import registerFontFamily
    from reportlab.pdfbase.ttfonts import TTFont

    if "VC" in pdfmetrics.getRegisteredFontNames():
        return
    d = os.path.join(matplotlib.get_data_path(), "fonts", "ttf")
    pdfmetrics.registerFont(TTFont("VC", os.path.join(d, "DejaVuSans.ttf")))
    pdfmetrics.registerFont(TTFont("VC-B", os.path.join(d, "DejaVuSans-Bold.ttf")))
    pdfmetrics.registerFont(TTFont("VC-I", os.path.join(d, "DejaVuSans-Oblique.ttf")))
    pdfmetrics.registerFont(TTFont("VC-BI", os.path.join(d, "DejaVuSans-BoldOblique.ttf")))
    registerFontFamily("VC", normal="VC", bold="VC-B", italic="VC-I", boldItalic="VC-BI")


def _esc(t) -> str:
    return (str(t) if t is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _surface_rows(surface) -> list:
    from .units import units_from_crs

    info = surface.info or {}
    xy = units_from_crs(surface.crs).xy_name
    rows = [("Surface file", os.path.basename(surface.source) or "—")]
    if surface.kind == "pointcloud":
        rows.append(("Point cloud", f"{info.get('points_used', 0):,} of {info.get('points_total', 0):,} points used; "
                                    f"excluded classes {info.get('excluded_classes') or 'none'}"
                     + (f"; only classes {info['included_classes']}" if info.get("included_classes") else "")))
        rows.append(("Grid", f"{surface.dx:g} {xy} cells, {info.get('statistic', 'mean')} elevation per cell, "
                             f"{info.get('filled_cells', 0):,} enclosed empty cells interpolated"))
    else:
        rows.append(("DEM", f"{surface.shape[1]:,} × {surface.shape[0]:,} cells of {surface.dx:g} {xy}"))
    if info.get("cleanup"):
        from .cleanup import summary

        u = units_from_crs(surface.crs)
        rows.append(("Cleanup", summary(info["cleanup"], u.z_name, u.area_label)))
    rows.append(("Coordinate system", surface.crs.name if surface.crs is not None else "none (native units)"))
    return rows


def render_accuracy_map(path: str, surface, points, res, size=(7.0, 4.6), dpi=200) -> str:
    """Checkpoints over a hillshade: dots coloured by Δz, arrows for the horizontal residuals (enlarged)."""
    from matplotlib.colors import TwoSlopeNorm

    from .accuracy import ROLE_CONTROL
    from .units import units_from_crs

    fig = Figure(figsize=size, dpi=dpi, facecolor="white")
    FigureCanvasAgg(fig)
    ax = fig.add_axes([0, 0, 0.86, 1])
    ax.set_axis_off()
    xs = np.array([p.x for p in points])
    ys = np.array([p.y for p in points])
    span = max(xs.max() - xs.min(), ys.max() - ys.min(), 20 * max(surface.dx, surface.dy))
    b = (xs.min() - 0.08 * span, ys.min() - 0.08 * span, xs.max() + 0.08 * span, ys.max() + 0.08 * span)
    x0, y0, x1, y1 = _fit_bounds(b, size[0] * 0.86 / size[1], pad=0.02)
    try:
        win = surface.crop((x0, y0, x1, y1), pad_cells=2)
        z, tr = win.display_grid(3_000_000)
        valid = np.isfinite(z)
        zf = np.where(valid, z, np.nanmin(z) if valid.any() else 0)
        hs = LightSource(azdeg=315, altdeg=45).hillshade(zf, vert_exag=1.0, dx=abs(tr.a), dy=abs(tr.e))
        g = 0.35 + 0.6 * hs
        rows, cols = z.shape
        ax.imshow(np.dstack([g, g, g, valid.astype(float)]), extent=(tr.c, tr.c + cols * tr.a, tr.f + rows * tr.e,
                  tr.f), origin="upper", interpolation="bilinear", zorder=0)
    except ValueError:
        pass
    u = units_from_crs(surface.crs)
    z_cm = u.z_to_m * 100 if u.z_to_m and np.isfinite(u.z_to_m) else 1.0
    dz = np.array([r.dz if (r.dz is not None and p.role != ROLE_CONTROL) else np.nan for p, r in zip(points, res)])
    vmax = float(np.nanmax(np.abs(dz))) * z_cm if np.isfinite(dz).any() else 1.0
    vmax = max(vmax, 1e-6)
    sc = None
    labels = []
    arrow_tips = []
    for p, r, d in zip(points, res, dz):
        if p.role == ROLE_CONTROL:
            ax.plot(p.x, p.y, "s", ms=6, mfc="#9aa3ad", mec="black", mew=0.6, zorder=5)
        elif np.isfinite(d):
            sc = ax.scatter([p.x], [p.y], c=[d * z_cm], cmap="RdBu_r", norm=TwoSlopeNorm(0, -vmax, vmax), s=46,
                            edgecolors="black", linewidths=0.6, zorder=6)
        else:
            ax.plot(p.x, p.y, "o", ms=6, mfc="white", mec="black", mew=0.6, zorder=5)
        labels.append(Label(p.x, p.y, p.name, mode="point", marker_px=7 * dpi / 72,
                            box=dict(boxstyle="round,pad=0.12", fc="white", ec="none", alpha=0.8)))
    dh = [(p, r) for p, r in zip(points, res) if r.dx is not None and p.role != ROLE_CONTROL and p.use]
    if dh:
        mx = max(r.dh for _, r in dh) or 1e-9
        k = 0.10 * (x1 - x0) / mx  # longest arrow = 10% of the map width
        for p, r in dh:
            ax.annotate("", xy=(p.x + r.dx * k, p.y + r.dy * k), xytext=(p.x, p.y), zorder=8,
                        arrowprops=dict(arrowstyle="-|>", lw=1.2, color="#1d3d66", shrinkA=0, shrinkB=0))
            arrow_tips.append((p.x, p.y, p.x + r.dx * k, p.y + r.dy * k))
        note = ax.text(x0 + 0.02 * (x1 - x0), y1 - 0.04 * (y1 - y0), f"Horizontal residuals drawn ×{k:,.0f}",
                       fontsize=7, va="top", zorder=9,
                       bbox=dict(boxstyle="round,pad=0.2", fc="white", ec="none", alpha=0.85))
    else:
        note = None
    ax.set_xlim(x0, x1)
    ax.set_ylim(y0, y1)
    ax.set_aspect("equal", adjustable="box")
    L = _nice_length((x1 - x0) / 5)
    bx, by = x0 + (x1 - x0) * 0.04, y0 + (y1 - y0) * 0.06
    ax.plot([bx, bx + L], [by, by], color="black", lw=4, solid_capstyle="butt", zorder=20)
    ax.plot([bx, bx + L / 2], [by, by], color="white", lw=2.4, solid_capstyle="butt", zorder=21)
    sb_text = ax.text(bx + L / 2, by + (y1 - y0) * 0.025, f"{L:g} {u.xy_name}", ha="center", va="bottom", fontsize=7,
                      zorder=22, bbox=dict(boxstyle="round,pad=0.15", fc="white", ec="none", alpha=0.8))
    if sc is not None:
        cax = fig.add_axes([0.89, 0.15, 0.025, 0.7])
        cb = fig.colorbar(sc, cax=cax)
        cb.set_label("Δz (cm)", fontsize=7)
        cb.ax.tick_params(labelsize=6)
    fig.canvas.draw()
    obstacles = [artist_box(sb_text), _bar_box(ax, bx, by, L)] + ([artist_box(note)] if note is not None else [])
    for ax0, ay0, ax1, ay1 in arrow_tips:  # keep labels off the residual arrows (sampled along each arrow)
        for f in (0.35, 0.65, 1.0):
            px, py = ax.transData.transform((ax0 + f * (ax1 - ax0), ay0 + f * (ay1 - ay0)))
            obstacles.append((px - 5, py - 5, px + 5, py + 5))
    place_labels(ax, labels, fontsize=6.5, min_fontsize=4.8, obstacles=obstacles, zorder=10)
    fig.savefig(path, facecolor="white")
    return path


def build_report(path: str, surface, volumes, meta: Optional[ReportMeta] = None,
                 units: Iterable[str] = ("yd3", "m3"), progress: ProgressFn = None,
                 accuracy: Optional[list] = None, sections: Optional[list] = None) -> dict:
    """volumes: objects with .name, .polygon, .settings, .result (computed) and .display (DisplaySettings or
    dict). For a multi-site report, each volume also has .site (site name) and .surface (that site's surface);
    `surface` may then be None. accuracy: optional list of {'site', 'surface', 'points', 'settings'} for an
    accuracy-assessment section per site (volumes may then be empty). sections: optional list of
    {'site', 'surface', 'sections': [Section]} for cross-section profiles (bases from that site's volumes).
    Returns {'pages': n, 'volumes': n, 'views_3d': n, 'sites': n}."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.platypus import (CondPageBreak, Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate,
                                    Spacer, Table, TableStyle)

    meta = meta or ReportMeta()
    units = [u for u in units if u in VOLUME_UNITS][:3]
    vols = []
    for v in volumes:
        if v.result is None:
            continue
        disp = v.display if isinstance(v.display, DisplaySettings) else DisplaySettings(**{
            k: val for k, val in (v.display or {}).items() if k in {f.name for f in fields(DisplaySettings)}})
        vsurf = getattr(v, "surface", None) or surface
        if vsurf is None:
            raise ValueError(f"No surface given for volume “{v.name}”.")
        vols.append(SimpleNamespace(name=v.name, polygon=v.polygon, settings=v.settings, result=v.result,
                                    display=disp, visible=True, site=getattr(v, "site", None) or "",
                                    surface=vsurf))
    accuracy = [a for a in (accuracy or []) if a.get("points")]
    n3d = 0
    if not vols and not accuracy:
        raise ValueError("No computed volumes to report.")
    # sites in first-appearance order: [(name, surface, [volumes])]
    groups = []
    for a in ([] if vols else accuracy):  # accuracy-only report
        if not any(g[0] == a.get("site", "") for g in groups):
            groups.append((a.get("site", "") or "", a["surface"], []))
    for v in vols:
        g = next((g for g in groups if g[0] == v.site and g[1] is v.surface), None)
        if g is None:
            g = (v.site, v.surface, [])
            groups.append(g)
        g[2].append(v)
    multi = len(groups) > 1
    _fonts()

    def prog(msg, f):
        if progress:
            progress(msg, f)

    _contour_cache = {}

    def _site_contours(surf):
        """(lines, interval) for a site's maps when the report includes contours (generated once per site)."""
        if not meta.contours or surf is None:
            return None
        if id(surf) not in _contour_cache:
            from .contours import ContourSettings, generate

            try:
                _contour_cache[id(surf)] = generate(surf, ContourSettings.from_dict(meta.contours))
            except ValueError:
                _contour_cache[id(surf)] = None
        return _contour_cache[id(surf)]

    NAVY = colors.HexColor("#1d3d66")
    GRID = colors.HexColor("#c9d3e0")
    body = ParagraphStyle("b", fontName="VC", fontSize=9, leading=12.5, spaceAfter=5)
    small = ParagraphStyle("s", parent=body, fontSize=7.5, leading=10, textColor=colors.HexColor("#555"))
    h1 = ParagraphStyle("h1", fontName="VC-B", fontSize=18, leading=22, textColor=NAVY, spaceAfter=4)
    h2 = ParagraphStyle("h2", fontName="VC-B", fontSize=12.5, leading=16, textColor=NAVY, spaceBefore=8, spaceAfter=5)
    sub = ParagraphStyle("sub", parent=body, fontSize=11, leading=14, textColor=colors.HexColor("#333"))
    cell = ParagraphStyle("c", fontName="VC", fontSize=7.8, leading=10)
    cellr = ParagraphStyle("cr", parent=cell, alignment=2)
    cellb = ParagraphStyle("cb", parent=cell, fontName="VC-B", textColor=colors.white)
    cellbr = ParagraphStyle("cbr", parent=cellb, alignment=2)
    W = letter[0] - 1.5 * inch

    def tbl(rows, widths, header=True, right_from=None, bold_last=False):
        out = []
        for i, r in enumerate(rows):
            line = []
            for j, c in enumerate(r):
                right = right_from is not None and j >= right_from
                st = (cellbr if right else cellb) if header and i == 0 else (cellr if right else cell)
                txt = _esc(c)
                if bold_last and i == len(rows) - 1:
                    txt = f"<b>{txt}</b>"
                line.append(Paragraph(txt, st))
            out.append(line)
        t = Table(out, colWidths=widths, repeatRows=1 if header else 0)
        style = [("GRID", (0, 0), (-1, -1), 0.4, GRID), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                 ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
                 ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4)]
        if header:
            style.append(("BACKGROUND", (0, 0), (-1, 0), NAVY))
        for i in range(1 if header else 0, len(rows)):
            if i % 2 == 0:
                style.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#f4f7fb")))
        if bold_last:
            style.append(("LINEABOVE", (0, -1), (-1, -1), 1.0, NAVY))
        t.setStyle(TableStyle(style))
        return t

    tmp = tempfile.mkdtemp(prefix="volcalc_report_")
    story = []
    today = date.today().isoformat()
    # Summary columns use the surfaces' native unit; if sites differ (e.g. one in feet, one in metres),
    # the first chosen volume unit is used instead so that totals are meaningful.
    natives = {v.result.units["volume_label"] for v in vols}
    common = None if len(natives) == 1 else (units[0] if units else "m3")

    def q(r, which):  # cut/fill/net in the summary unit
        return getattr(r, which) if common is None else getattr(r, which + "_conv")[common]

    vl = vols[0].result.units["volume_label"] if (common is None and vols) else VOLUME_UNITS[common or "m3"][0]

    def qv(r, native):  # any native volume (e.g. an uncertainty) in the summary unit
        return native if common is None else r.to_m3(native) / VOLUME_UNITS[common][2]

    from .materials import MASS_UNITS, mass
    mu = meta.mass_unit if meta.mass_unit in MASS_UNITS else "t"
    ml = MASS_UNITS[mu][0]
    has_unc = any(v.result.uncertainty for v in vols)
    has_t = any(v.result.tonnage is not None for v in vols)

    # ---------------- page 1: title, project info, summary, overview map
    head = [Paragraph(_esc(meta.title or "Volume Report"), h1)]
    if meta.site:
        head.append(Paragraph(_esc(meta.site), sub))
    if meta.client:
        head.append(Paragraph(f"Prepared for {_esc(meta.client)}", sub))
    logo = None
    if meta.logo_path and os.path.exists(meta.logo_path):
        try:
            from PIL import Image as PILImage

            lw, lh = PILImage.open(meta.logo_path).size
            h = 0.75 * inch
            w = min(h * lw / lh, 2.2 * inch)
            logo = Image(meta.logo_path, width=w, height=w * lh / lw)
        except Exception:  # noqa: BLE001
            logo = None
    if logo is not None:
        t = Table([[head, logo]], colWidths=[W - 2.3 * inch, 2.3 * inch])
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                               ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
        story.append(t)
    else:
        story += head
    story.append(Spacer(1, 8))
    info = [("Survey date", meta.survey_date or "—"), ("Report date", today)]
    if meta.prepared_by or meta.organization:
        info.append(("Prepared by", ", ".join(x for x in (meta.prepared_by, meta.organization) if x)))
    if multi:
        info.append(("Sites", f"{len(groups)}: " + ", ".join(g[0] or "(unnamed)" for g in groups)))
    else:
        info += _surface_rows(groups[0][1])
    story.append(tbl([list(r) for r in info], [1.35 * inch, W - 1.35 * inch], header=False))
    story.append(Spacer(1, 10))

    if vols:
        ucols = [VOLUME_UNITS[k][0] for k in units if VOLUME_UNITS[k][0] != vl]
        ukeys = [k for k in units if VOLUME_UNITS[k][0] != vl]

        def summary_table(group_vols, first_col):
            g_areas = {v.result.units["area_label"] for v in group_vols}
            gal = next(iter(g_areas)) if len(g_areas) == 1 else None  # one site = one area unit

            def area_txt(r):
                return f"{r.polygon_area:,.1f}" if gal else f"{r.polygon_area:,.1f} {r.units['area_label']}"

            nums = [f"Cut ({vl})", f"Fill ({vl})", f"Net ({vl})"] + ([f"± 1σ ({vl})"] if has_unc else []) \
                + [f"Net ({u})" for u in ucols] + ([f"Tonnage ({ml})"] if has_t else []) \
                + ([f"Area ({gal})"] if gal else ["Area"])
            with_base = len(nums) <= 6  # wide tables leave the base out (it is on each volume's page)
            hdr = [first_col] + (["Base surface"] if with_base else []) + nums
            rows = [hdr]
            tot = {"cut": 0.0, "fill": 0.0, "net": 0.0, "area": 0.0, "t": 0.0, **{k: 0.0 for k in ukeys}}
            for v in group_vols:
                r = v.result
                un = r.uncertainty
                rows.append([v.name] + ([r.base_label.replace(" (Default)", "")] if with_base else []) + [f"{q(r, 'cut'):,.1f}",
                             f"{q(r, 'fill'):,.1f}", f"{q(r, 'net'):,.1f}"]
                            + ([f"±{qv(r, un['total']):,.1f}" if un else "—"] if has_unc else [])
                            + [f"{r.net_conv[k]:,.1f}" for k in ukeys]
                            + ([f"{mass(r.tonnage, mu):,.1f}" if r.tonnage is not None else "—"] if has_t else [])
                            + [area_txt(r)])
                for key in ("cut", "fill", "net"):
                    tot[key] += q(r, key)
                tot["area"] += r.polygon_area
                tot["t"] += r.tonnage or 0.0
                for k in ukeys:
                    tot[k] += r.net_conv[k]
            cu = combined_uncertainty([v.result for v in group_vols]) if has_unc else None
            tot["unc"] = qv(group_vols[0].result, cu["total"]) if cu else None
            if len(group_vols) > 1:
                rows.append(["Total"] + ([""] if with_base else []) + [f"{tot['cut']:,.1f}", f"{tot['fill']:,.1f}",
                                                                       f"{tot['net']:,.1f}"]
                            + ([f"±{tot['unc']:,.1f}" if cu else "—"] if has_unc else [])
                            + [f"{tot[k]:,.1f}" for k in ukeys]
                            + ([f"{mass(tot['t'], mu):,.1f}"] if has_t else [])
                            + [f"{tot['area']:,.1f}" if gal else ""])
            n_num = len(nums)
            fixed = [1.45 * inch] + ([1.35 * inch] if with_base else [])
            num_w = (W - sum(fixed)) / n_num
            return tbl(rows, fixed + [num_w] * n_num, right_from=len(fixed),
                       bold_last=len(group_vols) > 1), tot

        if not multi:
            story.append(Paragraph("Volume summary", h2))
            story.append(summary_table(vols, "Volume")[0])
        else:
            # totals by site, then one table per site
            story.append(Paragraph("Totals by site", h2))
            site_rows = [["Site", "Volumes", f"Cut ({vl})", f"Fill ({vl})", f"Net ({vl})"]
                         + ([f"± 1σ ({vl})"] if has_unc else []) + [f"Net ({u})" for u in ucols]
                         + ([f"Tonnage ({ml})"] if has_t else [])]
            grand = {"cut": 0.0, "fill": 0.0, "net": 0.0, "t": 0.0, **{k: 0.0 for k in ukeys}}
            unc2, unc_ok = 0.0, True  # sites are surveyed separately: their uncertainties add in quadrature
            per_site = []
            for name, _surf, gv in groups:
                t, tot = summary_table(gv, "Volume")
                per_site.append((name, t))
                if tot.get("unc") is None:
                    unc_ok = False
                else:
                    unc2 += tot["unc"] ** 2
                site_rows.append([name or "(unnamed)", f"{len(gv)}", f"{tot['cut']:,.1f}", f"{tot['fill']:,.1f}",
                                  f"{tot['net']:,.1f}"]
                                 + ([f"±{tot['unc']:,.1f}" if tot.get("unc") is not None else "—"] if has_unc else [])
                                 + [f"{tot[k]:,.1f}" for k in ukeys]
                                 + ([f"{mass(tot['t'], mu):,.1f}"] if has_t else []))
                for key in grand:
                    grand[key] += tot[key]
            site_rows.append(["All sites", f"{len(vols)}", f"{grand['cut']:,.1f}", f"{grand['fill']:,.1f}",
                              f"{grand['net']:,.1f}"]
                             + ([f"±{math.sqrt(unc2):,.1f}" if unc_ok else "—"] if has_unc else [])
                             + [f"{grand[k]:,.1f}" for k in ukeys]
                             + ([f"{mass(grand['t'], mu):,.1f}"] if has_t else []))
            n_num = len(site_rows[0]) - 2
            num_w = (W - 1.8 * inch - 0.7 * inch) / n_num
            story.append(tbl(site_rows, [1.8 * inch, 0.7 * inch] + [num_w] * n_num, right_from=1, bold_last=True))
            if common is not None:
                story.append(Paragraph(f"The sites use different native units, so cut, fill and net are given in "
                                       f"{_esc(vl)} throughout.", small))
            for name, t in per_site:
                story.append(CondPageBreak(1.4 * inch))
                story.append(Paragraph(f"Volume summary — {_esc(name or '(unnamed)')}", h2))
                story.append(t)
        story.append(Paragraph("Cut = material above the base surface; fill = space below it; net = cut − fill."
                               + (" ± 1σ = volume uncertainty from the vertical accuracy (see each volume's page); "
                                  "the total's uncertainty adds the shared surface term and combines the base terms."
                                  if has_unc else "")
                               + (f" Tonnage = net volume × bulk density, in {'metric tonnes' if mu == 't' else 'US short tons'}."
                                  if has_t else ""), small))

        for gi, (name, gsurf, gv) in enumerate(groups):
            prog("Drawing overview map" + (f" — {name}" if multi else ""), 0.05 * (gi + 1) / len(groups))
            allb = np.array([v.polygon.bounds for v in gv])
            ob = (allb[:, 0].min(), allb[:, 1].min(), allb[:, 2].max(), allb[:, 3].max())
            om = os.path.join(tmp, f"overview{gi}.png")
            oh = 3.4 if multi else 4.0  # shorter maps so two site overviews fit on a page
            render_map(om, gsurf, gv, ob, units=units or ["yd3"], size=(7.0, oh), contours=_site_contours(gsurf))
            if multi:
                story.append(CondPageBreak(4.5 * inch))
                story.append(Paragraph(f"Overview — {_esc(name or '(unnamed)')}", h2))
                story.append(tbl([list(r) for r in _surface_rows(gsurf)], [1.35 * inch, W - 1.35 * inch], header=False))
                story.append(Spacer(1, 4))
            else:
                story.append(CondPageBreak(3.2 * inch))
                story.append(Paragraph("Overview", h2))
            story.append(Image(om, width=W, height=W * oh / 7.0))
            cinfo = _site_contours(gsurf)
            notes_map = []
            if cinfo is not None and cinfo[0]:
                ie = (meta.contours or {}).get("index_every", 5)
                zu = gv[0].result.units["z"] if gv and gv[0].result is not None else ""
                notes_map.append(f"Contour interval {cinfo[1]:g} {zu}" + (f", index contours every {cinfo[1] * ie:g} {zu}"
                                                                          if ie else "") + ".")
            if getattr(gsurf, "exclusion_geom", None) is not None:
                notes_map.append("Hatched purple areas are excluded (equipment or other objects removed; the ground is "
                                 "interpolated across them).")
            if notes_map:
                story.append(Paragraph(" ".join(notes_map), small))

        # ---------------- one page per volume
        n3d = 0
        if meta.include_volume_pages:
            for i, v in enumerate(vols):
                prog(f"Volume page: {v.name}", 0.1 + 0.8 * i / len(vols))
                r, s = v.result, v.settings
                # this page uses the volume's own (native) unit, plus the chosen units
                pvl, pal = r.units["volume_label"], r.units["area_label"]
                pkeys = [k for k in units if VOLUME_UNITS[k][0] != pvl]
                pcols = [VOLUME_UNITS[k][0] for k in pkeys]
                same_site = [w for w in vols if w.surface is v.surface]
                story.append(PageBreak())
                story.append(Paragraph(_esc(v.name), h1))
                story.append(Paragraph((f"{_esc(v.site)} · " if multi and v.site else "")
                                       + f"{_esc(r.base_label.replace(' (Default)', ''))} base · net "
                                       f"{r.net:,.1f} {pvl}" + "".join(f" · {r.net_conv[k]:,.1f} {VOLUME_UNITS[k][0]}"
                                                                       for k in pkeys), sub))
                mp = os.path.join(tmp, f"vol{i}.png")
                render_map(mp, v.surface, same_site, v.polygon.bounds, focus=v, units=units or ["yd3"],
                           size=(7.0, 3.0), contours=_site_contours(v.surface))
                imgs = [Image(mp, width=W, height=W * 3.0 / 7.0)]
                if meta.include_3d:
                    p3 = os.path.join(tmp, f"vol{i}_3d.png")
                    if render_3d(p3, v.surface, v):
                        imgs.append(Spacer(1, 4))
                        imgs.append(Image(p3, width=W * 0.6, height=W * 0.6 * 950 / 1500))
                        n3d += 1
                story.append(KeepTogether(imgs))
                res = [["Result", f"{pvl}"] + pcols]
                res.append(["Cut (above base)", f"{r.cut:,.2f}"] + [f"{r.cut_conv[k]:,.2f}" for k in pkeys])
                res.append(["Fill (below base)", f"{r.fill:,.2f}"] + [f"{r.fill_conv[k]:,.2f}" for k in pkeys])
                res.append(["Net (cut − fill)", f"{r.net:,.2f}"] + [f"{r.net_conv[k]:,.2f}" for k in pkeys])
                un = r.uncertainty
                if un and r.net:
                    res.append(["Uncertainty ±1σ / ±95%", f"±{un['total']:,.1f} / ±{un['total_95']:,.1f}"]
                               + [f"±{un['total'] * r.net_conv[k] / r.net:,.1f} / "
                                  f"±{un['total_95'] * r.net_conv[k] / r.net:,.1f}" for k in pkeys])
                cw = (W - 1.6 * inch) / (len(res[0]) - 1)
                story.append(Spacer(1, 6))
                story.append(tbl(res, [1.6 * inch] + [cw] * (len(res[0]) - 1), right_from=1))
                bs = r.base_stats
                if r.base_method == "custom":
                    base_lvl = f"{r.base_surface.constant:,.3f} {r.units['z']}"
                else:
                    where = ("of the surface model under the polygon" if r.base_method == "surface_model" else
                             "at the perimeter")
                    base_lvl = (f"{bs['perimeter_z_min']:,.2f} / {bs['perimeter_z_mean']:,.2f} / "
                                f"{bs['perimeter_z_max']:,.2f} {r.units['z']} (min / mean / max {where})")
                det = [("2D area", f"{r.polygon_area:,.1f} {pal}"),
                       ("Base surface", r.base_label.replace(" (Default)", "")
                        + (" from a densified perimeter" if s.perimeter_sampling == "densified" else
                           " from the perimeter vertices")),
                       ("Base elevation", base_lvl),
                       ("Perimeter fit", f"terrain − base along the perimeter: mean {r.perimeter_misfit_mean:+.3f}, "
                                         f"RMSE {r.perimeter_misfit_rmse:.3f} {r.units['z']}"),
                       ("Sensitivity", f"{r.volume_per_unit_base_shift:,.0f} {pvl} per 1 {r.units['z']} of base "
                                       f"elevation error")]
                if "plane_rmse" in bs:
                    det.append(("Fitted plane", f"RMSE {bs['plane_rmse']:.3f} {r.units['z']}, slope "
                                                f"{bs['plane_slope_pct']:.1f}%"))
                if un:
                    det.append(("Uncertainty", f"±{un['total']:,.1f} {pvl} (1σ)"
                                + (f", ±{un['pct']:.1f}% of the net volume" if un["pct"] is not None else "")
                                + f"; σz = {un['sigma_z']:.3f} {r.units['z']} ({un['source']}). Surface term σz × area "
                                f"±{un['surface']:,.1f} (conservative: the whole surface off by σz); base-fit term "
                                f"±{un['base']:,.1f} (perimeter fit RMSE × area); combined in quadrature."))
                if r.tonnage is not None:
                    det.append(("Tonnage", f"{mass(r.tonnage, mu):,.1f} {ml}"
                                + (f" ± {mass(un['tonnage'], mu):,.1f} (1σ)" if un and un.get("tonnage") else "")
                                + f" — net volume × {r.density:g} t/m³ bulk density"
                                + (f" ({_esc(r.material)})" if r.material else "")))
                if getattr(r, "method", "grid") == "tin" and r.tin:
                    g = r.grid_check or {}
                    gd = (f"; the grid ({r.cell_size:g} {r.units['xy']} cells) gives {g['net']:,.1f} {r.units['volume_label']}"
                          f" ({100 * (r.net - g['net']) / abs(g['net']):+.1f}% from the TIN)" if g.get("net") else "")
                    det.append(("Method", f"TIN of {r.tin['points_used']:,} points (mean spacing "
                                f"{r.tin['spacing']:.2g} {r.units['xy']}"
                                + (", an even sample" if r.tin.get("thinned") else "")
                                + "), clipped to the outline" + gd))
                else:
                    det.append(("Method", f"Grid: {r.cell_size:g} {r.units['xy']} cells, {r.cells:,} cells"
                                + (f", {r.void_pct:.1f}% of the area interpolated" if r.void_area > 0 else "")))
                if getattr(r, "excluded_area", 0) > 0:
                    det.append(("Excluded areas", f"{r.excluded_area:,.1f} {pal} "
                                f"({100 * r.excluded_area / r.polygon_area:.1f}% of the area; equipment or other "
                                "objects removed and the ground interpolated across them; hatched purple on the map)"))
                if multi:
                    det.insert(0, ("Site", f"{v.site} — {os.path.basename(v.surface.source) or 'surface'}"))
                for wmsg in r.warnings:
                    det.append(("Note", wmsg))
                story.append(Spacer(1, 6))
                story.append(tbl([list(x) for x in det], [1.35 * inch, W - 1.35 * inch], header=False))

    # ---------------- cross-sections
    sections = [x for x in (sections or []) if x.get("sections") and x.get("surface") is not None] \
        if meta.include_sections else []
    for si, xs in enumerate(sections):
        from .sections import cut_fill_area, plot_profile, profile

        site_vols = [v for v in vols if v.surface is xs["surface"]]
        story.append(PageBreak())
        story.append(Paragraph("Cross-sections" + (f" — {_esc(xs['site'])}" if multi and xs.get("site") else ""),
                               h2))
        secs = xs["sections"]
        allxy = np.vstack([sec.xy for sec in secs] + [np.asarray(v.polygon.bounds).reshape(2, 2) for v in site_vols])
        ob = (allxy[:, 0].min(), allxy[:, 1].min(), allxy[:, 0].max(), allxy[:, 1].max())
        om = os.path.join(tmp, f"sections{si}.png")
        prog("Drawing cross-sections", 0.9)
        render_map(om, xs["surface"], site_vols, ob, units=units or ["yd3"], size=(7.0, 3.3),
                   contours=_site_contours(xs["surface"]), sections=secs)
        story.append(Image(om, width=W, height=W * 3.3 / 7.0))
        story.append(Paragraph("Section lines on the surface. Each profile below shows the surface (solid) and the "
                               "base surface of every volume it crosses (dashed), cut shaded red and fill green, "
                               "vertically exaggerated to fit.", small))
        for k, sec in enumerate(secs):
            try:
                pr = profile(xs["surface"], sec, [(v.name, v.polygon, v.result) for v in site_vols])
            except ValueError:
                continue
            fig = Figure(figsize=(7.0, 2.45), dpi=200, facecolor="white")
            FigureCanvasAgg(fig)
            ax = fig.add_subplot(111)
            plot_profile(ax, pr, sec.name)
            fig.tight_layout(pad=0.4)
            fp = os.path.join(tmp, f"section{si}_{k}.png")
            fig.savefig(fp, dpi=200, facecolor="white")
            xyu, zu = pr.units.get("xy", ""), pr.units.get("z", "")
            au = f"{xyu}²" if xyu == zu else f"{xyu}·{zu}"
            areas = cut_fill_area(pr)
            cap = f"<b>{_esc(sec.name)}</b> — {pr.length:,.1f} {xyu} long" + (
                "; cross-sectional area: " + "; ".join(f"{_esc(n)} cut {c:,.1f}, fill {f:,.1f} {au}"
                                                       for n, c, f in areas) if areas else "")
            story.append(KeepTogether([Spacer(1, 6), Paragraph(cap, small),
                                       Image(fp, width=W, height=W * 2.45 / 7.0)]))

    # ---------------- accuracy assessment
    def fmt(v, to_cm, unit, signed=True):
        if v is None:
            return "—"
        sgn = "+" if signed else ""
        return (f"{v * to_cm:{sgn}.1f} cm" if to_cm else f"{v:{sgn}.3f} {unit}")

    def accuracy_section(a):
        from .accuracy import ROLE_CONTROL, AccuracySettings, residuals, statement, statistics
        from .units import units_from_crs

        surf, pts = a["surface"], a["points"]
        st = a.get("settings") or AccuracySettings()
        res = residuals(surf, pts)
        u = units_from_crs(surf.crs)
        h_cm = u.xy_to_m * 100 if u.xy_to_m and np.isfinite(u.xy_to_m) else None
        z_cm = u.z_to_m * 100 if u.z_to_m and np.isfinite(u.z_to_m) else None
        stats = statistics(pts, res, st, fmt=lambda x: fmt(x, h_cm, u.xy_name, False))
        first = not vols and a is accuracy[0]  # an accuracy-only report starts on page 1
        out = [] if first else [PageBreak()]
        out += [Paragraph("Accuracy assessment" + (f" — {_esc(a.get('site'))}" if len(accuracy) > 1
                                                                  and a.get("site") else ""), h2 if first else h1)]
        n_ctrl = stats["n_control"]
        out.append(Paragraph(
            f"{len(pts)} surveyed points: {len(pts) - n_ctrl} checkpoints"
            + (f" ({stats['n_excluded']} excluded)" if stats["n_excluded"] else "")
            + (f" and {n_ctrl} control point{'s' if n_ctrl != 1 else ''} used in processing (listed, not counted)"
               if n_ctrl else "")
            + ". Residuals are data minus survey: vertical from the surface elevation at each point, horizontal "
              "from the target's position in the data.", body))
        rows = [["Component", "Points", "RMSE", "Mean", "Std. dev.", "Min / max"]]
        h = stats.get("horizontal")
        if h:
            rows.append(["Δx (east) — RMSEx", str(h["n"]), fmt(h["rmse_x"], h_cm, u.xy_name, False),
                         fmt(h["mean_dx"], h_cm, u.xy_name), fmt(h["std_dx"], h_cm, u.xy_name, False), ""])
            rows.append(["Δy (north) — RMSEy", str(h["n"]), fmt(h["rmse_y"], h_cm, u.xy_name, False),
                         fmt(h["mean_dy"], h_cm, u.xy_name), fmt(h["std_dy"], h_cm, u.xy_name, False), ""])
            survey_h = abs(h["rmse_h"] - h["rmse_h1"]) > 1e-12
            rows.append(["Horizontal — RMSEH" + (" (data)" if survey_h else ""), str(h["n"]),
                         fmt(h["rmse_h1"], h_cm, u.xy_name, False), "", "",
                         f"max {fmt(h['max_dh'], h_cm, u.xy_name, False)}"])
            if survey_h:
                rows.append(["Horizontal — RMSEH incl. survey", str(h["n"]),
                             fmt(h["rmse_h"], h_cm, u.xy_name, False), "", "", ""])
        for key, tag in (("nva", "NVA (open)"), ("vva", "VVA (vegetated)")):
            v = (stats.get("vertical") or {}).get(key)
            if v:
                rows.append([f"{tag} — RMSEz", str(v["n"]), fmt(v["rmse"], z_cm, u.z_name, False),
                             fmt(v["mean"], z_cm, u.z_name), fmt(v["std"], z_cm, u.z_name, False),
                             f"{fmt(v['min'], z_cm, u.z_name)} / {fmt(v['max'], z_cm, u.z_name)}"])
                if abs(v["rmse_v"] - v["rmse"]) > 1e-12:
                    rows.append([f"{tag} — RMSEV incl. survey", str(v["n"]),
                                 fmt(v["rmse_v"], z_cm, u.z_name, False), "", "", ""])
        t3 = stats.get("three_d")
        if t3:
            rows.append(["3D — RMSE3D" + (" incl. survey" if abs(t3["rmse_3d"] - t3["rmse_3d1"]) > 1e-12
                                          else ""), str(t3["n"]), fmt(t3["rmse_3d"], h_cm, u.xy_name, False),
                         "", "", ""])
        out.append(tbl(rows, [2.05 * inch, 0.5 * inch] + [(W - 3.85 * inch) / 3] * 3 + [1.3 * inch], right_from=1))
        notes = []
        if getattr(st, "datum_note", ""):
            notes.append(st.datum_note + ".")
        if st.survey_rmse_h or st.survey_rmse_v:
            notes.append("RMSEH and RMSEV include the checkpoint survey accuracy (horizontal "
                         f"{fmt(st.survey_rmse_h, h_cm, u.xy_name, False)}, vertical "
                         f"{fmt(st.survey_rmse_v, z_cm, u.z_name, False)} RMSE), added in quadrature.")
        if h and "nssda_95" in h:
            notes.append(f"Legacy NSSDA horizontal accuracy at 95% confidence: {fmt(h['nssda_95'], h_cm, u.xy_name, False)}.")
        nva = (stats.get("vertical") or {}).get("nva")
        if nva and "nssda_95" in nva:
            notes.append(f"Legacy NSSDA vertical accuracy at 95% confidence (NVA): "
                         f"{fmt(nva['nssda_95'], z_cm, u.z_name, False)}.")
        vva = (stats.get("vertical") or {}).get("vva")
        if vva and "p95_abs" in vva:
            notes.append(f"VVA 95th percentile |Δz|: {fmt(vva['p95_abs'], z_cm, u.z_name, False)}.")
        for text, ok in stats.get("checks", []):
            notes.append(("✓ " if ok else "Note: ") + text)
        for b_ in stats.get("blunders", []):
            notes.append("Possible blunder — " + b_)
        for n_ in notes:
            out.append(Paragraph(_esc(n_), small))
        stmt = statement(stats, h_cm or 100.0, st)
        if stmt and (h_cm or z_cm):
            box = Table([[Paragraph(_esc(stmt), body)]], colWidths=[W])
            box.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#eef3f9")),
                                     ("BOX", (0, 0), (-1, -1), 0.6, GRID), ("LEFTPADDING", (0, 0), (-1, -1), 6),
                                     ("RIGHTPADDING", (0, 0), (-1, -1), 6), ("TOPPADDING", (0, 0), (-1, -1), 5),
                                     ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
            out += [Spacer(1, 6), box]
        mp = os.path.join(tmp, f"acc_{len(os.listdir(tmp))}.png")
        render_accuracy_map(mp, surf, pts, res, size=(7.0, 3.6))
        out += [Spacer(1, 6), Image(mp, width=W, height=W * 3.6 / 7.0)]
        rows = [["Point", "Role", "Cover", "Δx", "Δy", "ΔH", "Δz", "Notes"]]
        for p_, r_ in zip(pts, res):
            role = "control" if p_.role == ROLE_CONTROL else ("excluded" if not p_.use else "check")
            rows.append([p_.name, role, "veg." if p_.cover == "vegetated" else "open",
                         fmt(r_.dx, h_cm, u.xy_name), fmt(r_.dy, h_cm, u.xy_name),
                         fmt(r_.dh, h_cm, u.xy_name, False), fmt(r_.dz, z_cm, u.z_name),
                         "; ".join(r_.flags + ([p_.note] if p_.note else []))])
        out += [CondPageBreak(1.5 * inch), Paragraph("Checkpoint residuals", h2),
                tbl(rows, [0.85 * inch, 0.62 * inch, 0.52 * inch] + [0.66 * inch] * 4 + [W - 4.63 * inch],
                    right_from=3)]
        return out

    for a in accuracy:
        prog(f"Accuracy assessment {a.get('site') or ''}", 0.9)
        story += accuracy_section(a)

    # ---------------- method & notes
    prog("Writing method and notes", 0.93)
    story.append(CondPageBreak(3.5 * inch))
    story.append(Paragraph("Method", h2))
    used = sorted({v.result.base_label.replace(" (Default)", "") for v in vols})
    kinds = {g[1].kind for g in groups}
    if len(groups) == 1:
        src = "a LiDAR point cloud" if "pointcloud" in kinds else "a digital elevation model (DEM)"
    elif kinds == {"pointcloud"}:
        src = f"LiDAR point clouds ({len(groups)} sites)"
    elif "pointcloud" in kinds:
        src = f"LiDAR point clouds and digital elevation models ({len(groups)} sites)"
    else:
        src = f"digital elevation models ({len(groups)} sites)"
    method = [
        f"Volumes were computed with VolCalc {__version__} from {src}. "
        + ("Points were filtered by classification and gridded to a regular elevation grid; empty cells enclosed "
           "by data were filled by linear interpolation. " if "pointcloud" in kinds else "")
        + "Each volume is the integral of the difference between the measured terrain and a base surface inside "
          "the perimeter. Grid cells crossed by the perimeter are weighted by the exact fraction of the cell inside "
          "it.",
        f"Base surface{'s' if len(used) > 1 else ''} used: {', '.join(used)}. A triangulated base follows the ground "
        "along the perimeter; a fitted plane is a best-fit plane through the perimeter elevations; level bases are "
        "horizontal planes at the stated elevation.",
        "Cut is the material above the base surface and fill the space below it; the net volume is cut minus "
        "fill. The base surface is normally the largest source of uncertainty: the sensitivity figure on each "
        "page gives the change in volume for each unit of systematic error in the base elevation. Perimeter fit "
        "values close to zero indicate that the base meets the ground at the edge of the pile.",
    ]
    if not vols:
        method = []
    if accuracy:
        method.append(
            "Accuracy was assessed against independently surveyed checkpoints following the ASPRS Positional "
            "Accuracy Standards for Digital Geospatial Data, Edition 2, Version 2 (2024). Vertical residuals are the "
            "surface elevation interpolated at each checkpoint minus its surveyed elevation; horizontal residuals "
            "are the position of each target as found in the data (LiDAR intensity, orthophoto or hillshade) minus "
            "its surveyed position. RMSEH = √(RMSEx² + RMSEy²). Points used as control in processing are listed "
            "but not counted.")
    for t in method:
        story.append(Paragraph(_esc(t), body))
    if meta.notes.strip():
        story.append(Paragraph("Notes", h2))
        for para in meta.notes.strip().split("\n\n"):
            story.append(Paragraph(_esc(para).replace("\n", "<br/>"), body))

    footer_left = " · ".join(x for x in (meta.title, meta.site) if x)
    footer_right = " · ".join(x for x in (meta.organization or meta.prepared_by, today) if x)

    page_count = [0]

    class NumberedCanvas(rl_canvas.Canvas):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self._pages = []

        def showPage(self):  # noqa: N802 - reportlab API
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            n = len(self._pages)
            page_count[0] = n
            for st in self._pages:
                self.__dict__.update(st)
                self.setFont("VC", 7.5)
                self.setFillColor(colors.HexColor("#666666"))
                self.setStrokeColor(GRID)
                self.line(0.75 * inch, 0.62 * inch, letter[0] - 0.75 * inch, 0.62 * inch)
                self.drawString(0.75 * inch, 0.45 * inch, footer_left[:95])
                self.drawRightString(letter[0] - 0.75 * inch, 0.45 * inch,
                                     f"{footer_right} · page {self._pageNumber} of {n}")
                super().showPage()
            super().save()

    prog("Writing PDF", 0.96)
    doc = SimpleDocTemplate(path, pagesize=letter, leftMargin=0.75 * inch, rightMargin=0.75 * inch,
                            topMargin=0.65 * inch, bottomMargin=0.85 * inch, title=meta.title,
                            author=meta.prepared_by or meta.organization or "VolCalc",
                            subject=meta.site or "Volume report", creator=f"VolCalc {__version__}")
    doc.build(story, canvasmaker=NumberedCanvas)
    for f in os.listdir(tmp):
        try:
            os.remove(os.path.join(tmp, f))
        except OSError:
            pass
    try:
        os.rmdir(tmp)
    except OSError:
        pass
    prog("Report written", 1.0)
    return {"pages": page_count[0], "volumes": len(vols), "views_3d": n3d, "sites": len(groups)}
