"""3D scene building (pyvista, no Qt): terrain and base surfaces of each volume over the point
cloud or DEM. Used by the interactive 3D view and by off-screen renders for PDF reports.

Terrain inside the perimeter is drawn in the terrain colour and the base surface in the base colour;
the depth buffer then shows the terrain colour where material sits above the base (cut) and the base
colour where the terrain dips below it (fill).
"""
from __future__ import annotations

import numpy as np

IMPORT_ERROR = ""
try:
    import pyvista as pv
except Exception as _e:  # noqa: BLE001
    pv = None
    IMPORT_ERROR = f"import pyvista failed: {_e!r}"


def _grid_mesh(z: np.ndarray, transform, origin, step: int = 1):
    """Surface mesh of a (possibly NaN-holed) grid at cell centres; None if empty."""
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


def scene_origin(surface):
    b = surface.bounds
    z = surface.z
    zmin = float(np.nanmin(z)) if np.isfinite(z).any() else 0.0
    return np.array([(b[0] + b[2]) / 2, (b[1] + b[3]) / 2, zmin])


def build_scene(plotter, surface, items, origin=None, max_points: int = 1_500_000, show_context: bool = True):
    """Populate a pyvista plotter. Returns the origin used (subtracted from coordinates)."""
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
        if surface.display_xyz is not None and len(surface.display_xyz):
            pts = surface.display_xyz
            if len(pts) > max_points:
                sel = np.random.default_rng(0).choice(len(pts), max_points, replace=False)
                pts, rgb = pts[sel], surface.display_rgb[sel]
            else:
                rgb = surface.display_rgb
            # hide points inside computed perimeters so the cut/fill surfaces aren't buried in points
            done = [it.polygon for it in items if it.visible and it.result is not None]
            if done:
                import shapely

                hide = np.zeros(len(pts), bool)
                for poly in done:
                    shapely.prepare(poly)
                    hide |= shapely.contains_xy(poly, pts[:, 0], pts[:, 1])
                pts, rgb = pts[~hide], rgb[~hide]
            cloud = pv.PolyData(pts - origin)
            cloud["rgb"] = rgb
            plotter.add_mesh(cloud, scalars="rgb", rgb=True, point_size=2, render_points_as_spheres=False,
                             name="context")
        else:
            z, tr = surface.display_grid(1_500_000)
            mesh = _grid_mesh(z, tr, origin)
            if mesh is not None:
                plotter.add_mesh(mesh, color="#9a9a9a", smooth_shading=True, name="context")

    for i, it in enumerate(items):
        if not it.visible:
            continue
        d = it.display
        ring = np.asarray(it.polygon.exterior.coords)[:, :2]
        r = it.result
        if r is not None:
            ring_z = None
            if r.base_surface is not None:
                ring_z = r.base_surface.evaluate(ring[:, 0], ring[:, 1])
            if d.show_terrain:
                mesh = _grid_mesh(r.terrain, r.transform, origin)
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
        plotter.add_mesh(verts.glyph(geom=pv.Sphere(radius=rad), scale=False, orient=False),
                         color=d.vertex_color, name=f"verts{i}")
    return origin


def _base_mesh(r, origin):
    b = r.base_surface
    tri = b.triangles_xyz() if b is not None else None
    if tri is not None:  # true TIN for the triangulated base
        pts, tris = tri
        faces = np.hstack([np.full((len(tris), 1), 3), tris]).ravel()
        return _with_normals(pv.PolyData(pts - origin, faces))
    return _grid_mesh(r.base_grid, r.transform, origin)


def _sample_grid(grid, transform, pts):
    col = ((pts[:, 0] - transform.c) / abs(transform.a) - 0.5).round().astype(int)
    row = ((transform.f - pts[:, 1]) / abs(transform.e) - 0.5).round().astype(int)
    col = np.clip(col, 0, grid.shape[1] - 1)
    row = np.clip(row, 0, grid.shape[0] - 1)
    return grid[row, col]
