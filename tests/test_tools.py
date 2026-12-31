"""Measure tool, contours and exclusion areas."""
import json
import math
import os
import time

import numpy as np
import pytest
from affine import Affine
from shapely.geometry import Polygon, box

from volcalc.contours import ContourSettings, auto_interval, export_contours, generate, label_points
from volcalc.exclusions import ExclusionArea, apply_exclusions, raw_of
from volcalc.measure import measure_area, measure_line, spot, z_to_xy_factor
from volcalc.surface import Surface
from volcalc.volume import compute_volume


def plane(n=200, res=0.5, slope=0.1, bump=None):
    """z = 100 + slope * x on an n×n grid of res-sized cells from (0, 0); bump = (x0, y0, x1, y1, height)."""
    xs = (np.arange(n) + 0.5) * res
    ys = n * res - (np.arange(n) + 0.5) * res
    X, Y = np.meshgrid(xs, ys)
    z = 100 + slope * X
    if bump:
        x0, y0, x1, y1, h = bump
        z = z + h * ((X > x0) & (X < x1) & (Y > y0) & (Y < y1))
    return Surface(z, Affine(res, 0, 0, 0, -res, n * res))


# ---------------------------------------------------------------- measure
def test_measure_line_on_a_plane():
    s = plane()
    m = measure_line(s, [(10, 50), (60, 50), (60, 90)])
    assert m.horizontal == pytest.approx(90)
    assert m.surface_length == pytest.approx(50 * math.sqrt(1.01) + 40, rel=1e-6)
    assert m.dz == pytest.approx(5.0) and m.grade_pct == pytest.approx(5.0 / math.hypot(50, 40) * 100)
    assert m.slope_distance == pytest.approx(math.hypot(math.hypot(50, 40), 5))
    assert [round(sg["azimuth"]) for sg in m.segments] == [90, 0]
    assert m.segments[0]["grade_pct"] == pytest.approx(10) and not m.incomplete
    # the edge of the grid still has an elevation; off the surface it doesn't
    assert np.isfinite(measure_line(s, [(0, 50), (100, 50)]).dz)
    assert measure_line(s, [(-20, 50), (50, 50)]).incomplete


def test_measure_units_and_area():
    s = plane()
    f = 0.3048  # heights in feet, horizontal in metres
    m = measure_line(s, [(10, 50), (60, 50)], z_to_xy=f)
    assert m.surface_length == pytest.approx(50 * math.sqrt(1 + (0.1 * f) ** 2), rel=1e-6)
    a = measure_area(s, [(20, 20), (70, 20), (70, 60), (20, 60)])
    assert a.area == pytest.approx(2000) and a.perimeter == pytest.approx(180)
    assert a.surface_area == pytest.approx(2000 * math.sqrt(1.01), rel=2e-3)
    assert a.z_mean == pytest.approx(100 + 0.1 * 45, abs=0.02) and a.coverage_pct == pytest.approx(100)
    half_off = measure_area(s, [(80, 20), (140, 20), (140, 60), (80, 60)])
    assert half_off.coverage_pct == pytest.approx(100 / 3, abs=1)
    pts = spot(s, [(10, 10), (50, 10)])
    assert pts[:, 2] == pytest.approx([101, 105])

    class U:
        xy_to_m, z_to_m = 1.0, 0.3048
    assert z_to_xy_factor(U) == pytest.approx(0.3048)
    U.xy_to_m = float("nan")
    assert z_to_xy_factor(U) == 1.0


# ---------------------------------------------------------------- contours
def test_contours_on_a_plane(tmp_path):
    s = plane()  # 100 .. 110 over x = 0 .. 100
    lines, iv = generate(s, ContourSettings(interval=1, index_every=5, smoothing="none"))
    assert iv == 1
    levels = sorted({ln.level for ln in lines})
    assert levels == [float(k) for k in range(101, 110)]
    for ln in lines:  # a contour of z = 100 + 0.1 x is the line x = 10 (z - 100)
        assert np.allclose(ln.xy[:, 0], 10 * (ln.level - 100), atol=1e-6)
        assert ln.index == (int(ln.level) % 5 == 0)
    assert auto_interval(s.z) in (0.25, 0.5)
    clipped, _ = generate(s, ContourSettings(interval=1), clip=box(0, 0, 55, 100))
    assert max(ln.level for ln in clipped) == 105
    lp = label_points(lines, spacing=20)
    assert lp and all(abs(a) == pytest.approx(90) for _x, _y, a, _l in lp)
    st = ContourSettings.from_dict({"interval": 2, "smoothing": "bogus", "nope": 1})
    assert st.interval == 2 and st.smoothing == "light"
    with pytest.raises(ValueError):
        generate(s, ContourSettings(interval=1e-5))


