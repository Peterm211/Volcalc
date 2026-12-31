"""3D view display options: point size, colour modes and palettes, and the DEM surface layers."""
import json
import os

import numpy as np
import pytest

pv = pytest.importorskip("pyvista")

import volcalc.synthetic as ms  # noqa: E402
from volcalc import load_surface  # noqa: E402
from volcalc.render3d import (available_point_colours, build_scene, resolve_point_colour,  # noqa: E402
                              resolve_surface_layer)
from volcalc.surface import hillshade_rgb  # noqa: E402


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    d = tmp_path_factory.mktemp("v3d")
    ms.main(str(d))
    return {"laz": load_surface(str(d / "synthetic_piles.laz")), "dem": load_surface(str(d / "synthetic_dem.tif"))}


def _plotter():
    return pv.Plotter(off_screen=True, window_size=(320, 240))


def test_available_modes(data):
    laz, dem = data["laz"], data["dem"]
    assert available_point_colours(laz) == {"auto", "intensity", "height", "class", "single"}  # no RGB in the file
    assert laz.display_intensity.shape == laz.display_class.shape == (len(laz.display_xyz),)
    assert resolve_point_colour(laz, "auto") == "intensity"
    assert available_point_colours(dem) == set()  # a DEM has no points
    assert resolve_surface_layer(dem, "auto") == "hillshade" and resolve_surface_layer(laz, "auto") == "none"


@pytest.mark.parametrize("mode", ["intensity", "height", "class", "single", "rgb"])
def test_point_colour_modes_build(data, mode):
    pl = _plotter()
    build_scene(pl, data["laz"], [], style={"point_colour": mode, "point_size": 4, "round_points": True,
                                            "palette": "turbo"})
    a = pl.actors["context"]
    assert a.GetProperty().GetPointSize() == 4 and a.GetProperty().GetRenderPointsAsSpheres()
    assert a.mapper.dataset.n_points == len(data["laz"].display_xyz)
    pl.close()


@pytest.mark.parametrize("layer", ["hillshade", "height", "intensity"])
def test_surface_layers(data, layer):
    pl = _plotter()
    build_scene(pl, data["laz"], [], style={"surface": layer, "points": layer == "hillshade"})
    assert "surface_layer" in pl.actors
    assert ("context" in pl.actors) == (layer == "hillshade")
    pl.close()


def test_hillshade_layer_matches_the_2d_map(data):
    dem = data["dem"]
    pl = _plotter()
    origin = build_scene(pl, dem, [], style={"surface": "hillshade"})
    mesh = pl.actors["surface_layer"].mapper.dataset
    pts = np.asarray(mesh.points) + origin
    rgb = np.asarray(mesh.point_data["rgb"])
    z, tr = dem.display_grid(1_500_000)
    ref = (hillshade_rgb(z, tr, False) * 255).astype(np.uint8)
    k = np.random.default_rng(0).choice(len(pts), 200, replace=False)
    col = np.round((pts[k, 0] - tr.c) / tr.a - 0.5).astype(int)
    row = np.round((pts[k, 1] - tr.f) / tr.e - 0.5).astype(int)
    assert (rgb[k] == ref[row, col]).all()
    pl.close()


def test_cache_keeps_point_attributes(data, tmp_path):
    from volcalc.cache import load_surface_cache, save_surface_cache

    s = data["laz"]
    save_surface_cache(str(tmp_path / "c.vccache"), s, None)
    c = load_surface_cache(str(tmp_path / "c.vccache"))
    assert np.array_equal(c.display_class, s.display_class)
    assert np.allclose(c.display_intensity, s.display_intensity)
    assert available_point_colours(c) == available_point_colours(s)


def test_gui_style_controls_and_project(data, tmp_path):
    pytest.importorskip("pyvistaqt")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.app import MainWindow

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    w._surface_loaded(data["laz"], data["laz"].source, {"resolution": 0.5})
    w.tabs.setCurrentIndex(2)  # 3D view
    app.processEvents()
    p = w.view3d
    if p is None or not p.ok:
        pytest.skip("no 3D widget here")
    assert not p.cmb_colour.model().item(p.cmb_colour.findData("rgb")).isEnabled()
    p.cmb_colour.setCurrentIndex(p.cmb_colour.findData("height"))
    p.cmb_palette.setCurrentIndex(p.cmb_palette.findData("cividis"))
    p.spin_size.setValue(6)
    assert p.plotter.actors["context"].GetProperty().GetPointSize() == 6  # changed in place
    assert any(k.startswith("image_") for k in p.plotter.actors)  # the surface, drawn with the 2D symbology
    p.set_points_visible(False)
    assert not p.plotter.actors["context"].GetVisibility()  # the Point cloud layer's tick: no rebuild
    w.act_colour.setChecked(True)
    w._redraw_surface()
    assert p.style()["hillshade_colour"] is True  # follows the 2D map's colour hillshade
    assert w._write_project(str(tmp_path / "p.vcproj"))
    st = json.load(open(tmp_path / "p.vcproj"))["view"]["style3d"]
    assert st["point_colour"] == "height" and st["palette"] == "cividis" and st["point_size"] == 6
    w.dirty = False
    w.close()
    w2 = MainWindow()
    w2.open_project(str(tmp_path / "p.vcproj"))
    import time

    t0 = time.time()
    while (w2._loading or w2.surface is None) and time.time() - t0 < 60:
        app.processEvents()
        time.sleep(0.02)
    w2._update_3d()
    app.processEvents()
    assert w2.view3d.style()["palette"] == "cividis" and w2.view3d.spin_size.value() == 6
    w2.dirty = False
    w2.close()
