"""3D scene building (pyvista, no Qt): terrain and base surfaces of each volume over the point
cloud or DEM. Used by the interactive 3D view and by off-screen renders for PDF reports.

Terrain inside the perimeter is drawn in the terrain colour and the base surface in the base colour;
the depth buffer then shows the terrain colour where material sits above the base (cut) and the base
colour where the terrain dips below it (fill).
"""
from __future__ import annotations

from contextlib import contextmanager

import numpy as np

IMPORT_ERROR = ""
try:
    import pyvista as pv
except Exception as _e:  # noqa: BLE001
    pv = None
    IMPORT_ERROR = f"import pyvista failed: {_e!r}"


VOLUME_MESH_CELLS = 2_000_000  # a volume's cut / fill terrain drawn with at most this many cells (a 0.1 m grid:
# 2 ha inside the outline); a bigger one is drawn from every 2nd (3rd…) cell, which the screen can't tell apart


def _grid_mesh(z: np.ndarray, transform, origin, step: int = 1, max_cells: int = None):
    """Surface mesh of a (possibly NaN-holed) grid at cell centres; None if empty. max_cells: take every
    step-th cell so the mesh has about that many at most (display only)."""
    if max_cells:
        step = max(step, int(np.ceil(np.sqrt(np.isfinite(z).sum() / max_cells))))
    z = z[::step, ::step]
    dx, dy = abs(transform.a) * step, abs(transform.e) * step
    rows, cols = z.shape
    if rows < 2 or cols < 2:
        return None
    xs = transform.c + (np.arange(cols) + 0.5) * dx - origin[0]
    ys = transform.f - (np.arange(rows) + 0.5) * dy - origin[1]
    X, Y = np.meshgrid(xs, ys)
    valid = np.isfinite(z)
    if valid.sum() < 4:
        return None
    Z = np.where(valid, z, np.nanmin(z)) - origin[2]
    g = pv.StructuredGrid(X, Y, Z)
    g.point_data["valid"] = valid.ravel(order="F").astype(np.uint8)
    ids = np.flatnonzero(g.point_data["valid"])
    sub = g.extract_points(ids, adjacent_cells=False)
    if sub.n_cells == 0:
        return None
    return _with_normals(sub.extract_surface(algorithm=None))


def _with_normals(mesh):
    """Upward point normals so the surface is lit (otherwise it renders flat with no relief)."""
    mesh = mesh.compute_normals(cell_normals=False, point_normals=True, split_vertices=False,
                                consistent_normals=True, auto_orient_normals=False)
    n = mesh.point_data["Normals"]
    if len(n) and n[:, 2].mean() < 0:
        mesh.point_data["Normals"] = -n
    return mesh


def _pull_forward(actor, units: float = -3.0):
    """Draw this surface in front of coincident geometry (no z-fighting with the context surface)."""
    try:
        m = actor.mapper
        m.SetResolveCoincidentTopologyToPolygonOffset()
        m.SetRelativeCoincidentTopologyPolygonOffsetParameters(units, units)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- display style
from .symbology import PALETTES  # noqa: E402  (shared with the 2D map)

POINT_COLOURS = [("auto", "Automatic"), ("rgb", "RGB (true colour)"), ("intensity", "Intensity"),
                 ("height", "Elevation"), ("class", "Classification"), ("single", "Single colour")]
SURFACE_LAYERS = [("none", "None"), ("hillshade", "Hillshade (as 2D map)"), ("height", "DEM, coloured by elevation"),
                  ("intensity", "DEM, draped with intensity"), ("rgb", "DEM, draped with RGB (true colour)"),
                  ("ortho", "DEM, draped with the orthophoto")]
ORTHO_TEXTURE_PX = 8192  # longest side of the orthophoto texture (graphics cards take up to 16384)
# ASPRS standard classes (LAS 1.4)
CLASS_COLOURS = {0: "#bdbdbd", 1: "#9e9e9e", 2: "#a0522d", 3: "#b5e3a1", 4: "#5cb85c", 5: "#1e7b1e", 6: "#e05a47",
                 7: "#ff00ff", 8: "#ffd400", 9: "#3c8dde", 10: "#8b6914", 11: "#5d5d5d", 12: "#ffa500",
                 13: "#e0e000", 14: "#f0f000", 15: "#ff8c00", 16: "#ffb347", 17: "#7f7fff", 18: "#ff1493"}
