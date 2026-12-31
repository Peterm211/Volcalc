"""One viewer: 2D / 3D switch, and every drawing tool working in the 3D view too.
Run: pytest -q tests"""
import os
import time

import numpy as np
import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from test_pcedit import _cloud  # noqa: E402


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _pump(app, n=5):
    for _ in range(n):
        app.processEvents()
        time.sleep(0.01)


def _wait(app, cond, timeout=60):
    t0 = time.time()
    while not cond() and time.time() - t0 < timeout:
        app.processEvents()
        time.sleep(0.02)
    _pump(app)
    assert cond()


def _pt(w, x, y):
    return np.array([x, y, float(w.surface.sample_fast([x], [y])[0])])


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    from volcalc.gui.app import TAB_3D, MainWindow

    src = str(tmp_path / "c.laz")
    _cloud(src)
    w = MainWindow()
    w.resize(1200, 800)
    w.show()
    w.open_surface(src, kwargs={"resolution": 1.0, "exclude_classes": []}, target="replace")
    _wait(app, lambda: not w._loading and w.surface is not None)
    w.tabs.setCurrentIndex(TAB_3D)
    _pump(app)
    if w.view3d is None or not w.view3d.ok:
        w.dirty = False
        w.close()
        pytest.skip("no 3D view here")
    yield w
    w.dirty = False
    w.close()


def test_one_viewer_switch(app, window):
    from volcalc.gui.app import TAB_3D, TAB_HOME, TAB_MAP

    w = window
    assert w.tabs.tabs.count() == 2 and w.tabs.tabs.tabText(1) == "Viewer"
    assert w.tabs.currentIndex() == TAB_3D and w.tabs.btn["3d"].isChecked()
    w.tabs.btn["2d"].click()
    assert w.tabs.currentIndex() == TAB_MAP and w.tabs.stack.currentWidget() is w.view3d_host  # the same scene
    assert w.view3d.view_mode == "2d"
    cam = w.view3d.plotter.renderer.GetActiveCamera()
    assert cam.GetParallelProjection() and abs(cam.GetViewUp()[1] - 1) < 1e-6  # straight down, north up
    w.tabs.toggle_mode()  # F3
    assert w.tabs.currentIndex() == TAB_3D and not cam.GetParallelProjection()
    w.tabs.setCurrentIndex(TAB_HOME)
    w._leave_home()
    assert w.tabs.currentIndex() == TAB_3D  # back to the viewer as it was left
    assert w.layers_dock.isVisible() and w.results_dock.isVisible()


def test_tools_in_3d(app, window):
    w = window
    st = w.sites[w.active]
    # volume
    w.new_volume()
    v = w.view3d
    assert v.drawing and v.draw_kind == "volume" and not w.map.drawing
    for x, y in ((30, 30), (60, 30), (60, 60), (30, 60)):
        v.add_point(_pt(w, x, y))
    v._finish()
    assert len(w.items) == 1 and not v.drawing
    # exclusion area
    w.new_exclusion()
    assert v.drawing and v.draw_kind == "exclusion"
    for x, y in ((40, 40), (50, 40), (50, 50)):
        v.add_point(_pt(w, x, y))
    v._finish()
    _pump(app, 10)
    assert len(st.exclusions) == 1
    keys = [o["key"] for o in v._overlays]
    assert "exclusion" in keys  # drawn on the terrain in 3D too
    # cross-section
    w.new_section()
    assert v.draw_kind == "section"
    v.add_point(_pt(w, 10, 50))
    v.add_point(_pt(w, 90, 50))
    v._finish()
    _pump(app, 10)
    assert len(st.sections) == 1 and "section" in [o["key"] for o in v._overlays]
    # measuring stays on for the next measurement
    w.act_measure.trigger()
    assert v.drawing and v.draw_kind == "measure_line" and v.continuous
    v.add_point(_pt(w, 10, 10))
    v.add_point(_pt(w, 40, 50))
    v._finish()
    _pump(app, 10)
    assert v.drawing  # ready for the next one
    kind, pts = w.map.measurement
    assert kind == "measure_line" and np.allclose(pts, [[10, 10], [40, 50]])
    assert "measurement" in [o["key"] for o in v._overlays]
    w.measure_dock.close()
    _pump(app)
    assert not v.drawing


