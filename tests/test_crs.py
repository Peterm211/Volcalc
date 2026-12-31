"""Defining coordinate systems: the core helpers, surfaces and orthophotos loaded with a defined system,
projects, the command line, and the app's dialogs."""
import json
import os
import time

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from volcalc import crs as C
from volcalc import load_surface

SP_X0, SP_Y1 = 2999850.0, 1500150.0  # Colorado Central state plane, US survey feet


def _dem(path, crs, x0=SP_X0, y1=SP_Y1, n=200, px=1.0):
    yy, xx = np.mgrid[0:n, 0:n]
    z = (300 + 20 * np.exp(-((xx - n / 2) ** 2 + (yy - n / 2) ** 2) / 800.0)).astype("float32")
    with rasterio.open(path, "w", driver="GTiff", width=n, height=n, count=1, dtype="float32", crs=crs,
                       transform=from_origin(x0, y1, px, px)) as d:
        d.write(z, 1)
    return str(path)


def test_parse_text_and_describe():
    assert C.to_text(C.parse("6428")) == "EPSG:6428"
    assert C.to_text(C.parse("6428+6360")) == "EPSG:6428+6360"
    assert C.parse("") is None and C.to_text(None) is None
    with pytest.raises(ValueError):
        C.parse("not a crs")
    d = C.describe("EPSG:6428+6360")
    assert d.horizontal == "NAD83(2011) / Colorado Central (ftUS)" and d.horizontal_unit == "US ft"
    assert d.vertical == "NAVD88 height (ftUS)" and d.code == "EPSG:6428+6360"
    assert C.same("EPSG:6428", C.parse("6428")) and not C.same("EPSG:6428", "EPSG:6427")


def test_search_and_utm():
    r = C.search("colorado ftus")
    assert any(e.code == "6428" for e in r) and all("colorado" in (e.name + e.area).lower() for e in r)
    assert C.search("6428")[0].code == "6428"
    assert C.search("") == []
    assert C.to_text(C.utm(18, True, "WGS 84")) == "EPSG:32618"
    assert C.to_text(C.utm(18, True, "NAD83(2011)")) == "EPSG:6347"
    assert C.to_text(C.utm(33, False, "WGS 84")) == "EPSG:32733"
    with pytest.raises(ValueError):
        C.utm(61, True)
    assert C.utm_zone_for("EPSG:6428", (SP_X0, SP_Y1 - 100, SP_X0 + 100, SP_Y1)) == (13, True)  # Denver area
    assert C.utm_zone_for(None, (0, 0, 1, 1)) is None


def test_area_check_catches_feet_read_as_metres():
    b = (SP_X0, SP_Y1 - 2000, SP_X0 + 2000, SP_Y1)  # US-ft coordinates
    assert C.check_area("EPSG:6428", b).ok is True
    chk = C.check_area("EPSG:6427", b)  # the metre system: puts the data far east, in the sea
    assert chk.ok is False and chk.suggestion == "EPSG:6428"
    gtiff = C.parse(rasterio.crs.CRS.from_epsg(6427).to_wkt())  # a CRS from a file has no area of use
    assert C.check_area(gtiff, b).suggestion == "EPSG:6428"
    assert C.check_area("EPSG:4326", (-105.0, 39.7, -104.9, 39.8)).ok is True
    assert C.check_area("EPSG:4326", b).ok is False


def test_from_file(tmp_path):
    p = _dem(tmp_path / "d.tif", "EPSG:6428")
    assert C.to_text(C.from_file(p)) == "EPSG:6428"
    prj = tmp_path / "x.prj"
    prj.write_text(C.parse("EPSG:32618").to_wkt("WKT1_ESRI"))
    assert "UTM zone 18N" in C.from_file(str(prj)).name


