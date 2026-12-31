"""2D map symbology (hillshade, elevation, intensity, RGB) and checkpoints in the 3D view."""
import json
import os
import time

import numpy as np
import pytest

from volcalc import load_surface
from volcalc.symbology import available_map_modes, fill_from_nearest, map_rgb, map_style_with_defaults


def _rgb_las(path, sixteen_bit=True):
    """A small coloured point cloud: a mound on a slope; red = west half, blue = east half."""
    import laspy

    rng = np.random.default_rng(3)
    n = 40_000
    x = rng.uniform(0, 100, n)
    y = rng.uniform(0, 100, n)
    z = 100 + 0.05 * x + 5 * np.exp(-((x - 50) ** 2 + (y - 50) ** 2) / 200)
    h = laspy.LasHeader(point_format=3, version="1.2")
    h.scales = [0.001] * 3
    h.offsets = [0, 0, 0]
    las = laspy.LasData(h)
    las.x, las.y, las.z = x, y, z
    las.classification = np.full(n, 2, np.uint8)
    las.intensity = (1000 + 1000 * (y > 50)).astype(np.uint16)
    k = 257 if sixteen_bit else 1
    west = x < 50
    las.red = (np.where(west, 200, 10) * k).astype(np.uint16)
    las.green = np.full(n, 30 * k, np.uint16)
    las.blue = (np.where(west, 10, 220) * k).astype(np.uint16)
    las.write(str(path))
    return str(path)


@pytest.fixture(scope="module")
def rgb_surface(tmp_path_factory):
    d = tmp_path_factory.mktemp("sym")
    return load_surface(_rgb_las(d / "rgb.laz"), resolution=1.0)


def test_rgb_grid_and_cache(rgb_surface, tmp_path):
    s = rgb_surface
    assert s.rgb is not None and s.rgb.shape == s.z.shape + (4,)
    have = s.rgb[..., 3] > 0
    xs, ys = s.centers()
    west = have & (xs < 45)
    east = have & (xs > 55)
    assert np.all(s.rgb[west, 0] == 200) and np.all(s.rgb[east, 2] == 220)  # 16-bit colour scaled to 8 bits
    from volcalc.cache import load_surface_cache, save_surface_cache

    save_surface_cache(str(tmp_path / "c.vccache"), s, None)
    c = load_surface_cache(str(tmp_path / "c.vccache"))
    assert np.array_equal(c.rgb, s.rgb)
    assert available_map_modes(c) == {"hillshade", "hillshade_colour", "elevation", "intensity", "rgb"}


def test_eight_bit_colour(tmp_path):
    s = load_surface(_rgb_las(tmp_path / "rgb8.laz", sixteen_bit=False), resolution=1.0)
    have = s.rgb[..., 3] > 0
    assert s.rgb[have, 2].max() == 220


@pytest.mark.parametrize("mode", ["hillshade", "hillshade_colour", "elevation", "intensity", "rgb"])
def test_map_rgb_modes(rgb_surface, mode):
    rgb, valid, tr, legend = map_rgb(rgb_surface, {"mode": mode})
    assert rgb.shape == rgb_surface.z.shape + (3,) and rgb.dtype == np.float32
    assert 0 <= rgb.min() and rgb.max() <= 1
    assert (legend is not None) == (mode in ("elevation", "intensity"))
    if mode == "rgb":
        xs, _ = rgb_surface.centers()
        w = valid & (xs < 40)
        assert np.allclose(rgb[w].mean(axis=0), [200 / 255, 30 / 255, 10 / 255], atol=0.02)
        assert valid.sum() == np.isfinite(rgb_surface.z).sum()
    if mode == "intensity":
        assert legend["vmin"] == pytest.approx(1000) and legend["vmax"] == pytest.approx(2000)


def test_unavailable_mode_falls_back(rgb_surface):
    import dataclasses

    dem = dataclasses.replace(rgb_surface, rgb=None, intensity=None)
    assert available_map_modes(dem) == {"hillshade", "hillshade_colour", "elevation"}
    a = map_rgb(dem, {"mode": "rgb"})[0]
    b = map_rgb(dem, {"mode": "hillshade"})[0]
    assert np.array_equal(a, b)


def test_style_defaults_and_cleaning():
    st = map_style_with_defaults({"mode": "bogus", "palettes": {"elevation": "turbo", "rgb": "x"},
                                  "shade": {"intensity": True}})
    assert st["mode"] == "hillshade" and st["palettes"]["elevation"] == "turbo"
    assert "rgb" not in st["palettes"] and st["shade"]["intensity"] is True


def test_fill_from_nearest():
    v = np.array([[1.0, np.nan, np.nan, np.nan, np.nan, 9.0]])
    have = np.isfinite(v)
    out, h2 = fill_from_nearest(v, have, np.ones_like(have), max_dist=1)
    assert out[0, 1] == 1 and out[0, 4] == 9 and np.isnan(out[0, 2]) and not h2[0, 2]


