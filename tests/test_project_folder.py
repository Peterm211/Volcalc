"""Project folders: create, copy the data files in, relink, move the folder, gather later."""
import json
import os
import shutil
import time

import pytest

from volcalc.project_folder import (copy_files, inside, is_project_folder, make_folder, outside_files,
                                    project_files, safe_name, sidecars)


class _Site:
    def __init__(self, name, surface_path, accuracy=None):
        self.name, self.surface_path, self.accuracy = name, surface_path, accuracy or {}


def _write(p, n=1000):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(os.urandom(n))
    return str(p)


def test_files_sidecars_and_copy(tmp_path):
    src = tmp_path / "survey"
    dem = _write(src / "dem.tif", 5000)
    _write(src / "dem.tfw", 10)
    _write(src / "dem.tif.aux.xml", 20)
    laz = _write(src / "cloud.laz", 3000)
    _write(src / "cloud.lax", 30)
    other = _write(tmp_path / "other" / "dem.tif", 4000)  # same name, different file
    logo = _write(tmp_path / "logo.png", 50)
    assert sorted(os.path.basename(p) for p in sidecars(dem)) == ["dem.tfw", "dem.tif.aux.xml"]
    sites = [_Site("A", dem, {"ortho": other}), _Site("B", laz), _Site("C", dem), _Site("D", None)]
    files = project_files(sites, {"logo_path": logo})
    assert [f.kind for f in files] == ["surface", "ortho", "surface", "logo"]  # dem only once
    assert files[0].size == 5030
    folder = make_folder(str(tmp_path), "My: project?")
    assert os.path.basename(folder) == safe_name("My: project?") == "My_ project_"
    assert all(os.path.isdir(os.path.join(folder, s)) for s in ("data", "exports", "reports"))
    seen = []
    mapping = copy_files(files, folder, progress=lambda m, f: seen.append(f) or True, chunk=1024)
    data = os.path.join(folder, "data")
    names = sorted(os.listdir(data))
    assert "dem.tif" in names and "dem (2).tif" in names and "dem.tfw" in names and "dem.tif.aux.xml" in names
    assert "cloud.laz" in names and "cloud.lax" in names and "logo.png" in names
    assert mapping[dem] == os.path.join(data, "dem.tif") and mapping[other] == os.path.join(data, "dem (2).tif")
    assert open(mapping[other], "rb").read() == open(other, "rb").read()
    assert seen[-1] == 1.0 and seen == sorted(seen)
    assert int(os.path.getmtime(mapping[dem])) == int(os.path.getmtime(dem))
    assert os.path.exists(dem)  # copied, not moved
    # copying again changes nothing; files already inside are left alone
    t = os.path.getmtime(mapping[dem])
    again = copy_files(project_files(sites, {"logo_path": logo}), folder)
    assert again[dem] == mapping[dem] and os.path.getmtime(mapping[dem]) == t
    inner = project_files([_Site("A", mapping[dem])])
    assert outside_files(inner, folder) == [] and inside(mapping[dem], folder)
    assert is_project_folder(os.path.join(folder, "x.vcproj")) and not is_project_folder(str(tmp_path / "x.vcproj"))


def test_cancel_leaves_no_partial_file(tmp_path):
    big = _write(tmp_path / "big.laz", 50_000)
    folder = make_folder(str(tmp_path), "P")
    with pytest.raises(InterruptedError):
        copy_files(project_files([_Site("A", big)]), folder, progress=lambda m, f: f < 0.3, chunk=4096)
    assert os.listdir(os.path.join(folder, "data")) == []


def _wait_loaded(app, w, timeout=60):
    t0 = time.time()
    while (w._loading or w.surface is None) and time.time() - t0 < timeout:
        app.processEvents()
        time.sleep(0.02)


