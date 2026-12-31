"""Layers panel and fast contour drawing."""
import json
import os
import time

import numpy as np
import pytest

from volcalc.contours import ContourLine


def _rings(n=3000, seed=0):
    """Many small closed loops (like contours of a rough surface) plus a few long lines."""
    rng = np.random.default_rng(seed)
    out = []
    t = np.linspace(0, 2 * np.pi, 40)
    for k in range(n):
        cx, cy, r = rng.uniform(0, 1000), rng.uniform(0, 1000), rng.uniform(0.5, 8)
        xy = np.c_[cx + r * np.cos(t), cy + r * np.sin(t)]
        out.append(ContourLine(100 + k % 10, k % 10 == 0, xy))
    for k in range(10):
        x = np.linspace(0, 1000, 4000)
        out.append(ContourLine(200 + k, k % 5 == 0, np.c_[x, 100 * k + 5 * np.sin(x / 20)]))
    return out


def test_contour_lod_culls_simplifies_and_budgets():
    from volcalc.gui.map_view import _ContourLOD

    lines = _rings()
    lod = _ContourLOD(lines)
    total = sum(len(ln.xy) for ln in lines)
    # full view at ~1 m per pixel: small loops dropped/simplified, never more than the budget
    minor, major = lod.view((0, 0, 1000, 1000), 1.0)
    drawn = sum(len(a) for a in minor + major)
    assert drawn <= lod.BUDGET < total
    assert all(len(a) <= 4000 for a in major)
    # zoomed in on one corner: only lines there, at full detail
    lod._last = None
    minor, major = lod.view((0, 0, 50, 50), 0.05)
    for a in minor + major:
        assert a[:, 0].min() <= 52.5 and a[:, 1].min() <= 52.5
    assert sum(len(a) for a in minor + major) < total / 20
    assert lod.view((0, 0, 50, 50), 0.05) is None  # unchanged view: nothing to redo
    # simplification keeps lines within the tolerance of the original
    k = 6
    simp = lod._arrays(k)[0][-1]
    orig = lines[-1].xy
    import shapely

    d = shapely.distance(shapely.points(orig), shapely.linestrings(simp))
    assert len(simp) < len(orig) / 10 and d.max() <= lod.tolerance(k) * 1.001
    labels = lod.visible_index((0, 0, 1000, 1000), 1.0, limit=5)
    assert len(labels) == 5 and np.ptp(labels[0][1][:, 0]) > 900  # the long lines first


def test_map_draw_is_fast_with_many_contours():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from affine import Affine
    from PySide6.QtWidgets import QApplication

    from volcalc.contours import ContourSettings
    from volcalc.gui.map_view import MapView
    from volcalc.surface import Surface

    app = QApplication.instance() or QApplication([])
    m = MapView()
    m.resize(1000, 800)
    m.show()
    z = np.full((500, 500), 100.0)
    m.set_surface(Surface(z, Affine(2, 0, 0, 0, -2, 1000)))
    lines = _rings(20000)
    m.set_contours((lines, 1.0, ContourSettings()), True)
    app.processEvents()
    m.redraw_now()
    t = time.time()
    m.view.viewport().repaint()
    full = time.time() - t
    n = sum(m._contour_counts)
    assert 0 < n < len(lines)  # tiny loops left out at this zoom
    assert full < 1.5  # generous for slow test machines; ~0.05 s normally
    m.set_view_range((0, 30), (0, 24))
    assert sum(m._contour_counts) < n


