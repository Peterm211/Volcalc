"""Colouring of the gridded surface for display: hillshade, elevation, LiDAR intensity or true colour (RGB).

Used by the 2D map; the palettes are shared with the 3D view.
"""
from __future__ import annotations

import numpy as np

PALETTES = [("viridis", "Viridis"), ("turbo", "Turbo (rainbow)"), ("gist_earth", "Terrain"), ("plasma", "Plasma"),
            ("inferno", "Inferno"), ("cividis", "Cividis (colour-blind safe)"), ("Spectral_r", "Spectral"),
            ("RdYlBu_r", "Blue–red"), ("Greys_r", "Greyscale")]

MAP_MODES = [("hillshade", "Hillshade"), ("hillshade_colour", "Hillshade (colour)"), ("elevation", "Elevation"),
             ("intensity", "Intensity"), ("rgb", "RGB (true colour)"), ("ortho", "Orthophoto")]
DEFAULT_MAP_STYLE = {"mode": "hillshade",
                     "palettes": {"elevation": "gist_earth", "intensity": "Greys_r"},
                     "shade": {"elevation": True, "intensity": False, "rgb": False}}
USES_PALETTE = ("elevation", "intensity")
USES_SHADE = ("elevation", "intensity", "rgb")


def map_style_with_defaults(style) -> dict:
    st = {"mode": DEFAULT_MAP_STYLE["mode"], "palettes": dict(DEFAULT_MAP_STYLE["palettes"]),
          "shade": dict(DEFAULT_MAP_STYLE["shade"])}
    style = style or {}
    if style.get("mode") in dict(MAP_MODES):
        st["mode"] = style["mode"]
    known = dict(PALETTES)
    for k, v in (style.get("palettes") or {}).items():
        if k in USES_PALETTE and v in known:
            st["palettes"][k] = v
    for k, v in (style.get("shade") or {}).items():
        if k in USES_SHADE:
            st["shade"][k] = bool(v)
    return st


def available_map_modes(surface) -> set:
    out = {"hillshade", "hillshade_colour", "elevation"}
    if surface is None:
        return set()
    if surface.intensity is not None:
        out.add("intensity")
    if getattr(surface, "rgb", None) is not None:
        out.add("rgb")
    if getattr(surface, "ortho", None) is not None:
        out.add("ortho")
    return out


def stretch(v, lo_pct=2, hi_pct=98):
    v = np.asarray(v, float)
    fin = v[np.isfinite(v)]
    if not fin.size:
        return 0.0, 1.0
    lo, hi = np.percentile(fin, [lo_pct, hi_pct])
    return float(lo), float(hi if hi > lo else lo + 1e-6)


def _hillshade(z, tr):
    from matplotlib.colors import LightSource

    valid = np.isfinite(z)
    zf = np.where(valid, z, np.nanmin(z) if valid.any() else 0)
    return LightSource(azdeg=315, altdeg=45).hillshade(zf, vert_exag=1.0, dx=abs(tr.a), dy=abs(tr.e))


def fill_from_nearest(values, have, where, max_dist: float = 3.0):
    """Copy values into the cells of `where` that lack them (have False) from the nearest cell that has one, up to
    max_dist cells away: empty cells between LiDAR points would otherwise speckle intensity and colour images.
    Returns (values, have) updated."""
    from scipy import ndimage

    need = where & ~have
    if not need.any() or not have.any():
        return values, have
    dist, (ri, ci) = ndimage.distance_transform_edt(~have, return_indices=True)
    ok = need & (dist <= max_dist)
    values = values.copy()
    values[ok] = values[ri[ok], ci[ok]]
    return values, have | ok


def _ramp(cmap, t):
    """Palette colours (float32 0-1) of values already scaled to 0-1, via uint8 lookup to save memory."""
    return cmap(np.clip(np.asarray(t, np.float32), 0, 1), bytes=True)[..., :3].astype(np.float32) / 255.0


def map_rgb(surface, style=None, max_cells: int = 1_000_000):
    """(rgb float32 (rows, cols, 3) in 0-1, valid mask, transform, legend) for the 2D map.

    legend is None, or {"label", "vmin", "vmax", "palette"} for a colour ramp. Cells the chosen layer has no
    value for (gap-filled cells have no intensity or colour) show the grey hillshade instead.
    """
    import matplotlib

    from .surface import hillshade_rgb

    st = map_style_with_defaults(style)
    mode = st["mode"]
    if mode not in available_map_modes(surface):
        mode = "hillshade"
    z, tr = surface.display_grid(max_cells)
    step = max(1, int(round(abs(tr.a) / abs(surface.transform.a))))
    valid = np.isfinite(z)
    if mode in ("hillshade", "hillshade_colour"):
        return hillshade_rgb(z, tr, mode == "hillshade_colour").astype(np.float32), valid, tr, None

    hs = _hillshade(z, tr).astype(np.float32)
    grey = (0.15 + 0.75 * hs)[..., None]
    legend = None
    if mode == "elevation":
        lo, hi = stretch(z, 1, 99)
        cmap = matplotlib.colormaps[st["palettes"]["elevation"]]
        rgb = _ramp(cmap, (np.where(valid, z, lo) - lo) / (hi - lo))
        have = valid
        legend = {"label": "Elevation", "vmin": lo, "vmax": hi, "palette": st["palettes"]["elevation"]}
    elif mode == "intensity":
        it = surface.intensity[::step, ::step][: z.shape[0], : z.shape[1]]
        have = np.isfinite(it) & valid
        it, have = fill_from_nearest(it, have, valid)
        lo, hi = stretch(it[have] if have.any() else it)
        cmap = matplotlib.colormaps[st["palettes"]["intensity"]]
        rgb = _ramp(cmap, (np.where(have, it, lo) - lo) / (hi - lo))
        legend = {"label": "Intensity", "vmin": lo, "vmax": hi, "palette": st["palettes"]["intensity"]}
    elif mode == "ortho":  # on the display grid (the map shows the image itself, see ortho_map_image)
        from .ortho import on_grid

        c = on_grid(surface, tr, z.shape)
        have = c[..., 3] > 0
        rgb = c[..., :3].astype(np.float32) / 255.0
        valid = valid | have
    else:  # rgb
        c = surface.rgb[::step, ::step][: z.shape[0], : z.shape[1]]
        have = (c[..., 3] > 0) & valid
        c, have = fill_from_nearest(c, have, valid)
        rgb = c[..., :3].astype(np.float32) / 255.0
    if st["shade"].get(mode):
        # multiply in the relief, keeping colours recognisable (flat ground is left at ~full brightness)
        rgb = rgb * (0.35 + 0.65 * hs / max(float(np.nanpercentile(hs[valid], 90)) if valid.any() else 1.0, 1e-6)
                     ).clip(0, 1.15)[..., None]
    out = np.where(have[..., None], np.clip(rgb, 0, 1), grey)  # grey broadcasts over the 3 channels
    return out.astype(np.float32), valid, tr, legend


def palette_strip(palette: str, width: int = 120, height: int = 12) -> np.ndarray:
    """uint8 RGB image of a palette ramp (left = low)."""
    import matplotlib

    row = (matplotlib.colormaps[palette](np.linspace(0, 1, width))[:, :3] * 255).astype(np.uint8)
    return np.ascontiguousarray(np.repeat(row[None], height, axis=0))


def ortho_map_image(surface, max_pixels: int):
    """The orthophoto for the 2D map, at most max_pixels: (rgba uint8, transform), or None."""
    from .ortho import limited

    if getattr(surface, "ortho", None) is None:
        return None
    return limited(surface.ortho, surface.ortho_transform, max_pixels)