def test_gui_save_as_project_folder_and_move(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

    import volcalc.synthetic as ms
    from volcalc import load_surface
    from volcalc.gui.app import MainWindow
    from volcalc.gui.project_dialog import ProjectDialog

    app = QApplication.instance() or QApplication([])
    src = tmp_path / "incoming"
    ms.main(str(src))
    dem = str(src / "synthetic_dem.tif")
    w = MainWindow()
    s = load_surface(dem)
    w._surface_loaded(s, dem, {})
    b = s.bounds
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    import numpy as np

    w._polygon_drawn(np.array([(cx - 20, cy - 20), (cx + 20, cy - 20), (cx + 20, cy + 20), (cx - 20, cy + 20)]))
    net = w.items[0].result.net
    w.sites[0].accuracy = {"points": [], "ortho": dem}  # an orthophoto (same file: copied once)
    # the dialog: name, location, folder + copy
    dlg = ProjectDialog("save", "Yard Dec", str(tmp_path / "projects"), w._data_files(), parent=w)
    assert dlg.project_path() == str(tmp_path / "projects" / "Yard Dec" / "Yard Dec.vcproj")
    assert dlg.copy_data() and "Copies 1 data file" in dlg.preview.text()
    dlg.chk_folder.setChecked(False)
    assert dlg.project_path() == str(tmp_path / "projects" / "Yard Dec.vcproj") and not dlg.copy_data()
    dlg.chk_folder.setChecked(True)
    assert w._save_with_dialog(dlg)
    folder = tmp_path / "projects" / "Yard Dec"
    proj = folder / "Yard Dec.vcproj"
    assert proj.exists() and (folder / "data" / "synthetic_dem.tif").exists()
    assert w.surface_path == str(folder / "data" / "synthetic_dem.tif")
    assert w.sites[0].accuracy["ortho"] == str(folder / "data" / "synthetic_dem.tif")
    doc = json.load(open(proj))
    assert doc["sites"][0]["surface"]["relative_path"] == os.path.join("data", "synthetic_dem.tif")
    assert w._out_dir("exports") == str(folder / "exports") and w._out_dir("reports") == str(folder / "reports")
    # a surface added later from elsewhere: Save warns, Gather copies it in
    dem2 = shutil.copy(dem, tmp_path / "later.tif")
    w.sites[0].accuracy["ortho"] = str(dem2)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    assert w._write_project(str(proj)) and "outside the project folder" in w.statusBar().currentMessage()
    w.gather_data_files()
    assert (folder / "data" / "later.tif").exists()
    assert json.load(open(proj))["sites"][0]["accuracy"]["ortho"] == str(folder / "data" / "later.tif")
    w.dirty = False
    w.close()
    # move the whole folder and delete the originals: the project still opens
    moved = tmp_path / "elsewhere" / "Yard Dec"
    shutil.move(str(folder), str(moved))
    shutil.rmtree(src)
    w2 = MainWindow()
    w2.open_project(str(moved / "Yard Dec.vcproj"))
    _wait_loaded(app, w2)
    assert w2.surface_path == str(moved / "data" / "synthetic_dem.tif")
    assert w2.items[0].result.net == pytest.approx(net)
    # New Project: blank either way; "Create" also makes and saves a project folder
    monkeypatch.setattr(ProjectDialog, "exec", lambda self: ProjectDialog.LATER)
    w2.dirty = False
    w2.new_project()
    assert w2.project_path is None and w2.surface is None and not w2.items  # blank: nothing carried over
    assert len(w2.sites) == 1 and w2.sites[0].surface_path is None

    def create(self):
        self.ed_name.setText("Fresh")
        self.ed_loc.setText(str(tmp_path / "new"))
        return QDialog.Accepted
    monkeypatch.setattr(ProjectDialog, "exec", create)
    w2.dirty = False
    w2.new_project()
    assert w2.project_path == str(tmp_path / "new" / "Fresh" / "Fresh.vcproj")
    assert (tmp_path / "new" / "Fresh" / "Fresh.vcproj").exists() and w2.surface is None  # blank, saved
    monkeypatch.setattr(ProjectDialog, "exec", lambda self: QDialog.Rejected)
    w2.new_project()  # cancelled: nothing changes
    assert w2.project_path == str(tmp_path / "new" / "Fresh" / "Fresh.vcproj")
    w2.dirty = False
    w2.close()