DEFAULT_STYLE = {"points": True, "point_size": 2.0, "round_points": False, "point_colour": "auto",
                 "palette": "viridis", "single_colour": "#d0d0d0", "surface": "auto", "hillshade_colour": False,
                 "checkpoints": True, "checkpoint_labels": True}


def style_with_defaults(style) -> dict:
    out = dict(DEFAULT_STYLE)
    out.update({k: v for k, v in (style or {}).items() if k in DEFAULT_STYLE})
    return out


def available_point_colours(surface) -> set:
    """Point colour modes this surface supports."""
    out = {"auto", "height", "single"}
    if surface is None or surface.display_xyz is None:
        return set()
    if surface.info.get("display_rgb_source") == "rgb" or (surface.info.get("display_rgb_source") is None
                                                           and surface.display_rgb is not None):
        out.add("rgb")  # caches from before 0.6 don't say; their colours may be RGB or grey intensity
    if surface.display_intensity is not None:
        out.add("intensity")
    if surface.display_class is not None:
        out.add("class")
    return out


def resolve_point_colour(surface, mode: str) -> str:
    if mode != "auto":
        return mode
    src = surface.info.get("display_rgb_source")
    if src == "rgb" or src is None:
        return "rgb"  # stored colours: true RGB, or (older caches) intensity grey
    if surface.display_intensity is not None:
        return "intensity"
    return "height"


def resolve_surface_layer(surface, mode: str) -> str:
    if mode != "auto":
        return mode
    return "none" if (surface.display_xyz is not None and len(surface.display_xyz)) else "hillshade"


def _stretch(v, lo_pct=2, hi_pct=98):
    v = np.asarray(v, float)
    fin = v[np.isfinite(v)]
    if not fin.size:
        return 0.0, 1.0
    lo, hi = np.percentile(fin, [lo_pct, hi_pct])
    return float(lo), float(hi if hi > lo else lo + 1e-6)


def scene_origin(surface):
    b = surface.bounds
    z = surface.z
    zmin = float(np.nanmin(z)) if np.isfinite(z).any() else 0.0
    return np.array([(b[0] + b[2]) / 2, (b[1] + b[3]) / 2, zmin])


@contextmanager
def no_render(plotter):
    """Add or remove actors without drawing the scene each time (pyvista's add_mesh renders by default); the
    caller renders once afterwards."""
    had = "render" in vars(plotter)
    own = vars(plotter).get("render")
    plotter.render = lambda *a, **k: None
    try:
        yield plotter
    finally:
        if had:
            plotter.render = own
        else:
            del plotter.render


def update_volume(plotter, surface, it, i: int, origin):
    """Redraw volume i alone (after its outline or settings changed): the rest of the scene is kept."""
    with no_render(plotter):
        remove_volume(plotter, i)
        add_volume(plotter, surface, it, i, origin)


def build_scene(plotter, surface, items, origin=None, max_points: int = 1_500_000, show_context: bool = True,
                style: dict = None, z_label: str = "", render: bool = True):
    """Populate a pyvista plotter. Returns the origin used (subtracted from coordinates).
    style: point display (size, colour mode, palette) and surface layer; see DEFAULT_STYLE.
    The plotter isn't rendered while the scene is built (each add_mesh would otherwise draw the whole
    scene again: about four renders per volume); it is rendered once at the end."""
    with no_render(plotter):
        origin = _build_scene(plotter, surface, items, origin, max_points, show_context, style, z_label)
    if render:
        plotter.render()
    return origin