def test_contour_export(tmp_path):
    import ezdxf
    import pyogrio

    s = plane()
    lines, iv = generate(s, ContourSettings(interval=1, smoothing="none"))
    export_contours(str(tmp_path / "c.dxf"), lines, iv, labels=True, z_unit="m")
    doc = ezdxf.readfile(str(tmp_path / "c.dxf"))
    layers = [e.dxf.layer for e in doc.modelspace()]
    assert layers.count("C-TOPO-MAJR") == 1 and layers.count("C-TOPO-MINR") == 8 and "C-TOPO-TEXT" in layers
    pl = next(e for e in doc.modelspace() if e.dxftype() == "LWPOLYLINE")
    assert pl.dxf.elevation in [float(k) for k in range(101, 110)]
    for ext in ("gpkg", "shp", "geojson"):
        p = str(tmp_path / f"c.{ext}")
        export_contours(p, lines, iv, z_unit="m")
        export_contours(p, lines, iv, z_unit="m")  # overwriting works
        df = pyogrio.read_dataframe(p) if hasattr(pyogrio, "read_dataframe") and _has_gpd() else None
        info = pyogrio.read_info(p)
        assert info["features"] == len(lines) and list(info["fields"])[:2] == ["elev", "type"]
    with pytest.raises(ValueError):
        export_contours(str(tmp_path / "e.dxf"), [], 1)


def _has_gpd():
    try:
        import geopandas  # noqa: F401
        return True
    except ImportError:
        return False


# ---------------------------------------------------------------- exclusion areas
def test_exclusion_removes_an_object():
    truck = (40, 40, 46, 44, 3.0)
    s = plane(bump=truck)
    clean = plane()
    area = ExclusionArea("Truck", box(39, 39, 47, 45))
    e = apply_exclusions(s, [area])
    assert raw_of(e) is s and e.raw is s and raw_of(s) is s
    assert np.nanmax(np.abs(e.z - clean.z)) < 1e-6  # interpolated back onto the plane
    assert e.filled_mask.sum() == e.excluded.sum() > 0
    assert apply_exclusions(e, [ExclusionArea("off", box(39, 39, 47, 45), enabled=False)]) is s
    poly = box(30, 30, 60, 60)
    r_raw = compute_volume(s, poly)
    r_ex = compute_volume(e, poly)
    assert r_raw.net == pytest.approx(6 * 4 * 3, rel=0.05)  # the truck is "material" without the exclusion
    assert abs(r_ex.net) < 0.5 and r_ex.excluded_area == pytest.approx(8 * 6)
    assert "Excluded areas" in r_ex.summary()
    d = area.to_dict()
    assert ExclusionArea.from_dict(json.loads(json.dumps(d))).polygon.equals(area.polygon)


def test_exclusion_drops_3d_points(tmp_path):
    import volcalc.synthetic as ms
    from volcalc import load_surface

    ms.main(str(tmp_path))
    s = load_surface(str(tmp_path / "synthetic_piles.laz"), resolution=1.0)
    b = s.bounds
    zone = box(b[0], b[1], (b[0] + b[2]) / 2, b[3])
    e = apply_exclusions(s, [ExclusionArea("half", zone)])
    assert len(e.display_xyz) < 0.6 * len(s.display_xyz)
    assert len(e.display_xyz) == len(e.display_intensity) == len(e.display_class)
    assert (e.display_xyz[:, 0] >= (b[0] + b[2]) / 2 - 1e-6).all()