def test_load_with_defined_crs(tmp_path):
    p = _dem(tmp_path / "wrong.tif", "EPSG:6427")  # US-ft coordinates tagged as metres
    s = load_surface(p, crs="EPSG:6428+6360")
    assert s.crs.name.startswith("NAD83(2011) / Colorado Central (ftUS)") and s.info["crs_defined"]
    assert s.info["file_crs"] == "NAD83(2011) / Colorado Central"
    from volcalc.units import units_from_crs

    assert units_from_crs(s.crs).xy_name == "US ft" and not units_from_crs(s.crs).z_assumed
    n = load_surface(p, crs=C.NONE)
    assert n.crs is None and n.info["crs_defined"]
    assert load_surface(p).crs.name == "NAD83(2011) / Colorado Central"


def test_ortho_defined_crs_shift_and_black(tmp_path):
    from volcalc.ortho import OrthoOptions, attach, placement, read_ortho

    s = load_surface(_dem(tmp_path / "d.tif", "EPSG:6428"))
    img = np.full((3, 100, 100), 150, np.uint8)
    img[:, :20, :] = 0  # a black collar along the top
    img[:, 50:55, 50:55] = 0  # a black spot inside
    o = tmp_path / "o.tif"
    with rasterio.open(o, "w", driver="GTiff", width=100, height=100, count=3, dtype="uint8",
                       transform=from_origin(SP_X0, SP_Y1, 2.0, 2.0)) as d:  # no coordinate system
        d.write(img)
    with pytest.raises(ValueError, match="no coordinate system"):
        read_ortho(str(o), s)
    rgba, tr = read_ortho(str(o), s, options=OrthoOptions(crs="EPSG:6428", clear_black=True))
    assert (rgba[: int(rgba.shape[0] * 0.15), :, 3] == 0).all()  # the collar is cleared
    r, c = int(rgba.shape[0] * 0.52), int(rgba.shape[1] * 0.52)
    assert rgba[r, c, 3] == 255  # the inside spot is kept
    assert placement(str(o), s, OrthoOptions(crs="EPSG:6428"))["cover"] == pytest.approx(1.0)
    assert placement(str(o), s, OrthoOptions(crs="EPSG:6428", shift_x=100))["cover"] == pytest.approx(0.5)
    assert placement(str(o), s, OrthoOptions(crs="EPSG:6427"))["cover"] == 0  # read as metres: elsewhere
    shifted, tr2 = read_ortho(str(o), s, options=OrthoOptions(crs="EPSG:6428", shift_x=40))
    assert tr2.c == pytest.approx(SP_X0 + 40)  # the image now starts 40 ft east
    attach(s, rgba, tr)
    assert OrthoOptions.from_dict(OrthoOptions(crs="EPSG:6428", contrast=True).to_dict()).contrast


def test_project_keeps_crs_and_ortho_options(tmp_path):
    from shapely.geometry import box

    from volcalc.project import Project, ProjectVolume, Site, load_project, save_project
    from volcalc.volume import VolumeSettings

    p = _dem(tmp_path / "d.tif", "EPSG:6427")
    site = Site(name="A", surface_path=p, surface_kwargs={"crs": "EPSG:6428+6360"}, ortho_path=p,
                ortho_options={"crs": "EPSG:6428", "clear_black": True},
                volumes=[ProjectVolume("v", box(SP_X0 + 10, SP_Y1 - 50, SP_X0 + 50, SP_Y1 - 10), VolumeSettings())])
    save_project(str(tmp_path / "p.vcproj"), Project(sites=[site]))
    back = load_project(str(tmp_path / "p.vcproj")).sites[0]
    assert back.surface_kwargs["crs"] == "EPSG:6428+6360"
    assert back.ortho_options == {"crs": "EPSG:6428", "clear_black": True}
    assert C.to_text(C.from_file(str(tmp_path / "p.vcproj"))) == "EPSG:6428+6360"