def _build_scene(plotter, surface, items, origin, max_points, show_context, style, z_label):
    st = style_with_defaults(style)
    if pv is None:
        raise RuntimeError("pyvista is not installed")
    origin = scene_origin(surface) if origin is None else origin
    # clear_actors() keeps the scene lights; plotter.clear() also removes them,
    # which leaves everything flat-lit (no visible relief)
    plotter.clear_actors()
    try:
        if not plotter.renderer.lights:
            plotter.enable_lightkit()
    except Exception:  # noqa: BLE001
        pass
    plotter.set_background("#1d2026", top="#3a4250")
    if show_context:
        _add_surface_layer(plotter, surface, origin, st, z_label)
        if st["points"] and surface.display_xyz is not None and len(surface.display_xyz):
            _add_points(plotter, surface, items, origin, st, max_points, z_label,
                        ortho=surface if (style or {}).get("ortho_points") else None)
        elif surface.display_xyz is None and resolve_surface_layer(surface, st["surface"]) == "none":
            z, tr = surface.display_grid(1_500_000)  # a DEM with no layer chosen: plain grey relief
            mesh = _grid_mesh(z, tr, origin)
            if mesh is not None:
                plotter.add_mesh(mesh, color="#9a9a9a", smooth_shading=True, name="context")

    for i, it in enumerate(items):
        add_volume(plotter, surface, it, i, origin)
    return origin


VOLUME_ACTORS = ("terrain{}", "base{}", "line{}", "verts{}")


def add_volume(plotter, surface, it, i: int, origin):
    """The actors of volume i (cut / fill terrain, base, outline, vertices). Called by build_scene, and on its
    own to redraw one volume after it changed (remove_volume first) without rebuilding the scene."""
    if not it.visible:
        return
    d = it.display
    ring = np.asarray(it.polygon.exterior.coords)[:, :2]
    r = it.result
    if r is not None:
        ring_z = None
        if r.base_surface is not None:
            ring_z = r.base_surface.evaluate(ring[:, 0], ring[:, 1])
        if d.show_terrain:
            mesh = _grid_mesh(r.terrain, r.transform, origin, max_cells=VOLUME_MESH_CELLS)
            if mesh is not None:
                if d.terrain_shader == "Monochrome":
                    act = plotter.add_mesh(mesh, color=d.terrain_color, smooth_shading=True, name=f"terrain{i}")
                elif d.terrain_shader == "Height":
                    act = plotter.add_mesh(mesh, scalars=mesh.points[:, 2] + origin[2], cmap="turbo",
                                           smooth_shading=True, show_scalar_bar=False, name=f"terrain{i}")
                else:
                    dz = _sample_grid(r.dz, r.transform, mesh.points + origin)
                    lim = float(np.nanpercentile(np.abs(dz), 98)) or 1.0
                    act = plotter.add_mesh(mesh, scalars=dz, cmap="RdYlGn_r", clim=(-lim, lim),
                                           smooth_shading=True, show_scalar_bar=True,
                                           scalar_bar_args={"title": "cut / fill"}, name=f"terrain{i}")
                _pull_forward(act, -3.0)
        if d.show_base:
            bmesh = _base_mesh(r, origin)
            if bmesh is not None:
                kw = dict(color=d.base_color) if d.base_shader == "Monochrome" else dict(
                    scalars=bmesh.points[:, 2] + origin[2], cmap="viridis", show_scalar_bar=False)
                _pull_forward(plotter.add_mesh(bmesh, name=f"base{i}", smooth_shading=True, **kw), -2.0)
    else:
        ring_z = surface.sample(ring[:, 0], ring[:, 1])
    if ring_z is None:
        ring_z = surface.sample(ring[:, 0], ring[:, 1])
    pts = np.column_stack([ring, ring_z]) - origin
    line = pv.lines_from_points(pts)
    plotter.add_mesh(line, color=d.line_color, line_width=1 + d.line_width / 100 * 7, name=f"line{i}")
    span = max(it.polygon.bounds[2] - it.polygon.bounds[0], it.polygon.bounds[3] - it.polygon.bounds[1])
    rad = span * (0.002 + d.vertex_radius / 100 * 0.02)
    verts = pv.PolyData(pts[:-1])
    # 16 x 12 facets (pyvista's default is 30 x 30): the same small ball on screen with a quarter of the
    # triangles, which adds up for outlines with many vertices
    plotter.add_mesh(verts.glyph(geom=_vertex_sphere(rad), scale=False, orient=False),
                     color=d.vertex_color, name=f"verts{i}")


