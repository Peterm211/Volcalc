"""Surface cleanup tests: point filters, noise, and objects (loader, steam) removed from the top of piles.
Run: pytest -q tests"""
import json

import laspy
import numpy as np
import pytest
import rasterio
from pyproj import CRS
from rasterio.transform import from_origin
from shapely.geometry import Point, box

from volcalc import compute_volume, load_surface
from volcalc.cleanup import CleanupSettings, clean_grid, isolated_cells

RES = 0.5
POLY_A = Point(35, 50).buffer(16.5, 128)
POLY_B = box(68, 34, 112, 66)
TRUTH_A = np.pi * 15 ** 2 * 8 / 3


def _ground(x, y):
    return 100 + 0.01 * x + 0.005 * y


def _cone(x, y):
    return np.clip(8 * (1 - np.hypot(x - 35, y - 50) / 15), 0, None)


def _ridge(x, y):
    """Long pile with a flat top and a 3 m face dug out of it (x 95-105, y > 50)."""
    d = np.abs(y - 50)
    h = np.clip(np.minimum(6, 0.7 * (14 - d)), 0, None) * ((x > 70) & (x < 110))
    h = np.minimum(h, np.clip(0.7 * np.minimum(x - 70, 110 - x), 0, None))
    cut = (x > 95) & (x < 105) & (y > 50) & (h > 0)
    return np.where(cut, np.maximum(h - 3, 0), h)


def _truth_b():
    xs = np.arange(68, 112, 0.02) + 0.01
    ys = np.arange(34, 66, 0.02) + 0.01
    X, Y = np.meshgrid(xs, ys)
    return _ridge(X, Y).sum() * 0.02 * 0.02


def _scene(path, spacing=0.18, seed=1):
    """Two piles; a loader on the cone's flank, a steam plume over its top, bushes (two returns), birds and
    low multipath points. Returns the number of planted noise points."""
    rng = np.random.default_rng(seed)
    n = int(120 * 100 / spacing ** 2)
    x = rng.uniform(0, 120, n)
    y = rng.uniform(0, 100, n)
    lx, ly = 44.5, 50.0
    keep = ~((np.abs(x - lx) < 4.5) & (np.abs(y - ly) < 1.75))
    x, y = x[keep], y[keep]
    parts = [(x, y, _ground(x, y) + _cone(x, y) + _ridge(x, y), 1, 1)]

    def add(px, py, pz, r=1, nret=1):
        parts.append((px, py, pz, r, nret))

    m = int(9 * 3.5 / spacing ** 2)
    px, py = rng.uniform(lx - 4.5, lx + 4.5, m), rng.uniform(ly - 1.75, ly + 1.75, m)
    roof = float(np.max(_ground(px, py) + _cone(px, py))) + 3.4
    add(px, py, np.full(m, roof))  # loader roof
    k = 3000
    t = rng.uniform(0, 1, k)
    side = rng.integers(0, 4, k)
    sx = np.where(side < 2, lx - 4.5 + 9 * t, np.where(side == 2, lx - 4.5, lx + 4.5))
    sy = np.where(side == 0, ly - 1.75, np.where(side == 1, ly + 1.75, ly - 1.75 + 3.5 * t))
    sb = _ground(sx, sy) + _cone(sx, sy)
    add(sx, sy, sb + rng.uniform(0, 1, k) * (roof - sb))  # loader walls
    k = 4000
    a = rng.uniform(0, 2 * np.pi, k)
    rr = 5 * np.sqrt(rng.uniform(0, 1, k))
    sx, sy = 35 + rr * np.cos(a), 50 + rr * np.sin(a)
    add(sx, sy, _ground(sx, sy) + _cone(sx, sy) + rng.uniform(2, 9, k))  # steam
    for bx, by in [(72, 33), (80, 33), (90, 34), (100, 33), (108, 36), (75, 66)]:  # bushes: first returns
        k = 600
        a = rng.uniform(0, 2 * np.pi, k)
        rr = 1.5 * np.sqrt(rng.uniform(0, 1, k))
        sx, sy = bx + rr * np.cos(a), by + rr * np.sin(a)
        add(sx, sy, _ground(sx, sy) + 2 * (1 - (rr / 1.5) ** 2) + 0.2, r=1, nret=2)
    add(rng.uniform(0, 120, 30), rng.uniform(0, 100, 30), _ground(0, 0) + rng.uniform(20, 60, 30))  # birds
    bx, by = rng.uniform(0, 120, 40), rng.uniform(0, 100, 40)
    add(bx, by, _ground(bx, by) - rng.uniform(2, 6, 40))  # multipath
    h = laspy.LasHeader(point_format=1, version="1.4")
    h.offsets = [0, 0, 0]
    h.scales = [0.001, 0.001, 0.001]
    h.add_crs(CRS.from_epsg(32618))
    las = laspy.LasData(h)
    las.x = np.concatenate([p[0] for p in parts])
    las.y = np.concatenate([p[1] for p in parts])
    las.z = np.concatenate([p[2] for p in parts])
    cnt = [len(p[0]) for p in parts]
    las.classification = np.ones(sum(cnt), np.uint8)
    las.return_number = np.concatenate([np.full(c, p[3], np.uint8) for c, p in zip(cnt, parts)])
    las.number_of_returns = np.concatenate([np.full(c, p[4], np.uint8) for c, p in zip(cnt, parts)])
    las.intensity = np.full(sum(cnt), 100, np.uint16)
    las.write(str(path))
    return 70