def _checkpoint_dicts(s):
    b = s.bounds
    out = []
    for i, (fx, fy, ctl) in enumerate([(0.3, 0.3, False), (0.7, 0.6, False), (0.5, 0.8, True)]):
        x, y = b[0] + (b[2] - b[0]) * fx, b[1] + (b[3] - b[1]) * fy
        out.append({"x": x, "y": y, "z": float(s.sample_fast([x], [y])[0]), "name": f"P{i}", "colour": "#2ecc71",
                    "control": ctl})
    return out


def test_3d_checkpoint_markers(rgb_surface):
    pv = pytest.importorskip("pyvista")
    from volcalc.render3d import add_checkpoints, build_scene, checkpoint_size

    pl = pv.Plotter(off_screen=True, window_size=(320, 240))
    o = build_scene(pl, rgb_surface, [], style={"surface": "rgb", "points": False})
    assert "surface_layer" in pl.actors
    cps = _checkpoint_dicts(rgb_surface)
    size = checkpoint_size(rgb_surface)
    add_checkpoints(pl, cps, o, size)
    mesh = pl.actors["checkpoints"].mapper.dataset
    pts = np.asarray(mesh.points) + o
    for c in cps[:2]:  # cone tips sit exactly on the surveyed points
        d = np.linalg.norm(pts - [c["x"], c["y"], c["z"]], axis=1)
        assert d.min() < 1e-6 * max(size, 1)
    assert any(k.startswith("checkpoint_labels") for k in pl.actors)
    add_checkpoints(pl, cps, o, size, labels=False)
    assert not any(k.startswith("checkpoint_labels") for k in pl.actors)
    add_checkpoints(pl, [], o, size)
    assert not any(k.startswith("checkpoint") for k in pl.actors)
    pl.close()


def test_gui_symbology_and_3d_checkpoints(rgb_surface, tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from volcalc.gui.prefs import settings as _prefs
    from PySide6.QtWidgets import QApplication

    from volcalc.accuracy import CheckPoint
    from volcalc.gui.app import MainWindow

    app = QApplication.instance() or QApplication([])
    for k in ("map_style", "style3d"):  # start from the defaults, whatever earlier sessions saved
        _prefs().remove(k)
    w = MainWindow()
    s = rgb_surface
    w._surface_loaded(s, s.source, {"resolution": 1.0})
    app.processEvents()
    m = w.map
    assert all(m.cmb_sym.model().item(i).isEnabled() == (m.cmb_sym.itemData(i) != "ortho")
               for i in range(m.cmb_sym.count()))  # no orthophoto for this site
    b = s.bounds
    m.set_view_range((b[0] + 10, b[0] + 40), (b[1] + 10, b[1] + 40))
    xl0 = m.view_range()[0]
    m.cmb_sym.setCurrentIndex(m.cmb_sym.findData("rgb"))
    assert m.effective_mode() == "rgb"
    assert m.view_range()[0] == pytest.approx(xl0)  # changing symbology keeps the view
    m.cmb_sym.setCurrentIndex(m.cmb_sym.findData("elevation"))
    m.cmb_map_pal.setCurrentIndex(m.cmb_map_pal.findData("turbo"))
    assert m.symbology()["palettes"]["elevation"] == "turbo" and m._act_legend[1].isVisible()
    w.act_colour.trigger()  # View ▸ Colour hillshade switches the map to the colour hillshade
    assert m.symbology()["mode"] == "hillshade_colour" and not m._act_legend[1].isVisible()
    m.cmb_sym.setCurrentIndex(m.cmb_sym.findData("intensity"))
    assert w.act_colour.isChecked()  # still the hillshade colour used by the 3D view

    pts = [CheckPoint(c["name"], c["x"], c["y"], c["z"], role="control" if c["control"] else "check").to_dict()
           for c in _checkpoint_dicts(s)]
    w.set_accuracy_data({"points": pts})
    w._refresh_checkpoints()
    assert len(w._cp_overlay) == 3 and "Δz" in w._cp_overlay[0]["label"]
    w.tabs.setCurrentIndex(2)  # 3D view
    app.processEvents()
    p = w.view3d
    if p is not None and p.ok:
        assert "checkpoints" in p.plotter.actors and p.chk_cps.isEnabled()
        p.chk_cps.setChecked(False)
        assert "checkpoints" not in p.plotter.actors
        p.chk_cps.setChecked(True)
        p.cmb_surface.setCurrentIndex(p.cmb_surface.findData("hillshade"))  # rebuilding keeps the markers
        assert "checkpoints" in p.plotter.actors

    assert w._write_project(str(tmp_path / "p.vcproj"))
    v = json.load(open(tmp_path / "p.vcproj"))["view"]
    assert v["map_style"]["mode"] == "intensity" and v["map_style"]["palettes"]["elevation"] == "turbo"
    w.dirty = False
    w.close()
    _prefs().remove("map_style")
    w2 = MainWindow()
    w2.open_project(str(tmp_path / "p.vcproj"))
    t0 = time.time()
    while (w2._loading or w2.surface is None) and time.time() - t0 < 60:
        app.processEvents()
        time.sleep(0.02)
    assert w2.map.effective_mode() == "intensity" and w2.map.cmb_sym.currentData() == "intensity"
    w2.dirty = False
    w2.close()
