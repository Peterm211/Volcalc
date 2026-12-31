"""The viewer redraws only what changed: an unchanged scene keeps its point cloud, images and volumes; one changed
volume is redrawn alone; the points inside the outlines are found from a cache; big volume meshes are drawn
coarser; dragged handles move in place. Run: pytest -q tests"""
import os
import time

import numpy as np
import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from test_pcedit import _cloud  # noqa: E402


def test_hidden_points_match_and_are_cached():
    import shapely
    from shapely.geometry import Point, box

    from volcalc.render3d import _hidden_mask

    rng = np.random.default_rng(1)
    pts = np.c_[rng.uniform(0, 100, (50_000, 2)), np.zeros(50_000)]
    idx = np.sort(rng.choice(len(pts), 30_000, replace=False))
    polys = [Point(30, 30).buffer(12), box(60, 10, 90, 40)]
    brute = np.zeros(len(idx), bool)
    for p in polys:
        brute |= shapely.contains_xy(p, pts[idx, 0], pts[idx, 1])
    cache = {}
    assert np.array_equal(_hidden_mask(pts, idx, polys, cache), brute)
    first = cache["hide"][id(polys[0])][1]
    moved = [polys[0], Point(70, 70).buffer(5)]  # one outline unchanged, one new
    again = _hidden_mask(pts, idx, moved, cache)
    assert cache["hide"][id(polys[0])][1] is first  # reused, not tested again
    want = shapely.contains_xy(moved[0], pts[idx, 0], pts[idx, 1]) | shapely.contains_xy(moved[1], pts[idx, 0],
                                                                                         pts[idx, 1])
    assert np.array_equal(again, want) and id(polys[1]) not in cache["hide"]


def test_big_volume_mesh_is_capped():
    from rasterio.transform import from_origin

    from volcalc.render3d import _grid_mesh

    z = np.random.default_rng(0).normal(10, 1, (900, 900))
    tr = from_origin(0, 900, 1, 1)
    full = _grid_mesh(z, tr, np.zeros(3))
    capped = _grid_mesh(z, tr, np.zeros(3), max_cells=100_000)
    assert full.n_points == 810_000 and capped.n_points <= 100_000 * 1.05
    assert capped.bounds[1] - capped.bounds[0] > 890  # still covers the same ground


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _pump(app, n=5):
    for _ in range(n):
        app.processEvents()
        time.sleep(0.01)


@pytest.fixture
def window(app, tmp_path):
    from volcalc.gui.app import TAB_3D, MainWindow

    src = str(tmp_path / "c.laz")
    _cloud(src)
    w = MainWindow()
    w.resize(1200, 800)
    w.show()
    w.open_surface(src, kwargs={"resolution": 1.0, "exclude_classes": []}, target="replace")
    t0 = time.time()
    while (w._loading or w.surface is None) and time.time() - t0 < 60:
        _pump(app, 1)
    w.tabs.setCurrentIndex(TAB_3D)
    _pump(app)
    if w.view3d is None or not w.view3d.ok:
        w.dirty = False
        w.close()
        pytest.skip("no 3D view here")
    yield w
    w.dirty = False
    w.close()


def test_scene_keeps_what_did_not_change(app, window):
    from shapely.geometry import box

    from volcalc.gui.app import VolumeItem

    w = window
    w._add_item(VolumeItem("A", box(20, 20, 40, 40)), compute=False)
    w._add_item(VolumeItem("B", box(60, 60, 80, 80)), compute=False)
    w.compute_all(quiet=True)
    _pump(app, 10)
    v = w.view3d
    p = v.plotter
    before = {k: p.actors.get(k) for k in ("context", "terrain0", "terrain1", "line0", "line1")}
    assert all(a is not None for a in before.values())
    w._update_3d()  # nothing changed: the same actors stay
    _pump(app, 5)
    assert all(p.actors.get(k) is a for k, a in before.items())
    # volume 0 gets a new outline and result: it and the points (hidden inside the outlines) are redrawn,
    # volume 1 is kept
    w.items[0].polygon = box(20, 20, 45, 45)
    w.compute(0, refresh=False)
    w._update_3d()
    _pump(app, 5)
    assert p.actors.get("terrain1") is before["terrain1"] and p.actors.get("line1") is before["line1"]
    assert p.actors.get("terrain0") is not before["terrain0"] and p.actors.get("context") is not before["context"]
    # the points shown: none inside the computed outlines
    pts = p.actors["context"].mapper.dataset.points + v.origin
    for it in w.items:
        x0, y0, x1, y1 = it.polygon.bounds
        assert not ((pts[:, 0] > x0 + 0.01) & (pts[:, 0] < x1 - 0.01) & (pts[:, 1] > y0 + 0.01)
                    & (pts[:, 1] < y1 - 0.01)).any()
    # a volume removed: its actors go
    w.items.pop()
    w._update_3d()
    _pump(app, 5)
    assert "terrain1" not in p.actors and "line1" not in p.actors and "line0" in p.actors


def test_hidden_points_follow_a_vertex_edit_once_shown(app, window):
    from shapely.geometry import box

    from volcalc.gui.app import VolumeItem

    w = window
    w._add_item(VolumeItem("A", box(20, 20, 40, 40)))
    w.compute_all(quiet=True)
    _pump(app, 10)
    v = w.view3d
    v.set_points_visible(False)
    old = v.plotter.actors["context"]
    w.items[0].polygon = box(10, 10, 50, 50)
    w._vertex_moved(0)
    _pump(app, 10)
    assert v.plotter.actors["context"] is old  # hidden: not rebuilt yet
    v.set_points_visible(True)
    pts = v.plotter.actors["context"].mapper.dataset.points + v.origin
    inside = (pts[:, 0] > 10.5) & (pts[:, 0] < 49.5) & (pts[:, 1] > 10.5) & (pts[:, 1] < 49.5)
    assert v.plotter.actors["context"] is not old and not inside.any()


def test_drag_moves_handles_in_place(app, window):
    from shapely.geometry import box

    from volcalc.gui.app import TAB_MAP, VolumeItem

    w = window
    w.tabs.setCurrentIndex(TAB_MAP)
    _pump(app)
    w._add_item(VolumeItem("A", box(20, 20, 40, 40)), compute=False)
    _pump(app, 10)
    v = w.view3d
    v.reset_view((0, 0, 100, 100))
    w._select_row(0)
    _pump(app, 10)
    z = w.surface.z
    assert v._zstats() == pytest.approx((np.nanmin(z), np.nanmax(z), np.nanmean(z)))
    h = w.map.edit_handles()
    px, py = v._to_display(h["xy"][:1])[0]
    assert v._start_vertex_drag(px, py)
    a = v.plotter.actors["edit_vertices"]
    tx, ty = v._to_display(np.array([[22.0, 22.0]]))[0]
    v._drag_vertex_to(tx, ty)
    assert v.plotter.actors["edit_vertices"] is a  # moved, not rebuilt
    xy = a.mapper.dataset.points[:, :2] + v.origin[:2]
    assert np.hypot(*(xy - [22, 22]).T).min() < 1.5
    v._end_vertex_drag()
    _pump(app, 10)