def test_select_points_on_the_screen(app, window):
    """Edit Points draws a shape anywhere on the screen; every point inside it, through the whole depth, is
    selected (pink) and Delete deletes them."""
    w = window
    v = w.view3d
    w.tabs.btn["2d"].click()  # looking straight down: the shape is a footprint
    _pump(app)
    w.select_points()
    assert v.drawing and v.draw_kind == "lasso"
    r0 = v.screen_region([[0, 0], [1, 0], [0, 1]])
    z = 104.0
    corners, _front = r0.to_display([39, 51, 51, 39], [39, 39, 51, 51], [z] * 4)
    for x, y in corners:
        v.click(x, y)  # display pixels: anywhere, not only on the points
    assert len(v._lasso) == 4
    v._finish()
    assert not v.drawing and w._psel is not None and w._psel.region is not None
    assert "selected_points" in v.plotter.actors
    w._viewer_key("Delete")
    st = w.sites[w.active]
    _wait(app, lambda: w._pe_task is None and st.point_edits)
    pe = next(iter(st.point_edits.values()))
    assert 2_000 < pe.n_deleted < 2_000 + 0.03 * 40_000  # the machine and the ground under it
    assert "selected_points" not in v.plotter.actors
    xyz = w.surface.display_xyz
    inside = (xyz[:, 0] > 39.5) & (xyz[:, 0] < 50.5) & (xyz[:, 1] > 39.5) & (xyz[:, 1] < 50.5)
    assert not inside.any()
    w.undo()
    assert pe.n_deleted == 0


def test_tool_carries_on_across_the_switch(app, window):
    from volcalc.gui.app import TAB_3D, TAB_MAP

    w = window
    w.new_exclusion()
    v = w.view3d
    v.add_point(_pt(w, 40, 40))
    w.tabs.setCurrentIndex(TAB_MAP)
    _pump(app, 5)
    assert v.drawing and v.draw_kind == "exclusion" and len(v.draft) == 1 and not w.map.drawing
    v.add_point(_pt(w, 50, 40))
    w.tabs.setCurrentIndex(TAB_3D)
    _pump(app, 5)
    assert v.drawing and len(v.draft) == 2
    v.cancel_drawing()


def test_layers_match_the_scene(app, window):
    w = window
    v = w.view3d
    w._layer_toggled("pointcloud", -1, False)
    assert not v.plotter.actors["context"].GetVisibility()
    w._layer_toggled("pointcloud", -1, True)
    assert v.plotter.actors["context"].GetVisibility()
    assert [im["key"] for im in v._images] == ["surface"]
    w._layer_toggled("surface", -1, False)
    _pump(app, 10)
    assert "surface" not in [im["key"] for im in v._images]
    w._layer_toggled("surface", -1, True)
    _pump(app, 10)
    assert [im["key"] for im in v._images] == ["surface"]


def test_edit_outlines_in_the_scene(app, window):
    """Vertex handles of the selected volume: drag one (2D), click a volume to select it."""
    from volcalc.gui.app import TAB_MAP, VolumeItem
    from shapely.geometry import box

    w = window
    w.tabs.setCurrentIndex(TAB_MAP)
    _pump(app)
    w._add_item(VolumeItem("A", box(20, 20, 40, 40)), compute=False)
    w._add_item(VolumeItem("B", box(60, 60, 80, 80)), compute=False)
    _pump(app, 10)
    v = w.view3d
    v.reset_view((0, 0, 100, 100))
    w._select_row(0)
    _pump(app, 10)
    h = w.map.edit_handles()
    assert h is not None and len(h["xy"]) == 4
    assert "edit_vertices" in v.plotter.actors
    # the vertex at (40, 40) seen on screen
    k = int(np.argmin(np.hypot(*(h["xy"] - [40, 40]).T)))
    px, py = v._to_display(h["xy"][k:k + 1])[0]
    assert v._handle_at(px, py) == ("vertex", k)
    moved = []
    w.map.vertexMoved.connect(moved.append)
    assert v._start_vertex_drag(px, py)
    tx, ty = v._to_display(np.array([[45.0, 45.0]]))[0]
    v._drag_vertex_to(tx, ty)
    v._vdrag and v._end_vertex_drag()
    _pump(app, 10)
    xy = np.asarray(w.items[0].polygon.exterior.coords)[:-1]
    assert np.allclose(xy[k], [45, 45], atol=1.5) and moved == [0]
    # clicking inside the other volume selects it
    cx, cy = v._to_display(np.array([[70.0, 70.0]]))[0]
    v._plain_click(cx, cy, "left", False)
    _pump(app, 5)
    assert w.selected_rows() == [1]


def test_surface_symbology_dialog(app, window):
    w = window
    w.surface_symbology()
    d = w._sym_dialog
    d.mode.setCurrentIndex(d.mode.findData("elevation"))
    _pump(app, 10)
    assert w.map.symbology()["mode"] == "elevation" and d.palette.isEnabled()
    d.palette.setCurrentIndex(d.palette.findData("turbo"))
    _pump(app, 10)
    assert w.map.symbology()["palettes"]["elevation"] == "turbo"
    assert w.view3d.legend.isVisibleTo(w.view3d)  # the ramp in the viewer's bar
    d.mode.setCurrentIndex(d.mode.findData("hillshade"))  # the default again (it is remembered for new sites)
    _pump(app, 5)
    d.hide()


