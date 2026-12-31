"""Projects with several sites: switching, saving/reopening (with per-site caches), all-sites exports."""
import csv
import json
import os
import shutil
import time

import numpy as np
import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import volcalc.synthetic as ms  # noqa: E402
from volcalc import load_surface  # noqa: E402
from volcalc.base import BaseMethod  # noqa: E402
from volcalc.io_vector import read_polygons  # noqa: E402
from volcalc.project import Project, ProjectVolume, Site, load_project, save_project  # noqa: E402
from volcalc.volume import VolumeSettings  # noqa: E402


def metre_dem(path):
    """Flat ground at 100 m with a 10 × 20 × 5 m box = 1000 m³ (EPSG:32613, 0.5 m cells)."""
    import rasterio
    from rasterio.transform import from_origin

    z = np.full((200, 200), 100.0, "float32")
    z[60:80, 50:90] = 105.0
    with rasterio.open(path, "w", driver="GTiff", height=200, width=200, count=1, dtype="float32",
                       crs="EPSG:32613", transform=from_origin(430000, 4340100, 0.5, 0.5)) as ds:
        ds.write(z, 1)


BOX = None


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    from shapely.geometry import box

    global BOX
    d = tmp_path_factory.mktemp("sites")
    ms.main(str(d))
    metre_dem(str(d / "yard_b.tif"))
    sa = load_surface(str(d / "synthetic_dem.tif"))
    vols_a = [ProjectVolume(n, p, VolumeSettings())
              for n, p, _ in read_polygons(str(d / "synthetic_polygons.geojson"), sa.crs)]
    BOX = box(430020, 4340055, 430050, 4340075)
    vols_b = [ProjectVolume("Box pile", BOX, VolumeSettings(base=BaseMethod.LOWEST))]
    save_project(str(d / "two.vcproj"), Project(sites=[
        Site("North yard", surface_path=str(d / "synthetic_dem.tif"), volumes=vols_a),
        Site("South yard", surface_path=str(d / "yard_b.tif"), volumes=vols_b, cache_key="site2")],
        view={"volume_units": ["yd3", "m3"]}))
    return d


@pytest.fixture
def app():
    from volcalc.gui.prefs import settings as _prefs
    from PySide6.QtWidgets import QApplication

    _prefs().setValue("save_surface_cache", True)
    return QApplication.instance() or QApplication([])


def wait(w, app, timeout=60):
    t0 = time.time()
    app.processEvents()
    while w._loading and time.time() - t0 < timeout:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    assert not w._loading, "surface did not load"


def window(app):
    from volcalc.gui.app import MainWindow

    w = MainWindow()
    w.act_cache.setChecked(True)
    return w


def close(w):
    w.dirty = False
    w.close()