def test_project_and_cli(tmp_path):
    import volcalc.synthetic as ms
    from volcalc.cli import main
    from volcalc.project import Project, Site, load_project, save_project

    ms.main(str(tmp_path))
    dem = str(tmp_path / "synthetic_dem.tif")
    area = ExclusionArea("Loader", Polygon([(0, 0), (1, 0), (1, 1)]), enabled=False)
    p = str(tmp_path / "x.vcproj")
    save_project(p, Project(sites=[Site(name="A", surface_path=dem, exclusions=[area])]))
    st = load_project(p).sites[0]
    assert [a.name for a in st.exclusions] == ["Loader"] and st.exclusions[0].enabled is False
    # CLI: --exclude on compute, and the contours command
    from volcalc import load_surface

    s = load_surface(dem)
    b = s.bounds
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    poly = box(cx - 30, cy - 30, cx + 30, cy + 30)
    excl = box(cx - 5, cy - 5, cx + 5, cy + 5)
    for name, g in (("polys.geojson", poly), ("ex.geojson", excl)):
        with open(tmp_path / name, "w") as f:
            json.dump({"type": "FeatureCollection", "features": [
                {"type": "Feature", "properties": {"name": "P"}, "geometry": g.__geo_interface__}]}, f)
    out = tmp_path / "r.json"
    main(["compute", dem, "--polygons", str(tmp_path / "polys.geojson"), "--exclude", str(tmp_path / "ex.geojson"),
          "--out-json", str(out), "-q"])
    rec = json.load(open(out))["results"][0]
    assert rec["excluded_area"] == pytest.approx(100, rel=1e-6)
    main(["contours", dem, str(tmp_path / "c.gpkg"), "--interval", "1", "--clip", str(tmp_path / "polys.geojson"),
          "-q"])
    import pyogrio

    assert pyogrio.read_info(str(tmp_path / "c.gpkg"))["features"] > 0


# ---------------------------------------------------------------- GUI
def _window():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.app import MainWindow

    app = QApplication.instance() or QApplication([])
    return app, MainWindow()


def test_gui_measure(monkeypatch):
    monkeypatch.setenv("VOLCALC_NO_3D", "1")  # the classic 2D map (where the 3D engine is not available)
    app, w = _window()
    s = plane()
    w._surface_loaded(s, "plane.tif", {})
    w.act_measure.trigger()
    assert w.measure_dock.isVisibleTo(w) and w.map.measuring and w.map.draw_kind == "measure_line"
    m = w.map
    m.draft = [(10, 50), (60, 50), (60, 50)]  # a double-click repeats the last point
    m._finish()
    assert m.drawing and m.measurement[0] == "measure_line" and len(m.measurement[1]) == 2
    rows = dict(w.measure_panel.rows)
    assert rows["Horizontal distance"].startswith("50.00")
    w.measure_panel.buttons["measure_area"].click()
    assert m.draw_kind == "measure_area" and m.measurement is None
    m.draft = [(20, 20), (70, 20), (70, 60), (20, 60)]
    m._finish()
    assert dict(w.measure_panel.rows)["Area (2D)"].startswith("2,000.00")
    w.measure_panel.buttons["measure_point"].click()
    m.draft = [(10, 10)]
    m.measureChanged.emit("measure_point", np.array(m.draft), False)
    assert dict(w.measure_panel.rows)["Point 1"].endswith("101.000 unit")
    m.cancel_drawing()  # Esc
    assert not m.measuring and w.measure_panel.current_kind() == ""
    w.new_volume()
    assert m.drawing and m.draw_kind == "volume"
    m.cancel_drawing()
    w.measure_dock.close()
    w.dirty = False
    w.close()


