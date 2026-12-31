"""TIN volumes: the volume of a TIN of the points down to the base, clipped to the outline; in the app and on
the command line, with the grid as a cross-check. Run: pytest -q tests"""
import math
import os
import subprocess
import sys
import time

import laspy
import numpy as np
import pytest
from shapely.geometry import Polygon

from volcalc import load_surface
from volcalc.base import build_base
from volcalc.tin import _split_volumes, read_points, tin_for_volume, tin_volume
from volcalc.volume import VolumeSettings, apply_tin, compute_volume


def _circle(r, n=72, cx=0.0, cy=0.0):
    t = np.linspace(0, 2 * np.pi, n, endpoint=False)
    return Polygon(np.column_stack([cx + r * np.cos(t), cy + r * np.sin(t)]))


def test_split_volumes_exact():
    # heights 1, -1, -1 over a unit-area triangle: the positive part is a 1/4-area triangle of mean height 1/3
    pos, neg = _split_volumes(np.array([1.0, 1.0, 2.0]),
                              np.array([[1.0, -1.0, -1.0], [-1.0, 1.0, 1.0], [2.0, 3.0, 4.0]]))
    assert np.allclose(pos, [1 / 12, 5 / 12, 6.0]) and np.allclose(neg, [5 / 12, 1 / 12, 0.0])


def test_cone_on_flat_ground_is_exact():
    rng = np.random.default_rng(0)
    x, y = rng.uniform(-15, 15, 200_000), rng.uniform(-15, 15, 200_000)
    z = 100 + np.clip(5 * (1 - np.hypot(x, y) / 10), 0, None)
    poly = _circle(12)
    ring = np.column_stack([np.asarray(poly.exterior.coords)[:-1], np.full(72, 100.0)])
    t = tin_volume(np.column_stack([x, y, z]), poly, build_base("triangulated", ring))
    assert t.net == pytest.approx(math.pi * 100 * 5 / 3, rel=2e-3) and t.fill < 1e-6
    assert t.area == pytest.approx(poly.area, rel=1e-9) and not t.warnings and not t.thinned
    # thinned to a sample: close, and says so
    t2 = tin_volume(np.column_stack([x, y, z]), poly, build_base("triangulated", ring), max_points=20_000)
    assert t2.thinned and t2.points_used == 20_000 and t2.net == pytest.approx(t.net, rel=0.02)
    assert any("sample" in w for w in t2.warnings)
    # an outline running past the points: the uncovered part is reported
    t3 = tin_volume(np.column_stack([x, y, z]), _circle(20), build_base("lowest", np.column_stack(
        [np.asarray(_circle(20).exterior.coords)[:-1], np.full(72, 100.0)])))
    assert t3.uncovered_area > 0 and any("no points" in w for w in t3.warnings)


def _pile_laz(path, n=150_000, seed=1, with_truck=True):
    """A cone pile (radius 10 m, 5 m high) on ground at 100 m, plus a 'truck' (3 m box on top) and a few noise
    points of class 7 high above it."""
    rng = np.random.default_rng(seed)
    x, y = rng.uniform(0, 40, n), rng.uniform(0, 40, n)
    z = 100 + np.clip(5 * (1 - np.hypot(x - 20, y - 20) / 10), 0, None)
    cls = np.full(n, 2, np.uint8)
    if with_truck:
        tk = (x > 33) & (x < 37) & (y > 18) & (y < 22)
        z[tk] += 3.0
        cls[tk] = 1
    noise = rng.choice(n, 30, replace=False)
    z[noise] += 40
    cls[noise] = 7
    hdr = laspy.LasHeader(point_format=1, version="1.2")
    hdr.scales = [0.001] * 3
    hdr.offsets = [0, 0, 0]
    las = laspy.LasData(hdr)
    las.x, las.y, las.z, las.classification = x, y, z, cls
    las.write(path)
    return x, y, z, cls


