"""Surface models (extra DEMs / DSMs): matching to the site surface, volumes down to a model or from one,
changes between surfaces, projects, the command line and the app."""
import json
import os
import time

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_bounds
from rasterio.warp import transform_bounds
from shapely.geometry import Point

from volcalc import load_surface
from volcalc.base import BaseMethod
from volcalc.models import Change, SurfaceModel, change_rgba, compute_change, match_surface
from volcalc.volume import VolumeSettings, compute_volume

HERE = os.path.dirname(__file__)
DEM = os.path.join(HERE, "..", "sample_data", "synthetic_dem.tif")  # US survey feet
US_FT = 1200 / 3937
GROUND_FT = 590.0


@pytest.fixture(scope="module")
def site():
    return load_surface(DEM)


@pytest.fixture(scope="module")
def ground(tmp_path_factory, site):
    """Flat ground at 590 US ft, but as a UTM DEM in metres: it must be reprojected and converted."""
    left, bottom, right, top = transform_bounds(site.crs.to_wkt(), "EPSG:32613", *site.bounds)
    p = tmp_path_factory.mktemp("models") / "ground.tif"
    with rasterio.open(p, "w", driver="GTiff", width=150, height=150, count=1, dtype="float32", crs="EPSG:32613",
                       transform=from_bounds(left, bottom, right, top, 150, 150)) as d:
        d.write(np.full((150, 150), GROUND_FT * US_FT, np.float32), 1)
    return str(p)


def _poly(site, r=40):
    x0, y0, x1, y1 = site.bounds
    return Point((x0 + x1) / 2, (y0 + y1) / 2).buffer(r, 64)


def test_match_reprojects_and_converts_units(site, ground):
    m = match_surface(load_surface(ground), site)
    assert m.crs.equals(site.crs) and np.nanmax(np.abs(m.z - GROUND_FT)) < 1e-3
    assert any("reprojected" in n for n in m.info["matched"]) and any("US ft" in n for n in m.info["matched"])
    same = match_surface(site, site)
    assert same is site


def test_volume_down_to_a_model_equals_the_change(site, ground):
    m = match_surface(load_surface(ground), site)
    poly = _poly(site)
    s = VolumeSettings(base=BaseMethod.SURFACE, base_surface="ground")
    r = compute_volume(site, poly, s, base_model=m)
    assert r.base_label == "Surface Model (ground)" and r.base_stats["perimeter_z_mean"] == pytest.approx(GROUND_FT)
    # by hand: the surface above 590 ft inside the polygon
    c = compute_change(site, m, poly)
    assert r.net == pytest.approx(c.net, rel=0.01) and c.loss == 0
    with pytest.raises(ValueError, match="surface model"):
        compute_volume(site, poly, s)  # no model given
    tri = compute_volume(site, poly, VolumeSettings())
    assert abs(tri.net) < r.net  # the default base sits on the pile's toe, far above the old ground


def test_partial_model_cover_warns(site, tmp_path):
    x0, y0, x1, y1 = site.bounds
    p = tmp_path / "half.tif"
    with rasterio.open(p, "w", driver="GTiff", width=50, height=100, count=1, dtype="float32", crs=site.crs.to_wkt(),
                       transform=from_bounds(x0, y0, (x0 + x1) / 2, y1, 50, 100)) as d:
        d.write(np.full((100, 50), GROUND_FT, np.float32), 1)
    m = match_surface(load_surface(str(p)), site)
    r = compute_volume(site, _poly(site), VolumeSettings(base=BaseMethod.SURFACE, base_surface="half"), base_model=m)
    assert any("no data under" in w for w in r.warnings)


def test_change_and_colours(site, ground):
    c = compute_change(site, load_surface(ground), threshold=0.5, label="now − ground")
    assert c.gain > 0 and c.loss == 0 and c.net == c.gain and c.dz.shape == site.z.shape
    assert c.units["volume_label"] == "US ft³" and c.dz_min > -1e-3
    rgba, lim = change_rgba(np.array([[-2.0, 0.0, 2.0, np.nan]]), threshold=0.1)
    assert rgba[0, 0, 0] > rgba[0, 0, 2] and rgba[0, 2, 2] > rgba[0, 2, 0]  # red loss, blue gain
    assert rgba[0, 1, 3] == 0 and rgba[0, 3, 3] == 0  # no change / no data: clear
    from affine import Affine

    from volcalc.surface import Surface

    far = Surface(site.z.copy(), Affine.translation(1e6, 0) * site.transform, site.crs)  # 1,000,000 ft east
    with pytest.raises(ValueError, match="overlap"):
        compute_change(site, far)