def test_gui_exclusions_and_contours(tmp_path, monkeypatch):
    monkeypatch.setenv("VOLCALC_NO_3D", "1")  # the classic 2D map (where the 3D engine is not available)
    from volcalc.gui.prefs import settings as _prefs

    app, w = _window()
    s = plane(bump=(40, 40, 46, 44, 3.0))
    import rasterio

    dem = str(tmp_path / "bump.tif")
    with rasterio.open(dem, "w", driver="GTiff", height=s.z.shape[0], width=s.z.shape[1], count=1, dtype="float64",
                       transform=s.transform) as ds:
        ds.write(s.z, 1)
    from volcalc import load_surface

    s = load_surface(dem)
    w._surface_loaded(s, dem, {})
    w._polygon_drawn(np.array([(30, 30), (60, 30), (60, 60), (30, 60)]))
    v0 = w.items[0].result.net
    w.new_exclusion()
    assert w.map.draw_kind == "exclusion"
    w.map.draft = [(39, 39), (47, 39), (47, 45), (39, 45)]
    w.map._finish()
    assert not w.map.drawing and len(w.sites[0].exclusions) == 1
    assert abs(w.items[0].result.net) < 0.5 < v0 and w.items[0].result.excluded_area > 0
    assert w.surface.raw is s and w.map.surface is w.surface
    w._exclusion_action(0, "toggle")  # off: the object counts again
    assert w.items[0].result.net == pytest.approx(v0) and w.surface is s
    w.undo()
    assert w.sites[0].exclusions[0].enabled and abs(w.items[0].result.net) < 0.5
    # contours shown, saved with the project
    w.act_contours.trigger()
    assert w.map.contours is not None and w.map._contour_artists
    w._contours_applied(ContourSettings(interval=0.5, index_every=4), True)
    assert w.map.contours[1] == 0.5
    w.export_contours  # (file dialog not exercised here)
    p = str(tmp_path / "p.vcproj")
    assert w._write_project(p)
    doc = json.load(open(p))
    assert doc["sites"][0]["exclusions"][0]["name"] == "Exclusion 1"
    assert doc["view"]["contours"]["interval"] == 0.5 and doc["view"]["contours"]["show"] is True
    cache = [f for f in os.listdir(tmp_path) if f.endswith(".vccache")]
    if cache:  # the cache holds the surface as loaded, not with the exclusion applied
        from volcalc.cache import load_surface_cache

        assert np.nanmax(load_surface_cache(str(tmp_path / cache[0])).z) == pytest.approx(np.nanmax(s.z))
    w._exclusion_action(0, "delete")
    assert not w.sites[0].exclusions
    w.dirty = False
    w.close()
    w2 = __import__("volcalc.gui.app", fromlist=["MainWindow"]).MainWindow()
    w2.open_project(p)
    t0 = time.time()
    while (w2._loading or w2.surface is None) and time.time() - t0 < 60:
        app.processEvents()
        time.sleep(0.02)
    assert len(w2.sites[0].exclusions) == 1 and abs(w2.items[0].result.net) < 0.5
    assert w2.contours_shown and w2.contour_settings.interval == 0.5 and w2.map.contours is not None
    w2.dirty = False
    w2.close()
    _prefs().remove("map_style")


def test_report_with_contours_and_exclusions(tmp_path):
    from volcalc.display import DisplaySettings
    from volcalc.report import ReportMeta, build_report

    s = apply_exclusions(plane(bump=(40, 40, 46, 44, 3.0)), [ExclusionArea("Truck", box(39, 39, 47, 45))])

    class V:
        pass

    v = V()
    v.name, v.polygon = "Pad", box(30, 30, 60, 60)
    from volcalc.volume import VolumeSettings

    v.settings = VolumeSettings()
    v.result = compute_volume(s, v.polygon, v.settings, name="Pad")
    v.display = DisplaySettings()
    info = build_report(str(tmp_path / "r.pdf"), s, [v], ReportMeta(contours={"interval": 1}, include_3d=False))
    assert info["pages"] >= 2
    from pypdf import PdfReader

    text = " ".join(pg.extract_text() for pg in PdfReader(str(tmp_path / "r.pdf")).pages)
    assert "Contour interval 1" in text and "Excluded areas" in text and "Hatched purple" in text


