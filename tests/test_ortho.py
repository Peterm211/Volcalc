"""Orthophotos: reading (reprojected, 16-bit, grey, paletted), the map mode, the 3D drape, the report map,
projects and the app."""
import os
import time

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from volcalc import load_surface
from volcalc.ortho import attach, downsample, on_grid, read_ortho, window

HERE = os.path.dirname(__file__)
DEM = os.path.join(HERE, "..", "sample_data", "synthetic_dem.tif")  # EPSG:2232, 300 x 300 ft at 0.5 ft
X0, Y1 = 2999850.0, 1500150.0


def _write(path, data, crs="EPSG:2232", px=0.25, x0=X0, y1=Y1, **kw):
    count = data.shape[0]
    with rasterio.open(path, "w", driver="GTiff", width=data.shape[2], height=data.shape[1], count=count,
                       dtype=data.dtype, crs=crs, transform=from_origin(x0, y1, px, px), **kw) as ds:
        ds.write(data)
    return str(path)


def _marked(px=0.25, size=300.0):
    """RGB: green, a red block in the north-west corner, a blue block in the south-east corner."""
    n = int(size / px)
    img = np.zeros((3, n, n), np.uint8)
    img[1] = 140
    k = int(30 / px)
    img[:, :k, :k] = np.array([230, 20, 20])[:, None, None]
    img[:, -k:, -k:] = np.array([20, 20, 230])[:, None, None]
    return img


@pytest.fixture(scope="module")
def dem():
    return load_surface(DEM)


def test_read_same_crs_orientation_and_resolution(dem, tmp_path):
    p = _write(tmp_path / "o.tif", _marked(0.1), px=0.1)  # finer than a quarter cell (0.125): read at 0.125
    rgba, tr = read_ortho(p, dem)
    assert abs(tr.a - 0.125) < 1e-9 and tr.e < 0
    assert rgba.shape == (2400, 2400, 4) and (rgba[..., 3] == 255).all()
    assert tuple(rgba[10, 10, :3]) == (230, 20, 20)  # north-west
    assert tuple(rgba[-10, -10, :3]) == (20, 20, 230)  # south-east
    small, tr2 = read_ortho(p, dem, max_pixels=250_000)
    assert small.shape[0] * small.shape[1] <= 250_000 * 1.05 and tr2.a > tr.a