def test_project_keeps_models(tmp_path, ground):
    from shapely.geometry import box

    from volcalc.project import Project, ProjectVolume, Site, load_project, save_project
    from volcalc.project_folder import project_files

    st = Site(name="A", surface_path=os.path.abspath(DEM),
              surface_models=[SurfaceModel("ground", ground, "DEM", visible=False)], volume_surface="",
              changes=[Change("", "ground")],
              volumes=[ProjectVolume("v", box(0, 0, 1, 1), VolumeSettings(base=BaseMethod.SURFACE,
                                                                         base_surface="ground"))])
    save_project(str(tmp_path / "p.vcproj"), Project(sites=[st]))
    b = load_project(str(tmp_path / "p.vcproj")).sites[0]
    assert b.surface_models[0].name == "ground" and b.surface_models[0].path == ground
    assert not b.surface_models[0].visible and b.changes[0].b == "ground" and b.changes[0].label
    assert b.volumes[0].settings.base == BaseMethod.SURFACE and b.volumes[0].settings.base_surface == "ground"
    assert any(f.kind == "model" for f in project_files([b]))
    # a change or volume surface naming a model that isn't there is dropped
    doc = json.loads((tmp_path / "p.vcproj").read_text())
    doc["sites"][0]["volume_surface"] = "nope"
    doc["sites"][0]["changes"].append({"a": "nope", "b": ""})
    (tmp_path / "p.vcproj").write_text(json.dumps(doc))
    b = load_project(str(tmp_path / "p.vcproj")).sites[0]
    assert b.volume_surface == "" and len(b.changes) == 1


def test_cli_surface_base_and_change(ground, tmp_path, capsys):
    from volcalc.cli import main

    polys = os.path.join(HERE, "..", "sample_data", "synthetic_polygons.geojson")
    out = tmp_path / "r.json"
    main(["compute", DEM, "--polygons", polys, "--base", "surface_model", "--base-surface", ground,
          "--out-json", str(out), "-q"])
    res = json.loads(out.read_text())["results"]
    assert res[0]["base_method"] == "surface_model" and all(r["net"] > 0 for r in res)
    with pytest.raises(SystemExit):
        main(["compute", DEM, "--polygons", polys, "--base", "surface_model", "-q"])
    cj = tmp_path / "c.json"
    tif = tmp_path / "dz.tif"
    main(["change", DEM, ground, "--polygons", polys, "--out-json", str(cj), "--out-tif", str(tif), "-q"])
    ch = json.loads(cj.read_text())["results"]
    assert len(ch) == 3 and ch[0]["gain"] > 0
    with rasterio.open(tif) as d:
        assert d.count == 1 and d.crs is not None