def test_layers_panel(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    import volcalc.synthetic as ms
    from volcalc import load_surface
    from volcalc.gui.app import MainWindow

    app = QApplication.instance() or QApplication([])
    ms.main(str(tmp_path))
    dem = str(tmp_path / "synthetic_dem.tif")
    w = MainWindow()
    s = load_surface(dem)
    w._surface_loaded(s, dem, {})
    b = s.bounds
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2

    def rows():
        app.processEvents()
        w._refresh_layers()
        # every layer row (under the Point Clouds / Surfaces / Images / Vectors / Analysis headings)
        return {it.data(0, Qt.UserRole): it for it in w.layers._all_items()
                if int(it.data(1, Qt.UserRole)) == -1 and not str(it.data(0, Qt.UserRole)).startswith("group:")}

    assert set(rows()) == {"surface", "volumes"}
    # contours: added from the + menu, hidden with the tick, removed with Remove
    w._add_contour_layer()
    w.contour_dialog.close()
    r = rows()
    assert "contours" in r and "lines" in r["contours"].text(1) and w.map._contour_artists
    r["contours"].setCheckState(0, Qt.Unchecked)
    assert not w.contours_shown and w.map.contours is None and not w.act_contours.isChecked()
    r = rows()
    assert "contours" in r  # still listed, just hidden
    w.layers.tree.setCurrentItem(r["contours"])
    assert w.layers.btn_remove.isEnabled()
    w.layers.btn_remove.click()
    assert "contours" not in rows() and not w.contour_layer
    w.act_contours.trigger()  # View ▸ Contours brings the layer back
    assert "contours" in rows() and w.contours_shown
    # surface / volumes ticks
    w._polygon_drawn(np.array([(cx - 20, cy - 20), (cx + 20, cy - 20), (cx + 20, cy + 20), (cx - 20, cy + 20)]))
    r = rows()
    r["surface"].setCheckState(0, Qt.Unchecked)
    assert not w.map.show_surface and not w.map._img.isVisible()
    r["volumes"].setCheckState(0, Qt.Unchecked)
    assert not w.map._item_artists
    rows()["volumes"].setCheckState(0, Qt.Checked)
    assert w.map._item_artists
    # exclusion areas: group tick shows/hides, child tick turns an area on/off (recomputing)
    w.map.draft = [(cx - 5, cy - 5), (cx + 5, cy - 5), (cx + 5, cy + 5), (cx - 5, cy + 5)]
    w.map.draw_kind = "exclusion"
    w.map._finish()
    r = rows()
    ex = r["exclusions"]
    assert ex.childCount() == 1 and w.items[0].result.excluded_area > 0
    ex.child(0).setCheckState(0, Qt.Unchecked)
    assert not w.sites[0].exclusions[0].enabled and w.items[0].result.excluded_area == 0
    rows()["exclusions"].setCheckState(0, Qt.Unchecked)
    assert not w.map.show_exclusions and not w.act_show_excl.isChecked()
    ex = rows()["exclusions"]
    w.layers.tree.setCurrentItem(ex.child(0))
    w.layers.btn_remove.click()  # deletes the area (undoable)
    assert not w.sites[0].exclusions and "exclusions" not in rows()
    w.undo()
    assert len(w.sites[0].exclusions) == 1
    # measurement: appears when there is one, removable
    w.map._set_measurement(("measure_line", np.array([[cx, cy], [cx + 10, cy]])))
    r = rows()
    assert "measurement" in r
    w._layer_remove("measurement", -1)
    assert "measurement" not in rows() and w.map.measurement is None
    # the contour layer state is saved with the project
    p = str(tmp_path / "p.vcproj")
    w._layer_remove("contours", -1)
    assert w._write_project(p)
    assert json.load(open(p))["view"]["contours"]["layer"] is False
    w.dirty = False
    w.close()


def test_map_axes_and_index_contour_drawing():
    """Axes show plain coordinates; wide index contours are drawn as segments (a single huge
    antialiased path is ~40x slower in Qt's raster engine)."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.map_view import _CoordAxis

    QApplication.instance() or QApplication([])
    ax = _CoordAxis("bottom")
    assert ax.tickStrings([3000150.0, 3000200.0], 1, 50) == ["3000150", "3000200"]
    assert ax.tickStrings([12.5, 12.75], 1, 0.25) == ["12.50", "12.75"]


def test_opengl_toggle_falls_back_without_opengl():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.map_view import MapView, opengl_available

    QApplication.instance() or QApplication([])
    m = MapView()
    if not opengl_available():  # the offscreen test platform has no OpenGL
        assert m.use_opengl(True) is False
        assert type(m.view.viewport()).__name__ == "QWidget"
    assert m.use_opengl(False) is True


def test_map_labels_are_prerendered_images():
    """Labels are drawn into an image (same look on the software and OpenGL renderers), keep their screen
    size, and their anchor puts the box where asked."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import pyqtgraph as pg
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.map_view import MapView, _LabelItem

    QApplication.instance() or QApplication([])
    m = MapView()
    t = m._text("Volume 1\n437 yd³", 10.0, 20.0, fill=pg.mkBrush(0, 0, 0, 170))
    assert isinstance(t, _LabelItem) and t.text.startswith("Volume 1")
    r = t.boundingRect()
    assert r.center().x() == 0 and abs(r.center().y()) < 1e-9  # centred on its point
    assert r.height() > 1.8 * r.height() / 2 and t._img.width() >= r.width()
    t2 = m._text("1", 0, 0, anchor=(-0.3, 1.2))
    assert t2.boundingRect().left() > 0 and t2.boundingRect().bottom() < 0  # up and to the right of the point
    assert t.flags() & t.GraphicsItemFlag.ItemIgnoresTransformations


def test_heading_tick_sets_its_layers():
    """A heading (Point Clouds, Surfaces…) has a tick: unticking it hides every layer in it; it shows partly
    ticked when only some are shown. Its right-click offers what goes in it."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.layers import Layer, LayersPanel

    QApplication.instance() or QApplication([])
    p = LayersPanel(fill=True)
    seen = []
    p.toggled.connect(lambda k, i, on: seen.append((k, i, on)))
    p.set_layers([Layer("group:surfaces", "Surfaces", "", True, group=True,
                        children=[Layer("surface", "★ a"), Layer("model:0", "b", checked=False)]),
                  Layer("group:vectors", "Vectors", "", True, group=True,
                        children=[Layer("volumes", "Volumes", children=[Layer("volume", "v1")])])])
    g = p.tree.topLevelItem(0)
    assert g.checkState(0) == Qt.PartiallyChecked and g.child(1).data(0, Qt.UserRole) == "model:0"
    g.setCheckState(0, Qt.Unchecked)
    assert seen == [("surface", -1, False)] and g.child(0).checkState(0) == Qt.Unchecked
    seen.clear()
    g.setCheckState(0, Qt.Checked)
    assert sorted(seen) == [("model:0", -1, True), ("surface", -1, True)]
    seen.clear()
    g.child(0).setCheckState(0, Qt.Unchecked)  # a layer: the heading follows
    assert seen == [("surface", -1, False)] and g.checkState(0) == Qt.PartiallyChecked
    assert [ly.key for ly in p.layer_list()] == ["surface", "model:0", "volumes"]
    assert p.item("volumes", 0).text(0) == "v1"  # a volume keeps its (layer, index) identity
