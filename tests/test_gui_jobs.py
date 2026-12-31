"""The progress window: jobs show their step and can be cancelled; a job that changes the project locks editing
(the viewer stays usable) until it ends; exports offer another coordinate system. Run: pytest -q tests"""
import os
import time

import numpy as np
import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _dem(path):
    import rasterio
    from rasterio.transform import from_origin

    z = np.full((200, 200), 100.0, "float32")
    z[60:80, 50:90] = 105.0
    with rasterio.open(path, "w", driver="GTiff", height=200, width=200, count=1, dtype="float32",
                       crs="EPSG:32613", transform=from_origin(430000, 4340100, 0.5, 0.5)) as ds:
        ds.write(z, 1)
    return path


def _wait(app, cond, timeout=30):
    t0 = time.time()
    while not cond() and time.time() - t0 < timeout:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    return cond()


def _window():
    from volcalc.gui.app import MainWindow

    return MainWindow()


def test_cancel_a_load_and_the_lock(app, tmp_path):
    from volcalc.gui.app import LoadTask

    w = _window()
    started = {"n": 0}

    def slow(prog):
        for i in range(200):
            started["n"] = i + 1
            prog(f"step {i}", i / 200)
            time.sleep(0.02)
        raise AssertionError("not cancelled")

    w._start_load(LoadTask(str(tmp_path / "x.tif"), {}, loader=slow), str(tmp_path / "x.tif"), {}, None)
    assert _wait(app, lambda: started["n"] > 2)
    assert w._editing_locked(quiet=True) and not w.menuBar().isEnabled() and w.map.locked
    assert "load" in w.jobs.running() and "x.tif" in w.jobs.title_of("load")
    w.new_site()  # waits: nothing happens while loading
    assert len(w.sites) == 1
    w._job_tasks["load"].cancel()
    assert _wait(app, lambda: not w._loading)
    assert started["n"] < 200 and w.surface is None
    assert not w._editing_locked(quiet=True) and w.menuBar().isEnabled() and not w.map.locked
    assert not w.jobs.running() and not w.jobs.isVisible()
    w.dirty = False
    w.close()


def test_load_then_compute_all_cancel(app, tmp_path):
    from shapely.geometry import box

    from volcalc.cancel import Cancelled
    from volcalc.gui.app import VolumeItem

    w = _window()
    w.open_surface(_dem(str(tmp_path / "d.tif")), kwargs={}, target="replace")
    assert _wait(app, lambda: not w._loading and w.surface is not None)
    assert not w._editing_locked(quiet=True)
    w.items = [VolumeItem(f"V{k}", box(430020 + k, 4340055, 430050 + k, 4340075)) for k in range(12)]
    real = w._compute_one
    count = {"n": 0}

    def stop_after_four(it, errors=None, sigma=None):
        count["n"] += 1
        if count["n"] == 5:
            w._sync_cancels["compute"]()  # the progress window's Cancel
        real(it, errors, sigma)

    w._compute_one = stop_after_four
    w.compute_all(quiet=True)
    done = [it.result is not None for it in w.items]
    assert done[:5] == [True] * 5 and not any(done[5:])
    assert "cancelled" in w.statusBar().currentMessage().lower()
    assert not w._editing_locked(quiet=True) and not w.jobs.running()
    w._compute_one = real
    w.compute_all(quiet=True)
    assert all(it.result is not None for it in w.items)
    assert Cancelled  # the same exception every job uses
    w.dirty = False
    w.close()


def test_export_crs_box(app):
    from pyproj import CRS

    from volcalc.gui import export_crs
    from volcalc.gui.export_crs import ExportCrsBox

    export_crs._LAST["crs"] = None
    box = ExportCrsBox(CRS.from_user_input("EPSG:32613"), "the test")
    assert box.r_same.isChecked() and box.reprojection() is None
    box.target = CRS.from_epsg(4326)
    box.r_other.setChecked(True)
    rp = box.reprojection()
    assert rp is not None and rp.dst.is_geographic and "WGS 84" in box.note.text()
    assert export_crs._LAST["crs"]  # offered again next time
    box2 = ExportCrsBox(CRS.from_user_input("EPSG:32613"), "the test")
    assert box2.r_other.isChecked() and box2.reprojection() is not None
    none = ExportCrsBox(None, "the test")
    assert not none.r_other.isEnabled() and none.reprojection() is None
    export_crs._LAST["crs"] = None