def _vertex_sphere(radius):
    return pv.Sphere(radius=radius, theta_resolution=16, phi_resolution=12)


def remove_volume(plotter, i: int):
    for name in VOLUME_ACTORS:
        plotter.remove_actor(name.format(i), render=False)


def _base_mesh(r, origin):
    b = r.base_surface
    tri = b.triangles_xyz() if b is not None else None
    if tri is not None:  # true TIN for the triangulated base
        pts, tris = tri
        faces = np.hstack([np.full((len(tris), 1), 3), tris]).ravel()
        return _with_normals(pv.PolyData(pts - origin, faces))
    return _grid_mesh(r.base_grid, r.transform, origin, max_cells=VOLUME_MESH_CELLS)


def _sample_grid(grid, transform, pts):
    col = ((pts[:, 0] - transform.c) / abs(transform.a) - 0.5).round().astype(int)
    row = ((transform.f - pts[:, 1]) / abs(transform.e) - 0.5).round().astype(int)
    col = np.clip(col, 0, grid.shape[1] - 1)
    row = np.clip(row, 0, grid.shape[0] - 1)
    return grid[row, col]


def _hidden_mask(pts, idx, polygons, cache=None) -> np.ndarray:
    """Which of the points pts[idx] lie inside any of `polygons` (bool, len(idx)). Only the points in each
    polygon's bounding box are tested; with a cache dict, each polygon's result is kept (polygons are immutable,
    so the same polygon object gives the same answer)."""
    import shapely

    hide = np.zeros(len(idx), bool)
    if not polygons:
        return hide
    keep = {}
    old = cache.get("hide", {}) if cache is not None else {}
    x = y = None
    for poly in polygons:
        hit = old.get(id(poly))
        if hit is None or hit[0] is not poly:
            if x is None:
                xy = cache.get("xy") if cache is not None else None
                if xy is None:
                    xy = (pts[idx, 0], pts[idx, 1])
                    if cache is not None:
                        cache["xy"] = xy
                x, y = xy
            b = poly.bounds
            cand = np.flatnonzero((x >= b[0]) & (x <= b[2]) & (y >= b[1]) & (y <= b[3]))
            if len(cand):
                shapely.prepare(poly)
                cand = cand[shapely.contains_xy(poly, x[cand], y[cand])]
            hit = (poly, cand)
        keep[id(poly)] = hit
        hide[hit[1]] = True
    if cache is not None:
        cache["hide"] = keep
    return hide


def _points_cache_key(surface, max_points):
    """What a point display cache entry depends on: the display arrays themselves (compared by identity: point
    edits and reloads replace them) and the sample size."""
    return tuple(getattr(surface, k, None) for k in ("display_xyz", "display_class", "display_rgb",
                                                     "display_intensity")) + (max_points,)


def _same_key(a, b) -> bool:
    return a is not None and b is not None and len(a) == len(b) and all(
        (x is y) if isinstance(x, np.ndarray) or isinstance(y, np.ndarray) else x == y for x, y in zip(a, b))


