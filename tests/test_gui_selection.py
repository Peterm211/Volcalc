"""Multiple selection in the volume list: delete, compute and export only the selected volumes."""
import csv
import json
import os

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import volcalc.synthetic as ms  # noqa: E402
from volcalc import load_surface  # noqa: E402
from volcalc.io_vector import read_polygons  # noqa: E402


@pytest.fixture(scope="module")
def window(tmp_path_factory):
    from volcalc.gui.prefs import settings as _prefs
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.app import MainWindow, VolumeItem

    _prefs().setValue("report_logo", "")
    app = QApplication.instance() or QApplication([])
    d = tmp_path_factory.mktemp("site")
    ms.main(str(d))
    surf = load_surface(str(d / "synthetic_dem.tif"))
    w = MainWindow()
    w._surface_loaded(surf, str(d / "synthetic_dem.tif"), {})
    for name, poly, _ in read_polygons(str(d / "synthetic_polygons.geojson"), surf.crs):
        w._add_item(VolumeItem(name, poly), compute=True, mark_dirty=False)
    app.processEvents()
    yield w
    w.dirty = False
    w.close()


def _select(w, rows):
    from PySide6.QtCore import QItemSelectionModel

    w.list.clearSelection()
    w.list.setCurrentRow(rows[0])
    for r in rows[1:]:
        w.list.setCurrentRow(r, QItemSelectionModel.Select)


def test_selection_scopes_and_totals(window):
    w = window
    assert len(w.items) >= 3
    _select(w, [0, 2])
    assert w.selected_rows() == [0, 2]
    assert [it.name for it in w._export_items("selected")] == [w.items[0].name, w.items[2].name]
    assert w._default_scope(None) == "selected"
    assert w.btn_del.text() == "Delete (2)" and w.btn_compute.text() == "Compute (2)"
    assert "2 selected — total net" in w.result_title.text()
    assert w.map.selected == 2 and w.map.highlighted == {0}  # last clicked is current (editable)
    w.select_all_volumes()
    assert w.selected_rows() == list(range(len(w.items)))
    assert w._default_scope(None) == "all"  # everything selected -> no point asking


def test_export_only_selected(window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    from volcalc.gui import app as appmod

    w = window
    _select(w, [0, 2])
    names = {w.items[0].name, w.items[2].name}
    target = {}
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (target["path"], "")))
    target["path"] = str(tmp_path / "sel.csv")
    w.export("csv", scope="selected")
    assert {r["name"] for r in csv.DictReader(open(target["path"]))} == names
    target["path"] = str(tmp_path / "sel.geojson")
    w.export("geojson", scope="selected")
    assert {f["properties"]["name"] for f in json.load(open(target["path"]))["features"]} == names
    target["path"] = str(tmp_path / "all.json")
    w.export("json", scope="all")
    assert len(json.load(open(target["path"]))["results"]) == len(w.items)

    # vector export dialog: defaults to the selection
    from PySide6.QtCore import QSettings

    monkeypatch.setattr(QSettings, "value", lambda self, k, d=None: d)
    from volcalc.gui import export_dialog
    seen = {}

    def fake_exec(dlg):
        seen["scope"] = dlg.scope.currentData()
        seen["label"] = dlg.scope.currentText()
        dlg.fmt.setCurrentIndex(dlg.fmt.findData("geojson"))
        return export_dialog.ExportDialog.Accepted
    monkeypatch.setattr(export_dialog.ExportDialog, "exec", fake_exec)
    target["path"] = str(tmp_path / "vec.geojson")
    w.export_vectors()
    assert seen == {"scope": "selected", "label": "Selected volumes (2)"}
    assert {f["properties"]["name"] for f in json.load(open(target["path"]))["features"]} == names


def test_report_only_selected(window, tmp_path, monkeypatch):
    pytest.importorskip("reportlab")
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from volcalc.gui import report_dialog

    w = window
    _select(w, [1])
    seen = {}

    def fake_exec(dlg):
        seen["scope"] = dlg.scope.currentData()
        dlg.view3d.setChecked(False)
        return report_dialog.ReportDialog.Accepted
    monkeypatch.setattr(report_dialog.ReportDialog, "exec", fake_exec)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(tmp_path / "r.pdf"), "")))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.No))
    built = {}
    import volcalc.report as rep
    orig = rep.build_report
    monkeypatch.setattr(rep, "build_report", lambda path, surf, items, *a, **k: built.setdefault("n", len(items))
                        and orig(path, surf, items, *a, **k))
    w.create_report(scope="selected")
    assert seen["scope"] == "selected" and built["n"] == 1
    assert os.path.getsize(tmp_path / "r.pdf") > 1000


def test_delete_selected_and_undo(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    w = window
    before = [it.name for it in w.items]
    _select(w, [0, 2])
    asked = {}
    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda parent, title, text, *a, **k: asked.update(title=title, text=text) or QMessageBox.Yes))
    w.delete_volume()
    assert asked["title"] == "Delete volumes" and before[0] in asked["text"] and before[2] in asked["text"]
    assert [it.name for it in w.items] == [n for i, n in enumerate(before) if i not in (0, 2)]
    assert w.list.count() == len(w.items)
    assert w.act_undo.text() == "&Undo Delete 2 volumes"
    w.undo()
    assert [it.name for it in w.items] == before
    assert all(it.result is not None for it in w.items)