def test_open_switch_save_reopen(data, app, tmp_path, monkeypatch):
    w = window(app)
    w.open_project(str(data / "two.vcproj"))
    wait(w, app)
    assert [s.name for s in w.sites] == ["North yard", "South yard"] and w.active == 0
    assert w.site_combo.count() == 2 and "3 volumes" in w.site_combo.itemText(0)
    assert len(w.items) == 3 and all(it.result is not None for it in w.items)
    assert not w.dirty
    north_surface = w.surface

    w.switch_site(1)
    wait(w, app)
    assert w.active == 1 and len(w.items) == 1
    assert w.items[0].result.net == pytest.approx(1000.0, rel=1e-6)
    assert w.items[0].result.units["volume_label"] == "m³"
    assert "South yard" in w.windowTitle() and not w.dirty

    # undo history is per site
    w._checkpoint("Test edit")
    assert w.act_undo.isEnabled()
    w.switch_site(0)
    assert w.surface is north_surface  # kept in memory: no reload
    assert not w._loading and not w.act_undo.isEnabled()
    w.switch_site(1)
    assert w.act_undo.text() == "&Undo Test edit"

    # a new site from a DEM takes the file's name
    w._create_site("Site 3", auto_name=True)
    assert w.active == 2 and w.surface is None and w.dirty
    w.open_surface(str(data / "yard_b.tif"), target="replace")
    wait(w, app)
    assert w.sites[2].name == "yard_b" and w.surface is not None and w.items == []

    out = tmp_path / "saved.vcproj"
    assert w._write_project(str(out))
    assert os.path.exists(tmp_path / "saved.vccache")
    assert os.path.exists(tmp_path / "saved.site2.vccache")
    doc = json.load(open(out))
    assert doc["version"] == 2 and doc["active_site"] == 2
    assert [s["name"] for s in doc["sites"]] == ["North yard", "South yard", "yard_b"]
    assert doc["sites"][0]["view"].get("map_xlim") and "map_xlim" not in doc["view"]
    close(w)

    # reopen: active site restored, loaded from its cache
    w = window(app)
    w.open_project(str(out))
    wait(w, app)
    assert w.active == 2 and w.sites[2].name == "yard_b"
    w.switch_site(0)
    wait(w, app)
    assert w.surface.info.get("from_cache") and len(w.items) == 3
    assert all(it.result is not None for it in w.items) and not w.dirty

    # remove a site: its cache file goes on the next save
    monkeypatch.setattr("volcalc.gui.app.QMessageBox.question", staticmethod(lambda *a, **k: 0x00004000))  # Yes
    w.switch_site(2)
    wait(w, app)
    key = w.sites[2].cache_key
    w.remove_site()
    assert [s.name for s in w.sites] == ["North yard", "South yard"] and w.active == 1
    wait(w, app)
    assert w._write_project(str(out))
    assert not os.path.exists(tmp_path / f"saved.{key}.vccache")
    assert len(load_project(str(out)).sites) == 2
    close(w)


def test_all_sites_csv_and_report(data, app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    from volcalc.gui import report_dialog

    w = window(app)
    w.open_project(str(data / "two.vcproj"))
    wait(w, app)
    assert w.sites[1].surface is None  # never visited: computed on demand
    target = {}
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (target["p"], "")))
    target["p"] = str(tmp_path / "all.csv")
    w.export("csv", scope="all_sites")
    rows = list(csv.DictReader(open(target["p"])))
    assert [r["site"] for r in rows] == ["North yard"] * 3 + ["South yard"]
    assert float(rows[3]["net_m3"]) == pytest.approx(1000.0, rel=1e-6)
    target["p"] = str(tmp_path / "all.json")
    w.export("json", scope="all_sites")
    assert [s["site"] for s in json.load(open(target["p"]))["sites"]] == ["North yard", "South yard"]
    target["p"] = str(tmp_path / "north.csv")
    w.export("csv", scope="all")
    assert "site" not in open(target["p"]).readline()

    pytest.importorskip("reportlab")
    seen = {}

    def fake_exec(dlg):
        seen["scopes"] = [dlg.scope.itemData(i) for i in range(dlg.scope.count())]
        dlg.scope.setCurrentIndex(dlg.scope.findData("all_sites"))
        dlg.view3d.setChecked(False)
        return report_dialog.ReportDialog.Accepted

    monkeypatch.setattr(report_dialog.ReportDialog, "exec", fake_exec)
    monkeypatch.setattr("volcalc.gui.app.QMessageBox.question", staticmethod(lambda *a, **k: 0x00010000))  # No
    import volcalc.report as rep
    orig, got = rep.build_report, {}

    def spy(path, surface, vols, *a, **k):
        info = orig(path, surface, vols, *a, **k)
        got.update(info)
        return info

    monkeypatch.setattr(rep, "build_report", spy)
    target["p"] = str(tmp_path / "all.pdf")
    w.create_report()
    assert "all_sites" in seen["scopes"]
    assert got["sites"] == 2 and got["volumes"] == 4 and os.path.getsize(target["p"]) > 5000
    close(w)


