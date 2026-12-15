"""The accuracy window: load points, click-and-snap, find all, settings, save/reopen, new surface, report."""
import os
import time

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from volcalc import load_surface, synthetic  # noqa: E402


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    d = tmp_path_factory.mktemp("gacc")
    laz, pts = synthetic.accuracy_site(str(d))
    return {"dir": d, "laz": laz, "pts": pts, "surface": load_surface(laz)}


@pytest.fixture
def win(data):
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.app import MainWindow

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    w.act_cache.setChecked(True)
    w._surface_loaded(data["surface"], data["laz"], {"resolution": 0.1})
    yield w, app
    if w.accuracy_dialog is not None:
        w.accuracy_dialog.close()
    w.dirty = False
    w.close()


def _load_points(dlg, path):
    from volcalc.gui.accuracy_dialog import PointImportDialog

    imp = PointImportDialog(dlg.surface, dlg.main.units, dlg)
    imp.path.setText(path)
    imp._parse()
    assert len(imp.points) == 12 and "12 on the surface" in imp.preview.text()
    dlg.points = imp.points
    dlg.current = 0
    dlg.store()
    dlg.recompute()


def _click(dlg, dx, dy):
    from matplotlib.backend_bases import MouseEvent

    x, y = dlg.ax.transData.transform((dx, dy))
    dlg._click(MouseEvent("button_press_event", dlg.canvas, x, y, button=1))


def test_mark_find_save_reopen_report(win, data, tmp_path, monkeypatch):
    w, app = win
    w.open_accuracy()
    dlg = w.accuracy_dialog
    assert dlg.backdrop.currentData() == "intensity"  # LiDAR intensity available
    _load_points(dlg, data["pts"])
    assert w.dirty and len(w.map.checkpoints) == 12
    # click 15-20 cm off the first target: snapped to its centre, then on to the next point
    p0 = dlg.points[0]
    _click(dlg, 0.15, -0.12)
    assert p0.mark == "snap" and abs(p0.obs_x - p0.x - synthetic.ACC_SHIFT[0]) < 0.04
    assert abs(p0.obs_y - p0.y - synthetic.ACC_SHIFT[1]) < 0.04 and dlg.current == 1
    # click without snapping: placed exactly where clicked
    dlg.snap.setChecked(False)
    _click(dlg, 0.5, 0.5)
    p1 = dlg.points[1]
    assert p1.mark == "click" and abs(p1.obs_x - p1.x - 0.5) < 0.01
    dlg.current = 1
    dlg.clear_mark()
    assert p1.obs_x is None
    dlg.find_all()
    assert all(p.obs_x is not None for p in dlg.points)
    h = dlg.stats["horizontal"]
    assert h["n"] == 11 and abs(h["mean_dx"] - synthetic.ACC_SHIFT[0]) < 0.015
    assert "RMSEH" in dlg.summary.toPlainText() and "ONLY 11 checkpoints" in dlg.summary.toPlainText()
    # switching a point to control and back recomputes
    dlg._set_field(0, "role", "control")
    assert dlg.stats["horizontal"]["n"] == 10
    dlg._set_field(0, "role", "check")

    out = tmp_path / "acc.vcproj"
    assert w._write_project(str(out))
    dlg.close()
    from volcalc.gui.app import MainWindow

    w2 = MainWindow()
    w2.open_project(str(out))
    t0 = time.time()
    while w2._loading and time.time() - t0 < 60:
        app.processEvents()
        time.sleep(0.02)
    pts = w2.accuracy_data()["points"]
    assert len(pts) == 12 and all(p["obs_x"] is not None for p in pts)
    assert w2.surface.intensity is not None and w2.surface.info.get("from_cache")  # intensity kept in the cache
    assert len(w2.map.checkpoints) == 12

    # PDF report with the accuracy section only (no volumes)
    pytest.importorskip("reportlab")
    from PySide6.QtWidgets import QFileDialog

    from volcalc.gui import report_dialog

    seen = {}

    def fake_exec(d):
        seen["acc"] = (d.accuracy.isEnabled(), d.accuracy.isChecked(), d.accuracy.text())
        return report_dialog.ReportDialog.Accepted

    monkeypatch.setattr(report_dialog.ReportDialog, "exec", fake_exec)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(tmp_path / "r.pdf"), "")))
    monkeypatch.setattr("volcalc.gui.app.QMessageBox.question", staticmethod(lambda *a, **k: 0x00010000))
    w2.create_report()
    assert seen["acc"][:2] == (True, True) and "12 surveyed points" in seen["acc"][2]
    assert os.path.getsize(tmp_path / "r.pdf") > 5000

    # a new surface for the site: target marks belonged to the old one and are cleared
    w2._surface_loaded(load_surface(data["laz"]), data["laz"], {"resolution": 0.1})
    assert all(p["obs_x"] is None for p in w2.accuracy_data()["points"])
    w2.dirty = False
    w2.close()


def test_checkpoints_follow_the_site(win, data):
    w, app = win
    w.open_accuracy()
    _load_points(w.accuracy_dialog, data["pts"])
    w._create_site("Empty")  # the new site has no points
    assert w.map.checkpoints == [] and w.accuracy_dialog.points == []
    w.switch_site(0)
    assert len(w.map.checkpoints) == 12 and len(w.accuracy_dialog.points) == 12


def test_add_gcps_to_checkpoints_and_save(win, data, tmp_path):
    """A second file (here the same points as GCPs) is added to the checkpoints: names stay unique, roles
    and the import choices are kept with the project."""
    import json

    from volcalc.accuracy import ROLE_CHECK, ROLE_CONTROL
    from volcalc.gui.accuracy_dialog import PointImportDialog

    w, app = win
    w.open_accuracy()
    dlg = w.accuracy_dialog
    _load_points(dlg, data["pts"])
    n_ctrl0 = sum(p.role == ROLE_CONTROL for p in dlg.points)  # the file marks some as GCP itself
    n_nva0 = dlg.stats["vertical"]["nva"]["n"]
    imp = PointImportDialog(dlg.surface, dlg.main.units, dlg, settings=dlg.settings, appending=True)
    assert imp.windowTitle() == "Add surveyed points"
    imp.path.setText(data["pts"])
    imp.role.setCurrentIndex(imp.role.findData(ROLE_CONTROL))
    imp.zoff.setValue(0.25)
    imp._parse()
    assert len(imp.points) == 12 and all(p.role == ROLE_CONTROL for p in imp.points)
    note = dlg.settings.datum_note
    imp.store_settings(dlg.settings)
    dlg.add_points(imp.points, append=True, note_before=note)
    assert len(dlg.points) == 24 and len({p.name for p in dlg.points}) == 24
    assert sum(p.role == ROLE_CONTROL for p in dlg.points) == 12 + n_ctrl0
    assert sum(p.role == ROLE_CHECK for p in dlg.points) == 12 - n_ctrl0
    a, b = dlg.points[0], dlg.points[12]
    assert b.name == f"{a.name} (2)" and b.z == pytest.approx(a.z + 0.25)
    assert dlg.stats["vertical"]["nva"]["n"] == n_nva0  # the added control points are listed but not counted
    assert "+0.25 added" in dlg.summary.toPlainText()
    p = str(tmp_path / "gcps.vcproj")
    assert w._write_project(p)
    st = json.load(open(p))["sites"][0]["accuracy"]["settings"]
    assert st["z_offset"] == 0.25 and st["points_vcrs"] == "same"