def test_cli_crs(tmp_path):
    from volcalc.cli import main

    p = _dem(tmp_path / "wrong.tif", "EPSG:6427")
    g = tmp_path / "a.geojson"
    poly = {"type": "Polygon", "coordinates": [[[SP_X0 + 60, SP_Y1 - 140], [SP_X0 + 140, SP_Y1 - 140],
                                                [SP_X0 + 140, SP_Y1 - 60], [SP_X0 + 60, SP_Y1 - 60],
                                                [SP_X0 + 60, SP_Y1 - 140]]]}
    g.write_text(json.dumps({"type": "FeatureCollection",
                             "crs": {"type": "name", "properties": {"name": "EPSG:6428"}},
                             "features": [{"type": "Feature", "properties": {"name": "A"}, "geometry": poly}]}))
    out = tmp_path / "r.json"
    main(["compute", p, "--polygons", str(g), "--crs", "6428+6360", "--out-json", str(out), "-q"])
    r = json.loads(out.read_text())["results"][0]
    assert r["units"]["xy"] == "US ft" and r["net"] > 0


def _app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_crs_dialog_flow(tmp_path):
    _app()
    from volcalc.gui.crs_dialog import CrsDialog

    p = _dem(tmp_path / "wrong.tif", "EPSG:6427")
    s = load_surface(p)
    d = CrsDialog("wrong.tif", s.crs, C.from_file(p), s.bounds, True)
    assert d.b_suggest.isVisibleTo(d) and d.b_suggest.property("crs") == "EPSG:6428"
    d.search.setText("colorado ftus")
    d._run_search()
    assert d.tree.topLevelItemCount() > 3
    d._use_suggestion()
    d.v_combo.setCurrentIndex(d.v_combo.findData("EPSG:6360"))
    d._update()
    assert C.to_text(d.crs()) == "EPSG:6428+6360" and d.check.text().startswith("✓")
    d.utm_zone.setValue(13)  # (its guess came from the wrong, metre system the file declares)
    d._use_utm()
    assert "UTM zone 13N" in d.crs().name and C.describe(d.crs()).vertical.startswith("NAVD88")
    d._use_file_crs()
    assert C.same(d.crs(), "EPSG:6427")


def test_app_define_crs_and_ortho_properties(tmp_path, monkeypatch):
    app = _app()
    from volcalc.gui import crs_dialog
    from volcalc.gui.app import MainWindow

    p = _dem(tmp_path / "wrong.tif", "EPSG:6427")
    w = MainWindow()

    def wait():
        t0 = time.time()
        app.processEvents()
        while (w._loading or w.pool.activeThreadCount()) and time.time() - t0 < 60:
            app.processEvents()
            time.sleep(0.02)
        for _ in range(5):
            app.processEvents()

    w.open_surface(p, kwargs={}, target="replace")
    wait()
    assert w.units.xy_name == "m"
    monkeypatch.setattr(crs_dialog, "define_crs", lambda *a, **k: (True, C.parse("EPSG:6428+6360")))
    w.define_surface_crs()
    wait()
    assert w.surface_kwargs["crs"] == "EPSG:6428+6360" and w.units.xy_name == "US ft"
    assert "defined in VolCalc" in w.surface_info.text()
    # back to the file's own: the option is dropped
    monkeypatch.setattr(crs_dialog, "define_crs", lambda *a, **k: (True, C.parse("EPSG:6427")))
    w.define_surface_crs()
    wait()
    assert "crs" not in w.surface_kwargs and w.units.xy_name == "m"
    # orthophoto: defined system + black edges through the properties' apply
    o = tmp_path / "o.tif"
    img = np.full((3, 100, 100), 150, np.uint8)
    img[:, :10] = 0
    with rasterio.open(o, "w", driver="GTiff", width=100, height=100, count=3, dtype="uint8",
                       transform=from_origin(SP_X0, SP_Y1, 2.0, 2.0)) as d:
        d.write(img)
    from volcalc.ortho import OrthoOptions

    w.sites[w.active].ortho_path = str(o)
    w._apply_ortho(str(o), OrthoOptions(crs="EPSG:6427", clear_black=True))
    wait()
    st = w.sites[w.active]
    assert st.ortho_options == {"crs": "EPSG:6427", "clear_black": True}
    assert w.surface.ortho is not None and (w.surface.ortho[:5, :, 3] == 0).all()
    assert w.map.effective_mode() == "ortho"
    w._set_dirty(False)
    w.close()