@pytest.fixture(scope="module")
def messy(tmp_path_factory):
    p = tmp_path_factory.mktemp("cleanup") / "messy.laz"
    _scene(p)
    return str(p)


def _vols(surf):
    return compute_volume(surf, POLY_A).net, compute_volume(surf, POLY_B).net


def test_settings_roundtrip_and_describe():
    st = CleanupSettings(returns="last", intensity_min=10, noise=True, ground=True, max_object_m=8)
    d = json.loads(json.dumps(st.to_dict()))
    back = CleanupSettings.from_dict(d)
    assert back == st and back.active and back.filters_points and back.needs_reference
    txt = back.describe("m")
    assert "last returns" in txt and "noise" in txt and "8 m" in txt
    assert not CleanupSettings().active and CleanupSettings.from_dict(None) == CleanupSettings()


def test_objects_and_steam_removed_piles_kept(messy):
    raw = load_surface(messy, resolution=RES)
    a0, b0 = _vols(raw)
    assert a0 > TRUTH_A * 1.12  # the loader and the steam inflate the cone
    clean = load_surface(messy, resolution=RES, cleanup={"ground": True})
    a, b = _vols(clean)
    tb = _truth_b()
    assert abs(a / TRUTH_A - 1) < 0.02, a
    assert abs(b / tb - 1) < 0.01, (b, tb)  # the dug face and the flat top are kept
    info = clean.info["cleanup"]
    assert info["object_points"] > 5000 and info["removed_area"] > 50
    rm = clean.removed_mask
    assert rm is not None and rm.shape == clean.z.shape
    r, c = (int(round(float(v))) for v in clean.xy_to_rc(44.5, 50.0))
    assert rm[r, c]  # the loader footprint is marked
    r, c = (int(round(float(v))) for v in clean.xy_to_rc(90.0, 50.0))
    assert not rm[r, c]  # the ridge top is not
    v = compute_volume(clean, POLY_A)
    assert v.removed_pct > 1 and any("surface cleanup" in w for w in v.warnings)
    assert compute_volume(raw, POLY_A).removed_pct == 0


def test_noise_and_returns(messy):
    s = load_surface(messy, resolution=RES, cleanup={"noise": True})
    n = s.info["cleanup"]["noise_points"]
    assert 70 <= n <= 90  # the 30 birds and 40 multipath points, little else
    last = load_surface(messy, resolution=RES, cleanup={"returns": "last"})
    assert last.info["cleanup"]["filtered_points"] == 6 * 600  # the bush canopy (first of two returns)
    zr = load_surface(messy, resolution=RES, cleanup={"z_max": 115.0})
    assert np.nanmax(zr.z) <= 115.0 + 1e-6


def test_cleanup_changes_cache_key(messy):
    from volcalc.cache import fingerprint

    assert fingerprint(messy, {"resolution": RES}) != fingerprint(messy, {"resolution": RES,
                                                                         "cleanup": {"ground": True}})


def test_cache_roundtrip_removed_mask(messy, tmp_path):
    from volcalc.cache import fingerprint, load_surface_cache, save_surface_cache

    kw = {"resolution": RES, "cleanup": {"ground": True}}
    s = load_surface(messy, **kw)
    p = str(tmp_path / "c.vccache")
    save_surface_cache(p, s, fingerprint(messy, kw))
    c = load_surface_cache(p)
    assert np.array_equal(c.removed_mask, s.removed_mask)


def test_dem_cleanup(messy, tmp_path):
    """A DSM (highest point per cell) has the loader and the steam in it; cleanup removes the loader."""
    s = load_surface(messy, resolution=RES, statistic="max")
    path = str(tmp_path / "dsm.tif")
    with rasterio.open(path, "w", driver="GTiff", width=s.z.shape[1], height=s.z.shape[0], count=1,
                       dtype="float32", crs=s.crs, transform=s.transform, nodata=-9999) as ds:
        ds.write(np.where(np.isfinite(s.z), s.z, -9999).astype("float32"), 1)
    raw = load_surface(path)
    clean = load_surface(path, cleanup={"ground": True, "noise": True})
    a0, a = compute_volume(raw, POLY_A).net, compute_volume(clean, POLY_A).net
    assert a0 > TRUTH_A * 1.3 and abs(a / TRUTH_A - 1) < 0.08, (a0, a)
    assert clean.removed_mask.any() and clean.info["cleanup"]["object_cells"] > 0
    b0, b = compute_volume(raw, POLY_B).net, compute_volume(clean, POLY_B).net
    tb = _truth_b()  # a max DSM is a little high on slopes; the cleanup takes out the bushes but not the ridge
    assert tb * 0.99 < b < b0 and abs(b / tb - 1) < abs(b0 / tb - 1), (b0, b, tb)


