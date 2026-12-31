"""Cross-sections: profiles along a line, with the bases of the volumes they cross."""
import json
import os

import numpy as np
import pytest

from volcalc import compute_volume, load_surface
from volcalc.io_vector import read_polygons
from volcalc.sections import Section, cut_fill_area, densify, next_name, profile, write_profile_csv

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEM = os.path.join(HERE, "sample_data", "synthetic_dem.tif")
POLYS = os.path.join(HERE, "sample_data", "synthetic_polygons.geojson")


@pytest.fixture(scope="module")
def site():
    s = load_surface(DEM)
    vols = [(n, p, compute_volume(s, p, name=n)) for n, p, _ in read_polygons(POLYS, s.crs)]
    return s, vols


def test_names_and_geometry():
    assert next_name([]) == "A–A′" and next_name(["A–A′", "B–B′"]) == "C–C′"
    assert next_name(["B–B′"]) == "A–A′"
    assert Section("A–A′").end_labels() == ("A", "A′") and Section("North").end_labels() == ("North", "North′")
    sec = Section("A–A′", [[0, 0], [3, 4], [3, 10]])
    assert sec.length == pytest.approx(11.0)
    xy, s, vs = densify(sec.xy, 1.0)
    assert s[-1] == pytest.approx(11.0) and list(vs) == [0.0, 5.0, 11.0] and np.all(np.diff(s) > 0)
    assert Section.from_dict(sec.to_dict()) == sec


def test_profile_through_a_pile(site):
    s, vols = site
    name, poly, r = vols[0]
    c, b = poly.centroid, poly.bounds
    sec = Section("A–A′", [[b[0] - 10, c.y], [b[2] + 10, c.y]])
    pr = profile(s, sec, vols)
    assert pr.length == pytest.approx(b[2] - b[0] + 20) and [n for n, _ in pr.bases] == [name]
    zb = pr.bases[0][1]
    inside = np.isfinite(zb)
    assert inside.any() and not inside[0] and not inside[-1]  # base only inside the perimeter
    # surface above the base on the pile; depth at the middle matches the volume's own dz there
    v = pr.at(pr.length / 2)
    assert v["bases"] and v["bases"][0][2] > 1.0
    assert v["z"] == pytest.approx(float(s.sample(np.array([v["x"]]), np.array([v["y"]]))[0]))
    cut, fill = cut_fill_area(pr)[0][1:]
    assert cut > 0 and fill < 1e-3
    # the cross-sectional area through the centre is about (volume / pile width) .. 2x that for a cone
    assert r.net / (b[2] - b[0]) < cut < 2.5 * r.net / (b[2] - b[0])


def test_profile_csv_and_png(site, tmp_path):
    from volcalc.sections import save_profile_png

    s, vols = site
    b = vols[0][1].bounds
    pr = profile(s, Section("B–B′", [[b[0], b[1]], [b[2], b[3]]]), vols)
    f = tmp_path / "p.csv"
    write_profile_csv(str(f), pr, "B–B′")
    lines = f.read_text().splitlines()
    assert lines[0].startswith('"# Cross-section B–B′') and lines[1].startswith("chainage,x,y,z_surface,z_base_")
    assert len(lines) == len(pr.s) + 2
    png = tmp_path / "p.png"
    save_profile_png(str(png), pr, "B–B′", exaggeration=2)
    assert png.stat().st_size > 5000