def test_grid_and_tin_agree_and_edits_count(tmp_path):
    from volcalc.pcedit import PointEdits, Selection, box_polygon, select_indices

    src = str(tmp_path / "pile.laz")
    _pile_laz(src, with_truck=False)
    surf = load_surface(src, resolution=0.5)
    poly = _circle(12, cx=20, cy=20)
    r = compute_volume(surf, poly, VolumeSettings())
    t = tin_for_volume(r, src, poly, {}, surface=surf)
    true = math.pi * 100 * 5 / 3
    assert t.net == pytest.approx(true, rel=0.01) and r.net == pytest.approx(true, rel=0.02)
    grid_net = r.net
    apply_tin(r, t)
    assert r.method == "tin" and r.net == t.net and r.grid_check["net"] == grid_net
    assert r.net_conv["m3"] == pytest.approx(t.net, rel=1e-9)  # metres
    # class 7 noise is left out (the import's default filter)
    pts = read_points(src, poly, pad=1.5, exclude_classes=(7, 18))
    assert pts[:, 2].max() < 106
    # point edits count: delete the pile's top half -> less volume
    total = laspy.open(src).header.point_count
    pe = PointEdits(src, total)
    pe.delete(select_indices(src, Selection(polygon=box_polygon(15, 15, 25, 25), zmin=102.5)))
    t2 = tin_for_volume(r, src, poly, {}, surface=surf, edits=pe)
    assert t2.net < t.net - 20


def test_cleanup_objects_left_out(tmp_path):
    src = str(tmp_path / "pile.laz")
    _pile_laz(src)
    clean = {"ground": True, "max_object_m": 6.0, "min_object_m": 0.5}
    surf = load_surface(src, resolution=0.5, exclude_classes=[7, 18], cleanup=clean)
    assert surf.removed_mask is not None and surf.removed_mask.any()
    box = Polygon([(31, 14), (39, 14), (39, 26), (31, 26)])  # around the truck, on flat ground
    r = compute_volume(surf, box, VolumeSettings(base="lowest"))
    t_raw = tin_for_volume(r, src, box, {}, surface=None)  # no cleanup: the truck counts
    t = tin_for_volume(r, src, box, {"cleanup": clean}, surface=surf)
    assert t_raw.net > 30 and abs(t.net) < 0.1 * t_raw.net


def test_app_method_tin_and_report_row(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.app import RESULT_ROWS, MainWindow
    from volcalc.project import settings_from_dict, settings_to_dict

    app = QApplication.instance() or QApplication([])
    src = str(tmp_path / "pile.laz")
    _pile_laz(src, with_truck=False)
    w = MainWindow()
    w.open_surface(src, kwargs={"resolution": 0.5}, target="replace")
    t0 = time.time()
    while (w._loading or w.surface is None) and time.time() - t0 < 60:
        app.processEvents()
        time.sleep(0.02)
    w.add_polygon(_circle(12, cx=20, cy=20), name="Pile") if hasattr(w, "add_polygon") else None
    if not w.items:
        from volcalc.gui.app import VolumeItem

        w.items.append(VolumeItem("Pile", _circle(12, cx=20, cy=20)))
    it = w.items[0]
    it.settings.method = "tin"
    w.compute(0)
    r = it.result
    assert r is not None and r.method == "tin" and r.grid_check
    assert r.net == pytest.approx(math.pi * 100 * 5 / 3, rel=0.01)
    w._show_result(0)
    assert w.table.item(RESULT_ROWS.index("Method"), 0).text().startswith("TIN of ")
    assert w.table.item(RESULT_ROWS.index("Cross-check"), 0).text().startswith("Grid ")
    assert settings_from_dict(settings_to_dict(it.settings)).method == "tin"  # saved with the project
    w._set_dirty(False)
    w.close()


def test_cli_method_tin(tmp_path):
    import json

    src = str(tmp_path / "pile.laz")
    _pile_laz(src, with_truck=False)
    gj = tmp_path / "p.geojson"
    gj.write_text(json.dumps({"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"name": "Pile"},
         "geometry": {"type": "Polygon", "coordinates": [np.asarray(_circle(12, cx=20, cy=20).exterior.coords)
                                                         .tolist()]}}]}))
    out = tmp_path / "r.json"
    p = subprocess.run([sys.executable, "-m", "volcalc", "compute", src, "--polygons", str(gj), "--res", "0.5",
                        "--method", "tin", "--out-json", str(out), "--quiet"], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    d = json.loads(out.read_text())
    v = d["results"][0]
    assert v["method"] == "tin" and v["grid_check"]["net"] > 0
    assert v["net"] == pytest.approx(math.pi * 100 * 5 / 3, rel=0.01)