def test_isolated_cells_and_clean_grid():
    tr = from_origin(0, 50, 0.5, 0.5)
    yy, xx = np.mgrid[0:100, 0:100]
    z = 100 + 0.02 * xx.astype(float)
    z[50, 50] += 15  # spike
    z[20, 70] -= 8  # pit
    iso = isolated_cells(z, 0.5, 1.0, 1.4)
    assert iso[50, 50] and iso[20, 70] and iso.sum() == 2
    z2, removed, counts = clean_grid(z, tr, CleanupSettings(noise=True), 1.0, 1.0)
    assert removed[50, 50] and counts["noise_cells"] == 2


def test_cli_flags(messy, tmp_path, capsys):
    from volcalc.cli import main

    g = tmp_path / "a.geojson"
    g.write_text(json.dumps({"type": "FeatureCollection",
                             "crs": {"type": "name", "properties": {"name": "EPSG:32618"}},
                             "features": [{"type": "Feature", "properties": {"name": "A"},
                                           "geometry": POLY_A.__geo_interface__}]}))
    out = tmp_path / "r.json"
    main(["compute", messy, "--polygons", str(g), "--res", str(RES), "--remove-objects", "--remove-noise",
          "--returns", "last", "--out-json", str(out), "-q"])
    doc = json.loads(out.read_text())
    net = doc["results"][0]["net"]
    assert doc["surface_info"]["cleanup"]["object_points"] > 0
    assert abs(net / TRUTH_A - 1) < 0.02


def test_gui_cleanup_widget():
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.cleanup_dialog import CleanupWidget

    _app = QApplication.instance() or QApplication([])  # noqa: F841

    st = CleanupSettings(returns="last", noise=True, ground=True, max_object_m=9.0, z_min=101.0)
    w = CleanupWidget(st, True, (99.0, 125.0), "m")
    assert w.settings() == st
    assert w.cleanup() == st.to_dict()
    w2 = CleanupWidget(CleanupSettings(), False, None, "ft")  # DEM: no point filters
    assert w2.cleanup() is None


def test_gui_surface_cleanup_and_removed_layer(messy, monkeypatch):
    """Site ▸ Surface Cleanup… rebuilds the surface; the Removed layer shows where; volumes are recomputed."""
    import os
    import time

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QDialog

    from volcalc.gui import cleanup_dialog
    from volcalc.gui.app import MainWindow, VolumeItem

    app = QApplication.instance() or QApplication([])
    w = MainWindow()

    def wait():
        t0 = time.time()
        app.processEvents()
        while w._loading and time.time() - t0 < 120:
            app.processEvents()
            time.sleep(0.02)
        for _ in range(5):
            app.processEvents()
        assert not w._loading

    w.open_surface(messy, kwargs={"resolution": RES, "statistic": "mean"}, target="replace")
    wait()
    w._add_item(VolumeItem("A", POLY_A), compute=True)
    raw = w.items[0].result.net
    keys = lambda: [ly.key for ly in w.layers.layer_list()]  # noqa: E731
    w._refresh_layers()
    assert "removed" not in keys()

    class FakeDialog:
        def __init__(self, settings, point_cloud, z_range, z_unit, parent=None):
            assert point_cloud and z_range[1] > 120 and settings == CleanupSettings()

        def exec(self):
            return QDialog.Accepted

        def cleanup(self):
            return {"ground": True, "noise": True}

    monkeypatch.setattr(cleanup_dialog, "CleanupDialog", FakeDialog)
    w.edit_cleanup()
    wait()
    assert w.surface_kwargs["cleanup"] == {"ground": True, "noise": True}
    assert w.surface_kwargs["resolution"] == RES  # the gridding options are kept
    assert w.surface.removed_mask.any()
    for _ in range(20):
        if w.items[0].result is not None and w.items[0].result.net < raw * 0.95:
            break
        app.processEvents()
        time.sleep(0.05)
    assert abs(w.items[0].result.net / TRUTH_A - 1) < 0.02
    w._refresh_layers()
    assert "removed" in keys()
    assert "Cleanup:" in w.surface_info.text() and "object points" in w.surface_info.text()
    n = len(w.map._overlay_artists)
    w._layer_toggled("removed", -1, False)
    assert not w.map.show_removed and len(w.map._overlay_artists) == n - 1
    w._layer_toggled("removed", -1, True)
    from volcalc.report import _surface_rows

    assert any(k == "Cleanup" for k, _v in _surface_rows(w.surface))
    w._set_dirty(False)
    w.close()