def _add_points(plotter, surface, items, origin, st, max_points, z_label="", name: str = "context",
                bar: bool = True, ortho=None, cache: dict = None):
    """The point cloud's display sample (hidden inside the computed perimeters of `items`). Returns the actor.
    ortho: a surface holding an orthophoto (.ortho) to colour the points from, on screen only.
    cache: a dict kept by the caller between calls for the same surface: the sample, the colours of each colour
    mode and the points inside each perimeter are reused, so redrawing after one volume changed costs little."""
    pts = surface.display_xyz
    key = _points_cache_key(surface, max_points)
    if cache is not None and not _same_key(cache.get("key"), key):
        cache.clear()
        cache["key"] = key
    idx = cache.get("idx") if cache is not None else None
    if idx is None:
        idx = np.arange(len(pts))
        if len(pts) > max_points:
            idx = np.sort(np.random.default_rng(0).choice(len(pts), max_points, replace=False))
        if cache is not None:
            cache["idx"] = idx
    # hide points inside computed perimeters so the cut/fill surfaces aren't buried in points
    done = [it.polygon for it in items if it.visible and it.result is not None]
    shown = ~_hidden_mask(pts, idx, done, cache)
    sel = idx[shown]
    cloud = pv.PolyData(pts[sel] - origin)
    mode = resolve_point_colour(surface, st["point_colour"])
    if mode not in available_point_colours(surface) - {"auto"}:
        mode = "height"
    kw = dict(point_size=float(st["point_size"]), render_points_as_spheres=bool(st["round_points"]),
              name=name, lighting=False)

    def colours(ck, make):
        if cache is None:
            return make()
        k = ("col",) + tuple(id(c) if isinstance(c, np.ndarray) else c for c in ck)
        hit = cache.get(k)
        refs = tuple(c for c in ck if isinstance(c, np.ndarray))
        if hit is None or len(hit[0]) != len(refs) or any(a is not b for a, b in zip(hit[0], refs)):
            hit = (refs, make())
            cache[k] = hit
        return hit[1]

    if ortho is not None and getattr(ortho, "ortho", None) is not None:
        # coloured from the orthophoto on screen only (the points keep their own colours); points it doesn't
        # cover keep the colours they would have had
        from .ortho import sample_points

        def make_ortho():
            rgb, cov = sample_points(ortho.ortho, ortho.ortho_transform, pts[idx, 0], pts[idx, 1])
            if not cov.all():
                rgb[~cov] = _point_colours(surface, idx, pts, mode, st)[~cov]
            return rgb

        rgb = colours(("ortho", mode, st.get("palette"), st.get("single_colour"), ortho.ortho,
                       ortho.ortho_transform), make_ortho)
        cloud["rgb"] = rgb[shown]
        return plotter.add_mesh(cloud, scalars="rgb", rgb=True, **kw)
    if mode == "rgb":
        cloud["rgb"] = surface.display_rgb[sel]
        return plotter.add_mesh(cloud, scalars="rgb", rgb=True, **kw)
    if mode == "intensity":
        v = surface.display_intensity[sel]
        cloud["Intensity"] = v
        return plotter.add_mesh(cloud, scalars="Intensity", cmap=st["palette"], clim=_stretch(v), show_scalar_bar=bar,
                                scalar_bar_args=_bar_args("Intensity"), **kw)
    if mode == "class":
        cloud["rgb"] = _class_lut()[surface.display_class[sel]]
        return plotter.add_mesh(cloud, scalars="rgb", rgb=True, **kw)
    if mode == "single":
        return plotter.add_mesh(cloud, color=st["single_colour"], **kw)
    v = pts[sel, 2]  # height
    cloud["Elevation"] = v
    return plotter.add_mesh(cloud, scalars="Elevation", cmap=st["palette"], clim=_stretch(v, 1, 99),
                            show_scalar_bar=bar,
                            scalar_bar_args=_bar_args(f"Elevation{(' (' + z_label + ')') if z_label else ''}"), **kw)


_CLASS_LUT = None


def _class_lut() -> np.ndarray:
    """uint8 (256, 3) colours of the LAS classes (built once)."""
    global _CLASS_LUT
    if _CLASS_LUT is None:
        from matplotlib.colors import to_rgb

        _CLASS_LUT = (np.array([to_rgb(CLASS_COLOURS.get(k, "#9e9e9e")) for k in range(256)]) * 255).astype(np.uint8)
    return _CLASS_LUT


def _point_colours(surface, idx, pts, mode, st) -> np.ndarray:
    """uint8 (N, 3) colours of the points in a colour mode (for the points an orthophoto doesn't cover)."""
    import matplotlib
    from matplotlib.colors import to_rgb

    if mode == "rgb":
        return np.asarray(surface.display_rgb[idx], np.uint8)
    if mode == "class":
        lut = (np.array([to_rgb(CLASS_COLOURS.get(k, "#9e9e9e")) for k in range(256)]) * 255).astype(np.uint8)
        return lut[surface.display_class[idx]]
    if mode == "single":
        return np.tile((np.array(to_rgb(st["single_colour"])) * 255).astype(np.uint8), (len(idx), 1))
    v = surface.display_intensity[idx] if mode == "intensity" else pts[idx, 2]
    lo, hi = _stretch(v) if mode == "intensity" else _stretch(v, 1, 99)
    t = np.clip((np.asarray(v, float) - lo) / max(hi - lo, 1e-12), 0, 1)
    return (matplotlib.colormaps[st["palette"]](t)[:, :3] * 255).astype(np.uint8)