def test_report_includes_sections(site, tmp_path):
    from types import SimpleNamespace

    from pypdf import PdfReader

    from volcalc.report import ReportMeta, build_report
    from volcalc.volume import VolumeSettings

    s, vols = site
    vv = [SimpleNamespace(name=n, polygon=p, settings=VolumeSettings(), result=r, display={}) for n, p, r in vols]
    b = vols[0][1].bounds
    secs = [Section("A–A′", [[b[0] - 5, b[1]], [b[2] + 5, b[3]]]), Section("B–B′", [[b[0], b[3]], [b[2], b[1]]])]
    pdf = tmp_path / "r.pdf"
    build_report(str(pdf), s, vv, ReportMeta(include_3d=False), sections=[{"site": "", "surface": s, "sections": secs}])
    text = " ".join(" ".join(p.extract_text() for p in PdfReader(str(pdf)).pages).split())
    assert "Cross-sections" in text and "A–A′ —" in text and "B–B′ —" in text and "cross-sectional area" in text
    pdf2 = tmp_path / "r2.pdf"
    build_report(str(pdf2), s, vv, ReportMeta(include_3d=False, include_sections=False),
                 sections=[{"site": "", "surface": s, "sections": secs}])
    assert "Cross-sections" not in " ".join(p.extract_text() for p in PdfReader(str(pdf2)).pages)


def test_cli_profile(tmp_path, capsys):
    from volcalc.cli import main

    s = load_surface(DEM)
    b = s.bounds
    out = tmp_path / "p.csv"
    main(["profile", DEM, "--line", f"{b[0] + 5},{b[1] + 5} {b[2] - 5},{b[3] - 5}", "--polygons", POLYS,
          "--out-csv", str(out), "-q"])
    assert "A–A′:" in capsys.readouterr().out and out.exists()


def test_gui_sections(tmp_path, monkeypatch):
    monkeypatch.setenv("VOLCALC_NO_3D", "1")  # the classic 2D map (where the 3D engine is not available)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QInputDialog

    from volcalc.gui.app import MainWindow, TAB_MAP

    QApplication.instance() or QApplication([])
    s = load_surface(DEM)
    w = MainWindow()
    w.resize(1300, 900)
    w.show()
    w._surface_loaded(s, DEM, {})
    w.tabs.setCurrentIndex(TAB_MAP)
    for n, p, _ in read_polygons(POLYS, s.crs):
        w._polygon_drawn(np.asarray(p.exterior.coords)[:-1, :2])
    c0, c1 = w.items[0].polygon.centroid, w.items[1].polygon.centroid
    w.new_section()
    assert w.map.drawing and w.map.draw_kind == "section" and w.section_dock.isVisible()
    w.map.draft = [(c0.x - 60, c0.y), (c0.x, c0.y), (c1.x, c1.y)]
    w.map._finish()
    assert [x.name for x in w.section_list()] == ["A–A′"] and not w.map.drawing
    p = w.section_panel
    assert p.prof is not None and len(p.prof.bases) == 2 and "cut" in p.info.text()
    assert w.map.sections and w.map.current_section == 0
    # hover -> readout and a marker on the map
    from PySide6.QtCore import QPointF

    p._moved(p.vb.mapViewToScene(QPointF(p.prof.length * 0.3, float(np.nanmean(p.prof.z)))))
    assert "along" in p.readout.text() and len(w.map._section_marker.data) == 1
    # layers panel lists it
    w._refresh_layers()
    assert any(ly.key == "sections" and len(ly.children) == 1 for ly in w.layers.layer_list())
    # rename, a second one, delete, undo
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("North–North′", True)))
    w.rename_section(0)
    assert w.section_list()[0].name == "North–North′"
    w.new_section()
    w.map.draft = [(c1.x - 20, c1.y - 20), (c1.x + 20, c1.y + 20)]
    w.map._finish()
    assert [x.name for x in w.section_list()] == ["North–North′", "A–A′"]
    w.delete_section(0)
    assert [x.name for x in w.section_list()] == ["A–A′"]
    w.undo()
    assert [x.name for x in w.section_list()] == ["North–North′", "A–A′"]
    # a changed volume redraws the profile's base
    before = p.prof
    w.compute(0)
    assert p.prof is not before
    # saved with the project and back
    path = str(tmp_path / "s.vcproj")
    assert w._write_project(path)
    d = json.load(open(path))
    assert [x["name"] for x in d["sites"][0]["sections"]] == ["North–North′", "A–A′"]
    w.dirty = False
    w.close()
    w2 = MainWindow()
    w2.open_project(path)
    assert [x.name for x in w2.section_list()] == ["North–North′", "A–A′"]
    w2.dirty = False
    w2.close()