def test_app_models(ground, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox

    from volcalc.gui.app import MainWindow, VolumeItem

    app = QApplication.instance() or QApplication([])
    w = MainWindow()

    def wait():
        t0 = time.time()
        app.processEvents()
        while (w._loading or w.pool.activeThreadCount()) and time.time() - t0 < 60:
            app.processEvents()
            time.sleep(0.02)
        for _ in range(5):
            app.processEvents()

    w.open_surface(DEM, kwargs={}, target="replace")
    wait()
    poly = _poly(w.surface)
    w._add_item(VolumeItem("pile", poly), compute=True)
    tri = w.items[0].result.net
    w.add_surface_model(ground)
    wait()
    st = w.sites[w.active]
    assert "ground" in st.model_surfaces
    w._refresh_layers()
    keys = [ly.key for ly in w.layers.layer_list()]
    assert "model:0" in keys  # each dataset at the top of the Layers panel
    # the volume down to the model
    w.items[0].settings.base = BaseMethod.SURFACE
    w.items[0].settings.base_surface = "ground"
    w.compute(0)
    assert w.items[0].result.net > tri and "Surface Model" in w.items[0].result.base_label
    # ★ the model: the flat ground gives no volume above the default base; the DEM stays in the site
    w.items[0].settings.base = BaseMethod.TRIANGULATED
    star = w._star_name()
    w.use_for_volumes(0)
    wait()
    assert w._star_name() == "ground" and st.surface_models[0].name == star
    assert w.items[0].result is not None and abs(w.items[0].result.net) < 1.0
    w.use_for_volumes(0)  # and back
    wait()
    assert w._star_name() == star and st.surface_models[0].name == "ground"
    assert w.items[0].result.net == pytest.approx(tri)
    # a change layer, shown on the map
    monkeypatch.setattr(QMessageBox, "exec", lambda self: 0)
    w.add_change("", "ground")
    assert st.change_results[st.changes[0].label].gain > 0
    assert any(k.startswith("change:") for k, *_ in w.map.extra_images)
    assert any(k.startswith("model:") for k, *_ in w.map.extra_images)
    w._layer_toggled("models", 0, False)
    assert not any(k.startswith("model:") for k, *_ in w.map.extra_images)
    # removing the model drops its change and base uses
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    w.remove_model(0)
    assert not st.surface_models and not st.changes and not w.map.extra_images
    w._set_dirty(False)
    w.close()


def test_old_project_volume_surface_becomes_star(tmp_path):
    """Projects from before ★ computed volumes from a model: on opening, that model is the ★ dataset."""
    import json

    from volcalc.project import load_project

    p = tmp_path / "old.vcproj"
    doc = {"format": "volcalc-project", "version": 2, "sites": [{
        "name": "Yard", "surface": {"path": str(tmp_path / "cloud.laz"), "load_options": {"resolution": 0.5}},
        "surface_models": [{"name": "dsm", "path": str(tmp_path / "dsm.tif"), "kind": "DSM"}],
        "volume_surface": "dsm",
        "changes": [{"a": "dsm", "b": ""}],
        "volumes": [{"name": "v", "polygon": [[0, 0], [1, 0], [1, 1], [0, 0]],
                     "settings": {}}]}]}
    p.write_text(json.dumps(doc))
    st = load_project(str(p)).sites[0]
    assert st.surface_name == "dsm" and st.volume_surface == ""
    assert st.surface_stored_path.endswith("dsm.tif") and st.surface_kwargs == {}
    m = st.surface_models[0]
    assert m.name == "cloud" and m.kind == "Point cloud" and m.kwargs == {"resolution": 0.5}
    assert (st.changes[0].a, st.changes[0].b) == ("", "cloud")  # the references follow


def test_point_cloud_added_to_a_dem_site(tmp_path):
    """A point cloud added to a DEM site is a dataset of its own: its points and surface show in the viewer."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.app import TAB_MAP, MainWindow

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    w.show()

    def wait():
        t0 = time.time()
        app.processEvents()
        while (w._loading or w.pool.activeThreadCount()) and time.time() - t0 < 60:
            app.processEvents()
            time.sleep(0.02)
        for _ in range(10):
            app.processEvents()

    w.tabs.setCurrentIndex(TAB_MAP)
    w.open_surface(DEM, kwargs={}, target="replace")
    wait()
    laz = os.path.join(HERE, "..", "sample_data", "synthetic_piles.laz")
    w.add_data(os.path.abspath(laz), kwargs={"resolution": 1.0})
    wait()
    st = w.sites[w.active]
    m = st.surface_models[0]
    assert m.point_cloud and m.kind == "Point cloud"
    surf = st.model_surfaces[m.name]
    assert surf.display_xyz is not None and len(surf.display_xyz) > 1000
    w._refresh_layers()
    lay = {ly.key: ly for ly in w.layers.layer_list()}
    assert lay["model:0"].checked and lay["modelsurf:0"].checked  # its points, and its surface under Surfaces
    groups = [ly.key for ly in w.layers.layers]
    assert groups[:2] == ["group:pointclouds", "group:surfaces"]
    v = w.view3d
    if v is not None and v.ok:
        w._push_overlays()
        assert "dataset_0_points" in v.plotter.actors and "dataset_0_surface" in v.plotter.actors
        w._layer_toggled("model:0", -1, False)  # untick: the points go
        wait()
        w._push_overlays()
        assert "dataset_0_points" not in v.plotter.actors and "dataset_0_surface" in v.plotter.actors
    w._set_dirty(False)
    w.close()