def _bar_args(title):
    return {"title": title, "vertical": True, "position_x": 0.9, "position_y": 0.25, "height": 0.5, "width": 0.05,
            "title_font_size": 12, "label_font_size": 10, "fmt": "%.1f", "color": "white"}


def _add_surface_layer(plotter, surface, origin, st, z_label=""):
    """The DEM as a mesh: draped with the 2D map's hillshade, coloured by elevation, or draped with intensity."""
    layer = resolve_surface_layer(surface, st["surface"])
    if layer == "none" or (layer == "intensity" and surface.intensity is None) or (
            layer == "rgb" and getattr(surface, "rgb", None) is None) or (
            layer == "ortho" and getattr(surface, "ortho", None) is None):
        return
    z, tr = surface.display_grid(1_500_000)
    step = max(1, int(round(abs(tr.a) / abs(surface.transform.a))))  # display_grid's decimation
    rows, cols = z.shape
    grid = _grid_mesh_with(z, tr, origin)
    if grid is None:
        return
    g, ids = grid
    if layer == "hillshade":
        from .surface import hillshade_rgb

        rgb = (hillshade_rgb(z, tr, bool(st.get("hillshade_colour"))) * 255).astype(np.uint8)
        g.point_data["rgb"] = rgb.reshape(-1, 3, order="C")[_f_order(rows, cols)]
        mesh = _surface_of(g, ids)
        # the hillshade already contains the shading: draw it unlit so it looks like the 2D map
        plotter.add_mesh(mesh, scalars="rgb", rgb=True, lighting=False, name="surface_layer")
    elif layer == "ortho":
        from .ortho import limited

        img, otr = surface.ortho, surface.ortho_transform
        img, otr = limited(img, otr, ORTHO_TEXTURE_PX ** 2)
        while max(img.shape[:2]) > ORTHO_TEXTURE_PX:
            from .ortho import downsample

            img, otr = downsample(img, otr, 2)
        mesh = _surface_of(g, ids)
        oh, ow = img.shape[:2]
        x = mesh.points[:, 0] + origin[0]
        y = mesh.points[:, 1] + origin[1]
        u = (x - otr.c) / (ow * otr.a)
        v = (y - (otr.f + oh * otr.e)) / (-oh * otr.e)  # 0 at the image's bottom edge
        mesh.active_texture_coordinates = np.c_[u, v].astype(np.float32)
        rgb = img[..., :3].copy()
        if (img[..., 3] == 0).any():  # no image: grey, not black
            rgb[img[..., 3] == 0] = 150
        tex = pv.Texture(np.ascontiguousarray(rgb))  # PyVista takes the rows top-first (a flip here put it upside down)
        tex.repeat = False
        tex.interpolate = True
        try:
            tex.mipmap = True
        except AttributeError:  # older PyVista
            pass
        plotter.add_mesh(mesh, texture=tex, smooth_shading=True, ambient=0.35, diffuse=0.7, specular=0.0,
                         name="surface_layer")
    elif layer == "height":
        mesh = _surface_of(g, ids)
        v = mesh.points[:, 2] + origin[2]
        mesh["Elevation"] = v
        plotter.add_mesh(mesh, scalars="Elevation", cmap=st["palette"], clim=_stretch(v, 1, 99), smooth_shading=True,
                         show_scalar_bar=not st["points"], name="surface_layer",
                         scalar_bar_args=_bar_args(f"Elevation{(' (' + z_label + ')') if z_label else ''}"))
    elif layer == "rgb":
        c = surface.rgb[::step, ::step][:rows, :cols]
        from .surface import hillshade_rgb

        grey = (hillshade_rgb(z, tr, False) * 255).astype(np.uint8)  # cells without coloured points
        from .symbology import fill_from_nearest

        c, have = fill_from_nearest(c, (c[..., 3] > 0) & np.isfinite(z), np.isfinite(z))
        rgb = np.where(have[..., None], c[..., :3], grey)
        g.point_data["rgb"] = rgb.reshape(-1, 3, order="C")[_f_order(rows, cols)]
        mesh = _surface_of(g, ids)
        plotter.add_mesh(mesh, scalars="rgb", rgb=True, smooth_shading=True, name="surface_layer")
    else:  # intensity drape
        from .symbology import fill_from_nearest

        it = surface.intensity[::step, ::step][:rows, :cols]
        it, _ = fill_from_nearest(it, np.isfinite(it), np.isfinite(z))
        g.point_data["Intensity"] = np.nan_to_num(it, nan=float(np.nanmedian(it))).reshape(-1, order="C")[
            _f_order(rows, cols)]
        mesh = _surface_of(g, ids)
        pal = st["palette"] if st["palette"] != "viridis" else "Greys_r"
        plotter.add_mesh(mesh, scalars="Intensity", cmap=pal, clim=_stretch(mesh["Intensity"]), smooth_shading=True,
                         show_scalar_bar=False, name="surface_layer")