def test_unload_and_reload_keeps_results(data, app, monkeypatch):
    import volcalc.gui.app as appmod

    monkeypatch.setattr(appmod, "KEEP_SURFACES", 1)  # only the active site's surface stays loaded
    w = window(app)
    w.open_project(str(data / "two.vcproj"))
    wait(w, app)
    first = w.items[0].result
    w.switch_site(1)
    wait(w, app)
    assert w.sites[0].surface is None and w.sites[0].items[0].result is first
    w.switch_site(0)
    wait(w, app)
    assert w.surface is not None and w.items[0].result is first and not w.dirty
    close(w)


def test_missing_surface_and_v1_project(data, app, tmp_path, monkeypatch):
    # one site's surface missing: the user declines to locate it; the volumes are still listed
    d = tmp_path / "moved"
    d.mkdir()
    shutil.copy(data / "synthetic_dem.tif", d / "synthetic_dem.tif")
    doc = json.load(open(data / "two.vcproj"))
    doc["sites"][1]["surface"].update(path=str(d / "gone.tif"), relative_path="gone.tif")
    doc["sites"][0]["surface"].update(path=str(d / "synthetic_dem.tif"), relative_path="synthetic_dem.tif")
    (d / "p.vcproj").write_text(json.dumps(doc))
    asked = []
    monkeypatch.setattr("volcalc.gui.app.QMessageBox.question",
                        staticmethod(lambda *a, **k: asked.append(a[2]) or 0x00010000))  # No
    w = window(app)
    w.open_project(str(d / "p.vcproj"))
    wait(w, app)
    w.switch_site(1)
    wait(w, app)
    assert len(asked) == 1 and "South yard" in asked[0]
    assert w.surface is None and len(w.items) == 1 and "not found" in w.surface_info.text()
    w.switch_site(0)
    wait(w, app)
    w.switch_site(1)
    assert len(asked) == 1  # not asked again this session
    close(w)

    # a version 1 (single-surface) project opens as one site named after its surface file
    v1 = {"format": "volcalc-project", "version": 1,
          "surface": {"path": str(data / "yard_b.tif"), "relative_path": None, "load_options": {}},
          "volumes": [{"name": "Box pile", "polygon": [list(c) for c in BOX.exterior.coords],
                       "settings": {"base": "lowest"}}],
          "view": {"selected": 0, "volume_units": ["m3"]}}
    (tmp_path / "old.vcproj").write_text(json.dumps(v1))
    p = load_project(str(tmp_path / "old.vcproj"))
    assert [s.name for s in p.sites] == ["yard_b"] and p.sites[0].view == {"selected": 0}
    w = window(app)
    w.open_project(str(tmp_path / "old.vcproj"))
    wait(w, app)
    assert [s.name for s in w.sites] == ["yard_b"] and w.items[0].result.net == pytest.approx(1000.0)
    assert w.volume_units == ["m3"]
    close(w)


def test_opening_a_file_adds_it_to_the_site(data, app, monkeypatch):
    """Opening a file while a site has data adds it to the site (as a point cloud editor loads another model);
    a new site and replacing the ★ surface are their own commands."""
    from PySide6.QtWidgets import QFileDialog, QInputDialog

    w = window(app)
    w.open_project(str(data / "two.vcproj"))
    wait(w, app)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(data / "yard_b.tif"), "")))
    w.open_surface()  # File ▸ Open while North yard has a surface
    wait(w, app)
    assert len(w.sites) == 2 and w.active == 0 and len(w.items) == 3
    assert [m.name for m in w.sites[0].surface_models] == ["yard_b"]
    assert not w.sites[0].surface_path.endswith("yard_b.tif")
    w.open_surface(target="replace")  # Replace the ★ Surface…: a new survey, the volumes recomputed on it
    wait(w, app)
    assert len(w.sites) == 2 and len(w.items) == 3 and w.sites[0].surface_path.endswith("yard_b.tif")
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("Pit", True)))
    w.new_site()  # + ▸ New Site…: asks for its first data
    wait(w, app)
    assert [s.name for s in w.sites] == ["North yard", "South yard", "Pit"] and w.active == 2
    assert w.items == [] and w.surface.source.endswith("yard_b.tif")
    close(w)
