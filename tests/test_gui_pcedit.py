"""Edit Points in the app: select points, delete / keep / reclassify them; the edits are kept with the project
(the file is never changed), undo takes them back, the surface is out of date until ⟳, and File ▸ Export writes a
copy with them. Run: pytest -q tests"""
import os
import time

import laspy
import numpy as np
import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from test_pcedit import _cloud  # noqa: E402

from volcalc.pcedit import Selection, box_polygon  # noqa: E402


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _wait(app, cond, timeout=60):
    t0 = time.time()
    while not cond() and time.time() - t0 < timeout:
        app.processEvents()
        time.sleep(0.02)
    for _ in range(5):
        app.processEvents()
    assert cond()


def test_dialog_counts_and_narrows(app, tmp_path):
    from volcalc.gui.pcedit_dialog import PointEditDialog

    src = str(tmp_path / "c.laz")
    n, m = _cloud(src)
    dlg = PointEditDialog([("c", src, None, None)], Selection(polygon=box_polygon(39, 39, 51, 51)))
    _wait(app, lambda: dlg.result_census is not None)
    assert dlg.classes.topLevelItemCount() == 2
    assert "Selected:" in dlg.count_txt.text()
    dlg.use_zmin.setChecked(True)
    dlg.zmin.setValue(102)
    assert f"Selected: {m:,} points" in dlg.count_txt.text()
    assert f"{n:,} points will be left" in dlg.count_txt.text()  # after deleting them
    dlg.radio["classify"].setChecked(True)
    v = dlg.values()
    assert v["action"] == "classify" and v["new_class"] == 7 and v["selection"].zmin == 102
    assert v["selection"].polygon is not None and "path" not in v
    dlg.reject()


def _window(app, tmp_path, monkeypatch):
    monkeypatch.setenv("VOLCALC_NO_3D", "1")  # the classic 2D map (where the 3D engine is not available)
    from volcalc.gui.app import MainWindow

    src = str(tmp_path / "c.laz")
    _cloud(src)
    w = MainWindow()
    w.open_surface(src, kwargs={"resolution": 1.0, "exclude_classes": []}, target="replace")
    _wait(app, lambda: not w._loading and w.surface is not None)
    return w, src


def test_edits_kept_in_the_project_undo_regenerate_export(app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    w, src = _window(app, tmp_path, monkeypatch)
    size = os.path.getsize(src)
    assert np.nanmax(w.surface.z) > 103
    assert w.act_edit_points.isEnabled()
    shown = len(w.surface.display_xyz)

    w.select_points()
    assert w.map.drawing and w.map.draw_kind == "select"
    w.map.draft = [(39, 39), (51, 39), (51, 51), (39, 51)]
    w.map._finish()
    assert w._psel is not None and w._psel.polygon is not None and w.map.selection is not None
    # the machine only (above 102), as the Edit Points window would hand it over
    w.point_action("cut", selection=Selection(polygon=box_polygon(39, 39, 51, 51), zmin=102))
    st = w.sites[w.active]
    _wait(app, lambda: w._pe_task is None and st.point_edits)
    pe = st.point_edits[os.path.abspath(src)]
    assert pe.n_deleted == 2_000 and st.surface_outdated
    assert os.path.getsize(src) == size  # the file is never changed
    assert w._psel is None and w.map.selection is None  # the selection is cleared after the edit
    assert len(w.surface.display_xyz) < shown and w.surface.display_xyz[:, 2].max() < 101  # gone from view
    layers = {ly.key: ly for ly in w.layers.layer_list()}
    pc = layers["pointcloud"]
    assert "edited" in pc.detail and "points deleted" in pc.tooltip
    surf = layers["surface"]  # under Surfaces
    assert surf.name.startswith("★ ") and "out of date" in surf.name and surf.action
    assert np.nanmax(w.surface.z) > 103  # still the old surface

    w.undo()
    assert pe.n_deleted == 0 and not st.surface_outdated and len(w.surface.display_xyz) == shown
    w.redo()
    assert pe.n_deleted == 2_000 and st.surface_outdated

    w._layer_action("surface", -1)  # the ⟳ beside the surface
    _wait(app, lambda: not w._loading and not st.surface_outdated)
    assert np.nanmax(w.surface.z) < 101 and w.surface_kwargs.get("edits") == pe.digest()
    surf = {ly.key: ly for ly in w.layers.layer_list()}["surface"]
    assert "out of date" not in surf.name and not surf.action

    # reclassify part of the ground; then save, reopen: the edits come back with the project
    w.point_action("classify", 7, Selection(polygon=box_polygon(0, 0, 10, 10)))
    _wait(app, lambda: w._pe_task is None and len(pe.cls_idx) > 0)
    proj = str(tmp_path / "p.vcproj")
    w._write_project(proj)
    assert os.path.isdir(str(tmp_path / "p_edits")) and os.listdir(str(tmp_path / "p_edits"))
    w.dirty = False
    w.close()

    from volcalc.gui.app import MainWindow

    w2 = MainWindow()
    w2.open_project(proj)
    _wait(app, lambda: not w2._loading and w2.surface is not None)
    pe2 = w2.sites[w2.active].point_edits[os.path.abspath(src)]
    assert pe2.n_deleted == 2_000 and len(pe2.cls_idx) == len(pe.cls_idx) and pe2.digest() == pe.digest()
    assert np.nanmax(w2.surface.z) < 101
    assert w2.sites[w2.active].surface_outdated  # reclassified after the ⟳: still to regenerate

    out = str(tmp_path / "c_clean.laz")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (out, "")))
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: pytest.fail(str(a))))
    w2.export_point_cloud(src)
    _wait(app, lambda: os.path.exists(out) and not w2.progress.isVisible())
    las = laspy.read(out)
    assert len(las.points) == 40_000 and las.z.max() < 101
    assert int((np.asarray(las.classification) == 7).sum()) == len(pe.cls_idx)
    w2.dirty = False
    w2.close()


def test_keep_only_and_a_changed_cloud(app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    w, src = _window(app, tmp_path, monkeypatch)
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    w.point_action("crop", selection=Selection(polygon=box_polygon(0, 0, 50, 100)))
    st = w.sites[w.active]
    _wait(app, lambda: w._pe_task is None and st.point_edits)
    pe = st.point_edits[os.path.abspath(src)]
    assert 0.4 * 42_000 < pe.n_deleted < 0.6 * 42_000
    assert w.surface.display_xyz[:, 0].max() <= 50
    proj = str(tmp_path / "p.vcproj")
    w._write_project(proj)
    w.dirty = False
    w.close()

    _cloud(src, n=30_000)  # the file was replaced: the edits no longer fit it
    seen = []
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda _p, _t, msg, *a, **k: seen.append(msg)))
    from volcalc.project import load_project

    p = load_project(proj)
    assert not p.sites[0].point_edits and "has changed" in p.sites[0].notices[0]