def _f_order(rows, cols):
    """Index that reorders a C-ordered (rows, cols) array into StructuredGrid (Fortran) point order."""
    return np.arange(rows * cols).reshape(rows, cols).ravel(order="F")


def _grid_mesh_with(z, transform, origin):
    """StructuredGrid of a grid (valid flag attached) and the ids of valid points, for draping data."""
    dx, dy = abs(transform.a), abs(transform.e)
    rows, cols = z.shape
    if rows < 2 or cols < 2:
        return None
    xs = transform.c + (np.arange(cols) + 0.5) * dx - origin[0]
    ys = transform.f - (np.arange(rows) + 0.5) * dy - origin[1]
    X, Y = np.meshgrid(xs, ys)
    valid = np.isfinite(z)
    if valid.sum() < 4:
        return None
    Z = np.where(valid, z, np.nanmin(z)) - origin[2]
    g = pv.StructuredGrid(X, Y, Z)
    ids = np.flatnonzero(valid.ravel(order="F"))
    return g, ids


def _surface_of(g, ids):
    sub = g.extract_points(ids, adjacent_cells=False)
    return _with_normals(sub.extract_surface(algorithm=None))


# ---------------------------------------------------------------- images laid on the terrain
def drape_mesh(surface, origin, max_cells: int = 1_500_000):
    """The terrain as a mesh to lay images on (the display grid of the surface); None if empty."""
    z, tr = surface.display_grid(max_cells)
    grid = _grid_mesh_with(z, tr, origin)
    if grid is None:
        return None
    g, ids = grid
    return _with_normals(g.extract_points(ids, adjacent_cells=False).extract_surface(algorithm=None))


def _texture(rgba: np.ndarray):
    """A VTK texture of an image whose row 0 is the top (north) edge (PyVista takes the rows top-first: no flip)."""
    tex = pv.Texture(np.ascontiguousarray(rgba))
    tex.repeat = False
    tex.interpolate = True
    try:
        tex.mipmap = True
    except AttributeError:  # older PyVista
        pass
    return tex


def fit_texture(rgba: np.ndarray, transform, max_side: int = ORTHO_TEXTURE_PX):
    """Halve an image (keeping its transform right) until its longest side fits a texture."""
    from .ortho import downsample

    while max(rgba.shape[:2]) > max_side:
        rgba, transform = downsample(rgba, transform, 2)
    return rgba, transform