class _FakeDrag:
    """Just enough of a pyqtgraph mouse-drag event for MapView._on_drag."""

    def __init__(self, vb, start, now, phase):
        from PySide6.QtCore import QPointF

        self._down = vb.mapFromView(QPointF(*start))
        self._pos = vb.mapFromView(QPointF(*now))
        self._phase = phase

    def button(self):
        from PySide6.QtCore import Qt

        return Qt.LeftButton

    def isStart(self):  # noqa: N802
        return self._phase == "start"

    def isFinish(self):  # noqa: N802
        return self._phase == "finish"

    def buttonDownPos(self, _btn):  # noqa: N802
        return self._down

    def pos(self):
        return self._pos


def _drag(m, a, b):
    for phase, p in (("start", a), ("move", ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)), ("finish", b)):
        assert m._on_drag(_FakeDrag(m.vb, a, p, phase))


def test_gui_edit_exclusion_outline(tmp_path, monkeypatch):
    monkeypatch.setenv("VOLCALC_NO_3D", "1")  # the classic 2D map (where the 3D engine is not available)
    import rasterio

    from volcalc import load_surface

    app, w = _window()
    w.resize(1000, 700)
    w.show()
    s = plane(bump=(40, 40, 46, 44, 3.0))
    dem = str(tmp_path / "bump.tif")
    with rasterio.open(dem, "w", driver="GTiff", height=s.z.shape[0], width=s.z.shape[1], count=1, dtype="float64",
                       transform=s.transform) as ds:
        ds.write(s.z, 1)
    s = load_surface(dem)
    w._surface_loaded(s, dem, {})
    w.tabs.setCurrentIndex(1)
    w._polygon_drawn(np.array([(30, 30), (60, 30), (60, 60), (30, 60)]))
    w.map.zoom_to((35, 35, 50, 50), 0.0)
    app.processEvents()
    v0 = w.items[0].result.net
    # an exclusion over only part of the bump: the volume drops, but not to zero
    w.map.start_drawing("exclusion")
    w.map.draft = [(39, 39), (43, 39), (43, 45), (39, 45)]
    w.map._finish()
    v_part = w.items[0].result.net
    assert 0.5 < v_part < v0 - 0.5
    # edit its outline: drag the two right-hand vertices past the bump
    w._exclusion_action(0, "edit")
    m = w.map
    assert m.edit_excl == 0 and m._excl_edit_arts is not None and "Editing Exclusion 1" in w.statusBar().currentMessage()
    n_undo = len(w._undo)
    _drag(m, (43, 39), (47.5, 39))
    _drag(m, (43, 45), (47.5, 45))
    ex = w.sites[0].exclusions[0]
    assert ex.polygon.bounds == pytest.approx((39, 39, 47.5, 45))
    assert abs(w.items[0].result.net) < 0.5  # the whole bump is excluded now
    assert len(w._undo) == n_undo + 2 and w._undo[-1][0] == "Move exclusion vertex"
    assert w.map.edit_excl == 0  # still editing
    # a midpoint handle adds a vertex; a vertex can be deleted (not below 3)
    xy = m._sel_xy()
    mid = tuple((xy[0] + xy[1]) / 2)
    _drag(m, mid, (mid[0], 37))
    assert len(w.sites[0].exclusions[0].polygon.exterior.coords) == 6
    assert m.delete_vertex(1) and len(w.sites[0].exclusions[0].polygon.exterior.coords) == 5
    # each edit is one undo step (2 moves, 1 insert, 1 delete), and undo recomputes the volume
    assert len(w._undo) == n_undo + 4
    for _ in range(4):
        w.undo()
    assert w.sites[0].exclusions[0].polygon.bounds == pytest.approx((39, 39, 43, 45))
    assert w.items[0].result.net == pytest.approx(v_part)
    # Esc ends the edit; starting another tool does too
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent

    m.edit_exclusion(0)
    m.eventFilter(m.view, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
    assert m.edit_excl == -1
    m.edit_exclusion(0)
    m.start_drawing("measure_line")
    assert m.edit_excl == -1
    m.cancel_drawing()
    # a multi-part area can't be edited
    from shapely.geometry import MultiPolygon, box

    w.sites[0].exclusions[0].polygon = MultiPolygon([box(0, 0, 1, 1), box(3, 3, 4, 4)])
    m.edit_exclusion(0)
    assert m.edit_excl == -1
    w.dirty = False
    w.close()