def test_read_reprojected(dem, tmp_path):
    """The same image in UTM: read back into the DEM's state plane feet, the corners in the right places."""
    from rasterio.warp import transform_bounds

    left, bottom, right, top = transform_bounds("EPSG:2232", "EPSG:32613", X0, Y1 - 300, X0 + 300, Y1)
    px = (right - left) / 1200
    n = int(round((top - bottom) / px))
    img = np.zeros((3, n, 1200), np.uint8)
    img[1] = 140
    img[:, :n // 8, :150] = np.array([230, 20, 20])[:, None, None]
    p = _write(tmp_path / "utm.tif", img, crs="EPSG:32613", px=px, x0=left, y1=top)
    rgba, tr = read_ortho(p, dem)
    have = rgba[..., 3] > 0
    assert have.mean() > 0.9
    red = (rgba[..., 0] > 200) & have
    rr, cc = np.nonzero(red)
    assert rr.mean() < rgba.shape[0] * 0.2 and cc.mean() < rgba.shape[1] * 0.2  # still the north-west corner


def test_16bit_grey_paletted_and_errors(dem, tmp_path):
    a16 = (np.arange(1200 * 1200, dtype=np.uint32) % 4000 + 1000).astype(np.uint16).reshape(1, 1200, 1200)
    rgba, _ = read_ortho(_write(tmp_path / "g16.tif", a16), dem)
    assert rgba[..., 0].min() == 0 and rgba[..., 0].max() == 255
    assert (rgba[..., 0] == rgba[..., 1]).all()  # grey
    pal = np.zeros((1, 1200, 1200), np.uint8)
    pal[0, :600] = 1
    p = tmp_path / "pal.tif"
    with rasterio.open(p, "w", driver="GTiff", width=1200, height=1200, count=1, dtype="uint8", crs="EPSG:2232",
                       transform=from_origin(X0, Y1, 0.25, 0.25), photometric="palette") as ds:
        ds.write(pal)
        ds.write_colormap(1, {0: (0, 0, 255, 255), 1: (255, 0, 0, 255)})
    rgba, _ = read_ortho(str(p), dem)
    assert tuple(rgba[10, 10, :3]) == (255, 0, 0) and tuple(rgba[-10, 10, :3]) == (0, 0, 255)
    with pytest.raises(ValueError, match="overlap"):
        read_ortho(_write(tmp_path / "far.tif", _marked(1.0), x0=X0 + 5000), dem)
    nocrs = tmp_path / "nocrs.tif"
    with rasterio.open(nocrs, "w", driver="GTiff", width=10, height=10, count=3, dtype="uint8") as ds:
        ds.write(np.zeros((3, 10, 10), np.uint8))
    with pytest.raises(ValueError, match="coordinate system"):
        read_ortho(str(nocrs), dem)


def test_partial_cover_alpha_and_grids(dem, tmp_path):
    img = _marked(0.5, 150.0)  # covers only the north-west quarter of the DEM
    rgba, tr = read_ortho(_write(tmp_path / "q.tif", img, px=0.5), dem)
    assert rgba.shape[0] * tr.a <= 150.5  # only where the image is
    s = load_surface(DEM)
    attach(s, rgba, tr)
    g = on_grid(s, s.transform, s.z.shape)
    assert g.shape == s.z.shape + (4,)
    assert g[10, 10, 3] == 255 and g[-10, -10, 3] == 0  # image only in its quarter
    w = window(s, (X0, Y1 - 40, X0 + 40, Y1), max_pixels=1000)
    assert w is not None and w[0].shape[0] * w[0].shape[1] <= 1000 and w[0][2, 2, 0] == 230
    assert window(s, (X0 + 200, Y1 - 300, X0 + 300, Y1 - 200)) is None
    d, t2 = downsample(rgba, tr, 4)
    assert d.shape[0] == rgba.shape[0] // 4 and abs(t2.a - 4 * tr.a) < 1e-9
    attach(s, None, None)
    assert s.ortho is None


def test_map_mode_and_report_map(dem, tmp_path):
    from volcalc.report import render_map
    from volcalc.symbology import available_map_modes, map_rgb, ortho_map_image

    s = load_surface(DEM)
    assert "ortho" not in available_map_modes(s)
    attach(s, *read_ortho(_write(tmp_path / "o.tif", _marked(0.5), px=0.5), s))
    assert "ortho" in available_map_modes(s)
    rgb, valid, tr, legend = map_rgb(s, {"mode": "ortho"}, 100_000)
    assert legend is None and rgb[2, 2, 0] > 0.85 and rgb[2, 2, 1] < 0.2  # red north-west
    img, t = ortho_map_image(s, 50_000)
    assert img.shape[0] * img.shape[1] <= 50_000
    out = tmp_path / "map.png"
    render_map(str(out), s, [], s.bounds, size=(3, 3), dpi=60)
    from PIL import Image

    px = np.asarray(Image.open(out).convert("RGB"))
    assert ((px[..., 0] > 200) & (px[..., 1] < 60)).sum() > 50  # the orthophoto's red corner is in the report map


def test_3d_drape(tmp_path):
    pv = pytest.importorskip("pyvista")
    from volcalc.render3d import build_scene

    s = load_surface(DEM)
    attach(s, *read_ortho(_write(tmp_path / "o.tif", _marked(0.5), px=0.5), s))
    pl = pv.Plotter(off_screen=True, window_size=(200, 160))
    build_scene(pl, s, [], style={"surface": "ortho", "points": False})
    mesh = pl.actors["surface_layer"].mapper.dataset
    uv = np.asarray(mesh.active_texture_coordinates)
    assert uv.min() > -0.01 and uv.max() < 1.01
    i = int(np.argmin(mesh.points[:, 0] - mesh.points[:, 1]))  # north-west-most vertex
    assert uv[i, 0] < 0.05 and uv[i, 1] > 0.95
    assert pl.actors["surface_layer"].texture is not None
    pl.close()


def test_project_roundtrip_and_data_files(tmp_path):
    from shapely.geometry import box

    from volcalc.project import Project, ProjectVolume, Site, load_project, save_project
    from volcalc.project_folder import project_files
    from volcalc.volume import VolumeSettings

    o = _write(tmp_path / "data" / "o.tif", _marked(1.0), px=1.0) if (tmp_path / "data").mkdir() is None else ""
    site = Site(name="A", surface_path=os.path.abspath(DEM), ortho_path=o,
                volumes=[ProjectVolume("v", box(X0 + 10, Y1 - 50, X0 + 50, Y1 - 10), VolumeSettings())])
    p = tmp_path / "p.vcproj"
    save_project(str(p), Project(sites=[site]))
    back = load_project(str(p)).sites[0]
    assert back.ortho_path == o
    assert any(f.kind == "ortho" and f.path == o for f in project_files([back]))
    # moved with the project: found through the relative path
    moved = tmp_path / "moved"
    (moved / "data").mkdir(parents=True)
    os.replace(o, moved / "data" / "o.tif")
    os.replace(p, moved / "p.vcproj")
    back = load_project(str(moved / "p.vcproj")).sites[0]
    assert back.ortho_path == str(moved / "data" / "o.tif")
    os.remove(back.ortho_path)
    back = load_project(str(moved / "p.vcproj")).sites[0]
    assert back.ortho_path is None and back.ortho_stored_path == o  # kept for the next save


def test_gui_add_and_remove_ortho(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.app import MainWindow

    app = QApplication.instance() or QApplication([])
    w = MainWindow()

    def wait():
        t0 = time.time()
        app.processEvents()
        while (w._loading or w.pool.activeThreadCount()) and time.time() - t0 < 60:
            app.processEvents()
            time.sleep(0.02)
        for _ in range(5):
            app.processEvents()

    w.open_surface(DEM, kwargs={}, target="replace")
    wait()
    o = _write(tmp_path / "o.tif", _marked(0.5), px=0.5)
    w._set_ortho(o)
    wait()
    assert w.surface.ortho is not None and w.map.effective_mode() == "ortho"
    w._refresh_layers()
    lay = {ly.key: ly for ly in w.layers.layer_list()}
    assert "ortho" in lay and lay["ortho"].checked
    w._layer_toggled("ortho", -1, False)
    assert w.map.effective_mode() == "hillshade"
    w._layer_toggled("ortho", -1, True)
    assert w.map.effective_mode() == "ortho"
    # exclusions copy the surface: the orthophoto goes with it
    from shapely.geometry import box

    from volcalc.exclusions import ExclusionArea

    w.sites[w.active].exclusions.append(ExclusionArea("x", box(X0 + 100, Y1 - 120, X0 + 120, Y1 - 100)))
    w._apply_exclusion_surface()
    assert w.surface.ortho is not None and w.map.effective_mode() == "ortho"
    w.remove_ortho()
    assert w.surface.ortho is None and w.sites[w.active].ortho_path is None
    assert w.map.effective_mode() != "ortho"
    w._set_dirty(False)
    w.close()


def test_drape_is_not_upside_down():
    """An image laid on the terrain keeps north at the top (PyVista textures take rows top-first)."""
    pv = pytest.importorskip("pyvista")
    from rasterio.transform import from_origin

    from volcalc.render3d import drape_image

    img = np.zeros((100, 100, 4), np.uint8)
    img[..., 3] = 255
    img[:50, :, :3] = 255  # north half white
    plane = pv.Plane(center=(50, 50, 0), i_size=100, j_size=100, i_resolution=20, j_resolution=20).triangulate()
    try:
        p = pv.Plotter(off_screen=True, window_size=(200, 200))
    except Exception:  # noqa: BLE001
        pytest.skip("no off-screen rendering here")
    drape_image(p, plane, np.zeros(3), img, from_origin(0, 100, 1, 1), "im")
    p.view_xy()
    p.camera.parallel_projection = True
    p.reset_camera()
    a = p.screenshot(return_img=True)
    p.close()
    assert a[60, 100].mean() > 200 and a[140, 100].mean() < 50


def test_ortho_colours_the_points_on_screen_only(tmp_path):
    """While the Orthophoto layer is ticked, the point clouds are coloured from it in the viewer; the points' own
    colours are untouched (Colorize writes them into a copy)."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.app import TAB_3D, MainWindow

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    w.resize(1200, 800)
    w.show()

    def wait():
        t0 = time.time()
        app.processEvents()
        while (w._loading or w.pool.activeThreadCount()) and time.time() - t0 < 60:
            app.processEvents()
            time.sleep(0.02)
        for _ in range(5):
            app.processEvents()

    laz = os.path.join(HERE, "..", "sample_data", "synthetic_piles.laz")
    w.open_surface(laz, kwargs={"resolution": 1.0}, target="replace")
    wait()
    w.tabs.setCurrentIndex(TAB_3D)
    wait()
    v = w.view3d
    if v is None or not v.ok:
        pytest.skip("no 3D engine here")
    before = None if w.surface.display_rgb is None else w.surface.display_rgb.copy()
    w._set_ortho(_write(tmp_path / "o.tif", _marked(0.5), px=0.5))
    wait()
    w._refresh_layers()
    wait()
    assert w.map.effective_mode() == "ortho" and v.ortho_points and w._points_shown()
    rgb = np.asarray(v.plotter.actors["context"].mapper.dataset["rgb"])
    assert (rgb[:, 1] == 140).mean() > 0.5  # mostly the orthophoto's green
    if before is not None:
        assert np.array_equal(w.surface.display_rgb, before)  # nothing written to the points
    w._layer_toggled("ortho", -1, False)
    w._refresh_layers()
    assert not v.ortho_points
    w._set_dirty(False)
    w.close()