def drape_image(plotter, mesh, origin, rgba: np.ndarray, transform, name: str, offset: float = -1.0,
                opacity: float = 1.0, lit: bool = True):
    """Lay an image (rows top-first, rasterio-style transform) on the terrain mesh, drawn in front of the terrain
    by `offset`. Only the part of the mesh under the image is used. lit: a soft light so the relief shows in 3D
    under images that have no shading of their own (an orthophoto); seen from straight above it changes little.
    Returns the actor, or None."""
    if mesh is None or rgba is None:
        return None
    rgba, transform = fit_texture(rgba, transform)
    h, w = rgba.shape[:2]
    x0, x1 = sorted((transform.c, transform.c + w * transform.a))
    y0, y1 = sorted((transform.f, transform.f + h * transform.e))
    x = mesh.points[:, 0] + origin[0]
    y = mesh.points[:, 1] + origin[1]
    inside = (x >= x0) & (x <= x1) & (y >= y0) & (y <= y1)
    if not inside.any():
        return None
    part = mesh if inside.all() else mesh.extract_points(np.flatnonzero(inside), adjacent_cells=False
                                                         ).extract_surface(algorithm=None)
    if part.n_points == 0:
        return None
    px = part.points[:, 0] + origin[0]
    py = part.points[:, 1] + origin[1]
    u = (px - transform.c) / (w * transform.a)
    v = (py - (transform.f + h * transform.e)) / (-h * transform.e)  # 0 at the image's bottom edge
    part.active_texture_coordinates = np.c_[u, v].astype(np.float32)
    if rgba.shape[2] == 3:
        rgba = np.dstack([rgba, np.full(rgba.shape[:2], 255, np.uint8)])
    kw = dict(ambient=0.62, diffuse=0.45, specular=0.0) if lit else dict(lighting=False)
    actor = plotter.add_mesh(part, texture=_texture(rgba), name=name, opacity=opacity, render=False, pickable=False,
                             **kw)
    _pull_forward(actor, offset)
    return actor


# ---------------------------------------------------------------- checkpoints / GCPs
def checkpoint_size(surface) -> float:
    """Marker size: about 1/50 of the site's width, so markers are visible at full-site zoom."""
    b = surface.bounds
    return max(b[2] - b[0], b[3] - b[1]) / 50.0


def add_checkpoints(plotter, cps, origin, size: float, labels: bool = True):
    """Surveyed points as markers at their surveyed XYZ: checkpoints as downward cones whose tip is the point,
    control points as cubes; coloured like the 2D map (by |dz|). cps: dicts with x, y, z, name, colour, control,
    and optionally label. Points without a surveyed Z are placed on the surface (z from the caller)."""
    for name in [k for k in list(plotter.actors) if k.startswith("checkpoint")]:  # labels add a "-labels" suffix
        try:
            plotter.remove_actor(name, render=False)
        except Exception:  # noqa: BLE001
            pass
    cps = [c for c in cps if c.get("z") is not None and np.isfinite(c["z"])]
    if not cps or pv is None:
        return
    from matplotlib.colors import to_rgb

    blocks = []
    for c in cps:
        p = np.array([c["x"], c["y"], c["z"]]) - origin
        if c.get("control"):
            m = pv.Cube(center=p + [0, 0, size * 0.45], x_length=size * 0.9, y_length=size * 0.9,
                        z_length=size * 0.9)
        else:  # cone tip exactly on the surveyed point
            m = pv.Cone(center=p + [0, 0, size], direction=(0, 0, -1), height=size * 2, radius=size * 0.6,
                        resolution=16)
        m = m.triangulate()
        m.point_data["rgb"] = np.tile((np.array(to_rgb(c.get("colour", "#ffd400"))) * 255).astype(np.uint8),
                                      (m.n_points, 1))
        blocks.append(m)
    merged = blocks[0].merge(blocks[1:]) if len(blocks) > 1 else blocks[0]
    plotter.add_mesh(merged, scalars="rgb", rgb=True, name="checkpoints", smooth_shading=False,
                     show_edges=False, render=False)
    if labels:
        pts = np.array([[c["x"], c["y"], c["z"]] for c in cps]) - origin + [0, 0, size * 2.3]
        plotter.add_point_labels(pts, [c.get("label", c["name"]) for c in cps], name="checkpoint_labels",
                                 font_size=11, text_color="white", shape_color="#000000", shape_opacity=0.55,
                                 show_points=False, always_visible=True, margin=2, render=False)