def test_classic_map_option(app, window):
    from volcalc.gui.app import TAB_MAP

    w = window
    w.tabs.setCurrentIndex(TAB_MAP)
    w.act_classic.setChecked(True)
    _pump(app, 5)
    assert w.tabs.stack.currentWidget() is w.map and not w._in_3d()
    w.new_exclusion()
    assert w.map.drawing and not w.view3d.drawing  # the tools go to the classic map
    w.map.cancel_drawing()
    w.act_classic.setChecked(False)
    _pump(app, 5)
    assert w.tabs.stack.currentWidget() is w.view3d_host and w._in_3d()


def test_vertex_edit_redraws_only_that_volume(app, window):
    """Moving a vertex recomputes that volume and redraws it alone: the scene isn't rebuilt, one render."""
    from shapely.geometry import box

    from volcalc.gui.app import VolumeItem

    w = window
    w._add_item(VolumeItem("A", box(20, 20, 40, 40)))
    w._add_item(VolumeItem("B", box(60, 60, 80, 80)))
    w.compute_all(quiet=True)
    _pump(app, 10)
    v = w.view3d
    calls = {"scene": 0, "render": 0}
    real_scene, real_render = v.set_scene, v.plotter.render
    v.set_scene = lambda *a, **k: (calls.__setitem__("scene", calls["scene"] + 1), real_scene(*a, **k))[1]
    v.plotter.render = lambda *a, **k: (calls.__setitem__("render", calls["render"] + 1), real_render(*a, **k))[1]
    before = w.items[0].result.net
    w.items[0].polygon = box(20, 20, 45, 45)
    w._vertex_moved(0)
    _pump(app, 20)
    assert calls["scene"] == 0 and 1 <= calls["render"] <= 2
    assert w.items[0].result.net != before and "line0" in v.plotter.actors and "line1" in v.plotter.actors
    v.set_scene, v.plotter.render = real_scene, real_render


def test_single_volume_edits_keep_the_scene(app, window, monkeypatch):
    """Settings, display, name, visibility, material and undo / redo of one volume redraw that volume alone;
    adding or deleting a volume still rebuilds the scene."""
    from dataclasses import replace

    from shapely.geometry import box

    import volcalc.gui.app as A
    from volcalc.gui.app import VolumeItem

    w = window
    for k in range(3):
        w._add_item(VolumeItem(f"V{k}", box(10 + 30 * k, 20, 30 + 30 * k, 40)))
    w.compute_all(quiet=True)
    _pump(app, 10)
    v = w.view3d
    n = {"scene": 0, "upd": 0}
    real_scene, real_upd = v.set_scene, v.update_volume
    v.set_scene = lambda *a, **k: (n.__setitem__("scene", n["scene"] + 1), real_scene(*a, **k))[1]
    v.update_volume = lambda *a, **k: (n.__setitem__("upd", n["upd"] + 1), real_upd(*a, **k))[1]

    class Dlg:
        Accepted = 1
        want = None

        def __init__(self, name, s, d, *a, **k):
            self._n, self._s, self._d = name, s, d

        def exec(self):
            return 1

        def name(self):
            return self._n

        def values(self):
            return Dlg.want(self._s, self._d)

    monkeypatch.setattr(A, "VolumeSettingsDialog", Dlg)
    w._select_row(1)
    Dlg.want = lambda s, d: (s, replace(d, line_color="#ff00ff"))
    w.edit_settings()
    Dlg.want = lambda s, d: (replace(s, base=A.BaseMethod.LOWEST), d)
    before = w.items[1].result.net
    w.edit_settings()
    assert w.items[1].result.net != before
    w._apply_rename(1, "Renamed")
    w.list.item(2).setCheckState(A.Qt.Unchecked)
    assert not w.items[2].visible
    w._checkpoint("Move vertex")
    poly0 = w.items[0].polygon
    w.items[0].polygon = box(10, 20, 35, 45)
    w._vertex_moved(0)
    moved = w.items[0].result.net
    w.undo()
    assert w.items[0].polygon.equals(poly0) and w.items[0].result.net != moved
    w.redo()
    assert w.items[0].result.net == moved
    _pump(app, 10)
    assert n["scene"] == 0 and n["upd"] >= 6
    assert all(f"line{k}" in v.plotter.actors for k in (0, 1)) and "line2" not in v.plotter.actors
    w._add_item(VolumeItem("V3", box(10, 60, 30, 80)), compute=True)  # the list changed: rebuilt
    _pump(app, 10)
    assert n["scene"] == 1
    v.set_scene, v.update_volume = real_scene, real_upd
